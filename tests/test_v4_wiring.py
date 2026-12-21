"""Tests for Wave 2 V4 wiring: /su reminder, 3-tier RBAC, events, uploads, and shift removal."""

from __future__ import annotations

import asyncio
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
from aiohttp.test_utils import TestClient, TestServer

from erlc_bot.config import GuildConfig
from erlc_bot.dashboard import (
    SESSION_COOKIE_NAME,
    DashboardSession,
    TicketDashboardServer,
)
from erlc_bot.feedback import SpamReportButton, build_staff_group, build_staff_review_embed
from erlc_bot.licensing import (
    ALL_FEATURES,
    FEATURE_LABELS,
    feature_for_command,
    normalize_feature_overrides,
    normalize_features,
)
from erlc_bot.main import ErlcBot
from erlc_bot.stats_channels import clear_stats_channel_cooldowns
from erlc_bot.uploads import validate_and_save_upload

PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32


def _make_member(
    user_id: int,
    name: str,
    *,
    role_ids: list[int] | None = None,
    manage_guild: bool = False,
    administrator: bool = False,
    guild: object | None = None,
) -> discord.Member:
    member = MagicMock(spec=discord.Member)
    member.id = user_id
    member.name = name
    member.display_name = name
    member.mention = f"<@{user_id}>"
    member.bot = False
    member.guild = guild
    member.display_avatar = SimpleNamespace(url=f"https://cdn.discordapp.com/avatars/{user_id}/a.png")
    member.guild_permissions = SimpleNamespace(
        manage_guild=manage_guild,
        administrator=administrator,
    )
    member.roles = [SimpleNamespace(id=rid) for rid in (role_ids or [])]
    member.add_roles = AsyncMock()
    member.remove_roles = AsyncMock()
    member.__str__ = MagicMock(return_value=name)
    return member


def _make_interaction(
    guild: object,
    user: object,
    channel: object | None = None,
    *,
    client: object | None = None,
    message: object | None = None,
) -> MagicMock:
    ix = MagicMock(spec=discord.Interaction)
    ix.guild = guild
    ix.user = user
    ix.channel = channel
    ix.client = client
    ix.message = message
    ix.response = SimpleNamespace(
        send_message=AsyncMock(),
        defer=AsyncMock(),
        edit_message=AsyncMock(),
        is_done=MagicMock(return_value=False),
    )
    ix.edit_original_response = AsyncMock()
    ix.followup = SimpleNamespace(send=AsyncMock())
    return ix


