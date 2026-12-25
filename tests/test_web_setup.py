"""Tests for the web-based /setup wizard (API, auth, validation, uploads, Discord link/fallback)."""

from __future__ import annotations

import asyncio
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import discord
from aiohttp.test_utils import TestClient, TestServer

from erlc_bot.config import GuildConfig
from erlc_bot.dashboard import (
    SESSION_COOKIE_NAME,
    DashboardSession,
    TicketDashboardServer,
)
from erlc_bot.main import ErlcBot


def _make_role(
    role_id: int,
    name: str,
    *,
    position: int = 1,
    color_val: int = 0xEB5816,
    default: bool = False,
    managed: bool = False,
) -> MagicMock:
    r = MagicMock(spec=discord.Role)
    r.id = role_id
    r.name = name
    r.position = position
    r.color = SimpleNamespace(value=color_val)
    r.is_default = MagicMock(return_value=default)
    r.managed = managed
    r.__lt__ = lambda self, other: self.position < other.position
    r.__ge__ = lambda self, other: self.position >= other.position
    return r


def _make_channel(
    channel_id: int,
    name: str,
    ch_type: discord.ChannelType = discord.ChannelType.text,
    *,
    position: int = 0,
    category_name: str | None = None,
) -> MagicMock:
    ch = MagicMock()
    ch.id = channel_id
    ch.name = name
    ch.type = ch_type
    ch.position = position
    ch.category = SimpleNamespace(name=category_name) if category_name else None
    ch.send = AsyncMock()
    ch.edit = AsyncMock()
    return ch


def _make_member(
    user_id: int,
    name: str,
    *,
    roles: list[MagicMock] | None = None,
    manage_guild: bool = False,
    administrator: bool = False,
    bot: bool = False,
) -> MagicMock:
    m = MagicMock(spec=discord.Member)
    m.id = user_id
    m.name = name.lower()
    m.display_name = name
    m.bot = bot
    m.display_avatar = SimpleNamespace(url=f"https://cdn.discordapp.com/avatars/{user_id}/a.png")
    m.guild_permissions = SimpleNamespace(
        manage_guild=manage_guild,
        administrator=administrator,
    )
    m.roles = list(roles or [])
    m.__str__ = MagicMock(return_value=name)
    return m


def _make_guild(guild_id: int = 7001) -> tuple[MagicMock, dict[str, MagicMock]]:
    everyone = _make_role(guild_id, "@everyone", position=0, default=True)
    mod_role = _make_role(101, "Moderator", position=2)
    admin_role = _make_role(102, "Admin", position=3)
    mm_role = _make_role(103, "Mod Manager", position=4)
    bot_top = _make_role(199, "BotRole", position=5, managed=True)
    high_role = _make_role(200, "OwnerRole", position=10)

    text_ch = _make_channel(501, "server-status", discord.ChannelType.text, category_name="ERLC")
    news_ch = _make_channel(502, "announcements", discord.ChannelType.news, category_name="ERLC")
    vc_ch = _make_channel(503, "Members: 0", discord.ChannelType.voice, category_name="Stats")
    cat_ch = _make_channel(504, "Tickets", discord.ChannelType.category)

    admin_member = _make_member(1001, "ServerAdmin", roles=[everyone], manage_guild=True)
    mm_member = _make_member(1002, "ModMgrUser", roles=[everyone, mm_role])
    regular_member = _make_member(1003, "RegularJoe", roles=[everyone])

    me = MagicMock(spec=discord.Member)
    me.id = 9999
    me.nick = None
    me.top_role = bot_top
    me.guild_permissions = SimpleNamespace(
        view_channel=True,
        send_messages=True,
        embed_links=True,
        add_reactions=True,
        manage_messages=True,
        manage_channels=True,
        manage_roles=True,
        change_nickname=True,
        connect=True,
        speak=True,
    )
    me.edit = AsyncMock()

    roles_by_id = {r.id: r for r in (everyone, mod_role, admin_role, mm_role, bot_top, high_role)}
    chans_by_id = {c.id: c for c in (text_ch, news_ch, vc_ch, cat_ch)}
    members_by_id = {m.id: m for m in (admin_member, mm_member, regular_member)}

    guild = MagicMock(spec=discord.Guild)
    guild.id = guild_id
    guild.name = "Liberty County RP"
    guild.icon = SimpleNamespace(url="https://cdn.discordapp.com/icons/7001/icon.png")
    guild.member_count = 42
    guild.me = me
    guild.roles = list(roles_by_id.values())
    guild.channels = list(chans_by_id.values())
    guild.members = list(members_by_id.values())
    guild.get_role = MagicMock(side_effect=lambda rid: roles_by_id.get(rid))
    guild.get_channel = MagicMock(side_effect=lambda cid: chans_by_id.get(cid))
    guild.get_member = MagicMock(side_effect=lambda uid: members_by_id.get(uid))
    guild.fetch_member = AsyncMock(side_effect=lambda uid: members_by_id[uid] if uid in members_by_id else (_ for _ in ()).throw(discord.NotFound(MagicMock(), "not found")))

    refs = {
        "mod_role": mod_role,
        "admin_role": admin_role,
        "mm_role": mm_role,
        "high_role": high_role,
        "text_ch": text_ch,
        "news_ch": news_ch,
        "vc_ch": vc_ch,
        "cat_ch": cat_ch,
        "admin_member": admin_member,
        "mm_member": mm_member,
        "regular_member": regular_member,
        "me": me,
    }
    return guild, refs


