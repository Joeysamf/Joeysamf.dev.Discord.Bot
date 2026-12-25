"""End-to-end integration tests for Vector v5 feature expansion wiring."""

from __future__ import annotations

import asyncio
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
from aiohttp.test_utils import TestClient, TestServer
from discord import app_commands

from erlc_bot.config import GuildConfig
from erlc_bot.dashboard import (
    SESSION_COOKIE_NAME,
    DashboardSession,
    TicketDashboardServer,
)
from erlc_bot.database import BotDatabase
from erlc_bot.erlc_intel import get_erlc_intel_store
from erlc_bot.erlc_logs import poll_guild_erlc_logs
from erlc_bot.licensing import feature_for_command
from erlc_bot.main import ErlcBot
from erlc_bot.staff_apps import get_staff_ops_store
from erlc_bot.tickets import finalize_ticket_closure, format_ticket_topic
from erlc_bot.tickets_extras import TicketExtrasStore


def _make_member(
    user_id: int,
    name: str,
    *,
    role_ids: list[int] | None = None,
    manage_guild: bool = False,
    administrator: bool = False,
) -> MagicMock:
    member = MagicMock(spec=discord.Member)
    member.id = user_id
    member.name = name
    member.display_name = name
    member.mention = f"<@{user_id}>"
    member.bot = False
    member.display_avatar = SimpleNamespace(
        url=f"https://cdn.discordapp.com/avatars/{user_id}/a.png"
    )
    member.guild_permissions = SimpleNamespace(
        manage_guild=manage_guild,
        administrator=administrator,
    )
    member.roles = [SimpleNamespace(id=rid) for rid in (role_ids or [])]
    member.send = AsyncMock()
    member.__str__.return_value = name
    return member


def _make_interaction(
    guild: object,
    user: object,
    channel: object | None = None,
    *,
    client: object | None = None,
) -> MagicMock:
    ix = MagicMock(spec=discord.Interaction)
    ix.guild = guild
    ix.user = user
    ix.channel = channel
    ix.client = client
    ix.response = SimpleNamespace(
        send_message=AsyncMock(),
        defer=AsyncMock(),
        edit_message=AsyncMock(),
        is_done=MagicMock(return_value=False),
    )
    ix.edit_original_response = AsyncMock()
    ix.followup = SimpleNamespace(send=AsyncMock())
    return ix