def test_su_reminder_banners_pings_join_button_and_mod_manager_rbac(tmp_path: Path) -> None:
    async def _run() -> None:
        bot = ErlcBot(config_path=tmp_path / "guilds.json", enable_dashboard=False)
        bot._register_app_commands()

        status_ch = MagicMock(spec=discord.TextChannel)
        status_ch.id = 100
        status_ch.mention = "<#100>"
        status_ch.send = AsyncMock(
            return_value=SimpleNamespace(
                id=700, jump_url="https://discord.com/channels/42/100/700"
            )
        )
        guild = SimpleNamespace(
            id=42,
            name="Liberty RP",
            get_channel=lambda cid: status_ch if cid == 100 else None,
        )

        cfg = GuildConfig(
            mod_role_ids=[10],
            admin_role_ids=[20],
            mod_manager_role_ids=[30],
            ping_role_ids=[401, 402],
            server_key="srv-key",
            authorization="auth-key",
            status_channel_id=100,
            session_banner_url="https://example.com/session.png",
            reminder_banner_url="https://example.com/reminder.png",
        )
        bot.config_store.set(42, cfg)

        bot.erlc.fetch_server_status = AsyncMock(  # type: ignore[method-assign]
            return_value={
                "Name": "Liberty RP",
                "CurrentPlayers": 24,
                "MaxPlayers": 60,
                "JoinKey": "LIBRP",
            }
        )

        su_group = bot.tree.get_command("su")
        assert isinstance(su_group, discord.app_commands.Group)
        reminder_cmd = su_group.get_command("reminder")
        assert reminder_cmd is not None

        ssv_cmd = bot.tree.get_command("ssv")
        ss_cmd = bot.tree.get_command("ss")
        ssd_cmd = bot.tree.get_command("ssd")
        assert ssv_cmd is not None and ss_cmd is not None and ssd_cmd is not None

        mod_user = _make_member(1, "ModUser", role_ids=[10])
        admin_user = _make_member(2, "AdminUser", role_ids=[20])
        mm_user = _make_member(3, "ModManager", role_ids=[30])

        # 1. Under 3-tier config, Mod and Admin are rejected for /su reminder, /ssv, /ss, /ssd
        for denied_user in (mod_user, admin_user):
            ix_rem = _make_interaction(guild, denied_user)
            await reminder_cmd.callback(ix_rem, "Still active!")  # type: ignore[misc]
            assert "not authorized" in ix_rem.response.send_message.call_args.args[0].lower()

            ix_ssv = _make_interaction(guild, denied_user)
            await ssv_cmd.callback(ix_ssv, None)  # type: ignore[misc]
            assert "not authorized" in ix_ssv.response.send_message.call_args.args[0].lower()

            ix_ss = _make_interaction(guild, denied_user)
            await ss_cmd.callback(ix_ss, None)  # type: ignore[misc]
            assert "not authorized" in ix_ss.response.send_message.call_args.args[0].lower()

            ix_ssd = _make_interaction(guild, denied_user)
            await ssd_cmd.callback(ix_ssd)  # type: ignore[misc]
            assert "not authorized" in ix_ssd.response.send_message.call_args.args[0].lower()

        status_ch.send.assert_not_awaited()

        # 2. Mod Manager succeeds with custom reminder_banner_url, pings, note, and Join In-Game button
        ix_ok = _make_interaction(guild, mm_user)
        await reminder_cmd.callback(ix_ok, "Patrol units needed in downtown!")  # type: ignore[misc]
        status_ch.send.assert_awaited_once()
        send_kwargs = status_ch.send.call_args.kwargs
        assert send_kwargs["content"] == "<@&401> <@&402>"
        assert send_kwargs["allowed_mentions"].roles is True

        embed: discord.Embed = send_kwargs["embed"]
        assert "still" in (embed.description or "").lower()
        assert embed.image.url == "https://example.com/reminder.png"
        fields = {f.name: f.value for f in embed.fields}
        assert fields["Note"] == "Patrol units needed in downtown!"
        assert fields["Players Online"] == "24 / 60"
        assert "`LIBRP`" in fields["Join Code"]

        view = send_kwargs["view"]
        assert isinstance(view, discord.ui.View)
        buttons = [c for c in view.children if isinstance(c, discord.ui.Button)]
        assert len(buttons) == 1
        assert buttons[0].label == "Join In-Game"
        assert buttons[0].url is not None and "LIBRP" in buttons[0].url

        # 3. Fallback to session_banner_url when reminder_banner_url is unset
        status_ch.send.reset_mock()
        cfg.reminder_banner_url = None
        ix_fallback = _make_interaction(guild, mm_user)
        await reminder_cmd.callback(ix_fallback, None)  # type: ignore[misc]
        status_ch.send.assert_awaited_once()
        fb_embed: discord.Embed = status_ch.send.call_args.kwargs["embed"]
        assert fb_embed.image.url == "https://example.com/session.png"

        # 4. Legacy unmigrated guild (only allowed_role_ids, no 3-tier fields) still allows legacy role
        status_ch.send.reset_mock()
        legacy_cfg = GuildConfig(
            allowed_role_ids=[99],
            server_key="srv-key",
            authorization="auth-key",
            status_channel_id=100,
        )
        bot.config_store.set(42, legacy_cfg)
        legacy_staff = _make_member(9, "LegacyStaff", role_ids=[99])
        ix_legacy = _make_interaction(guild, legacy_staff)
        await reminder_cmd.callback(ix_legacy, None)  # type: ignore[misc]
        status_ch.send.assert_awaited_once()

        await bot.close()

    asyncio.run(_run())


