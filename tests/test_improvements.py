"""Comprehensive tests for all bot improvements, bug fixes, and Melonly-style /shift manage."""

from __future__ import annotations

import asyncio
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import discord
from aiohttp.test_utils import TestClient, TestServer

from erlc_bot.config import GuildConfig
from erlc_bot.dashboard import (
    SESSION_COOKIE_NAME,
    DashboardSession,
    TicketDashboardServer,
)
from erlc_bot.erlc_logs import poll_guild_erlc_logs
from erlc_bot.main import ErlcBot
from erlc_bot.music import MusicManager
from erlc_bot.music_sources import Track
from erlc_bot.staff_shifts import (
    OFFLINE_COLOUR,
    ONBREAK_COLOUR,
    ONDUTY_COLOUR,
    LoaReviewButton,
    ShiftActionButton,
    ShiftManageView,
    build_loa_group,
    build_shift_group,
    build_shift_manage_embed,
    format_duration_human,
)
from erlc_bot.tickets import (
    TICKET_CATEGORIES,
    TicketCategorySelect,
    TicketOpenModal,
    build_ticket_group,
    check_stale_tickets_for_guild,
    create_ticket_for_interaction,
)
from erlc_bot.transcripts import (
    TicketTranscript,
    _format_message_text,
    render_transcript_html,
)


def _make_member(
    user_id: int = 1001,
    name: str = "StaffUser",
    role_ids: list[int] | None = None,
    *,
    admin: bool = False,
    bot: bool = False,
) -> MagicMock:
    m = MagicMock(spec=discord.Member)
    m.id = user_id
    m.name = name
    m.display_name = name
    m.mention = f"<@{user_id}>"
    m.bot = bot
    m.roles = [SimpleNamespace(id=rid) for rid in (role_ids or [])]
    m.guild_permissions = SimpleNamespace(administrator=admin, manage_guild=admin)
    m.display_avatar = SimpleNamespace(url="https://cdn.discordapp.com/avatars/1/abc.png")
    m.edit = AsyncMock()
    m.send = AsyncMock()
    m.__str__ = lambda self: name  # type: ignore[method-assign]
    return m


def _make_interaction(
    *,
    bot: ErlcBot,
    guild: Any,
    user: Any,
    channel: Any = None,
) -> MagicMock:
    ix = MagicMock(spec=discord.Interaction)
    ix.client = bot
    ix.guild = guild
    ix.user = user
    ix.channel = channel or SimpleNamespace(id=500, send=AsyncMock())
    ix.response = SimpleNamespace(
        send_message=AsyncMock(),
        edit_message=AsyncMock(),
        defer=AsyncMock(),
        send_modal=AsyncMock(),
        is_done=MagicMock(return_value=False),
    )
    ix.followup = SimpleNamespace(send=AsyncMock())
    ix.edit_original_response = AsyncMock()
    return ix


# ---------------------------------------------------------------------------
# 1. Melonly-Style /shift manage + Shifts DB + LOA System
# ---------------------------------------------------------------------------


