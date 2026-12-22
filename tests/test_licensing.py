"""Comprehensive tests for open-source licensing, self-hosted heartbeat, and owner /admin panel."""

from __future__ import annotations

import asyncio
import sqlite3
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import discord
import pytest
from aiohttp import web

try:
    from cryptography.fernet import Fernet
except ImportError:  # pragma: no cover
    Fernet = None  # type: ignore[assignment]

from erlc_bot.config import GuildConfig, SecretCipher
from erlc_bot.dashboard import SESSION_COOKIE_NAME, DashboardSession
from erlc_bot.database import BotDatabase
from erlc_bot.licensing import (
    ALL_FEATURES,
    LicenseAuthority,
    LicenseClient,
    LicenseValidationError,
    hash_license_key,
)
from erlc_bot.main import EXIT_CODE_FATAL_CONFIG, ErlcBot


def _make_cipher() -> SecretCipher:
    if Fernet is None:
        return SecretCipher("")
    return SecretCipher(Fernet.generate_key().decode("utf-8"))


def _make_member(
    user_id: int = 1001, *, manage_guild: bool = True, role_ids: list[int] | None = None
) -> discord.Member:
    m = MagicMock(spec=discord.Member)
    m.id = user_id
    m.mention = f"<@{user_id}>"
    m.__str__ = MagicMock(return_value=f"User{user_id}")
    m.bot = False
    m.guild_permissions = SimpleNamespace(manage_guild=manage_guild, administrator=manage_guild)
    m.roles = [SimpleNamespace(id=r) for r in (role_ids or [])]
    return m


def _make_guild_stub(guild_id: int, name: str = "Test RP", member_count: int = 42) -> MagicMock:
    g = MagicMock(spec=discord.Guild)
    g.id = guild_id
    g.name = name
    g.member_count = member_count
    g.icon = None
    g.leave = AsyncMock()
    return g


def test_license_key_lifecycle_hashing_and_limits(tmp_path: Path) -> None:
    db = BotDatabase(tmp_path / "bot.db")
    auth = LicenseAuthority(db, cipher=_make_cipher())

    rec, raw_key = auth.create_key(
        label="Customer One",
        created_by=999,
        key_type="hosted",
        max_guilds=1,
        max_instances=1,
        features={"music": False},
    )
    assert raw_key.startswith("erlc_live_")
    assert rec["key_hash"] == hash_license_key(raw_key)

    # Raw key must never be stored in SQLite
    raw_bytes = (tmp_path / "bot.db").read_bytes()
    assert raw_key.encode("utf-8") not in raw_bytes

    # Wrong mode rejected (hosted-only key cannot validate self-hosted)
    code, resp = auth.validate_self_hosted(raw_key, instance_id="inst-1")
    assert code == 403
    assert resp["status"] == "wrong_type"

    # Activate guild 1 succeeds
    ok, msg, bound = auth.bind_guild_by_raw_key(
        raw_key, guild_id=101, guild_name="Server A", mode="hosted"
    )
    assert ok and bound is not None
    assert "Customer One" in msg

    # Guild 2 rejected due to max_guilds=1
    ok2, msg2, _ = auth.bind_guild_by_raw_key(
        raw_key, guild_id=102, guild_name="Server B", mode="hosted"
    )
    assert not ok2
    assert "server limit" in msg2.lower()

    # Key default disables music, keeps erlc enabled
    assert auth.check_hosted_guild_access(101, feature="erlc").allowed is True
    music_dec = auth.check_hosted_guild_access(101, feature="music")
    assert music_dec.allowed is False
    assert "Music" in music_dec.reason

    # Per-guild override enables music for guild 101
    auth.update_guild_access(101, enabled=True, feature_overrides={"music": True}, actor="owner:999")
    assert auth.check_hosted_guild_access(101, feature="music").allowed is True

    # Suspend guild blocks all features
    auth.update_guild_access(101, enabled=False, feature_overrides={"music": True}, actor="owner:999")
    assert auth.check_hosted_guild_access(101, feature="erlc").allowed is False

    # Re-enable guild, then suspend & reactivate key, then revoke
    auth.update_guild_access(101, enabled=True, feature_overrides={}, actor="owner:999")
    auth.set_key_status(rec["id"], "suspended", actor="owner:999")
    assert auth.check_hosted_guild_access(101).allowed is False

    auth.set_key_status(rec["id"], "active", actor="owner:999")
    assert auth.check_hosted_guild_access(101).allowed is True

    auth.set_key_status(rec["id"], "revoked", actor="owner:999")
    assert auth.check_hosted_guild_access(101).allowed is False

    # Delete key cascades bound guilds
    assert auth.delete_key(rec["id"], actor="owner:999") is True
    assert db.get_license_guild(101) is None

    db.close()