def test_three_tier_erlc_command_rbac_slash_prefix_and_quick_mod(tmp_path: Path) -> None:
    async def _run() -> None:
        bot = ErlcBot(config_path=tmp_path / "guilds.json", enable_dashboard=False)
        bot._register_app_commands()
        bot.command_delete_delay = 0
        bot.erlc.run_command = AsyncMock(return_value=(True, ""))  # type: ignore[method-assign]
        bot.erlc.fetch_mod_calls = AsyncMock(  # type: ignore[method-assign]
            return_value=[{"Caller": "Civ:1", "Moderator": "Mod:2", "Timestamp": 1700000000}]
        )

        cfg = GuildConfig(
            mod_role_ids=[10],
            admin_role_ids=[20],
            mod_manager_role_ids=[30],
            server_key="srv-key",
            authorization="auth-key",
        )
        bot.config_store.set(42, cfg)

        guild = SimpleNamespace(id=42, get_channel=lambda cid: None)
        channel = SimpleNamespace(id=555, send=AsyncMock())

        civilian = _make_member(100, "Civ", role_ids=[999])
        mod_user = _make_member(101, "Tier1Mod", role_ids=[10])
        admin_user = _make_member(102, "Tier2Admin", role_ids=[20])

        command_cmd = bot.tree.get_command("command")
        erlc_group = bot.tree.get_command("erlc")
        assert command_cmd is not None and isinstance(erlc_group, discord.app_commands.Group)
        kick_cmd = erlc_group.get_command("kick")
        ban_cmd = erlc_group.get_command("ban")
        hint_cmd = erlc_group.get_command("hint")
        modcalls_cmd = erlc_group.get_command("modcalls")
        assert all(c is not None for c in (kick_cmd, ban_cmd, hint_cmd, modcalls_cmd))

        # 1. /command: Mod allowed for :kick, denied for :ban; Admin allowed for :ban
        ix_mod_kick = _make_interaction(guild, mod_user, channel)
        await command_cmd.callback(ix_mod_kick, ";kick Troll RDM")  # type: ignore[misc]
        bot.erlc.run_command.assert_awaited_once_with("auth-key", "srv-key", ":kick Troll RDM")

        bot.erlc.run_command.reset_mock()
        ix_mod_ban = _make_interaction(guild, mod_user, channel)
        await command_cmd.callback(ix_mod_ban, ":ban Troll")  # type: ignore[misc]
        bot.erlc.run_command.assert_not_awaited()
        assert "restricted" in ix_mod_ban.response.send_message.call_args.args[0].lower()

        ix_admin_ban = _make_interaction(guild, admin_user, channel)
        await command_cmd.callback(ix_admin_ban, ":ban Troll")  # type: ignore[misc]
        bot.erlc.run_command.assert_awaited_once_with("auth-key", "srv-key", ":ban Troll")

        # 2. ; prefix via on_message: Mod allowed for ;h, denied for ;ban / ;shutdown; Admin allowed for ;ban
        def _make_msg(author: discord.Member, content: str) -> MagicMock:
            msg = MagicMock(spec=discord.Message)
            msg.author = author
            msg.guild = guild
            msg.channel = channel
            msg.content = content
            msg.add_reaction = AsyncMock()
            msg.delete = AsyncMock()
            msg.reply = AsyncMock()
            return msg

        bot.erlc.run_command.reset_mock()
        mod_hint_msg = _make_msg(mod_user, ";h Keep RP realistic")
        await bot.on_message(mod_hint_msg)
        bot.erlc.run_command.assert_awaited_once_with("auth-key", "srv-key", ":h Keep RP realistic")
        mod_hint_msg.add_reaction.assert_awaited_once_with("👍")

        bot.erlc.run_command.reset_mock()
        mod_shutdown_msg = _make_msg(mod_user, ";shutdown")
        await bot.on_message(mod_shutdown_msg)
        bot.erlc.run_command.assert_not_awaited()
        mod_shutdown_msg.reply.assert_awaited_once()
        assert "restricted" in mod_shutdown_msg.reply.call_args.args[0].lower()

        bot.erlc.run_command.reset_mock()
        admin_ban_msg = _make_msg(admin_user, ";ban Exploiter")
        await bot.on_message(admin_ban_msg)
        bot.erlc.run_command.assert_awaited_once_with("auth-key", "srv-key", ":ban Exploiter")

        # 3. /erlc kick, /erlc ban, /erlc hint, /erlc modcalls
        bot.erlc.run_command.reset_mock()
        ix_ek = _make_interaction(guild, mod_user, channel)
        await kick_cmd.callback(ix_ek, "BadPlayer", "FailRP")  # type: ignore[misc,union-attr]
        bot.erlc.run_command.assert_awaited_once_with("auth-key", "srv-key", ":kick BadPlayer FailRP")

        bot.erlc.run_command.reset_mock()
        ix_eb_mod = _make_interaction(guild, mod_user, channel)
        await ban_cmd.callback(ix_eb_mod, "BadPlayer")  # type: ignore[misc,union-attr]
        bot.erlc.run_command.assert_not_awaited()
        assert "restricted" in ix_eb_mod.response.send_message.call_args.args[0].lower()

        ix_eb_admin = _make_interaction(guild, admin_user, channel)
        await ban_cmd.callback(ix_eb_admin, "BadPlayer")  # type: ignore[misc,union-attr]
        bot.erlc.run_command.assert_awaited_once_with("auth-key", "srv-key", ":ban BadPlayer")

        ix_mc_mod = _make_interaction(guild, mod_user, channel)
        await modcalls_cmd.callback(ix_mc_mod)  # type: ignore[misc,union-attr]
        ix_mc_mod.edit_original_response.assert_awaited_once()

        ix_mc_civ = _make_interaction(guild, civilian, channel)
        await modcalls_cmd.callback(ix_mc_civ)  # type: ignore[misc,union-attr]
        assert "not authorized" in ix_mc_civ.response.send_message.call_args.args[0].lower()

        if bot._background_tasks:
            await asyncio.gather(*list(bot._background_tasks), return_exceptions=True)
        await bot.close()

    asyncio.run(_run())