def test_shift_manage_melonly_card_and_full_lifecycle(tmp_path: Path) -> None:
    assert format_duration_human(0) == "0 seconds"
    assert format_duration_human(45) == "45 seconds"
    assert format_duration_human(7200) == "2 hours"
    assert format_duration_human(9 * 3600 + 6 * 60) == "9 hours 6 minutes"

    async def _run() -> None:
        bot = ErlcBot(config_path=tmp_path / "guilds.json", enable_dashboard=False)
        shift_log_ch = MagicMock(spec=discord.TextChannel)
        shift_log_ch.id = 910
        shift_log_ch.send = AsyncMock()

        bot.config_store.set(
            42,
            GuildConfig(
                mod_role_ids=[10],
                mod_manager_role_ids=[30],
                staff_shifts_channel_id=910,
                shift_quota_minutes=120,
            ),
        )
        staff = _make_member(2001, "OfficerAlex", role_ids=[10])
        guild = SimpleNamespace(
            id=42,
            name="Metro RP",
            icon=SimpleNamespace(url="https://cdn.discordapp.com/icons/42/a.png"),
            get_channel=lambda cid: shift_log_ch if cid == 910 else None,
            get_member=lambda uid: staff if uid == 2001 else None,
        )

        # Seed a completed historical shift so Recent Shifts & quota render cleanly
        t0 = time.time() - 10800
        bot.db.start_shift(42, 2001, "OfficerAlex", now=t0)
        bot.db.end_shift(42, 2001, now=t0 + 7200)

        # /shift manage opens offline Melonly-style card with Start Shift button
        group = build_shift_group(bot)
        manage_cmd = group.get_command("manage")
        assert manage_cmd is not None
        assert group.get_command("start") is None
        assert group.get_command("end") is None

        ix_open = _make_interaction(bot=bot, guild=guild, user=staff)
        await manage_cmd.callback(ix_open, None)  # type: ignore[union-attr]
        ix_open.response.send_message.assert_awaited_once()
        kwargs = ix_open.response.send_message.call_args.kwargs
        embed: discord.Embed = kwargs["embed"]
        view: ShiftManageView = kwargs["view"]

        assert embed.author.name == "You're Offline"
        assert embed.colour == OFFLINE_COLOUR
        assert "Your last shift ended <t:" in (embed.description or "")
        field_map = {f.name: f.value for f in embed.fields}
        assert field_map["Total Shift Time"] == "2 hours"
        assert field_map["Total Break Time"] == "0 seconds"
        assert "100%" in (field_map["Activity Quota"] or "")
        assert "Recent Shifts [1]" in field_map
        assert ">>> <t:" in (field_map["Recent Shifts [1]"] or "")
        assert len(view.children) == 1
        assert getattr(view.children[0], "action", None) == "start"

        # Click Start Shift -> transitions to On Duty (green) with Break / End / Refresh
        start_btn = ShiftActionButton("start", 42, 2001)
        ix_start = _make_interaction(bot=bot, guild=guild, user=staff)
        await start_btn.callback(ix_start)
        ix_start.response.edit_message.assert_awaited_once()
        edit_kw = ix_start.response.edit_message.call_args.kwargs
        assert edit_kw["embed"].author.name == "You're On Duty"
        assert edit_kw["embed"].colour == ONDUTY_COLOUR
        assert [getattr(c, "action", None) for c in edit_kw["view"].children] == [
            "break",
            "end",
            "refresh",
        ]

        # Click Take Break -> transitions to On Break (amber) with Resume / End / Refresh
        break_btn = ShiftActionButton("break", 42, 2001)
        ix_brk = _make_interaction(bot=bot, guild=guild, user=staff)
        await break_btn.callback(ix_brk)
        brk_kw = ix_brk.response.edit_message.call_args.kwargs
        assert brk_kw["embed"].author.name == "You're On Break"
        assert brk_kw["embed"].colour == ONBREAK_COLOUR
        assert [getattr(c, "action", None) for c in brk_kw["view"].children] == [
            "resume",
            "end",
            "refresh",
        ]

        # Click Resume Shift -> back to On Duty
        resume_btn = ShiftActionButton("resume", 42, 2001)
        ix_res = _make_interaction(bot=bot, guild=guild, user=staff)
        await resume_btn.callback(ix_res)
        res_kw = ix_res.response.edit_message.call_args.kwargs
        assert res_kw["embed"].author.name == "You're On Duty"

        # Click End Shift -> back to Offline and Recent Shifts count increments to [2]
        end_btn = ShiftActionButton("end", 42, 2001)
        ix_end = _make_interaction(bot=bot, guild=guild, user=staff)
        await end_btn.callback(ix_end)
        end_kw = ix_end.response.edit_message.call_args.kwargs
        assert end_kw["embed"].author.name == "You're Offline"
        assert any(f.name == "Recent Shifts [2]" for f in end_kw["embed"].fields)
        assert shift_log_ch.send.await_count == 4

        # Non-manager cannot click another user's shift button
        other = _make_member(2099, "OtherMod", role_ids=[10])
        ix_other = _make_interaction(bot=bot, guild=guild, user=other)
        await start_btn.callback(ix_other)
        ix_other.response.send_message.assert_awaited_once()
        assert "only control your own" in ix_other.response.send_message.call_args.args[0]

        # /shift quota updates quota_minutes
        manager = _make_member(2002, "ChiefMgr", role_ids=[30])
        quota_cmd = group.get_command("quota")
        assert quota_cmd is not None
        ix_quota = _make_interaction(bot=bot, guild=guild, user=manager)
        await quota_cmd.callback(ix_quota, 180)  # type: ignore[union-attr]
        assert bot.config_store.get(42).shift_quota_minutes == 180  # type: ignore[union-attr]

        # Check build_shift_manage_embed quota > 100% displays checkmark like reference (228% ✅)
        summary_high = {
            "active_shift": None,
            "total_shift_seconds": 9 * 3600 + 6 * 60,
            "total_break_seconds": 0.0,
            "period_shift_seconds": 9 * 3600 + 6 * 60,
            "last_ended_at": time.time() - 3600,
            "recent_shifts": [],
        }
        high_embed = build_shift_manage_embed(
            bot, guild, staff, summary_high, quota_minutes=240  # type: ignore[arg-type]
        )
        hf = {f.name: f.value for f in high_embed.fields}
        assert hf["Total Shift Time"] == "9 hours 6 minutes"
        assert "228%" in (hf["Activity Quota"] or "")

        await bot.close()

    asyncio.run(_run())