def test_hosted_command_tree_gate_activate_and_exempt_guilds(tmp_path: Path) -> None:
    async def _run() -> None:
        bot = ErlcBot(
            config_path=tmp_path / "guilds.json",
            enable_dashboard=False,
            license_mode="server",
            license_owner_ids={999},
            license_exempt_guild_ids={5555},
        )
        bot._register_app_commands()
        assert bot.license.authority is not None
        rec, raw_key = bot.license.authority.create_key(
            label="Hosted Guild Key",
            created_by=999,
            key_type="hosted",
            features={"music": False},
        )

        # Unlicensed guild blocked on /players
        players_cmd = bot.tree.get_command("players")
        assert players_cmd is not None
        ix_blocked = MagicMock(spec=discord.Interaction)
        ix_blocked.command = players_cmd
        ix_blocked.guild = _make_guild_stub(2001, "Unlicensed Server")
        ix_blocked.user = _make_member(10)
        ix_blocked.response = SimpleNamespace(
            is_done=lambda: False, send_message=AsyncMock()
        )
        ix_blocked.followup = SimpleNamespace(send=AsyncMock())
        assert await bot.tree.interaction_check(ix_blocked) is False
        ix_blocked.response.send_message.assert_awaited_once()
        assert "/activate" in ix_blocked.response.send_message.call_args.args[0]

        # /activate and /license are exempt from the gate
        activate_cmd = bot.tree.get_command("activate")
        license_cmd = bot.tree.get_command("license")
        assert activate_cmd is not None and license_cmd is not None
        ix_act = MagicMock(spec=discord.Interaction)
        ix_act.command = activate_cmd
        ix_act.guild = _make_guild_stub(2001, "Activated Server")
        ix_act.user = _make_member(10, manage_guild=True)
        ix_act.response = SimpleNamespace(
            is_done=lambda: False, send_message=AsyncMock(), defer=AsyncMock()
        )
        ix_act.edit_original_response = AsyncMock()
        assert await bot.tree.interaction_check(ix_act) is True
        await activate_cmd.callback(ix_act, raw_key)
        assert "✅" in ix_act.edit_original_response.call_args.kwargs["content"]

        # Now /players works and records command usage
        ix_ok = MagicMock(spec=discord.Interaction)
        ix_ok.command = players_cmd
        ix_ok.guild = _make_guild_stub(2001, "Activated Server")
        ix_ok.user = _make_member(10)
        ix_ok.response = SimpleNamespace(is_done=lambda: False, send_message=AsyncMock())
        assert await bot.tree.interaction_check(ix_ok) is True
        usage = bot.license.authority.get_usage_summary(license_id=rec["id"])
        assert usage["all_time"] == 1

        # /play is blocked because music=False on the key
        play_cmd = bot.tree.get_command("play")
        assert play_cmd is not None
        ix_music = MagicMock(spec=discord.Interaction)
        ix_music.command = play_cmd
        ix_music.guild = _make_guild_stub(2001, "Activated Server")
        ix_music.user = _make_member(10)
        ix_music.response = SimpleNamespace(is_done=lambda: False, send_message=AsyncMock())
        assert await bot.tree.interaction_check(ix_music) is False
        assert "Music" in ix_music.response.send_message.call_args.args[0]

        # Owner exempt guild 5555 bypasses activation completely
        ix_exempt = MagicMock(spec=discord.Interaction)
        ix_exempt.command = play_cmd
        ix_exempt.guild = _make_guild_stub(5555, "Owner Server")
        ix_exempt.user = _make_member(999)
        ix_exempt.response = SimpleNamespace(is_done=lambda: False, send_message=AsyncMock())
        assert await bot.tree.interaction_check(ix_exempt) is True

        await bot.close()

    asyncio.run(_run())