def test_v5_guild_config_fields_round_trip() -> None:
    defaults = GuildConfig()
    assert defaults.auto_hint_enabled is False
    assert defaults.auto_hint_interval_minutes == 15
    assert defaults.auto_hint_messages == []
    assert defaults.auto_hint_mode == "hint"
    assert defaults.staff_ratio_alert_enabled is False
    assert defaults.staff_ratio_min_players == 10
    assert defaults.staff_ratio_min_staff == 2
    assert defaults.staff_ratio_alert_channel_id is None
    assert defaults.staff_ratio_alert_role_id is None
    assert defaults.staff_ratio_cooldown_minutes == 30
    assert defaults.quota_digest_enabled is False
    assert defaults.quota_digest_channel_id is None
    assert defaults.quota_digest_weekday == 6
    assert defaults.quota_digest_hour_utc == 18
    assert defaults.infraction_escalation_threshold == 0
    assert defaults.infraction_escalation_channel_id is None
    assert defaults.ticket_ratings_enabled is True
    assert defaults.suggestions_channel_id is None

    # Default payload omits default-valued v5 keys cleanly
    default_payload = defaults.to_dict()
    assert "ticket_ratings_enabled" not in default_payload
    assert "auto_hint_enabled" not in default_payload

    custom = GuildConfig(
        auto_hint_enabled=True,
        auto_hint_interval_minutes=20,
        auto_hint_messages=["Follow RP rules!", "Join our Discord!"],
        auto_hint_mode="message",
        staff_ratio_alert_enabled=True,
        staff_ratio_min_players=18,
        staff_ratio_min_staff=3,
        staff_ratio_alert_channel_id=11101,
        staff_ratio_alert_role_id=11102,
        staff_ratio_cooldown_minutes=45,
        quota_digest_enabled=True,
        quota_digest_channel_id=22201,
        quota_digest_weekday=0,
        quota_digest_hour_utc=14,
        infraction_escalation_threshold=3,
        infraction_escalation_channel_id=22202,
        ticket_ratings_enabled=False,
        suggestions_channel_id=33301,
    )
    serialized = custom.to_dict()
    reloaded = GuildConfig.from_dict(serialized)
    assert reloaded.auto_hint_enabled is True
    assert reloaded.auto_hint_interval_minutes == 20
    assert reloaded.auto_hint_messages == ["Follow RP rules!", "Join our Discord!"]
    assert reloaded.auto_hint_mode == "message"
    assert reloaded.staff_ratio_alert_enabled is True
    assert reloaded.staff_ratio_min_players == 18
    assert reloaded.staff_ratio_min_staff == 3
    assert reloaded.staff_ratio_alert_channel_id == 11101
    assert reloaded.staff_ratio_alert_role_id == 11102
    assert reloaded.staff_ratio_cooldown_minutes == 45
    assert reloaded.quota_digest_enabled is True
    assert reloaded.quota_digest_channel_id == 22201
    assert reloaded.quota_digest_weekday == 0
    assert reloaded.quota_digest_hour_utc == 14
    assert reloaded.infraction_escalation_threshold == 3
    assert reloaded.infraction_escalation_channel_id == 22202
    assert reloaded.ticket_ratings_enabled is False
    assert reloaded.suggestions_channel_id == 33301

    # Invalid/out-of-range inputs fall back safely
    clamped = GuildConfig.from_dict(
        {
            "auto_hint_mode": "invalid",
            "auto_hint_interval_minutes": 0,
            "quota_digest_weekday": 99,
            "quota_digest_hour_utc": -5,
            "infraction_escalation_threshold": -3,
        }
    )
    assert clamped.auto_hint_mode == "hint"
    assert clamped.auto_hint_interval_minutes == 1
    assert clamped.quota_digest_weekday == 6
    assert clamped.quota_digest_hour_utc == 18
    assert clamped.infraction_escalation_threshold == 0