def test_loa_request_approve_and_nick_prefix(tmp_path: Path) -> None:
    async def _run() -> None:
        bot = ErlcBot(config_path=tmp_path / "guilds.json", enable_dashboard=False)
        log_ch = MagicMock(spec=discord.TextChannel)
        log_ch.id = 911
        log_ch.send = AsyncMock()
        bot.config_store.set(
            42,
            GuildConfig(
                mod_role_ids=[10],
                mod_manager_role_ids=[30],
                staff_shifts_channel_id=911,
            ),
        )
        staff = _make_member(3001, "DeputySam", role_ids=[10])
        manager = _make_member(3002, "ChiefMgr", role_ids=[30])
        guild = SimpleNamespace(
            id=42,
            name="Metro RP",
            get_channel=lambda cid: log_ch if cid == 911 else None,
            get_member=lambda uid: staff if uid == 3001 else manager,
        )

        loa_group = build_loa_group(bot)
        req_cmd = loa_group.get_command("request")
        assert req_cmd is not None

        ix_req = _make_interaction(bot=bot, guild=guild, user=staff)
        await req_cmd.callback(ix_req, "5 days", "Family vacation")  # type: ignore[union-attr]
        ix_req.response.send_message.assert_awaited_once()
        log_ch.send.assert_awaited_once()

        loas = bot.db.list_loas(42, status="pending")
        assert len(loas) == 1
        loa_id = int(loas[0]["id"])

        # Manager approves LOA -> updates status, prefixes [LOA] nickname, DMs staff
        approve_btn = LoaReviewButton("approve", 42, loa_id)
        ix_app = _make_interaction(bot=bot, guild=guild, user=manager)
        await approve_btn.callback(ix_app)
        ix_app.response.edit_message.assert_awaited_once()

        updated = bot.db.get_loa(loa_id)
        assert updated is not None
        assert updated["status"] == "approved"
        assert updated["reviewer_id"] == 3002
        staff.edit.assert_awaited_once()
        assert staff.edit.call_args.kwargs["nick"] == "[LOA] DeputySam"
        staff.send.assert_awaited_once()

        await bot.close()

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 2. ER:LC Batched Polling, BOLO Alerts, High-Risk Command Alerts, /roblox, /bolo
# ---------------------------------------------------------------------------