def test_feedback_three_tier_permissions(tmp_path: Path) -> None:
    async def _run() -> None:
        bot = ErlcBot(config_path=tmp_path / "guilds.json", enable_dashboard=False)
        cfg = GuildConfig(
            mod_role_ids=[10],
            admin_role_ids=[20],
            mod_manager_role_ids=[30],
            feedback_channel_id=777,
        )
        bot.config_store.set(42, cfg)

        fb_channel = MagicMock(spec=discord.TextChannel)
        fb_channel.id = 777
        fb_channel.mention = "<#777>"
        fb_channel.send = AsyncMock(
            return_value=SimpleNamespace(
                id=888, jump_url="https://discord.com/channels/42/777/888"
            )
        )
        guild = MagicMock(spec=discord.Guild)
        guild.id = 42
        guild.icon = None
        guild.get_channel.side_effect = lambda cid: fb_channel if cid == 777 else None
        guild.get_thread.side_effect = lambda cid: None

        mod_user = _make_member(1, "Tier1Mod", role_ids=[10])
        admin_user = _make_member(2, "Tier2Admin", role_ids=[20])
        mm_user = _make_member(3, "Tier3MM", role_ids=[30])

        staff_group = build_staff_group(bot)
        panel_cmd = staff_group.get_command("panel")
        assert panel_cmd is not None

        # Only Mod Manager can post /staff panel when 3-tier roles are configured
        for denied in (mod_user, admin_user):
            ix = _make_interaction(guild, denied, fb_channel)
            await panel_cmd.callback(ix)  # type: ignore[misc]
            assert "not authorized" in ix.response.send_message.call_args.args[0].lower()
        fb_channel.send.assert_not_awaited()

        ix_mm = _make_interaction(guild, mm_user, fb_channel)
        await panel_cmd.callback(ix_mm)  # type: ignore[misc]
        fb_channel.send.assert_awaited_once()

        # Tier 1 Mod CAN mark feedback as spam
        review_embed = build_staff_review_embed(admin_user, mod_user, 1, "troll")
        msg = SimpleNamespace(id=555, embeds=[review_embed])
        ix_spam = _make_interaction(guild, mod_user, fb_channel, client=bot, message=msg)
        await SpamReportButton(guild_id=42).callback(ix_spam)
        ix_spam.response.edit_message.assert_awaited_once()

        await bot.close()

    asyncio.run(_run())