def test_v5_database_schema_and_infraction_expiry(tmp_path: Path) -> None:
    db = BotDatabase(tmp_path / "bot.db")
    try:
        tables = {
            str(r["name"])
            for r in db._conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        expected_tables = {
            "erlc_log_history",
            "erlc_telemetry_snapshots",
            "scheduled_ssus",
            "app_forms",
            "app_submissions",
            "staff_feedback_records",
            "quota_digest_runs",
            "ticket_snippets",
            "ticket_ratings",
            "ticket_rating_prompts",
            "suggestions",
            "suggestion_votes",
            "embed_presets",
        }
        missing = expected_tables - tables
        assert not missing, f"Missing v5 SQLite tables: {missing}"

        inf_cols = {
            str(r["name"])
            for r in db._conn.execute("PRAGMA table_info(staff_infractions)").fetchall()
        }
        assert "expires_at" in inf_cols

        created = db.create_infraction(42, 1001, 2001, "Warning", "Test reason")
        assert "expires_at" in created
        assert created["expires_at"] is None
    finally:
        db.close()


def test_v5_command_tree_registration_and_licensing_map(tmp_path: Path) -> None:
    async def _run() -> None:
        bot = ErlcBot(config_path=tmp_path / "guilds.json", enable_dashboard=False)
        bot._register_app_commands()

        # ER:LC history & SSU schedule group
        erlc_group = bot.tree.get_command("erlc")
        assert isinstance(erlc_group, app_commands.Group)
        assert erlc_group.get_command("history") is not None

        ssu_group = bot.tree.get_command("ssu")
        assert isinstance(ssu_group, app_commands.Group)
        for sub in ("schedule", "schedules", "cancel", "automation"):
            assert ssu_group.get_command(sub) is not None

        # Staff apps, staff profile, shift digest, infraction expires_in_days
        assert bot.tree.get_command("apply") is not None
        apps_group = bot.tree.get_command("applications")
        assert isinstance(apps_group, app_commands.Group)
        assert apps_group.get_command("list") is not None

        staff_group = bot.tree.get_command("staff")
        assert isinstance(staff_group, app_commands.Group)
        assert staff_group.get_command("feedback") is not None
        assert staff_group.get_command("profile") is not None

        shift_group = bot.tree.get_command("shift")
        assert isinstance(shift_group, app_commands.Group)
        assert shift_group.get_command("digest") is not None

        inf_group = bot.tree.get_command("infraction")
        assert isinstance(inf_group, app_commands.Group)
        issue_cmd = inf_group.get_command("issue")
        assert issue_cmd is not None
        assert "expires_in_days" in issue_cmd._params

        # Ticket snippets & Community suggestions
        ticket_group = bot.tree.get_command("ticket")
        assert isinstance(ticket_group, app_commands.Group)
        snippet_sub = ticket_group.get_command("snippet")
        assert isinstance(snippet_sub, app_commands.Group)
        assert snippet_sub.get_command("add") is not None
        assert snippet_sub.get_command("send") is not None

        assert bot.tree.get_command("suggest") is not None
        suggestion_group = bot.tree.get_command("suggestion")
        assert isinstance(suggestion_group, app_commands.Group)
        for sub in ("status", "channel", "top"):
            assert suggestion_group.get_command(sub) is not None

        # Licensing feature map
        assert feature_for_command("ssu") == "sessions"
        assert feature_for_command("apply") == "staff_management"
        assert feature_for_command("applications") == "staff_management"
        assert feature_for_command("suggest") == "feedback"
        assert feature_for_command("suggestion") == "feedback"

        await bot.close()

    asyncio.run(_run())


def test_v5_runtime_hooks_logs_telemetry_feedback_infractions_and_ticket_rating(
    tmp_path: Path,
) -> None:
    async def _run() -> None:
        bot = ErlcBot(config_path=tmp_path / "guilds.json", enable_dashboard=False)
        bot._register_app_commands()

        log_ch = MagicMock(spec=discord.TextChannel)
        log_ch.id = 601
        log_ch.mention = "<#601>"
        log_ch.send = AsyncMock(
            return_value=SimpleNamespace(
                id=901, jump_url="https://discord.com/channels/42/601/901"
            )
        )
        status_ch = MagicMock(spec=discord.TextChannel)
        status_ch.id = 602
        status_ch.send = AsyncMock(return_value=SimpleNamespace(id=902))
        fb_ch = MagicMock(spec=discord.TextChannel)
        fb_ch.id = 603
        fb_ch.mention = "<#603>"
        fb_ch.send = AsyncMock(
            return_value=SimpleNamespace(
                id=903, jump_url="https://discord.com/channels/42/603/903"
            )
        )
        esc_ch = MagicMock(spec=discord.TextChannel)
        esc_ch.id = 604
        esc_ch.mention = "<#604>"
        esc_ch.send = AsyncMock(return_value=SimpleNamespace(id=904))

        channels = {601: log_ch, 602: status_ch, 603: fb_ch, 604: esc_ch}
        owner_member = _make_member(5001, "TicketOpener")
        staff_member = _make_member(5002, "StaffOne", role_ids=[10])
        mm_member = _make_member(5003, "ModManager", role_ids=[30])
        members = {5001: owner_member, 5002: staff_member, 5003: mm_member}

        guild = MagicMock(spec=discord.Guild)
        guild.id = 42
        guild.name = "Vector RP"
        guild.icon = None
        guild.get_channel.side_effect = lambda cid: channels.get(cid)
        guild.get_thread.side_effect = lambda cid: None
        guild.get_member.side_effect = lambda uid: members.get(uid)
        status_ch.guild = guild

        cfg = GuildConfig(
            mod_role_ids=[10],
            mod_manager_role_ids=[30],
            server_key="srv-key",
            authorization="auth-key",
            status_channel_id=602,
            log_channel_id=601,
            erlc_log_channel_id=601,
            erlc_log_feeds=["joinlogs"],
            feedback_channel_id=603,
            staff_infractions_channel_id=601,
            infraction_escalation_threshold=1,
            infraction_escalation_channel_id=604,
            ticket_ratings_enabled=True,
        )
        bot.config_store.set(42, cfg)
        bot.get_guild = lambda gid: guild if gid == 42 else None  # type: ignore[method-assign]
        bot.get_channel = lambda cid: channels.get(cid)  # type: ignore[method-assign]
        bot.erlc.get_owner_name = AsyncMock(return_value="OwnerName")  # type: ignore[method-assign]

        # 1. ER:LC log polling archives 30-day history
        await poll_guild_erlc_logs(
            bot,
            42,
            cfg,
            prefetched_feeds={
                "joinlogs": [
                    {"Player": "OfficerAlex:12345", "Join": True, "Timestamp": time.time()}
                ]
            },
        )
        intel = get_erlc_intel_store(bot)
        history_rows = intel.query_player_history(42, "OfficerAlex")
        assert len(history_rows) == 1

        # 2. Live status update records telemetry snapshot
        await bot.update_guild_status(
            "42",
            cfg,
            prefetched_data={
                "Name": "Vector RP",
                "CurrentPlayers": 14,
                "MaxPlayers": 60,
                "JoinKey": "VEC42",
                "OwnerId": 1,
                "Players": [{"Player": "StaffOne:11", "Permission": "Server Moderator"}],
            },
        )
        series = intel.get_telemetry_series(42, hours=24)
        assert len(series) == 1
        assert series[0]["player_count"] == 14

        # 3. /staff feedback persists into staff_feedback_records
        staff_group = bot.tree.get_command("staff")
        assert isinstance(staff_group, app_commands.Group)
        fb_cmd = staff_group.get_command("feedback")
        assert fb_cmd is not None
        ix_fb = _make_interaction(guild, owner_member, fb_ch, client=bot)
        await fb_cmd.callback(ix_fb, staff_member, 5, "Super helpful!")  # type: ignore[misc]
        fb_summary = get_staff_ops_store(bot.db).get_staff_feedback_summary(
            42, staff_member.id
        )
        assert fb_summary["count"] == 1
        assert fb_summary["avg_rating"] == 5.0

        # 4. /infraction issue with expires_in_days persists expiry & posts escalation alert
        inf_group = bot.tree.get_command("infraction")
        assert isinstance(inf_group, app_commands.Group)
        issue_cmd = inf_group.get_command("issue")
        assert issue_cmd is not None
        ix_inf = _make_interaction(guild, mm_member, log_ch, client=bot)
        await issue_cmd.callback(  # type: ignore[misc]
            ix_inf,
            member=staff_member,
            infraction_type="Strike",
            reason="Missed shift logs",
            notes="First strike",
            expires_in_days=30,
        )
        infs = bot.db.list_infractions(42, target_user_id=staff_member.id)
        assert len(infs) == 1
        assert infs[0]["expires_at"] is not None
        esc_ch.send.assert_awaited_once()

        # 5. Ticket closure sends rating DM prompt
        ticket_ch = MagicMock(spec=discord.TextChannel)
        ticket_ch.id = 777
        ticket_ch.name = "general-opener"
        ticket_ch.topic = format_ticket_topic(owner_member.id, "general")
        ticket_ch.delete = AsyncMock()
        ticket_ch.history = MagicMock(return_value=AsyncMock(__aiter__=lambda self: self, __anext__=AsyncMock(side_effect=StopAsyncIteration)))
        ix_close = _make_interaction(guild, mm_member, ticket_ch, client=bot)
        await finalize_ticket_closure(bot, ix_close, expected_guild_id=42, close_reason="Resolved")
        assert owner_member.send.await_count >= 1
        sent_embeds = [
            call.kwargs.get("embed")
            for call in owner_member.send.call_args_list
            if call.kwargs.get("embed") is not None
        ]
        assert any("Rate Your Support Experience" in (e.title or "") for e in sent_embeds)

        await bot.close()

    asyncio.run(_run())


def test_v5_dashboard_routes_and_nav_links_and_rating_summary(tmp_path: Path) -> None:
    async def _run() -> None:
        bot = ErlcBot(config_path=tmp_path / "guilds.json", enable_dashboard=False)
        cfg = GuildConfig(
            allowed_role_ids=[10],
            mod_manager_role_ids=[30],
            server_key="srv-key",
            authorization="auth-key",
        )
        bot.config_store.set(42, cfg)

        # Record a ticket rating and create an application form
        extras = TicketExtrasStore(bot.db)
        extras.record_rating(42, "tr-1", "general-user", 5001, 5, staff_id=9000)
        app_form = get_staff_ops_store(bot.db).create_form(
            42,
            "Moderator Application",
            ["Why do you want to join staff?"],
            description="Apply for server moderator",
        )
        form_id = int(app_form["id"])

        owner = _make_member(9000, "AdminOwner", role_ids=[30], manage_guild=True, administrator=True)
        guild42 = SimpleNamespace(
            id=42,
            name="Vector City RP",
            icon=None,
            member_count=250,
            text_channels=[],
            roles=[],
            get_member=lambda uid: owner if uid == 9000 else None,
            get_channel=lambda cid: None,
        )
        bot.get_guild = lambda gid: guild42 if gid == 42 else None  # type: ignore[method-assign]

        server = TicketDashboardServer(
            bot,
            host="127.0.0.1",
            port=0,
            base_url="https://vector.joeysamf.dev",
        )

        async with TestClient(TestServer(server.app)) as client:
            # Unauthenticated access redirects or returns 401/302 on gated routes
            for path in (
                "/dashboard/42/erlc",
                "/dashboard/42/applications",
                "/dashboard/42/builder",
                f"/apply/42/{form_id}",
            ):
                unauth = await client.get(path, allow_redirects=False)
                assert unauth.status in (302, 401), f"Expected auth gate on {path}, got {unauth.status}"

            # Public guild applications index renders cleanly
            pub_apply = await client.get("/apply/42")
            assert pub_apply.status == 200

            # Authenticated admin/staff session
            sess = DashboardSession(
                session_id="v5-admin-sid",
                user_id=9000,
                username="adminowner",
                global_name="AdminOwner",
                avatar_url=None,
                guilds=[{"id": "42", "name": "Vector City RP", "owner": True, "permissions": "8"}],
                expires_at=time.time() + 3600,
            )
            await server._save_session(sess)
            cookie = {SESSION_COOKIE_NAME: server._sign_token("v5-admin-sid")}

            # Guild dashboard renders v5 nav links & ticket satisfaction metric
            dash_resp = await client.get("/dashboard/42", cookies=cookie)
            assert dash_resp.status == 200
            dash_html = await dash_resp.text()
            assert "/dashboard/42/erlc" in dash_html
            assert "/dashboard/42/applications" in dash_html
            assert "/dashboard/42/builder" in dash_html
            assert "Ticket Satisfaction" in dash_html
            assert "5.00 ★ (1)" in dash_html

            # All new v5 routes serve 200 for authorized staff/member
            for path in (
                "/dashboard/42/erlc",
                "/dashboard/42/applications",
                "/dashboard/42/builder",
                "/apply/42",
                f"/apply/42/{form_id}",
            ):
                resp = await client.get(path, cookies=cookie)
                assert resp.status == 200, f"Expected 200 on {path}, got {resp.status}"

        await bot.close()

    asyncio.run(_run())


def test_v5_bot_setup_hook_and_close_lifecycle(tmp_path: Path) -> None:
    async def _run() -> None:
        bot = ErlcBot(
            config_path=tmp_path / "guilds.json",
            enable_dashboard=False,
            enable_lifecycle_webhooks=False,
        )
        bot.tree.sync = AsyncMock(return_value=[])  # type: ignore[method-assign]
        bot.wait_until_ready = AsyncMock()  # type: ignore[method-assign]
        bot.license.startup_validate = AsyncMock()  # type: ignore[method-assign]

        # Mock load_application_emojis via fetch_application_emojis returning []
        bot.fetch_application_emojis = AsyncMock(return_value=[])  # type: ignore[method-assign]

        await bot.setup_hook()
        assert bot.v5_scheduler_loop.is_running()
        assert bot.tree.get_command("ssu") is not None
        assert bot.tree.get_command("apply") is not None
        assert bot.tree.get_command("suggest") is not None

        await bot.close()
        # Allow cancelled tasks to finalize
        await asyncio.sleep(0)

    asyncio.run(_run())