def test_erlc_bolo_and_high_risk_command_alerts(tmp_path: Path) -> None:
    async def _run() -> None:
        bot = ErlcBot(config_path=tmp_path / "guilds.json", enable_dashboard=False)
        log_ch = MagicMock(spec=discord.TextChannel)
        log_ch.id = 800
        log_ch.send = AsyncMock()
        bolo_ch = MagicMock(spec=discord.TextChannel)
        bolo_ch.id = 801
        bolo_ch.send = AsyncMock()

        cfg = GuildConfig(
            server_key="srv",
            authorization="auth",
            erlc_log_channel_id=800,
            bolo_channel_id=801,
            erlc_log_feeds=["joinlogs", "commandlogs"],
        )
        bot.config_store.set(42, cfg)
        bot.db.add_bolo(42, "BadActor99", "Repeated RDM", added_by=100)

        guild = SimpleNamespace(
            id=42,
            name="Metro RP",
            get_channel=lambda cid: {800: log_ch, 801: bolo_ch}.get(cid),
        )
        bot.get_guild = MagicMock(return_value=guild)  # type: ignore[method-assign]

        # First poll establishes cursor baseline
        await poll_guild_erlc_logs(
            bot,
            42,
            cfg,
            prefetched_feeds={
                "joinlogs": [{"Player": "InitUser:1", "Join": True, "Timestamp": 1000}],
                "commandlogs": [{"Player": "Mod:2", "Command": ":h welcome", "Timestamp": 1000}],
            },
        )
        bolo_ch.send.assert_not_awaited()

        # Second poll sees BOLO player join AND high-risk :shutdown command
        await poll_guild_erlc_logs(
            bot,
            42,
            cfg,
            prefetched_feeds={
                "joinlogs": [
                    {"Player": "InitUser:1", "Join": True, "Timestamp": 1000},
                    {"Player": "BadActor99:999", "Join": True, "Timestamp": 1010},
                ],
                "commandlogs": [
                    {"Player": "Mod:2", "Command": ":h welcome", "Timestamp": 1000},
                    {"Player": "RogueMod:77", "Command": ":shutdown", "Timestamp": 1015},
                ],
            },
        )

        # Both BOLO join alert and High-Risk command alert went to bolo_ch (or log_ch)
        all_alert_embeds = [
            call.kwargs["embed"]
            for call in (*bolo_ch.send.call_args_list, *log_ch.send.call_args_list)
            if "embed" in call.kwargs
        ]
        all_titles = [(e.title or "") for e in all_alert_embeds]
        assert any("BOLO" in t for t in all_titles)
        assert any("BadActor99" in (e.description or "") for e in all_alert_embeds)
        assert any("High-Risk" in t for t in all_titles)

        await bot.close()

    asyncio.run(_run())


def test_erlc_commands_roblox_bolo_and_session_stats_registered(tmp_path: Path) -> None:
    async def _run() -> None:
        bot = ErlcBot(config_path=tmp_path / "guilds.json", enable_dashboard=False)
        bot._register_app_commands()

        erlc_group = bot.tree.get_command("erlc")
        assert isinstance(erlc_group, discord.app_commands.Group)
        for sub in ("kick", "ban", "unban", "pm", "hint", "announce", "vehicles", "bans", "modcalls"):
            assert erlc_group.get_command(sub) is not None, f"Missing /erlc {sub}"

        roblox_group = bot.tree.get_command("roblox")
        assert isinstance(roblox_group, discord.app_commands.Group)
        for sub in ("link", "unlink", "whois"):
            assert roblox_group.get_command(sub) is not None, f"Missing /roblox {sub}"

        bolo_group = bot.tree.get_command("bolo")
        assert isinstance(bolo_group, discord.app_commands.Group)
        for sub in ("add", "remove", "list"):
            assert bolo_group.get_command(sub) is not None, f"Missing /bolo {sub}"

        su_group = bot.tree.get_command("su")
        assert isinstance(su_group, discord.app_commands.Group)
        assert su_group.get_command("stats") is not None

        assert bot.tree.get_command("replay") is not None
        assert bot.tree.get_command("247") is not None
        sp_group = bot.tree.get_command("savedplaylist")
        assert isinstance(sp_group, discord.app_commands.Group)
        for sub in ("save", "load", "list", "delete"):
            assert sp_group.get_command(sub) is not None, f"Missing /savedplaylist {sub}"

        await bot.close()

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 3. Tickets: Blacklist, Roblox Auto-Fill, Stale Auto-Close, SLA & FTS5 Transcripts
# ---------------------------------------------------------------------------