def test_bot_v4_event_wiring_and_stats_channels(tmp_path: Path) -> None:
    clear_stats_channel_cooldowns()

    async def _run() -> None:
        bot = ErlcBot(config_path=tmp_path / "guilds.json", enable_dashboard=False)
        bot._register_app_commands()
        bot._connection.user = SimpleNamespace(id=999)  # type: ignore[assignment]

        join_role = SimpleNamespace(id=501, name="Member", managed=False, position=1, is_default=lambda: False)
        react_role = SimpleNamespace(id=502, name="Alerts", managed=False, position=1, is_default=lambda: False)
        roles = {501: join_role, 502: react_role}

        welcome_ch = MagicMock(spec=discord.TextChannel)
        welcome_ch.id = 601
        welcome_ch.send = AsyncMock(return_value=SimpleNamespace(id=1))

        member_count_ch = SimpleNamespace(id=602, name="Members: 9", edit=AsyncMock())
        join_code_ch = SimpleNamespace(id=603, name="Join Code: Offline", edit=AsyncMock())
        status_ch = MagicMock(spec=discord.TextChannel)
        status_ch.id = 604
        status_ch.send = AsyncMock(return_value=SimpleNamespace(id=7777))

        channels: dict[int, object] = {
            601: welcome_ch,
            602: member_count_ch,
            603: join_code_ch,
            604: status_ch,
        }

        guild = SimpleNamespace(
            id=42,
            name="Pinal RP",
            icon=None,
            member_count=10,
            me=SimpleNamespace(top_role=SimpleNamespace(position=50)),
            get_role=lambda rid: roles.get(rid),
            get_channel=lambda cid: channels.get(cid),
            get_thread=lambda cid: None,
            get_member=lambda uid: None,
        )
        status_ch.guild = guild

        cfg = GuildConfig(
            server_key="srv-key",
            authorization="auth-key",
            status_channel_id=604,
            join_role_ids=[501],
            welcome_channel_id=601,
            member_count_channel_id=602,
            join_code_channel_id=603,
            reaction_role_message_id=8080,
            reaction_role_mappings=[{"emoji": "🔔", "role_id": 502, "label": "Alerts"}],
        )
        bot.config_store.set(42, cfg)

        new_member = _make_member(7001, "Newcomer", guild=guild)
        guild.get_member = lambda uid: new_member if uid == 7001 else None
        bot.get_guild = lambda gid: guild if gid == 42 else None  # type: ignore[method-assign]
        bot.get_channel = lambda cid: channels.get(cid)  # type: ignore[method-assign]

        # 1. on_member_join triggers join auto-roles, welcome embed, and member count channel
        await bot.on_member_join(new_member)
        new_member.add_roles.assert_awaited_once_with(join_role, reason="Join auto-role")
        welcome_ch.send.assert_awaited_once()
        member_count_ch.edit.assert_awaited_once_with(
            name="Members: 10", reason="Updated member count stats channel"
        )

        # 2. on_member_remove updates member count channel (after cooldown cleared)
        clear_stats_channel_cooldowns()
        guild.member_count = 9
        member_count_ch.name = "Members: 10"
        member_count_ch.edit.reset_mock()
        await bot.on_member_remove(new_member)
        member_count_ch.edit.assert_awaited_once_with(
            name="Members: 9", reason="Updated member count stats channel"
        )

        # 3. on_raw_reaction_add & on_raw_reaction_remove toggle reaction role
        new_member.add_roles.reset_mock()
        new_member.remove_roles.reset_mock()
        payload = SimpleNamespace(
            guild_id=42,
            user_id=7001,
            message_id=8080,
            emoji=SimpleNamespace(name="🔔", id=None, __str__=lambda self: "🔔"),
            member=new_member,
        )
        await bot.on_raw_reaction_add(payload)  # type: ignore[arg-type]
        new_member.add_roles.assert_awaited_once_with(react_role, reason="Reaction role added")

        await bot.on_raw_reaction_remove(payload)  # type: ignore[arg-type]
        new_member.remove_roles.assert_awaited_once_with(react_role, reason="Reaction role removed")

        # 4. update_guild_status updates join_code_channel and member_count_channel
        clear_stats_channel_cooldowns()
        member_count_ch.edit.reset_mock()
        guild.member_count = 11
        bot.erlc.get_owner_name = AsyncMock(return_value="OwnerOne")  # type: ignore[method-assign]
        await bot.update_guild_status(
            "42",
            cfg,
            prefetched_data={
                "Name": "Pinal RP",
                "CurrentPlayers": 12,
                "MaxPlayers": 60,
                "JoinKey": "PINAL42",
                "OwnerId": 1,
            },
        )
        join_code_ch.edit.assert_awaited_once_with(
            name="Join Code: PINAL42", reason="Updated ER:LC join code stats channel"
        )
        member_count_ch.edit.assert_awaited_once_with(
            name="Members: 11", reason="Updated member count stats channel"
        )

        await bot.close()

    asyncio.run(_run())