def test_self_hosted_client_and_owner_admin_panel_end_to_end(
    tmp_path: Path, monkeypatch
) -> None:
    if Fernet is None:
        pytest.skip("cryptography not installed")

    fernet_key = Fernet.generate_key().decode("utf-8")
    monkeypatch.setenv("CONFIG_ENCRYPTION_KEY", fernet_key)

    async def _run() -> None:
        # 1. Start central License Server + Dashboard on ephemeral localhost port
        server_dir = tmp_path / "server"
        server_dir.mkdir()
        server_bot = ErlcBot(
            config_path=server_dir / "guilds.json",
            enable_dashboard=True,
            license_mode="server",
            license_owner_ids={777001},
        )
        assert server_bot.dashboard is not None
        assert server_bot.license.authority is not None

        runner = web.AppRunner(server_bot.dashboard.app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]
        base_url = f"http://127.0.0.1:{port}"

        try:
            # Create sessions: one owner, one non-owner
            owner_sess = DashboardSession(
                session_id="sid-owner",
                user_id=777001,
                username="joey",
                global_name="Joey",
                avatar_url=None,
                guilds=[],
                expires_at=time.time() + 3600,
                csrf_token="csrf-owner-123",
            )
            other_sess = DashboardSession(
                session_id="sid-other",
                user_id=888002,
                username="stranger",
                global_name="Stranger",
                avatar_url=None,
                guilds=[],
                expires_at=time.time() + 3600,
                csrf_token="csrf-other-456",
            )
            await server_bot.dashboard._save_session(owner_sess)
            await server_bot.dashboard._save_session(other_sess)
            owner_cookie = {
                SESSION_COOKIE_NAME: server_bot.dashboard._sign_token(owner_sess.session_id)
            }
            other_cookie = {
                SESSION_COOKIE_NAME: server_bot.dashboard._sign_token(other_sess.session_id)
            }

            async with aiohttp.ClientSession() as http:
                # 2. Non-owner gets 403 on /admin and never sees Owner Panel link
                async with http.get(f"{base_url}/admin", cookies=other_cookie) as r:
                    assert r.status == 403
                async with http.get(f"{base_url}/dashboard", cookies=other_cookie) as r:
                    assert r.status == 200
                    text = await r.text()
                    assert "/admin" not in text

                # 3. Owner sees /admin and CSRF is enforced on POST
                async with http.get(f"{base_url}/admin", cookies=owner_cookie) as r:
                    assert r.status == 200
                    assert "no-store" in r.headers.get("Cache-Control", "")
                async with http.post(
                    f"{base_url}/admin/keys/create",
                    cookies=owner_cookie,
                    data={"csrf_token": "wrong", "label": "Bad"},
                ) as r:
                    assert r.status == 403

                # 4. Owner creates a self-hosted key via /admin/keys/create
                async with http.post(
                    f"{base_url}/admin/keys/create",
                    cookies=owner_cookie,
                    data={
                        "csrf_token": owner_sess.csrf_token,
                        "label": "Remote Community",
                        "key_type": "self_hosted",
                        "max_guilds": "2",
                        "max_instances": "1",
                        "features": ["erlc", "sessions", "tickets", "staff_management", "feedback", "mod_scenes", "autoroles", "welcome", "stats_channels", "dashboard"],
                    },
                    allow_redirects=True,
                ) as r:
                    assert r.status == 200
                    html_text = await r.text()
                    assert "erlc_live_" in html_text
                    start = html_text.index("erlc_live_")
                    end = html_text.index("</code>", start)
                    issued_key = html_text[start:end].strip()

            # 5. Boot a self-hosted client bot with invalid key -> LicenseValidationError
            client_dir = tmp_path / "client"
            client_dir.mkdir()
            bad_client = ErlcBot(
                config_path=client_dir / "guilds.json",
                enable_dashboard=False,
                license_mode="client",
                license_key="erlc_live_totally_invalid",
                license_server_url=base_url,
            )
            with pytest.raises(LicenseValidationError):
                await bad_client.license.startup_validate()
            await bad_client.close()

            # 6. Boot a valid self-hosted client bot and verify heartbeat + encrypted GuildConfig sync
            client_bot = ErlcBot(
                config_path=client_dir / "guilds.json",
                enable_dashboard=True,
                license_mode="client",
                license_key=issued_key,
                license_server_url=base_url,
            )
            # Self-hosted dashboard must NOT mount /admin
            assert client_bot.dashboard is not None
            assert client_bot.dashboard.admin_panel is None

            remote_guild = _make_guild_stub(9001, "Remote RP Guild", member_count=128)
            client_bot._connection._guilds[9001] = remote_guild  # type: ignore[assignment]
            client_bot.config_store.set(
                9001,
                GuildConfig(
                    allowed_role_ids=[111, 222],
                    server_key="SECRET-ERLC-SERVER-KEY-999",
                    authorization="SECRET-ERLC-AUTH-TOKEN-888",
                    server_name="Remote RP",
                    vote_threshold=12,
                ),
            )

            await client_bot.license.startup_validate()
            assert client_bot.license.check_guild_access(9001, feature="erlc").allowed is True
            assert client_bot.license.check_guild_access(9001, feature="music").allowed is False

            client_bot.license.record_usage(9001, "players")
            client_bot.license.record_usage(9001, "players")
            await client_bot.license.heartbeat()

            # Verify server DB encrypted ER:LC secrets at rest (no plaintext in SQLite!)
            con = sqlite3.connect(str(server_dir / "data" / "bot.db"))
            row = con.execute(
                "SELECT config_ciphertext FROM license_guild_snapshots WHERE guild_id = '9001'"
            ).fetchone()
            con.close()
            assert row is not None
            assert row[0].startswith("enc:v1:")
            assert "SECRET-ERLC-SERVER-KEY-999" not in row[0]
            assert "SECRET-ERLC-AUTH-TOKEN-888" not in row[0]

            # Owner inspects /admin/servers/9001 and sees decrypted full GuildConfig + usage
            async with aiohttp.ClientSession() as http:
                async with http.get(
                    f"{base_url}/admin/servers/9001", cookies=owner_cookie
                ) as r:
                    assert r.status == 200
                    srv_html = await r.text()
                    assert "Remote RP Guild" in srv_html
                    assert "SECRET-ERLC-SERVER-KEY-999" in srv_html
                    assert "SECRET-ERLC-AUTH-TOKEN-888" in srv_html

                # Owner pushes a remote GuildConfig edit & enables music override for guild 9001
                async with http.post(
                    f"{base_url}/admin/servers/9001/access",
                    cookies=owner_cookie,
                    data={
                        "csrf_token": owner_sess.csrf_token,
                        "enabled": "1",
                        "feat_music": "on",
                        **{f"feat_{f}": "inherit" for f in ALL_FEATURES if f != "music"},
                    },
                    allow_redirects=False,
                ) as r:
                    assert r.status == 302

                async with http.post(
                    f"{base_url}/admin/servers/9001/config",
                    cookies=owner_cookie,
                    data={
                        "csrf_token": owner_sess.csrf_token,
                        "server_name": "Remote RP Edited",
                        "vote_threshold": "25",
                        "allowed_role_ids": "111,222,333",
                    },
                    allow_redirects=False,
                ) as r:
                    assert r.status == 302

            # Next heartbeat delivers both feature override AND remote GuildConfig edit!
            await client_bot.license.heartbeat()
            assert client_bot.license.check_guild_access(9001, feature="music").allowed is True
            updated_cfg = client_bot.config_store.get(9001)
            assert updated_cfg is not None
            assert updated_cfg.server_name == "Remote RP Edited"
            assert updated_cfg.vote_threshold == 25
            assert updated_cfg.allowed_role_ids == [111, 222, 333]
            # Existing ER:LC credentials preserved when left blank in structured form
            assert updated_cfg.server_key == "SECRET-ERLC-SERVER-KEY-999"
            assert updated_cfg.authorization == "SECRET-ERLC-AUTH-TOKEN-888"

            # Owner clicks Force Leave -> next heartbeat calls guild.leave()
            # First test remote in-game ER:LC command from /admin/servers/9001/erlc-command
            server_bot.erlc.run_command = AsyncMock(return_value=(True, ""))  # type: ignore[method-assign]
            async with aiohttp.ClientSession() as http:
                # Non-owner blocked
                async with http.post(
                    f"{base_url}/admin/servers/9001/erlc-command",
                    cookies=other_cookie,
                    data={"csrf_token": other_sess.csrf_token, "command": "h Unauthorized"},
                    allow_redirects=False,
                ) as r:
                    assert r.status == 403
                # Owner sends bare command -> normalized to :h and executed with decrypted server creds
                async with http.post(
                    f"{base_url}/admin/servers/9001/erlc-command",
                    cookies=owner_cookie,
                    data={"csrf_token": owner_sess.csrf_token, "command": "h Hello from admin"},
                    allow_redirects=False,
                ) as r:
                    assert r.status == 302
                    assert "Sent%20in-game%20command" in r.headers["Location"]
            server_bot.erlc.run_command.assert_awaited_once_with(
                "SECRET-ERLC-AUTH-TOKEN-888",
                "SECRET-ERLC-SERVER-KEY-999",
                ":h Hello from admin",
            )
            audit_entries = server_bot.db.list_license_audit(guild_id="9001")
            assert any(
                a["action"] == "admin_erlc_command"
                and a["details"].get("command") == ":h Hello from admin"
                and a["details"].get("ok") is True
                for a in audit_entries
            )

            # Owner clicks Force Leave -> next heartbeat calls guild.leave()
            async with aiohttp.ClientSession() as http:
                async with http.post(
                    f"{base_url}/admin/servers/9001/leave",
                    cookies=owner_cookie,
                    data={"csrf_token": owner_sess.csrf_token},
                    allow_redirects=False,
                ) as r:
                    assert r.status == 302

            await client_bot.license.heartbeat()
            remote_guild.leave.assert_awaited_once()

            # Owner revokes key -> next heartbeat triggers client shutdown & blocks access
            key_list = server_bot.db.list_license_keys()
            assert len(key_list) == 1
            key_id = key_list[0]["id"]
            async with aiohttp.ClientSession() as http:
                async with http.post(
                    f"{base_url}/admin/keys/{key_id}/status",
                    cookies=owner_cookie,
                    data={"csrf_token": owner_sess.csrf_token, "status": "revoked"},
                    allow_redirects=False,
                ) as r:
                    assert r.status == 302

            client_bot.close = AsyncMock(wraps=client_bot.close)  # type: ignore[method-assign]
            await client_bot.license.heartbeat()
            client_bot.close.assert_awaited_once()
            assert client_bot.license.check_guild_access(9001).allowed is False

        finally:
            await runner.cleanup()
            await server_bot.close()

    asyncio.run(_run())