def test_ticket_blacklist_roblox_prefill_and_stale_autoclose(tmp_path: Path) -> None:
    async def _run() -> None:
        bot = ErlcBot(config_path=tmp_path / "guilds.json", enable_dashboard=False)
        cfg = GuildConfig(
            mod_role_ids=[10],
            admin_role_ids=[20],
            ticket_require_modal=False,
            ticket_auto_close_hours=24,
        )
        bot.config_store.set(42, cfg)

        # Link Roblox account and verify TicketOpenModal prefills it
        bot.db.set_roblox_link(5001, 77777, "LinkedOfficer")
        modal = TicketOpenModal(
            bot,
            42,
            TICKET_CATEGORIES["general"],
            default_roblox_username="LinkedOfficer",
        )
        assert modal.roblox_username.default == "LinkedOfficer"

        # Blacklist user 5001 -> blocked from creating ticket via select OR direct helper
        bot.db.add_ticket_blacklist(42, 5001, 999, reason="Spamming tickets")
        user = _make_member(5001, "Spammer")
        guild = SimpleNamespace(
            id=42,
            name="Metro RP",
            text_channels=[],
            create_text_channel=AsyncMock(),
        )
        ix = _make_interaction(bot=bot, guild=guild, user=user)
        await create_ticket_for_interaction(bot, ix, 42, "general")
        guild.create_text_channel.assert_not_awaited()
        ix.response.send_message.assert_awaited_once()
        assert "blacklisted" in ix.response.send_message.call_args.args[0].lower()

        # TicketCategorySelect also blocks blacklisted user
        sel = TicketCategorySelect(guild_id=42)
        ix_sel = _make_interaction(bot=bot, guild=guild, user=user)
        ix_sel.data = {"values": ["general"]}
        await sel.callback(ix_sel)
        ix_sel.response.send_message.assert_awaited_once()
        assert "blacklisted" in ix_sel.response.send_message.call_args.args[0].lower()

        # Stale ticket auto-close warns or closes old idle ticket channel
        old_msg = SimpleNamespace(
            created_at=datetime.now(timezone.utc) - timedelta(hours=30),
            author=user,
        )

        async def _stale_history(*args: object, **kwargs: object):
            yield old_msg

        stale_ch = MagicMock(spec=discord.TextChannel)
        stale_ch.id = 8888
        stale_ch.name = "ticket-gen-old"
        stale_ch.topic = "ticket_owner:5002 | category:general"
        stale_ch.created_at = datetime.now(timezone.utc) - timedelta(hours=40)
        stale_ch.history = _stale_history
        stale_ch.send = AsyncMock()
        stale_ch.delete = AsyncMock()

        guild_stale = SimpleNamespace(
            id=42,
            name="Metro RP",
            text_channels=[stale_ch],
            get_channel=lambda cid: None,
            get_member=lambda uid: None,
        )
        # First pass sends inactivity notice (or archives & deletes depending on implementation)
        closed = await check_stale_tickets_for_guild(bot, guild_stale, cfg)  # type: ignore[arg-type]
        assert closed >= 1 or stale_ch.send.await_count >= 1

        # Verify /ticket blacklist and /ticket unblacklist commands exist
        tg = build_ticket_group(bot)
        assert tg.get_command("blacklist") is not None
        assert tg.get_command("unblacklist") is not None

        await bot.close()

    asyncio.run(_run())


