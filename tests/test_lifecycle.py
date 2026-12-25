from __future__ import annotations

import asyncio
import zlib
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, PropertyMock

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from erlc_bot.lifecycle import (
    CommitInfo,
    build_lifecycle_webhook_payload,
    classify_startup_event,
    format_uptime,
    read_local_git_commit,
)
from erlc_bot.main import ErlcBot


def test_read_local_git_commit_from_dot_git_and_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("GIT_COMMIT_SHA", raising=False)
    monkeypatch.delenv("GITHUB_SHA", raising=False)
    monkeypatch.delenv("GIT_COMMIT_MESSAGE", raising=False)
    monkeypatch.delenv("GITHUB_REPO_URL", raising=False)

    sha = "a1b2c3d4e5f60718293a4b5c6d7e8f9012345678"
    git_dir = tmp_path / ".git"
    (git_dir / "refs" / "heads").mkdir(parents=True)
    (git_dir / "HEAD").write_text("ref: refs/heads/master\n", encoding="utf-8")
    (git_dir / "refs" / "heads" / "master").write_text(f"{sha}\n", encoding="utf-8")

    # Create a loose commit object with a subject line
    obj_dir = git_dir / "objects" / sha[:2]
    obj_dir.mkdir(parents=True)
    body = b"tree 0000\nauthor Joey <j@example.com> 0 +0000\n\nAdd lifecycle webhook alerts\n\nBody details\n"
    raw_obj = f"commit {len(body)}\x00".encode("utf-8") + body
    (obj_dir / sha[2:]).write_bytes(zlib.compress(raw_obj))

    info = read_local_git_commit(tmp_path)
    assert info.sha == sha
    assert info.short_sha == "a1b2c3d"
    assert info.message == "Add lifecycle webhook alerts"
    assert info.commit_url == f"https://github.com/Joeysamf/Vector/commit/{sha}"

    # Env override wins over local .git
    env_sha = "11223344556677889900aabbccddeeff00112233"
    monkeypatch.setenv("GIT_COMMIT_SHA", env_sha)
    monkeypatch.setenv("GIT_COMMIT_MESSAGE", "Deploy from CI")
    info_env = read_local_git_commit(tmp_path)
    assert info_env.sha == env_sha
    assert info_env.message == "Deploy from CI"
    assert info_env.commit_url == f"https://github.com/Joeysamf/Vector/commit/{env_sha}"


def test_classify_startup_event_all_modes() -> None:
    sha_a = "aaaaaaa000000000000000000000000000000000"
    sha_b = "bbbbbbb000000000000000000000000000000000"

    # First boot ever -> online
    ev, _ = classify_startup_event(
        previous_sha=None,
        current_sha=sha_a,
        previous_state=None,
        last_shutdown_at=None,
        now=1000.0,
    )
    assert ev == "online"

    # Commit changed -> updated
    ev, _ = classify_startup_event(
        previous_sha=sha_a,
        current_sha=sha_b,
        previous_state="stopped",
        last_shutdown_at=990.0,
        now=1000.0,
    )
    assert ev == "updated"

    # Same commit, quick shutdown -> restarted
    ev, note = classify_startup_event(
        previous_sha=sha_a,
        current_sha=sha_a,
        previous_state="stopped",
        last_shutdown_at=985.0,
        now=1000.0,
    )
    assert ev == "restarted"
    assert note and "15s" in note

    # Same commit, previous run crashed while running -> restarted
    ev, note = classify_startup_event(
        previous_sha=sha_a,
        current_sha=sha_a,
        previous_state="running",
        last_shutdown_at=None,
        now=5000.0,
    )
    assert ev == "restarted"
    assert note is not None

    # Same commit, cleanly stopped a long time ago -> online
    ev, _ = classify_startup_event(
        previous_sha=sha_a,
        current_sha=sha_a,
        previous_state="stopped",
        last_shutdown_at=1000.0,
        now=2000.0,
    )
    assert ev == "online"