def test_self_hosted_grace_period_and_main_exit_78(
    tmp_path: Path, monkeypatch
) -> None:
    from erlc_bot import main as main_mod

    # Verify main() exits with EXIT_CODE_FATAL_CONFIG (78) on LicenseValidationError
    monkeypatch.setenv("DISCORD_TOKEN", "dummy-token")
    fake_bot = MagicMock()
    fake_bot.run.side_effect = LicenseValidationError("Invalid BOT_LICENSE_KEY")
    monkeypatch.setattr(main_mod, "ErlcBot", lambda: fake_bot)
    with pytest.raises(SystemExit) as exc_info:
        main_mod.main()
    assert exc_info.value.code == EXIT_CODE_FATAL_CONFIG

    # Verify grace period caches permissions during transient outage and blocks once expired
    async def _run() -> None:
        bot = ErlcBot(
            config_path=tmp_path / "guilds.json",
            enable_dashboard=False,
            license_mode="client",
            license_key="erlc_live_test",
            license_server_url="http://127.0.0.1:1",
        )
        assert isinstance(bot.license.client, LicenseClient)
        client = bot.license.client
        client.grace_seconds = 60.0
        client._apply_server_response(
            {
                "status": "active",
                "key_prefix": "erlc_live_test...",
                "max_guilds": 2,
                "key_features": {"erlc": True, "music": False},
                "guild_policies": {},
            }
        )
        assert client.check_guild_access(123, feature="erlc").allowed is True
        assert client.check_guild_access(123, feature="music").allowed is False

        # Simulate elapsed time past grace period
        client.last_ok_at = time.time() - 120.0
        dec = client.check_guild_access(123, feature="erlc")
        assert dec.allowed is False
        assert "grace" in dec.reason.lower()
        await bot.close()

    asyncio.run(_run())