def test_transcript_sla_fts5_and_rich_markdown_rendering(tmp_path: Path) -> None:
    async def _run() -> None:
        bot = ErlcBot(config_path=tmp_path / "guilds.json", enable_dashboard=False)
        t_start = datetime(2026, 6, 1, 12, 0, 0, tzinfo=timezone.utc)
        t_staff = datetime(2026, 6, 1, 12, 5, 0, tzinfo=timezone.utc)
        t_end = datetime(2026, 6, 1, 12, 30, 0, tzinfo=timezone.utc)

        transcript = TicketTranscript(
            transcript_id="t-fts-1",
            guild_id=42,
            guild_name="Metro RP",
            channel_id=700,
            channel_name="ticket-gen-citizen",
            category_key="general",
            category_label="General Support",
            category_emoji="🎫",
            owner_id=1001,
            owner_name="Citizen",
            closed_by_id=2001,
            closed_by_name="Officer",
            created_at=t_start.isoformat(),
            closed_at=t_end.isoformat(),
            close_reason="Resolved",
            messages=[
                {
                    "id": 1,
                    "author_id": 1001,
                    "author_name": "Citizen",
                    "author_avatar_url": None,
                    "author_bot": False,
                    "created_at": t_start.isoformat(),
                    "content": "Need help with **billing** and `code_snippet`",
                },
                {
                    "id": 2,
                    "author_id": 2001,
                    "author_name": "Officer",
                    "author_avatar_url": None,
                    "author_bot": False,
                    "created_at": t_staff.isoformat(),
                    "content": "```python\nprint('ok')\n```\n> Quoted note <@1001>",
                    "reply_to": {
                        "author_name": "Citizen",
                        "content_preview": "Need help with billing",
                    },
                },
            ],
        )

        first_resp, duration = transcript.compute_sla_metrics()
        assert first_resp == 300.0
        assert duration == 1800.0

        await bot.transcript_store.save_async(transcript)
        sla = bot.db.get_ticket_sla_stats(42)
        assert sla["total"] == 1
        assert sla["avg_first_response"] == 300.0
        assert sla["avg_duration"] == 1800.0

        # FTS5 search matches message body words
        rows, total = bot.db.query_transcript_index(guild_id=42, search_query="billing")
        assert total == 1
        assert rows[0].transcript_id == "t-fts-1"

        # Rich markdown + reply bar render in HTML
        formatted = _format_message_text("Hello **bold** `code` <@1001> https://example.com")
        assert "<strong>bold</strong>" in formatted
        assert "<code>code</code>" in formatted
        assert 'class="mention"' in formatted
        assert 'href="https://example.com"' in formatted

        html_doc = render_transcript_html(transcript)
        assert "reply-bar" in html_doc
        assert "<pre><code>" in html_doc
        assert 'class="quote"' in html_doc

        await bot.close()

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 4. Dashboard: Custom Categories, Bot Owner Transcript Access, /health/details, Staff Ops
# ---------------------------------------------------------------------------