def test_dashboard_uploads_route_and_reminder_banner_setting(tmp_path: Path) -> None:
    async def _run() -> None:
        uploads_dir = tmp_path / "uploads"
        validate_and_save_upload(
            PNG_BYTES,
            "banner.png",
            "image/png",
            42,
            "reminder_banner",
            uploads_dir=uploads_dir,
            public_base_url="https://bot.joeysamf.dev",
        )
        # Write a decoy file outside the guild folder to test traversal rejection
        secret_file = tmp_path / "secret.png"
        secret_file.write_bytes(PNG_BYTES)

        bot = ErlcBot(config_path=tmp_path / "guilds.json", enable_dashboard=False)
        bot.config_store.set(
            42,
            GuildConfig(
                allowed_role_ids=[10],
                server_key="srv-key",
                authorization="auth-key",
            ),
        )
        owner = _make_member(9000, "Owner", manage_guild=True)
        guild42 = SimpleNamespace(
            id=42,
            name="Pinal RP",
            text_channels=[],
            get_member=lambda uid: owner if uid == 9000 else None,
        )
        bot.get_guild = lambda gid: guild42 if gid == 42 else None  # type: ignore[method-assign]

        server_obj = TicketDashboardServer(
            bot,
            host="127.0.0.1",
            port=0,
            base_url="https://bot.joeysamf.dev",
            uploads_dir=uploads_dir,
        )
        async with TestClient(TestServer(server_obj.app)) as client:
            # 1. Valid upload served with proper Content-Type and Cache-Control
            ok = await client.get("/uploads/42/reminder_banner.png")
            assert ok.status == 200
            assert ok.headers["Content-Type"].startswith("image/png")
            assert "max-age=" in ok.headers.get("Cache-Control", "")
            assert await ok.read() == PNG_BYTES

            # 2. Missing file returns 404
            missing = await client.get("/uploads/42/status_banner.png")
            assert missing.status == 404

            # 3. Path traversal and invalid guild_id/extension rejected with 400 or 404
            for bad_url in (
                "/uploads/42/..%2F..%2Fsecret.png",
                "/uploads/..%2F/secret.png",
                "/uploads/notanumber/reminder_banner.png",
                "/uploads/42/shell.sh",
                "/uploads/42/..secret.png",
            ):
                bad = await client.get(bad_url)
                assert bad.status in (400, 404), f"Expected 400/404 for {bad_url}, got {bad.status}"

            # 4. Dashboard settings form accepts & saves reminder_banner_url
            sess = DashboardSession(
                session_id="admin-sid",
                user_id=9000,
                username="owner",
                global_name="Owner",
                avatar_url=None,
                guilds=[{"id": "42", "name": "Pinal RP", "owner": True, "permissions": "8"}],
                expires_at=time.time() + 3600,
            )
            await server_obj._save_session(sess)
            cookie = {SESSION_COOKIE_NAME: server_obj._sign_token("admin-sid")}

            page = await client.get("/dashboard/42", cookies=cookie)
            assert page.status == 200
            assert "reminder_banner_url" in await page.text()

            save = await client.post(
                "/dashboard/42/settings",
                cookies=cookie,
                data={
                    "csrf_token": sess.csrf_token,
                    "vote_threshold": "15",
                    "reminder_banner_url": "https://bot.joeysamf.dev/uploads/42/reminder_banner.png",
                },
                allow_redirects=False,
            )
            assert save.status == 302
            assert "saved=1" in save.headers["Location"]
            updated = bot.config_store.get(42)
            assert updated is not None
            assert (
                updated.reminder_banner_url
                == "https://bot.joeysamf.dev/uploads/42/reminder_banner.png"
            )

        await bot.close()

    asyncio.run(_run())