def test_bot_owner_can_run_any_command_in_any_guild_without_guild_perms(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setenv("BOT_OWNER_IDS", "855200534004891698")

    async def _run() -> None:
        bot = ErlcBot(
            config_path=tmp_path / "guilds.json",
            enable_dashboard=False,
            license_mode="server",
            license_owner_ids={855200534004891698},
        )
        bot._register_app_commands()
        bot.erlc.run_command = AsyncMock(return_value=(True, ""))  # type: ignore[method-assign]

        # None of /setup, /customize, /activate, /license should have Discord-level default_permissions hiding them
        for name in ("setup", "customize", "activate", "license"):
            cmd = bot.tree.get_command(name)
            assert cmd is not None
            assert cmd.default_permissions is None

        # Foreign guild (unlicensed, with strict allowed_role_ids & command_channel_ids)
        guild = _make_guild_stub(424242, "Another Person's Server")
        guild.roles = []
        guild.channels = []
        guild.text_channels = []
        guild.voice_channels = []
        guild.categories = []
        guild.get_channel = MagicMock(return_value=None)
        bot.config_store.set(
            424242,
            GuildConfig(
                allowed_role_ids=[999999],
                command_channel_ids=[888888],
                server_key="srv",
                authorization="auth",
            ),
        )

        owner_member = _make_member(855200534004891698, manage_guild=False, role_ids=[])
        regular_member = _make_member(111111, manage_guild=False, role_ids=[])

        # 1. Owner bypasses license gate on unlicensed guild
        setup_cmd = bot.tree.get_command("setup")
        customize_cmd = bot.tree.get_command("customize")
        activate_cmd = bot.tree.get_command("activate")
        command_cmd = bot.tree.get_command("command")
        assert setup_cmd and customize_cmd and activate_cmd and command_cmd

        for cmd in (setup_cmd, customize_cmd, activate_cmd, command_cmd):
            ix = MagicMock(spec=discord.Interaction)
            ix.command = cmd
            ix.guild = guild
            ix.user = owner_member
            ix.response = SimpleNamespace(is_done=lambda: False, send_message=AsyncMock())
            assert await bot.tree.interaction_check(ix) is True

        # 2. Owner can execute /setup, /customize, /activate, and /command (even outside command_channel_ids)
        ix_setup = MagicMock(spec=discord.Interaction)
        ix_setup.guild = guild
        ix_setup.user = owner_member
        ix_setup.response = SimpleNamespace(send_message=AsyncMock())
        await setup_cmd.callback(ix_setup)
        assert "feature checklist" in ix_setup.response.send_message.call_args.args[0].lower()

        ix_cust = MagicMock(spec=discord.Interaction)
        ix_cust.guild = guild
        ix_cust.user = owner_member
        ix_cust.response = SimpleNamespace(send_message=AsyncMock())
        await customize_cmd.callback(ix_cust)
        assert "customize" in ix_cust.response.send_message.call_args.args[0].lower()

        ix_cmd = MagicMock(spec=discord.Interaction)
        ix_cmd.guild = guild
        ix_cmd.channel = SimpleNamespace(id=123456)  # NOT in command_channel_ids
        ix_cmd.user = owner_member
        ix_cmd.response = SimpleNamespace(send_message=AsyncMock(), defer=AsyncMock())
        ix_cmd.edit_original_response = AsyncMock()
        await command_cmd.callback(ix_cmd, "h Owner test")
        bot.erlc.run_command.assert_awaited_once_with("auth", "srv", ":h Owner test")

        # 3. Regular member without Manage Server is still blocked from /setup and /customize
        ix_reg_setup = MagicMock(spec=discord.Interaction)
        ix_reg_setup.guild = guild
        ix_reg_setup.user = regular_member
        ix_reg_setup.response = SimpleNamespace(send_message=AsyncMock())
        await setup_cmd.callback(ix_reg_setup)
        assert "Manage Server" in ix_reg_setup.response.send_message.call_args.args[0]

        ix_reg_cust = MagicMock(spec=discord.Interaction)
        ix_reg_cust.guild = guild
        ix_reg_cust.user = regular_member
        ix_reg_cust.response = SimpleNamespace(send_message=AsyncMock())
        await customize_cmd.callback(ix_reg_cust)
        assert "mod manager" in ix_reg_cust.response.send_message.call_args.args[0].lower()

        await bot.close()

    asyncio.run(_run())


def test_admin_panel_welcome_dm_and_no_server_invite_endpoint(tmp_path: Path) -> None:
    async def _run() -> None:
        bot = ErlcBot(
            config_path=tmp_path / "guilds.json",
            enable_dashboard=True,
            license_mode="server",
            license_owner_ids={777001},
        )
        assert bot.dashboard is not None

        hosted_guild = _make_guild_stub(6001, "Hosted Server Test", member_count=25)
        hosted_guild.me = MagicMock(spec=discord.Member)
        bot._connection._guilds[6001] = hosted_guild  # type: ignore[assignment]

        runner = web.AppRunner(bot.dashboard.app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]
        base_url = f"http://127.0.0.1:{port}"

        try:
            owner_sess = DashboardSession(
                session_id="sid-owner-inv",
                user_id=777001,
                username="joey",
                global_name="Joey",
                avatar_url=None,
                guilds=[],
                expires_at=time.time() + 3600,
                csrf_token="csrf-inv-ok",
            )
            other_sess = DashboardSession(
                session_id="sid-other-inv",
                user_id=888002,
                username="other",
                global_name="Other",
                avatar_url=None,
                guilds=[],
                expires_at=time.time() + 3600,
                csrf_token="csrf-inv-other",
            )
            await bot.dashboard._save_session(owner_sess)
            await bot.dashboard._save_session(other_sess)
            owner_cookie = {
                SESSION_COOKIE_NAME: bot.dashboard._sign_token(owner_sess.session_id)
            }
            other_cookie = {
                SESSION_COOKIE_NAME: bot.dashboard._sign_token(other_sess.session_id)
            }

            async with aiohttp.ClientSession() as http:
                # 1. Send Setup DM and Force Leave appear, while Join Server invite button is absent
                async with http.get(f"{base_url}/admin/servers", cookies=owner_cookie) as r:
                    assert r.status == 200
                    servers_html = await r.text()
                    assert "/admin/servers/6001/invite" not in servers_html
                    assert "/admin/servers/6001/welcome-dm" in servers_html
                    assert "/admin/servers/6001/leave" in servers_html
                async with http.get(f"{base_url}/admin/servers/6001", cookies=owner_cookie) as r:
                    assert r.status == 200
                    detail_html = await r.text()
                    assert "/admin/servers/6001/invite" not in detail_html
                    assert "/admin/servers/6001/welcome-dm" in detail_html
                    assert "/admin/servers/6001/leave" in detail_html

                # 2. Removed /invite route returns 404
                async with http.post(
                    f"{base_url}/admin/servers/6001/invite",
                    cookies=owner_cookie,
                    data={"csrf_token": owner_sess.csrf_token},
                    allow_redirects=False,
                ) as r:
                    assert r.status == 404

                # 3. Owner can trigger welcome/setup DM to the server's owner; non-owner gets 403
                guild_owner = SimpleNamespace(id=919191, send=AsyncMock())
                hosted_guild.owner = guild_owner
                hosted_guild.owner_id = 919191
                async with http.post(
                    f"{base_url}/admin/servers/6001/welcome-dm",
                    cookies=other_cookie,
                    data={"csrf_token": other_sess.csrf_token},
                    allow_redirects=False,
                ) as r:
                    assert r.status == 403
                async with http.post(
                    f"{base_url}/admin/servers/6001/welcome-dm",
                    cookies=owner_cookie,
                    data={"csrf_token": owner_sess.csrf_token},
                    allow_redirects=False,
                ) as r:
                    assert r.status == 302
                    assert "Sent%20setup" in r.headers["Location"]
                guild_owner.send.assert_awaited_once()
        finally:
            await runner.cleanup()
            await bot.close()

    asyncio.run(_run())


def test_admin_panel_major_update_broadcast_dedup_and_scopes(tmp_path: Path) -> None:
    async def _run() -> None:
        bot = ErlcBot(
            config_path=tmp_path / "guilds.json",
            enable_dashboard=True,
            license_mode="server",
            license_owner_ids={777001},
        )
        assert bot.dashboard is not None
        assert bot.license.authority is not None

        # Create 1 active key bound to two guilds owned by the same user (10001),
        # plus 1 unlicensed guild owned by another user (10002) whose DMs are closed.
        _, raw_key = bot.license.authority.create_key(
            label="Active Key", created_by=777001, max_guilds=5
        )
        owner_a = SimpleNamespace(id=10001, send=AsyncMock())
        owner_b = SimpleNamespace(
            id=10002,
            send=AsyncMock(side_effect=discord.Forbidden(MagicMock(), "DMs closed")),
        )
        bot_owner_user = SimpleNamespace(id=777001, send=AsyncMock())
        bot.fetch_user = AsyncMock(return_value=bot_owner_user)  # type: ignore[method-assign]

        g1 = _make_guild_stub(7001, "Alpha RP")
        g1.owner = owner_a
        g1.owner_id = 10001
        g2 = _make_guild_stub(7002, "Beta RP")
        g2.owner = owner_a
        g2.owner_id = 10001
        g3 = _make_guild_stub(7003, "Unlicensed RP")
        g3.owner = owner_b
        g3.owner_id = 10002

        bot._connection._guilds[7001] = g1  # type: ignore[assignment]
        bot._connection._guilds[7002] = g2  # type: ignore[assignment]
        bot._connection._guilds[7003] = g3  # type: ignore[assignment]

        bot.license.authority.bind_guild_by_raw_key(raw_key, guild_id=7001, guild_name="Alpha RP")
        bot.license.authority.bind_guild_by_raw_key(raw_key, guild_id=7002, guild_name="Beta RP")

        runner = web.AppRunner(bot.dashboard.app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]
        base_url = f"http://127.0.0.1:{port}"

        try:
            owner_sess = DashboardSession(
                session_id="sid-owner-upd",
                user_id=777001,
                username="joey",
                global_name="Joey",
                avatar_url=None,
                guilds=[],
                expires_at=time.time() + 3600,
                csrf_token="csrf-upd-ok",
            )
            other_sess = DashboardSession(
                session_id="sid-other-upd",
                user_id=888002,
                username="other",
                global_name="Other",
                avatar_url=None,
                guilds=[],
                expires_at=time.time() + 3600,
                csrf_token="csrf-upd-other",
            )
            await bot.dashboard._save_session(owner_sess)
            await bot.dashboard._save_session(other_sess)
            owner_cookie = {
                SESSION_COOKIE_NAME: bot.dashboard._sign_token(owner_sess.session_id)
            }
            other_cookie = {
                SESSION_COOKIE_NAME: bot.dashboard._sign_token(other_sess.session_id)
            }

            async with aiohttp.ClientSession() as http:
                # 1. Non-owner gets 403; owner sees /admin/updates
                async with http.get(f"{base_url}/admin/updates", cookies=other_cookie) as r:
                    assert r.status == 403
                async with http.get(f"{base_url}/admin/updates", cookies=owner_cookie) as r:
                    assert r.status == 200
                    assert "Broadcast Update" in await r.text()

                # 2. Test preview mode sends ONLY to the bot owner
                async with http.post(
                    f"{base_url}/admin/updates/broadcast",
                    cookies=owner_cookie,
                    data={
                        "csrf_token": owner_sess.csrf_token,
                        "title": "v0.4.0 Major Update",
                        "scope": "owner_test",
                        "preview": "New live ER:LC feeds and faster music!",
                        "action_required": "Run /setup -> Music & Logs to pick your feed channel.",
                        "changelog_url": "https://github.com/Joeysamf/Joeysamf.dev.Discord.Bot/releases",
                    },
                    allow_redirects=False,
                ) as r:
                    assert r.status == 302
                    assert "test%20preview" in r.headers["Location"]
                bot_owner_user.send.assert_awaited_once()
                owner_a.send.assert_not_awaited()
                owner_b.send.assert_not_awaited()

                # 3. Licensed scope deduplicates owner_a (1 DM listing both Alpha RP & Beta RP) and skips unlicensed owner_b
                async with http.post(
                    f"{base_url}/admin/updates/broadcast",
                    cookies=owner_cookie,
                    data={
                        "csrf_token": owner_sess.csrf_token,
                        "title": "v0.4.0 Major Update",
                        "scope": "licensed",
                        "preview": "New live ER:LC feeds!",
                        "action_required": "Run /setup to configure your log channel.",
                        "changelog_url": "https://github.com/Joeysamf/Joeysamf.dev.Discord.Bot/releases",
                    },
                    allow_redirects=False,
                ) as r:
                    assert r.status == 302
                    assert "1/1%20unique%20server%20owner" in r.headers["Location"]
                owner_a.send.assert_awaited_once()
                owner_b.send.assert_not_awaited()

                sent_embed: discord.Embed = owner_a.send.call_args.kwargs["embed"]
                sent_view: discord.ui.View = owner_a.send.call_args.kwargs["view"]
                assert "v0.4.0 Major Update" in (sent_embed.title or "")
                assert "New live ER:LC feeds!" in (sent_embed.description or "")
                fields_text = "\n".join(f"{f.name} {f.value}" for f in sent_embed.fields)
                assert "/setup" in fields_text
                assert "Applies to Your Server" not in fields_text
                buttons = [c for c in sent_view.children if isinstance(c, discord.ui.Button)]
                assert len(buttons) == 2

                # 4. All scope reaches owner_b too and reports closed-DM failure cleanly
                owner_a.send.reset_mock()
                async with http.post(
                    f"{base_url}/admin/updates/broadcast",
                    cookies=owner_cookie,
                    data={
                        "csrf_token": owner_sess.csrf_token,
                        "title": "v0.4.1 Hotfix",
                        "scope": "all",
                        "preview": "Bug fixes across all servers.",
                    },
                    allow_redirects=False,
                ) as r:
                    assert r.status == 302
                    assert "1/2%20unique%20server%20owner" in r.headers["Location"]
                owner_a.send.assert_awaited_once()
                owner_b.send.assert_awaited_once()

                # 5. History appears on /admin/updates
                async with http.get(f"{base_url}/admin/updates", cookies=owner_cookie) as r:
                    assert r.status == 200
                    hist_html = await r.text()
                    assert "v0.4.0 Major Update" in hist_html
                    assert "v0.4.1 Hotfix" in hist_html

                # 6. Pending auto-generated update drafts workflow (queue -> test DM -> approve & publish -> dismiss)
                from erlc_bot.update_drafts import queue_update_draft

                d1 = queue_update_draft(
                    title="v0.5.0 Auto-Drafted Release",
                    preview="• New auto-draft workflow",
                    action_required="Run /setup if needed.",
                    db_path=tmp_path / "data" / "bot.db",
                )
                d2 = queue_update_draft(
                    title="v0.5.1 Discardable Draft",
                    preview="• Draft to dismiss",
                    db_path=tmp_path / "data" / "bot.db",
                )

                async with http.get(f"{base_url}/admin/updates", cookies=owner_cookie) as r:
                    assert r.status == 200
                    drafts_html = await r.text()
                    assert "Broadcast Update (2)" in drafts_html
                    assert "v0.5.0 Auto-Drafted Release" in drafts_html
                    assert "v0.5.1 Discardable Draft" in drafts_html

                # Test DM keeps draft pending
                bot_owner_user.send.reset_mock()
                async with http.post(
                    f"{base_url}/admin/updates/drafts/{d1['id']}/publish",
                    cookies=owner_cookie,
                    data={
                        "csrf_token": owner_sess.csrf_token,
                        "title": "v0.5.0 Edited Draft",
                        "preview": "• Edited preview",
                        "action_required": "Run /customize",
                        "scope": "licensed",
                        "mode": "test",
                    },
                    allow_redirects=False,
                ) as r:
                    assert r.status == 302
                    assert "test%20preview" in r.headers["Location"]
                bot_owner_user.send.assert_awaited_once()
                still_pending = bot.db.get_update_draft(d1["id"])
                assert still_pending is not None and still_pending["status"] == "pending"
                assert still_pending["title"] == "v0.5.0 Edited Draft"

                # Approve & Publish sends to licensed owner and marks draft published
                owner_a.send.reset_mock()
                async with http.post(
                    f"{base_url}/admin/updates/drafts/{d1['id']}/publish",
                    cookies=owner_cookie,
                    data={
                        "csrf_token": owner_sess.csrf_token,
                        "title": "v0.5.0 Edited Draft",
                        "preview": "• Edited preview",
                        "action_required": "Run /customize",
                        "scope": "licensed",
                        "mode": "publish",
                    },
                    allow_redirects=False,
                ) as r:
                    assert r.status == 302
                    assert "Approved" in r.headers["Location"]
                owner_a.send.assert_awaited_once()
                published = bot.db.get_update_draft(d1["id"])
                assert published is not None and published["status"] == "published"

                # Dismiss removes d2 from pending queue
                async with http.post(
                    f"{base_url}/admin/updates/drafts/{d2['id']}/dismiss",
                    cookies=owner_cookie,
                    data={"csrf_token": owner_sess.csrf_token},
                    allow_redirects=False,
                ) as r:
                    assert r.status == 302
                dismissed = bot.db.get_update_draft(d2["id"])
                assert dismissed is not None and dismissed["status"] == "dismissed"
                assert bot.db.count_pending_update_drafts() == 0

                # 7. Promo DM by numeric user ID and by username in shared guild
                promo_member = SimpleNamespace(
                    id=444555,
                    name="targetowner",
                    global_name="Target Owner",
                    display_name="Target Owner",
                    bot=False,
                    send=AsyncMock(),
                )
                g1.members = [promo_member]
                bot.fetch_user = AsyncMock(return_value=promo_member)  # type: ignore[method-assign]

                async with http.get(f"{base_url}/admin/promo", cookies=other_cookie) as r:
                    assert r.status == 403
                async with http.get(f"{base_url}/admin/promo", cookies=owner_cookie) as r:
                    assert r.status == 200
                    assert "Send Bot Pitch" in await r.text()

                # Send by username
                async with http.post(
                    f"{base_url}/admin/promo/send",
                    cookies=owner_cookie,
                    data={
                        "csrf_token": owner_sess.csrf_token,
                        "target": "targetowner",
                        "note": "Check this out!",
                        "mode": "send",
                    },
                    allow_redirects=False,
                ) as r:
                    assert r.status == 302
                    assert "Sent%20promo%20DM" in r.headers["Location"]
                promo_member.send.assert_awaited_once()
                promo_embed: discord.Embed = promo_member.send.call_args.kwargs["embed"]
                promo_view: discord.ui.View = promo_member.send.call_args.kwargs["view"]
                assert "Check this out!" in (promo_embed.description or "")
                assert "Why Use" in (promo_embed.title or "")
                promo_buttons = [
                    c for c in promo_view.children if isinstance(c, discord.ui.Button)
                ]
                assert any(b.url == "https://invite.joeysamf.dev" for b in promo_buttons)
                assert any(
                    b.url == "https://discord.com/users/777001" for b in promo_buttons
                )

                # Send by numeric User ID
                promo_member.send.reset_mock()
                async with http.post(
                    f"{base_url}/admin/promo/send",
                    cookies=owner_cookie,
                    data={
                        "csrf_token": owner_sess.csrf_token,
                        "target": "444555",
                        "mode": "send",
                    },
                    allow_redirects=False,
                ) as r:
                    assert r.status == 302
                    assert "Sent%20promo%20DM" in r.headers["Location"]
                promo_member.send.assert_awaited_once()
        finally:
            await runner.cleanup()
            await bot.close()

    asyncio.run(_run())


def test_update_dm_opt_out_button_and_broadcast_filtering(tmp_path: Path) -> None:
    from erlc_bot.views import UpdateDmOptOutButton

    async def _run() -> None:
        bot = ErlcBot(
            config_path=tmp_path / "guilds.json",
            enable_dashboard=True,
            license_mode="server",
            license_owner_ids={777001},
        )
        assert bot.dashboard is not None
        assert bot.dashboard.admin_panel is not None

        # 1. Update DM embed always includes the persistent Opt Out button
        embed, view = bot.dashboard.admin_panel._build_update_notice_dm(
            title="v4.1",
            preview="New web setup wizard",
            action_required="",
            changelog_url="https://example.com/changelog",
        )
        assert "Opt Out" in (embed.footer.text or "")
        optout_items = [c for c in view.children if isinstance(c, UpdateDmOptOutButton)]
        assert len(optout_items) == 1
        assert optout_items[0].item.custom_id == "erlc:updates:optout:off"

        # 2. Clicking Opt Out saves to DB and toggles button to Re-enable; clicking again re-enables
        ix = MagicMock(spec=discord.Interaction)
        ix.client = bot
        ix.user = SimpleNamespace(id=919001)
        ix.message = SimpleNamespace(components=[])
        ix.response = SimpleNamespace(
            edit_message=AsyncMock(),
            send_message=AsyncMock(),
            is_done=MagicMock(return_value=True),
        )
        ix.followup = SimpleNamespace(send=AsyncMock())

        await optout_items[0].callback(ix)
        assert bot.db.is_update_dm_opted_out(919001) is True
        edited_view = ix.response.edit_message.call_args.kwargs["view"]
        toggled = [c for c in edited_view.children if isinstance(c, UpdateDmOptOutButton)]
        assert len(toggled) == 1
        assert toggled[0].item.custom_id == "erlc:updates:optout:on"

        # 3. Broadcast skips opted-out owner while still delivering to active owner
        opted_out_owner = SimpleNamespace(id=919001, send=AsyncMock())
        active_owner = SimpleNamespace(id=919002, send=AsyncMock())
        g1 = _make_guild_stub(6101, "Opted Out RP", member_count=10)
        g1.owner = opted_out_owner
        g1.owner_id = 919001
        g2 = _make_guild_stub(6102, "Active RP", member_count=10)
        g2.owner = active_owner
        g2.owner_id = 919002
        bot._connection._guilds[6101] = g1  # type: ignore[assignment]
        bot._connection._guilds[6102] = g2  # type: ignore[assignment]

        owner_sess = DashboardSession(
            session_id="sid-optout-test",
            user_id=777001,
            username="joey",
            global_name="Joey",
            avatar_url=None,
            guilds=[],
            expires_at=time.time() + 3600,
        )
        sent, failed, total = await bot.dashboard.admin_panel._deliver_update_notice(
            session=owner_sess,
            title="v4.1",
            preview="Preview text",
            action_required="",
            changelog_url=None,
            scope="all",
        )
        assert (sent, failed, total) == (1, 0, 1)
        opted_out_owner.send.assert_not_awaited()
        active_owner.send.assert_awaited_once()

        # 4. Clicking Re-enable clears the opt-out
        ix2 = MagicMock(spec=discord.Interaction)
        ix2.client = bot
        ix2.user = SimpleNamespace(id=919001)
        ix2.message = SimpleNamespace(components=[])
        ix2.response = SimpleNamespace(
            edit_message=AsyncMock(),
            send_message=AsyncMock(),
            is_done=MagicMock(return_value=True),
        )
        ix2.followup = SimpleNamespace(send=AsyncMock())
        await toggled[0].callback(ix2)
        assert bot.db.is_update_dm_opted_out(919001) is False

        await bot.close()

    asyncio.run(_run())