def test_dashboard_custom_categories_owner_access_and_health_details(tmp_path: Path) -> None:
    async def _run() -> None:
        bot = ErlcBot(
            config_path=tmp_path / "guilds.json",
            enable_dashboard=False,
            license_mode="disabled",
            license_owner_ids={9999},
        )
        cfg = GuildConfig(
            server_name="Custom City RP",
            ticket_categories=[
                {
                    "key": "appeals",
                    "short_slug": "appeal",
                    "label": "Ban Appeals",
                    "emoji": "⚖️",
                    "role_ids": [401],
                },
            ],
        )
        bot.config_store.set(42, cfg)

        # Save a transcript for guild 42
        tr = TicketTranscript(
            transcript_id="tr-owner-1",
            guild_id=42,
            guild_name="Custom City RP",
            channel_id=701,
            channel_name="ticket-appeal-user",
            category_key="appeals",
            category_label="Ban Appeals",
            category_emoji="⚖️",
            owner_id=1001,
            owner_name="User1",
            closed_by_id=2001,
            closed_by_name="Staff1",
            created_at=datetime.now(timezone.utc).isoformat(),
            closed_at=datetime.now(timezone.utc).isoformat(),
            close_reason="Done",
            messages=[],
        )
        await bot.transcript_store.save_async(tr)

        # Add an active shift and infraction so Staff Ops card renders
        bot.db.start_shift(42, 2001, "Staff1")
        bot.db.create_infraction(42, 2002, 9999, "Warn", "Late")

        fake_guild = SimpleNamespace(
            id=42,
            name="Custom City RP",
            icon=None,
            text_channels=[],
            channels=[],
            roles=[],
            member_count=50,
            get_member=lambda uid: None,
        )
        bot.get_guild = MagicMock(return_value=fake_guild)  # type: ignore[method-assign]

        server = TicketDashboardServer(bot)
        app = server._build_app()

        # Create a session for bot owner who is NOT in guild 42's OAuth guilds list
        sid = "owner-test-session"
        await server._save_session(
            DashboardSession(
                session_id=sid,
                user_id=9999,
                username="BotOwner",
                global_name="BotOwner",
                avatar_url=None,
                guilds=[],
                expires_at=time.time() + 3600,
            )
        )
        owner_cookies = {SESSION_COOKIE_NAME: server._sign_token(sid)}

        async with TestClient(TestServer(app)) as client:
            # 1. /health/details succeeds for bot owner
            resp_hd = await client.get("/health/details", cookies=owner_cookies)
            assert resp_hd.status == 200
            hd_json = await resp_hd.json()
            assert hd_json["ok"] is True
            assert hd_json["db_latency_ms"] is not None

            # 2. Bot owner can view transcript even when not in OAuth guilds list
            resp_tr = await client.get("/transcript/tr-owner-1", cookies=owner_cookies)
            assert resp_tr.status == 200
            tr_html = await resp_tr.text()
            assert "Ban Appeals" in tr_html

            # 3. Guild dashboard renders custom category filter + Staff Ops summary
            resp_dash = await client.get("/dashboard/42", cookies=owner_cookies)
            assert resp_dash.status == 200
            dash_html = await resp_dash.text()
            assert "Ban Appeals" in dash_html
            assert "Staff Operations" in dash_html or "Active Shifts" in dash_html

            # 4. Non-owner gets 403 on /health/details
            sid_user = "regular-test-session"
            await server._save_session(
                DashboardSession(
                    session_id=sid_user,
                    user_id=1234,
                    username="Regular",
                    global_name="Regular",
                    avatar_url=None,
                    guilds=[],
                    expires_at=time.time() + 3600,
                )
            )
            user_cookies = {SESSION_COOKIE_NAME: server._sign_token(sid_user)}
            resp_forbidden = await client.get("/health/details", cookies=user_cookies)
            assert resp_forbidden.status == 403

        await bot.close()

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 5. Performance: Sticky Feedback Debounce, Hot sync_json=False, Panel Fingerprints
# ---------------------------------------------------------------------------


def test_sticky_feedback_debounce_and_panel_fingerprint_skip(tmp_path: Path) -> None:
    async def _run() -> None:
        bot = ErlcBot(config_path=tmp_path / "guilds.json", enable_dashboard=False)
        bot.feedback_sticky_debounce_seconds = 0.25
        cfg = GuildConfig(
            feedback_panel_channel_id=600,
            feedback_panel_message_id=1000,
            ticket_panel_channel_id=601,
            ticket_panel_message_id=2000,
        )
        bot.config_store.set(42, cfg)

        fb_ch = MagicMock(spec=discord.TextChannel)
        fb_ch.id = 600
        fb_ch.send = AsyncMock(return_value=SimpleNamespace(id=1001))
        fb_ch.get_partial_message = MagicMock(
            return_value=SimpleNamespace(delete=AsyncMock(), edit=AsyncMock())
        )
        guild = SimpleNamespace(
            id=42,
            name="Metro RP",
            icon=None,
            get_channel=lambda cid: fb_ch if cid == 600 else None,
        )
        bot.get_guild = MagicMock(return_value=guild)  # type: ignore[method-assign]

        # 1. Burst of 4 messages in feedback channel -> 1 immediate + 1 coalesced delayed = 2 reposts (not 4)
        user = _make_member(555, "Chatter")
        for idx in range(4):
            msg = MagicMock(spec=discord.Message)
            msg.id = 5000 + idx
            msg.guild = guild
            msg.channel = fb_ch
            msg.author = user
            msg.content = f"msg {idx}"
            msg.embeds = []
            await bot.on_message(msg)

        assert fb_ch.send.await_count == 1
        await asyncio.sleep(0.35)
        assert fb_ch.send.await_count == 2

        # 2. ConfigStore save_async(sync_json=False) skips JSON rewrite until flush_json_snapshot
        json_path = tmp_path / "guilds.json"
        cfg.session_join_key = "HOTKEY"
        await bot.config_store.save_async(42, sync_json=False)
        assert "HOTKEY" not in json_path.read_text(encoding="utf-8")
        bot.config_store.flush_json_snapshot()
        assert "HOTKEY" in json_path.read_text(encoding="utf-8")

        # 3. Panel refresh with force=False skips unchanged panel edit
        fp = bot._compute_panel_fingerprint(guild, cfg, "ticket")  # type: ignore[arg-type]
        bot._panel_fingerprints[(42, "ticket")] = fp
        skipped = await bot.refresh_ticket_panel(42, cfg, force=False)
        assert skipped is False

        await bot.close()

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 6. Music: 24/7 Mode, Replay, Saved Playlists, yt-dlp Cookies Env
# ---------------------------------------------------------------------------