def test_build_lifecycle_webhook_payload_contains_github_links() -> None:
    prev_sha = "1111111000000000000000000000000000000000"
    cur_sha = "2222222000000000000000000000000000000000"
    commit = CommitInfo(sha=cur_sha, message="Fix dropdown width")

    payload = build_lifecycle_webhook_payload(
        event="updated",
        commit=commit,
        bot_name="Vector",
        bot_id=12345,
        guild_count=12,
        previous_sha=prev_sha,
    )
    embed = payload["embeds"][0]
    assert embed["title"] == "🚀 Bot Updated"
    assert embed["url"] == f"https://github.com/Joeysamf/Vector/commit/{cur_sha}"
    fields = {f["name"]: f["value"] for f in embed["fields"]}
    assert f"https://github.com/Joeysamf/Vector/commit/{cur_sha}" in fields["GitHub Commit"]
    assert "https://github.com/Joeysamf/Vector/compare/1111111...2222222" in fields["GitHub Commit"]
    assert fields["Commit Message"] == "Fix dropdown width"

    shut = build_lifecycle_webhook_payload(
        event="shutdown",
        commit=commit,
        bot_name="Vector",
        bot_id=12345,
        guild_count=12,
        uptime_seconds=3665,
    )
    shut_embed = shut["embeds"][0]
    assert shut_embed["title"] == "🔴 Bot Shutting Down"
    shut_fields = {f["name"]: f["value"] for f in shut_embed["fields"]}
    assert shut_fields["Uptime"] == "1h 1m 5s"
    assert format_uptime(90061) == "1d 1h 1m 1s"


def test_bot_lifecycle_webhooks_end_to_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    received: list[dict[str, Any]] = []

    async def _run() -> None:
        app = web.Application()

        async def _hook(request: web.Request) -> web.Response:
            received.append(await request.json())
            return web.Response(status=204)

        app.router.add_post("/webhook", _hook)

        async with TestServer(app) as srv:
            hook_url = str(srv.make_url("/webhook"))
            monkeypatch.setenv("ERROR_WEBHOOK_URL", hook_url)
            sha1 = "aaaa111000000000000000000000000000000000"
            sha2 = "bbbb222000000000000000000000000000000000"
            monkeypatch.setenv("GIT_COMMIT_SHA", sha1)
            monkeypatch.setenv("GIT_COMMIT_MESSAGE", "Initial release")

            async def _boot_and_close(
                *, trigger_reconnect: bool = False
            ) -> None:
                bot = ErlcBot(
                    config_path=tmp_path / "guilds.json",
                    enable_dashboard=False,
                    enable_lifecycle_webhooks=True,
                    license_mode="disabled",
                )
                bot.clear_stale_guild_commands_once = AsyncMock(return_value=0)  # type: ignore[method-assign]
                bot.license.heartbeat = AsyncMock()  # type: ignore[method-assign]
                bot.mod_scenes.cleanup_empty_scenes = AsyncMock()  # type: ignore[method-assign]
                monkeypatch.setattr(
                    type(bot),
                    "user",
                    PropertyMock(return_value=SimpleNamespace(id=999, display_name="Vector")),
                )
                monkeypatch.setattr(type(bot), "guilds", PropertyMock(return_value=[]))
                await bot.on_ready()
                if trigger_reconnect:
                    # Second on_ready (gateway resume) must not duplicate webhook
                    await bot.on_ready()
                await bot.close()

            # 1. Cold start -> online, then shutdown -> shutdown
            await _boot_and_close(trigger_reconnect=True)
            assert [p["embeds"][0]["title"] for p in received] == [
                "🟢 Bot Online",
                "🔴 Bot Shutting Down",
            ]

            # 2. Immediate restart on same commit -> restarted, then shutdown
            await _boot_and_close()
            assert [p["embeds"][0]["title"] for p in received[-2:]] == [
                "🔄 Bot Restarted",
                "🔴 Bot Shutting Down",
            ]

            # 3. Boot on a new commit -> updated (with compare link), then shutdown
            monkeypatch.setenv("GIT_COMMIT_SHA", sha2)
            monkeypatch.setenv("GIT_COMMIT_MESSAGE", "Second release")
            await _boot_and_close()
            assert [p["embeds"][0]["title"] for p in received[-2:]] == [
                "🚀 Bot Updated",
                "🔴 Bot Shutting Down",
            ]
            update_embed = received[-2]["embeds"][0]
            assert f"https://github.com/Joeysamf/Vector/commit/{sha2}" in update_embed["url"]
            fields = {f["name"]: f["value"] for f in update_embed["fields"]}
            assert "compare/aaaa111...bbbb222" in fields["GitHub Commit"]

    asyncio.run(_run())