def test_licensing_v4_features_and_legacy_shifts_compatibility() -> None:
    assert "shifts" not in ALL_FEATURES
    assert "shifts" not in FEATURE_LABELS
    for expected in ("staff_management", "autoroles", "welcome", "stats_channels"):
        assert expected in ALL_FEATURES
        assert expected in FEATURE_LABELS

    assert feature_for_command("promote") == "staff_management"
    assert feature_for_command("demote") == "staff_management"
    assert feature_for_command("infraction") == "staff_management"
    assert feature_for_command("autorole") == "autoroles"
    assert feature_for_command("su") == "sessions"
    assert feature_for_command("upload") == "erlc"
    assert feature_for_command("shift") is None

    # Legacy DB rows with "shifts" map cleanly to "staff_management"
    legacy = normalize_features({"shifts": False, "erlc": True})
    assert legacy["staff_management"] is False
    assert "shifts" not in legacy

    # Explicit "staff_management" takes precedence over legacy "shifts"
    explicit = normalize_features({"shifts": False, "staff_management": True})
    assert explicit["staff_management"] is True

    overrides = normalize_feature_overrides({"shifts": False})
    assert overrides == {"staff_management": False}


def test_zero_shifts_module_imports_remain() -> None:
    repo_root = Path(__file__).resolve().parent.parent
    assert not (repo_root / "erlc_bot" / "shifts.py").exists()

    offenders: list[str] = []
    for folder in ("erlc_bot", "tests"):
        for py_file in (repo_root / folder).rglob("*.py"):
            if py_file.name == "test_v4_wiring.py":
                continue
            text = py_file.read_text(encoding="utf-8")
            if "erlc_bot.shifts" in text or "from .shifts" in text or "import shifts" in text:
                offenders.append(str(py_file.relative_to(repo_root)))
    assert offenders == [], f"Unexpected shifts imports found in: {offenders}"