def _make_session(
    server: TicketDashboardServer, user_id: int, name: str, guild_id: int = 7001
) -> tuple[str, str]:
    sid = f"sid-{user_id}"
    sess = DashboardSession(
        session_id=sid,
        user_id=user_id,
        username=name.lower(),
        global_name=name,
        avatar_url=None,
        guilds=[{"id": str(guild_id), "name": "Liberty County RP", "permissions": "0"}],
        expires_at=time.time() + 3600,
    )
    server._sessions[sid] = sess
    return server._sign_token(sid), sess.csrf_token


def test_web_setup_auth_permissions_and_csrf(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("DASHBOARD_BASE_URL", "https://vector.joeysamf.dev")
    monkeypatch.setenv("ERLC_GLOBAL_AUTHORIZATION", "global-auth-secret")

    async def _run() -> None:
        bot = ErlcBot(
            config_path=tmp_path / "guilds.json",
            enable_dashboard=False,
            license_mode="server",
        )
        guild, refs = _make_guild(7001)
        bot.get_guild = MagicMock(side_effect=lambda gid: guild if gid == 7001 else None)  # type: ignore[method-assign]
        bot.config_store.set(
            7001,
            GuildConfig(
                mod_manager_role_ids=[103],
                server_key="super-secret-erlc-key",
                authorization="super-secret-auth",
                mod_user_ids=[1002],
            ),
        )
        server = TicketDashboardServer(bot, uploads_dir=tmp_path / "uploads")

        async with TestClient(TestServer(server.app)) as client:
            # 1. Unauthenticated page redirects to login; API returns 401
            r_page = await client.get("/setup/7001", allow_redirects=False)
            assert r_page.status == 302
            assert r_page.headers["Location"] in (
                "/auth/login?next=%2Fsetup%2F7001",
                "/auth/login?next=/setup/7001",
            )
            r_api = await client.get("/api/setup/7001/bootstrap")
            assert r_api.status == 401

            # 2. Static assets serve cleanly
            r_css = await client.get("/static/setup/setup.css")
            assert r_css.status == 200
            assert "text/css" in r_css.headers["Content-Type"]
            r_bad = await client.get("/static/setup/secret.py")
            assert r_bad.status == 404

            # 3. Regular member without Manage Server / Mod Manager gets 403
            reg_cookie, _ = _make_session(server, 1003, "RegularJoe")
            r_reg = await client.get(
                "/api/setup/7001/bootstrap",
                cookies={SESSION_COOKIE_NAME: reg_cookie},
            )
            assert r_reg.status == 403

            # 4. Manage Server admin gets full bootstrap, with secrets NEVER leaked
            adm_cookie, adm_csrf = _make_session(server, 1001, "ServerAdmin")
            r_adm = await client.get(
                "/api/setup/7001/bootstrap",
                cookies={SESSION_COOKIE_NAME: adm_cookie},
            )
            assert r_adm.status == 200
            boot = await r_adm.json()
            assert boot["privileged"] is True
            assert boot["guild"]["id"] == "7001"
            assert boot["config"]["has_server_key"] is True
            assert "super-secret-erlc-key" not in str(boot)
            assert "super-secret-auth" not in str(boot)
            assert boot["users"]["1002"]["name"] == "ModMgrUser"
            assert len(boot["channels"]) == 4
            assert len(boot["roles"]) == 5  # excludes @everyone

            # 5. Missing CSRF header is rejected with 403
            r_nocsrf = await client.post(
                "/api/setup/7001/apply",
                cookies={SESSION_COOKIE_NAME: adm_cookie},
                json={"config": {"enabled_features": ["erlc"]}},
            )
            assert r_nocsrf.status == 403

            # 6. Mod Manager (without Manage Server) gets privileged=False and cannot alter mod_manager_role_ids
            mm_cookie, mm_csrf = _make_session(server, 1002, "ModMgrUser")
            r_mm = await client.get(
                "/api/setup/7001/bootstrap",
                cookies={SESSION_COOKIE_NAME: mm_cookie},
            )
            assert r_mm.status == 200
            assert (await r_mm.json())["privileged"] is False

            r_mm_apply = await client.post(
                "/api/setup/7001/apply",
                cookies={SESSION_COOKIE_NAME: mm_cookie},
                headers={"X-CSRF-Token": mm_csrf},
                json={"config": {"mod_manager_role_ids": [101], "vote_threshold": 20}},
            )
            assert r_mm_apply.status == 200
            mm_res = await r_mm_apply.json()
            assert mm_res["ok"] is True
            assert any("Manage Server" in w for w in mm_res["warnings"])
            saved = bot.config_store.get(7001)
            assert saved is not None
            assert saved.mod_manager_role_ids == [103]  # unchanged
            assert saved.vote_threshold == 20

            # 7. Foreign channel/role IDs rejected with 422
            r_bad_ids = await client.post(
                "/api/setup/7001/apply",
                cookies={SESSION_COOKIE_NAME: adm_cookie},
                headers={"X-CSRF-Token": adm_csrf},
                json={"config": {"status_channel_id": "999999999"}},
            )
            assert r_bad_ids.status == 422
            assert (await r_bad_ids.json())["ok"] is False

            # 8. Member search returns matching non-bot members
            r_mem = await client.get(
                "/api/setup/7001/members?q=mod",
                cookies={SESSION_COOKIE_NAME: adm_cookie},
            )
            assert r_mem.status == 200
            mems = (await r_mem.json())["members"]
            assert any(m["id"] == "1002" for m in mems)

        await bot.close()

    asyncio.run(_run())


def test_web_setup_apply_uploads_and_erlc_test(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("DASHBOARD_BASE_URL", "https://vector.joeysamf.dev")
    monkeypatch.setenv("ERLC_GLOBAL_AUTHORIZATION", "global-auth-xyz")

    async def _run() -> None:
        bot = ErlcBot(
            config_path=tmp_path / "guilds.json",
            enable_dashboard=False,
            license_mode="server",
        )
        bot.erlc.validate_credentials = AsyncMock(  # type: ignore[method-assign]
            return_value=(True, {"Name": "Liberty RP", "CurrentPlayers": 12, "MaxPlayers": 40, "JoinKey": "LIB123"})
        )
        bot.refresh_guild_embeds = AsyncMock()  # type: ignore[method-assign]

        guild, refs = _make_guild(7001)
        bot.get_guild = MagicMock(side_effect=lambda gid: guild if gid == 7001 else None)  # type: ignore[method-assign]
        server = TicketDashboardServer(bot, uploads_dir=tmp_path / "uploads")
        adm_cookie, adm_csrf = _make_session(server, 1001, "ServerAdmin")

        async with TestClient(TestServer(server.app)) as client:
            # 1. Test ER:LC connection endpoint
            r_test = await client.post(
                "/api/setup/7001/erlc/test",
                cookies={SESSION_COOKIE_NAME: adm_cookie},
                headers={"X-CSRF-Token": adm_csrf},
                json={"server_key": "live-key-123"},
            )
            assert r_test.status == 200
            t_data = await r_test.json()
            assert t_data["ok"] is True
            assert t_data["server_name"] == "Liberty RP"

            # 2. Upload valid PNG banner
            fake_png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
            form = aiohttp.FormData()
            form.add_field("file", fake_png, filename="banner.png", content_type="image/png")
            r_up = await client.post(
                "/api/setup/7001/upload/status_banner",
                cookies={SESSION_COOKIE_NAME: adm_cookie},
                headers={"X-CSRF-Token": adm_csrf},
                data=form,
            )
            assert r_up.status == 200
            up_data = await r_up.json()
            assert up_data["ok"] is True
            assert "/uploads/7001/status_banner.png" in up_data["url"]

            # 3. Upload rejects non-image & unknown slot
            bad_form = aiohttp.FormData()
            bad_form.add_field("file", b"not an image", filename="bad.txt", content_type="text/plain")
            r_bad_up = await client.post(
                "/api/setup/7001/upload/status_banner",
                cookies={SESSION_COOKIE_NAME: adm_cookie},
                headers={"X-CSRF-Token": adm_csrf},
                data=bad_form,
            )
            assert r_bad_up.status == 400

            # 4. Full apply with role hierarchy warning (OwnerRole >= BotRole)
            r_apply = await client.post(
                "/api/setup/7001/apply",
                cookies={SESSION_COOKIE_NAME: adm_cookie},
                headers={"X-CSRF-Token": adm_csrf},
                json={
                    "config": {
                        "enabled_features": ["erlc", "sessions", "tickets", "autoroles", "welcome", "branding"],
                        "mod_role_ids": ["101"],
                        "admin_role_ids": ["102"],
                        "mod_manager_role_ids": ["103"],
                        "status_channel_id": "502",
                        "welcome_channel_id": "501",
                        "welcome_message": "Hey {user}!",
                        "join_role_ids": ["200"],
                        "bot_nickname": "Liberty Ops",
                        "status_banner_url": up_data["url"],
                        "server_key": "live-key-123",
                    }
                },
            )
            assert r_apply.status == 200
            res = await r_apply.json()
            assert res["ok"] is True
            assert any("OwnerRole" in w for w in res["warnings"])
            assert "embeds" in res["applied"]
            bot.refresh_guild_embeds.assert_awaited_once()
            refs["me"].edit.assert_awaited_once()

            cfg = bot.config_store.get(7001)
            assert cfg is not None
            assert cfg.server_key == "live-key-123"
            assert cfg.status_channel_id == 502
            assert cfg.welcome_channel_id == 501
            assert cfg.bot_nickname == "Liberty Ops"
            assert cfg.mod_role_ids == [101]

        await bot.close()

    asyncio.run(_run())


def test_slash_setup_links_to_web_when_enabled_and_falls_back_when_disabled(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setenv("DASHBOARD_BASE_URL", "https://vector.joeysamf.dev")

    async def _run() -> None:
        # 1. With dashboard enabled + DISCORD_CLIENT_SECRET set -> sends link button
        monkeypatch.setenv("DISCORD_CLIENT_SECRET", "test-oauth-secret")
        monkeypatch.setenv("DASHBOARD_ENABLED", "1")
        bot = ErlcBot(config_path=tmp_path / "guilds.json", enable_dashboard=True)
        bot._register_app_commands()
        setup_cmd = bot.tree.get_command("setup")
        assert setup_cmd is not None

        guild, refs = _make_guild(7001)
        ix = MagicMock(spec=discord.Interaction)
        ix.guild = guild
        ix.user = refs["admin_member"]
        ix.response = SimpleNamespace(send_message=AsyncMock())

        await setup_cmd.callback(ix)
        kwargs = ix.response.send_message.call_args.kwargs
        assert kwargs["ephemeral"] is True
        assert "embed" in kwargs
        buttons = [item for item in kwargs["view"].children if isinstance(item, discord.ui.Button)]
        assert len(buttons) == 1
        assert buttons[0].url == "https://vector.joeysamf.dev/setup/7001"
        await bot.close()

        # 2. Without DISCORD_CLIENT_SECRET -> falls back to in-Discord V4SetupFlowView
        monkeypatch.delenv("DISCORD_CLIENT_SECRET", raising=False)
        bot2 = ErlcBot(config_path=tmp_path / "guilds2.json", enable_dashboard=True)
        bot2._register_app_commands()
        setup_cmd2 = bot2.tree.get_command("setup")
        assert setup_cmd2 is not None

        ix2 = MagicMock(spec=discord.Interaction)
        ix2.guild = guild
        ix2.user = refs["admin_member"]
        ix2.response = SimpleNamespace(send_message=AsyncMock())

        await setup_cmd2.callback(ix2)
        assert "feature checklist" in ix2.response.send_message.call_args.args[0].lower()
        await bot2.close()

    asyncio.run(_run())


def test_per_ticket_type_discord_categories(tmp_path: Path, monkeypatch) -> None:
    from erlc_bot.tickets import _resolve_ticket_category

    monkeypatch.setenv("DASHBOARD_BASE_URL", "https://vector.joeysamf.dev")

    async def _run() -> None:
        bot = ErlcBot(
            config_path=tmp_path / "guilds.json",
            enable_dashboard=False,
            license_mode="server",
        )
        guild, refs = _make_guild(7001)
        ia_cat = _make_channel(505, "IA Tickets", discord.ChannelType.category)
        custom_cat = _make_channel(506, "Appeals", discord.ChannelType.category)
        orig_get_ch = guild.get_channel.side_effect
        guild.get_channel = MagicMock(
            side_effect=lambda cid: ia_cat if cid == 505 else (custom_cat if cid == 506 else orig_get_ch(cid))
        )
        bot.get_guild = MagicMock(side_effect=lambda gid: guild if gid == 7001 else None)  # type: ignore[method-assign]
        server = TicketDashboardServer(bot, uploads_dir=tmp_path / "uploads")
        adm_cookie, adm_csrf = _make_session(server, 1001, "ServerAdmin")

        async with TestClient(TestServer(server.app)) as client:
            # 1. Default ticket types with separate Discord category for IA
            r1 = await client.post(
                "/api/setup/7001/apply",
                cookies={SESSION_COOKIE_NAME: adm_cookie},
                headers={"X-CSRF-Token": adm_csrf},
                json={
                    "config": {
                        "enabled_features": ["tickets"],
                        "ticket_category_id": "504",
                        "ticket_ia_category_id": "505",
                    }
                },
            )
            assert r1.status == 200
            cfg = bot.config_store.get(7001)
            assert cfg is not None
            assert cfg.ticket_category_id_for("general") == 504
            assert cfg.ticket_category_id_for("internal_affairs") == 505
            assert _resolve_ticket_category(guild, cfg, None, "general") is refs["cat_ch"]
            assert _resolve_ticket_category(guild, cfg, None, "internal_affairs") is ia_cat

            # 2. Custom ticket types with their own Discord category
            r2 = await client.post(
                "/api/setup/7001/apply",
                cookies={SESSION_COOKIE_NAME: adm_cookie},
                headers={"X-CSRF-Token": adm_csrf},
                json={
                    "config": {
                        "enabled_features": ["tickets"],
                        "ticket_category_id": "504",
                        "ticket_categories": [
                            {
                                "key": "appeals",
                                "label": "Ban Appeals",
                                "emoji": "⚖️",
                                "description": "Appeal a ban",
                                "select_description": "Appeal a ban",
                                "role_ids": ["102"],
                                "category_id": "506",
                            },
                            {
                                "key": "general",
                                "label": "General",
                                "emoji": "🎫",
                                "description": "General help",
                                "select_description": "General help",
                                "role_ids": ["101"],
                                "category_id": None,
                            },
                        ],
                    }
                },
            )
            assert r2.status == 200
            cfg2 = bot.config_store.get(7001)
            assert cfg2 is not None
            assert cfg2.ticket_category_id_for("appeals") == 506
            assert cfg2.ticket_category_id_for("general") == 504
            assert _resolve_ticket_category(guild, cfg2, None, "appeals") is custom_cat
            assert _resolve_ticket_category(guild, cfg2, None, "general") is refs["cat_ch"]

            # 3. Unknown category_id on a custom ticket type is rejected with 422
            r3 = await client.post(
                "/api/setup/7001/apply",
                cookies={SESSION_COOKIE_NAME: adm_cookie},
                headers={"X-CSRF-Token": adm_csrf},
                json={
                    "config": {
                        "ticket_categories": [
                            {
                                "key": "bad",
                                "label": "Bad Cat",
                                "category_id": "99999999",
                            }
                        ]
                    }
                },
            )
            assert r3.status == 422

        await bot.close()

    asyncio.run(_run())


def test_web_setup_auto_posts_and_auto_updates_ticket_and_feedback_embeds(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setenv("DASHBOARD_BASE_URL", "https://vector.joeysamf.dev")

    async def _run() -> None:
        bot = ErlcBot(
            config_path=tmp_path / "guilds.json",
            enable_dashboard=False,
            license_mode="server",
        )
        guild, refs = _make_guild(7001)

        ticket_ch = refs["text_ch"]
        feedback_ch = refs["news_ch"]
        ticket_partial = SimpleNamespace(
            id=8001, edit=AsyncMock(return_value=SimpleNamespace(id=8001))
        )
        feedback_partial = SimpleNamespace(
            id=8002, edit=AsyncMock(return_value=SimpleNamespace(id=8002))
        )
        ticket_ch.send = AsyncMock(return_value=SimpleNamespace(id=8001))
        ticket_ch.get_partial_message = MagicMock(return_value=ticket_partial)
        feedback_ch.send = AsyncMock(return_value=SimpleNamespace(id=8002))
        feedback_ch.get_partial_message = MagicMock(return_value=feedback_partial)

        bot.get_guild = MagicMock(side_effect=lambda gid: guild if gid == 7001 else None)  # type: ignore[method-assign]
        server = TicketDashboardServer(bot, uploads_dir=tmp_path / "uploads")
        adm_cookie, adm_csrf = _make_session(server, 1001, "ServerAdmin")

        async with TestClient(TestServer(server.app)) as client:
            # 1. Saving setup with ticket & feedback embed channels posts both automatically
            r1 = await client.post(
                "/api/setup/7001/apply",
                cookies={SESSION_COOKIE_NAME: adm_cookie},
                headers={"X-CSRF-Token": adm_csrf},
                json={
                    "config": {
                        "enabled_features": ["tickets", "feedback"],
                        "ticket_panel_channel_id": "501",
                        "feedback_channel_id": "502",
                        "feedback_panel_channel_id": "502",
                    }
                },
            )
            assert r1.status == 200
            d1 = await r1.json()
            assert d1["ok"] is True
            assert "ticket_panel" in d1["applied"]
            assert "feedback_panel" in d1["applied"]
            ticket_ch.send.assert_awaited_once()
            feedback_ch.send.assert_awaited_once()

            cfg = bot.config_store.get(7001)
            assert cfg is not None
            assert cfg.ticket_panel_channel_id == 501
            assert cfg.ticket_panel_message_id == 8001
            assert cfg.feedback_panel_channel_id == 502
            assert cfg.feedback_panel_message_id == 8002

            # 2. Re-saving setup edits existing messages in place (no duplicates)
            r2 = await client.post(
                "/api/setup/7001/apply",
                cookies={SESSION_COOKIE_NAME: adm_cookie},
                headers={"X-CSRF-Token": adm_csrf},
                json={
                    "config": {
                        "ticket_panel_channel_id": "501",
                        "feedback_panel_channel_id": "502",
                        "ticket_banner_url": "https://example.com/new-banner.png",
                    }
                },
            )
            assert r2.status == 200
            assert ticket_ch.send.await_count == 1
            assert feedback_ch.send.await_count == 1
            ticket_partial.edit.assert_awaited_once()
            feedback_partial.edit.assert_awaited_once()

            # 3. Changing ticket_panel_channel_id resets message ID and posts to new channel
            feedback_ch.send.reset_mock()
            feedback_ch.send.return_value = SimpleNamespace(id=8003)
            r3 = await client.post(
                "/api/setup/7001/apply",
                cookies={SESSION_COOKIE_NAME: adm_cookie},
                headers={"X-CSRF-Token": adm_csrf},
                json={
                    "config": {
                        "ticket_panel_channel_id": "502",
                    }
                },
            )
            assert r3.status == 200
            cfg3 = bot.config_store.get(7001)
            assert cfg3 is not None
            assert cfg3.ticket_panel_channel_id == 502
            assert cfg3.ticket_panel_message_id == 8003
            feedback_ch.send.assert_awaited_once()

            # 4. on_guild_update (server rename/icon change) auto-updates both panels
            ticket_partial.edit.reset_mock()
            feedback_partial.edit.reset_mock()
            before_guild = SimpleNamespace(id=7001, name="Old Name", icon=None)
            after_guild = SimpleNamespace(id=7001, name="New Name", icon=None)
            await bot.on_guild_update(before_guild, after_guild)  # type: ignore[arg-type]
            assert feedback_partial.edit.await_count == 2

        await bot.close()

    asyncio.run(_run())


def test_web_setup_auto_generates_license_and_activates_guild(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setenv("LICENSE_SERVER_MODE", "1")
    monkeypatch.setenv("LICENSE_ENFORCEMENT", "1")
    monkeypatch.setenv("LICENSE_ALLOW_UNENCRYPTED_SNAPSHOTS", "1")
    monkeypatch.delenv("LICENSE_EXEMPT_GUILD_IDS", raising=False)

    async def _run() -> None:
        bot = ErlcBot(
            config_path=tmp_path / "guilds.json",
            enable_dashboard=False,
            license_mode="server",
        )
        guild, _ = _make_guild(7001)
        bot.get_guild = lambda gid: guild if gid == 7001 else None  # type: ignore[method-assign]
        bot.refresh_guild_embeds = AsyncMock()  # type: ignore[method-assign]

        # Initially unactivated, but /setup is allowed so the server can onboard itself.
        assert bot.license.is_server is True
        assert bot.license.check_guild_access(7001).allowed is False
        assert bot.license.can_run_setup(7001) is True

        server = TicketDashboardServer(bot, uploads_dir=tmp_path / "uploads")
        adm_cookie, adm_csrf = _make_session(server, 1001, "ServerAdmin")

        async with TestClient(TestServer(server.app)) as client:
            # 1. Completing setup auto-generates a license key and activates the guild
            r1 = await client.post(
                "/api/setup/7001/apply",
                cookies={SESSION_COOKIE_NAME: adm_cookie},
                headers={"X-CSRF-Token": adm_csrf},
                json={
                    "config": {
                        "enabled_features": ["erlc", "tickets"],
                        "mod_role_ids": ["101"],
                    }
                },
            )
            assert r1.status == 200
            d1 = await r1.json()
            assert d1["ok"] is True
            assert "license" in d1["applied"]
            assert d1["license"] is not None
            assert d1["license"]["auto_activated"] is True
            assert d1["license"]["key"].startswith("erlc_live_")
            assert bot.license.check_guild_access(7001).allowed is True
            assert len(bot.db.list_license_keys()) == 1

            # 2. Saving setup again does not create duplicate keys
            r2 = await client.post(
                "/api/setup/7001/apply",
                cookies={SESSION_COOKIE_NAME: adm_cookie},
                headers={"X-CSRF-Token": adm_csrf},
                json={"config": {"enabled_features": ["erlc", "tickets"]}},
            )
            assert r2.status == 200
            d2 = await r2.json()
            assert d2["license"] is None
            assert len(bot.db.list_license_keys()) == 1

            # 3. If owner suspends the key, setup cannot bypass suspension or mint a new key
            key_id = bot.db.list_license_keys()[0]["id"]
            assert bot.license.authority is not None
            bot.license.authority.set_key_status(key_id, "suspended", actor="owner:1")
            assert bot.license.check_guild_access(7001).allowed is False
            assert bot.license.can_run_setup(7001) is False

            r3 = await client.post(
                "/api/setup/7001/apply",
                cookies={SESSION_COOKIE_NAME: adm_cookie},
                headers={"X-CSRF-Token": adm_csrf},
                json={"config": {"enabled_features": ["erlc"]}},
            )
            assert r3.status == 200
            d3 = await r3.json()
            assert d3["license"] is None
            assert bot.license.check_guild_access(7001).allowed is False
            assert len(bot.db.list_license_keys()) == 1

            # 4. Removing the bot while suspended does NOT delete the suspended key
            await bot.on_guild_remove(guild)
            assert len(bot.db.list_license_keys()) == 1
            assert bot.license.check_guild_access(7001).allowed is False

            # 5. Removing the bot with an active auto-generated key deletes the key without blacklisting
            bot.license.authority.set_key_status(key_id, "active", actor="owner:1")
            assert bot.license.check_guild_access(7001).allowed is True
            await bot.on_guild_remove(guild)
            assert len(bot.db.list_license_keys()) == 0
            assert bot.db.get_license_guild("7001") is None
            # Re-inviting later allows /setup again and mints a fresh key (not blacklisted)
            assert bot.license.can_run_setup(7001) is True
            r4 = await client.post(
                "/api/setup/7001/apply",
                cookies={SESSION_COOKIE_NAME: adm_cookie},
                headers={"X-CSRF-Token": adm_csrf},
                json={"config": {"enabled_features": ["erlc"]}},
            )
            assert r4.status == 200
            d4 = await r4.json()
            assert d4["license"] is not None
            assert d4["license"]["auto_activated"] is True
            assert bot.license.check_guild_access(7001).allowed is True

            # 6. Removing the bot with a manual owner-created key leaves the manual key intact
            manual_rec, _ = bot.license.authority.create_key(
                label="VIP Manual Key", created_by=1, key_type="hosted"
            )
            bot.license.authority.bind_guild_by_license_id(
                manual_rec["id"], guild_id=8888, guild_name="VIP Server"
            )
            vip_guild = SimpleNamespace(id=8888, name="VIP Server")
            await bot.on_guild_remove(vip_guild)  # type: ignore[arg-type]
            assert bot.db.get_license_key_by_id(manual_rec["id"]) is not None

        await bot.close()

    asyncio.run(_run())


def test_web_setup_banner_maker_assets_and_bootstrap(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("DASHBOARD_BASE_URL", "https://vector.joeysamf.dev")

    async def _run() -> None:
        bot = ErlcBot(
            config_path=tmp_path / "guilds.json",
            enable_dashboard=False,
            license_mode="disabled",
        )
        guild, _refs = _make_guild(7001)
        bot.get_guild = MagicMock(side_effect=lambda gid: guild if gid == 7001 else None)  # type: ignore[method-assign]
        server = TicketDashboardServer(bot, uploads_dir=tmp_path / "uploads")
        adm_cookie, _adm_csrf = _make_session(server, user_id=1001, name="ServerAdmin")

        async with TestClient(TestServer(server.app)) as client:
            r_boot = await client.get(
                "/api/setup/7001/bootstrap",
                cookies={SESSION_COOKIE_NAME: adm_cookie},
            )
            assert r_boot.status == 200
            boot = await r_boot.json()
            bgs = boot["banner_backgrounds"]
            assert len(bgs) == 4
            assert [bg["id"] for bg in bgs] == [
                "banner_bg_1",
                "banner_bg_2",
                "banner_bg_3",
                "banner_bg_4",
            ]
            for bg in bgs:
                r_img = await client.get(bg["url"])
                assert r_img.status == 200
                assert r_img.content_type == "image/png"
                raw = await r_img.read()
                assert raw[:8] == b"\x89PNG\r\n\x1a\n"

            r_bad = await client.get("/static/setup/banners/unknown.png")
            assert r_bad.status == 404

            r_js = await client.get("/static/setup/setup.js")
            assert r_js.status == 200
            js_text = await r_js.text()
            assert "openBannerMaker" in js_text
            assert "Auto-fill all" in js_text
            assert "BANNER_STYLES" in js_text
            assert "bm-font-menu" in js_text

        await bot.close()

    asyncio.run(_run())


def test_embed_accent_color_setup_and_embeds(tmp_path: Path) -> None:
    """Custom guild embed_accent_color validates, persists, and unifies bot embeds & cards."""
    from erlc_bot.autoroles import build_reaction_roles_embed
    from erlc_bot.config import GuildConfig, normalize_hex_color, resolve_embed_colour
    from erlc_bot.erlc_logs import build_log_feed_embed
    from erlc_bot.feedback import build_staff_feedback_panel_embed
    from erlc_bot.setup_apply import apply_setup_payload, config_to_web
    from erlc_bot.staff_management import build_promotion_embed
    from erlc_bot.tickets import TicketPanelView
    from erlc_bot.views import ServerStatusView, SessionView

    assert normalize_hex_color("#3b82f6") == "#3B82F6"
    assert normalize_hex_color("23a55a") == "#23A55A"
    assert normalize_hex_color("not-a-color") is None
    assert normalize_hex_color("#123") is None

    async def _run() -> None:
        bot = ErlcBot(
            config_path=tmp_path / "guilds.json",
            enable_dashboard=False,
            license_mode="disabled",
        )
        guild, _refs = _make_guild(7002)

        # Invalid hex color is rejected
        bad_res = await apply_setup_payload(
            bot,
            guild,
            {"embed_accent_color": "blue"},
            can_edit_privileged=True,
            actor_label="Admin",
        )
        assert not bad_res.ok
        assert any("hex color" in err.lower() for err in bad_res.errors)

        # Valid hex color saves normalized uppercase and round-trips through web serialization
        ok_res = await apply_setup_payload(
            bot,
            guild,
            {"embed_accent_color": "3b82f6"},
            can_edit_privileged=True,
            actor_label="Admin",
        )
        assert ok_res.ok
        assert ok_res.config is not None
        assert ok_res.config.embed_accent_color == "#3B82F6"
        assert config_to_web(ok_res.config)["embed_accent_color"] == "#3B82F6"

        expected = discord.Colour(0x3B82F6)
        cfg = ok_res.config
        assert resolve_embed_colour(cfg) == expected

        # Verify Components V2 cards & classic embeds all adopt the unified accent color
        status_view = ServerStatusView(
            data={"CurrentPlayers": 5, "MaxPlayers": 40, "JoinKey": "ABC"},
            owner_name="Owner",
            config=cfg,
            refresh_interval=30,
        )
        status_containers = [
            c for c in status_view.children if isinstance(c, discord.ui.Container)
        ]
        assert status_containers and status_containers[0].accent_colour == expected

        session_view = SessionView(
            guild_id=7002, state="up", server_name="Test RP", config=cfg
        )
        session_containers = [
            c for c in session_view.children if isinstance(c, discord.ui.Container)
        ]
        assert session_containers and session_containers[0].accent_colour == expected

        ticket_view = TicketPanelView(guild_id=7002, config=cfg, server_name="Test RP")
        ticket_containers = [
            c for c in ticket_view.children if isinstance(c, discord.ui.Container)
        ]
        assert ticket_containers and all(
            c.accent_colour == expected for c in ticket_containers
        )

        assert build_staff_feedback_panel_embed(guild, cfg).colour == expected
        assert build_reaction_roles_embed(guild, cfg).colour == expected
        assert build_log_feed_embed("joinlogs", {"Join": True, "Player": "A:1"}, config=cfg).colour == expected
        assert (
            build_promotion_embed(
                guild,
                SimpleNamespace(id=1, mention="<@1>", display_avatar=None),
                SimpleNamespace(id=2, mention="<@2>"),
                new_role=SimpleNamespace(mention="<@&9>"),
                reason="Great work",
                case_number=1,
                config=cfg,
            ).colour
            == expected
        )

        # Clearing embed_accent_color resets back to None / default colors
        reset_res = await apply_setup_payload(
            bot,
            guild,
            {"embed_accent_color": ""},
            can_edit_privileged=True,
            actor_label="Admin",
        )
        assert reset_res.ok
        assert reset_res.config is not None
        assert reset_res.config.embed_accent_color is None
        assert resolve_embed_colour(GuildConfig(), discord.Colour.green()) == discord.Colour.green()

        await bot.close()

    asyncio.run(_run())


def test_web_setup_erlc_automation_feature_and_presets(tmp_path: Path) -> None:
    """Web setup exposes erlc_automation with pre-configured PM & :m/:h presets and persists them."""
    from erlc_bot.setup_apply import apply_setup_payload, config_to_web

    async def _run() -> None:
        bot = ErlcBot(
            config_path=tmp_path / "guilds.json",
            enable_dashboard=False,
            license_mode="disabled",
        )
        guild, refs = _make_guild(7003)
        bot.get_guild = MagicMock(side_effect=lambda gid: guild if gid == 7003 else None)  # type: ignore[method-assign]
        server = TicketDashboardServer(bot, uploads_dir=tmp_path / "uploads")
        adm_cookie, _adm_csrf = _make_session(server, user_id=1001, name="ServerAdmin")

        async with TestClient(TestServer(server.app)) as client:
            r_boot = await client.get(
                "/api/setup/7003/bootstrap",
                cookies={SESSION_COOKIE_NAME: adm_cookie},
            )
            assert r_boot.status == 200
            boot = await r_boot.json()
            feat_keys = [f["key"] for f in boot["features"]]
            assert "erlc_automation" in feat_keys
            assert "{server}" in boot["default_auto_join_pm_message"]
            assert any(m.startswith(":m ") for m in boot["default_auto_hint_messages"])
            assert any(m.startswith(":h ") for m in boot["default_auto_hint_messages"])

            r_js = await client.get("/static/setup/setup.js")
            assert r_js.status == 200
            js_text = await r_js.text()
            assert "STEP_RENDER.erlc_automation" in js_text
            assert "Private Message From [REMOTE SERVER MANAGEMENT]:" in js_text

        res = await apply_setup_payload(
            bot,
            guild,
            {
                "enabled_features": ["erlc", "erlc_automation"],
                "auto_join_pm_enabled": True,
                "auto_join_pm_message": "Welcome to {server}! Code is {code}",
                "auto_hint_enabled": True,
                "auto_hint_mode": "hint",
                "auto_hint_interval_minutes": 12,
                "auto_hint_messages": [
                    ":m Welcome to {server}!",
                    ":h Need help? Type !mod in-game.",
                ],
                "staff_ratio_alert_enabled": True,
                "staff_ratio_alert_channel_id": str(refs["text_ch"].id),
                "staff_ratio_alert_role_id": str(refs["mod_role"].id),
                "staff_ratio_min_players": 12,
                "staff_ratio_min_staff": 3,
                "staff_ratio_cooldown_minutes": 20,
            },
            can_edit_privileged=True,
            actor_label="ServerAdmin",
        )
        assert res.ok, res.errors
        assert res.config is not None
        assert "erlc_automation" in res.config.enabled_features
        assert res.config.auto_join_pm_enabled is True
        assert res.config.auto_join_pm_message == "Welcome to {server}! Code is {code}"
        assert res.config.auto_hint_enabled is True
        assert res.config.auto_hint_interval_minutes == 12
        assert res.config.auto_hint_messages == [
            ":m Welcome to {server}!",
            ":h Need help? Type !mod in-game.",
        ]
        assert res.config.staff_ratio_alert_channel_id == refs["text_ch"].id
        assert res.config.staff_ratio_alert_role_id == refs["mod_role"].id

        web_cfg = config_to_web(res.config)
        assert web_cfg["auto_join_pm_enabled"] is True
        assert web_cfg["staff_ratio_alert_role_id"] == str(refs["mod_role"].id)

        await bot.close()

    asyncio.run(_run())