def test_music_247_replay_saved_playlists_and_cookies(
    tmp_path: Path, monkeypatch: object
) -> None:
    cookies_file = tmp_path / "yt_cookies.txt"
    cookies_file.write_text("# Netscape HTTP Cookie File\n", encoding="utf-8")
    monkeypatch.setenv("YTDLP_COOKIES_FILE", str(cookies_file))  # type: ignore[attr-defined]

    captured_opts: list[dict[str, Any]] = []

    class _FakeYDL:
        def __init__(self, opts: dict[str, Any]) -> None:
            captured_opts.append(dict(opts))
            self.params = dict(opts)

        def __enter__(self) -> _FakeYDL:
            return self

        def __exit__(self, *args: object) -> None:
            return None

        def extract_info(self, target: str, download: bool = True) -> dict[str, Any]:
            return {"url": "https://stream.example/audio.webm", "title": "Song One"}

        def prepare_filename(self, info: dict[str, Any]) -> str:
            return str(tmp_path / "nonexistent.webm")

    import yt_dlp

    monkeypatch.setattr(yt_dlp, "YoutubeDL", _FakeYDL)  # type: ignore[attr-defined]

    async def _run() -> None:
        bot = ErlcBot(config_path=tmp_path / "guilds.json", enable_dashboard=False)
        mgr = MusicManager(bot)

        # Verify YTDLP_COOKIES_FILE is passed to yt-dlp options
        t_probe = Track(
            title="Song One",
            artist="Artist A",
            source="YouTube",
            webpage_url="https://youtu.be/abc",
            search_query="Song One Artist A",
            duration=180,
            requester_id=1001,
            requester_name="DJ",
        )
        await mgr.resolver.prepare_audio(t_probe)
        assert captured_opts
        assert captured_opts[0].get("cookiefile") == str(cookies_file)

        # 24/7 mode toggle
        player = mgr.get_player(42)
        assert player.stay_247 is False
        player.stay_247 = True
        assert player.stay_247 is True

        # Replay current track re-inserts at front of queue
        t1 = t_probe
        player.current = t1
        vc = MagicMock(spec=discord.VoiceClient)
        vc.is_connected.return_value = True
        vc.is_playing.return_value = True
        vc.is_paused.return_value = False
        vc.stop = MagicMock()
        player.voice_client = vc

        replayed = await player.replay_current()
        assert replayed is t1
        assert player.queue[0] is t1
        vc.stop.assert_called_once()

        # Saved playlists CRUD in SQLite
        bot.db.save_playlist(
            42,
            "Patrol Mix",
            1001,
            [{"title": "Song One", "artist": "Artist A", "webpage_url": "https://youtu.be/abc"}],
        )
        pl = bot.db.get_playlist(42, "patrol mix")
        assert pl is not None
        assert len(pl["tracks"]) == 1
        assert len(bot.db.list_playlists(42)) == 1
        assert bot.db.delete_playlist(42, "Patrol Mix") is True
        assert bot.db.get_playlist(42, "Patrol Mix") is None

        await bot.close()

    asyncio.run(_run())
