from __future__ import annotations

import asyncio
import time
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest
from aiohttp.test_utils import TestClient, TestServer
from discord import app_commands

from erlc_bot.config import GuildConfig
from erlc_bot.dashboard import (
    SESSION_COOKIE_NAME,
    DashboardSession,
    TicketDashboardServer,
)
from erlc_bot.erlc_intel import (
    WEEKLY_SECONDS,
    ErlcIntelStore,
    attach_erlc_history_command,
    build_ssu_schedule_group,
    create_discord_scheduled_event_best_effort,
    delete_discord_scheduled_event_best_effort,
    parse_ssu_schedule_time,
    register_erlc_intel_routes,
    run_erlc_automation_tick,
    run_scheduled_ssu_tick,
    safe_json,
    sanitize_console_action,
    summarize_telemetry_series,
)
from erlc_bot.main import ErlcBot


def _make_member(
    user_id: int,
    name: str,
    *,
    role_ids: list[int] | None = None,
    manage_guild: bool = False,
    administrator: bool = False,
) -> discord.Member:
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
    member.__str__ = MagicMock(return_value=name)
    return member


def _make_interaction(
    guild: object, user: object, channel: object | None = None
) -> discord.Interaction:
    ix = MagicMock(spec=discord.Interaction)
    ix.guild = guild
    ix.user = user
    ix.channel = channel
    ix.response = SimpleNamespace(
        send_message=AsyncMock(),
        defer=AsyncMock(),
        edit_message=AsyncMock(),
        is_done=lambda: False,
    )
    ix.edit_original_response = AsyncMock()
    ix.followup = SimpleNamespace(send=AsyncMock())
    return ix


# ---------------------------------------------------------------------------
# 1. SQLite Store: Log history, telemetry, and scheduled SSUs
# ---------------------------------------------------------------------------


def test_log_history_record_dedupe_query_and_prune(tmp_path: Path) -> None:
    bot = ErlcBot(config_path=tmp_path / "guilds.json", enable_dashboard=False)
    try:
        store = ErlcIntelStore(bot.db)
        base_now = 1_760_000_000.0

        entries_join = [
            {"Player": "OfficerAlice:101", "Join": True, "Timestamp": base_now - 3600},
            {"Player": "CivBob:202", "Join": False, "Timestamp": base_now - 1800},
        ]
        entries_kill = [
            {
                "Killer": "OfficerAlice:101",
                "Killed": "CivBob:202",
                "Timestamp": base_now - 1200,
            }
        ]
        entries_cmd = [
            {
                "Player": "OfficerAlice:101",
                "Command": ":kick CivBob RDM",
                "Timestamp": base_now - 600,
            }
        ]
        entries_mod = [
            {
                "Caller": "CivBob:202",
                "Moderator": "OfficerAlice:101",
                "Timestamp": base_now - 300,
            }
        ]
        old_entry = [
            {
                "Player": "OfficerAlice:101",
                "Join": True,
                "Timestamp": base_now - 40 * 86400,
            }
        ]

        assert store.record_log_entries(42, "joinlogs", entries_join, now=base_now) == 2
        # Duplicate insertion is ignored cleanly
        assert store.record_log_entries(42, "joinlogs", entries_join, now=base_now) == 0
        assert store.record_log_entries(42, "killlogs", entries_kill, now=base_now) == 1
        assert store.record_log_entries(42, "commandlogs", entries_cmd, now=base_now) == 1
        assert store.record_log_entries(42, "modcalls", entries_mod, now=base_now) == 1
        assert store.record_log_entries(42, "joinlogs", old_entry, now=base_now) == 1

        # Case-insensitive substring query within 30 days excludes the 40-day-old entry
        alice_results = store.query_player_history(
            42, "alice", days=30, limit=50, now=base_now
        )
        assert len(alice_results) == 4
        assert {e.feed for e in alice_results} == {
            "joinlogs",
            "killlogs",
            "commandlogs",
            "modcalls",
        }
        # Newest first
        assert alice_results[0].occurred_at >= alice_results[-1].occurred_at

        # Exact Roblox ID match also works
        bob_results = store.query_player_history(
            42, "202", days=30, limit=50, now=base_now
        )
        assert len(bob_results) == 3

        # Guild isolation
        assert store.query_player_history(99, "alice", days=30, now=base_now) == []

        # Pruning removes only records older than retention_days
        pruned = store.prune_old_history(retention_days=30, now=base_now)
        assert pruned == 1
        assert len(store.query_player_history(42, "alice", days=365, now=base_now)) == 4
    finally:
        bot.db.close()


def test_telemetry_snapshots_downsampling_and_pruning(tmp_path: Path) -> None:
    bot = ErlcBot(config_path=tmp_path / "guilds.json", enable_dashboard=False)
    try:
        store = ErlcIntelStore(bot.db)
        base_now = 1_760_000_000.0

        # Insert 300 snapshots over the last 24 hours + 2 stale snapshots from 10 days ago
        for i in range(300):
            ts = base_now - (300 - i) * 240  # every 4 minutes (~20 hours)
            store.record_telemetry_snapshot(
                42,
                player_count=10 + (i % 30),
                max_players=60,
                queue_count=i % 5,
                staff_count=2 + (i % 3),
                recorded_at=ts,
            )
        store.record_telemetry_snapshot(42, 5, 60, 0, 1, recorded_at=base_now - 10 * 86400)
        store.record_telemetry_snapshot(42, 8, 60, 1, 1, recorded_at=base_now - 8 * 86400)

        series_24h = store.get_telemetry_series(42, hours=24, max_points=180, now=base_now)
        assert 1 < len(series_24h) <= 180
        # Monotonic timestamps
        timestamps = [p["recorded_at"] for p in series_24h]
        assert timestamps == sorted(timestamps)

        stats = summarize_telemetry_series(series_24h)
        assert stats["count"] == len(series_24h)
        assert stats["peak_players"] > 0
        assert stats["avg_players"] > 0

        # Convenience helper from ER:LC server payload
        row_id = store.record_telemetry_from_server_data(
            42,
            {
                "CurrentPlayers": 25,
                "MaxPlayers": 60,
                "Queue": [1, 2, 3],
                "Players": [
                    {"Player": "Mod1:1", "Permission": "Server Moderator"},
                    {"Player": "Civ1:2", "Permission": "Normal"},
                ],
            },
            recorded_at=base_now,
        )
        assert row_id > 0

        pruned = store.prune_old_telemetry(retention_days=7, now=base_now)
        assert pruned == 2
    finally:
        bot.db.close()


def test_scheduled_ssu_store_lifecycle_and_weekly_rollover(tmp_path: Path) -> None:
    bot = ErlcBot(config_path=tmp_path / "guilds.json", enable_dashboard=False)
    try:
        store = ErlcIntelStore(bot.db)
        base_now = 1_760_000_000.0

        one_time = store.create_scheduled_ssu(
            42,
            "Evening Patrol",
            1001,
            base_now + 3600,
            recurrence="none",
            channel_id=500,
            role_id=600,
            auto_ssv=True,
            now=base_now,
        )
        weekly = store.create_scheduled_ssu(
            42,
            "Friday SSU",
            1002,
            base_now + 7200,
            recurrence="weekly",
            channel_id=500,
            auto_ssv=False,
            now=base_now,
        )

        upcoming = store.list_upcoming_ssus(42)
        assert [s.id for s in upcoming] == [one_time.id, weekly.id]

        store.mark_ssu_reminder_sent(one_time.id, "30")
        loaded = store.get_scheduled_ssu(42, one_time.id)
        assert loaded is not None and loaded.reminder_30_sent and not loaded.reminder_5_sent

        store.mark_ssu_reminder_sent(one_time.id, "5")
        loaded = store.get_scheduled_ssu(42, one_time.id)
        assert loaded is not None and loaded.reminder_5_sent

        # One-time SSU becomes completed when triggered
        done_one = store.mark_ssu_triggered(one_time.id, now=base_now + 3605)
        assert done_one is not None
        assert done_one.status == "completed"
        assert done_one.triggered is True

        # Weekly SSU advances by +7 days and resets reminder/triggered flags
        store.mark_ssu_reminder_sent(weekly.id, "5")
        rolled = store.mark_ssu_triggered(weekly.id, now=base_now + 7205)
        assert rolled is not None
        assert rolled.status == "scheduled"
        assert rolled.scheduled_at == pytest.approx(base_now + 7200 + WEEKLY_SECONDS)
        assert rolled.reminder_30_sent is False
        assert rolled.reminder_5_sent is False
        assert rolled.triggered is False

        # Cancel weekly SSU
        cancelled = store.cancel_scheduled_ssu(42, weekly.id)
        assert cancelled is not None and cancelled.status == "cancelled"
        assert store.list_upcoming_ssus(42) == []
    finally:
        bot.db.close()


# ---------------------------------------------------------------------------
# 2. Automation Engine: Auto-Hints Rotation & Staff-Ratio Alert Cooldown
# ---------------------------------------------------------------------------


def test_automation_tick_hints_rotation_and_staff_ratio_cooldown(tmp_path: Path) -> None:
    async def _run() -> None:
        bot = ErlcBot(config_path=tmp_path / "guilds.json", enable_dashboard=False)
        bot.erlc.run_command = AsyncMock(return_value=(True, ""))  # type: ignore[method-assign]

        alert_channel = MagicMock(spec=discord.TextChannel)
        alert_channel.id = 888
        alert_channel.send = AsyncMock()

        guild = SimpleNamespace(
            id=42,
            name="Pinal County RP",
            get_channel=lambda cid: alert_channel if cid == 888 else None,
        )

        cfg = GuildConfig(
            server_key="srv-key",
            authorization="auth-key",
            server_name="Pinal County RP",
        )
        # Attach optional automation attributes dynamically (before config.py adds them)
        setattr(cfg, "auto_hint_enabled", True)
        setattr(cfg, "auto_hint_interval_minutes", 10)
        setattr(cfg, "auto_hint_messages", ["Follow all RP rules!", "Join our Discord!"])
        setattr(cfg, "auto_hint_mode", "hint")
        setattr(cfg, "staff_ratio_alert_enabled", True)
        setattr(cfg, "staff_ratio_min_players", 10)
        setattr(cfg, "staff_ratio_min_staff", 2)
        setattr(cfg, "staff_ratio_alert_channel_id", 888)
        setattr(cfg, "staff_ratio_alert_role_id", 999)
        setattr(cfg, "staff_ratio_cooldown_minutes", 30)

        t0 = 1_760_000_000.0

        # 1. Server inactive (0 players, no startup state) -> no hint, no ratio alert
        res0 = await run_erlc_automation_tick(
            bot, guild, cfg, {"CurrentPlayers": 0}, [], now=t0
        )
        assert res0["hint_sent"] is False
        assert res0["ratio_alert_sent"] is False
        bot.erlc.run_command.assert_not_awaited()
        alert_channel.send.assert_not_awaited()

        # 1b. last_session_state == "startup" counts as active even with 0 players
        setattr(cfg, "last_session_state", "startup")
        res0b = await run_erlc_automation_tick(
            bot, guild, cfg, {"CurrentPlayers": 0}, [], now=t0 + 1
        )
        assert res0b["ssu_active"] is True
        assert res0b["hint_sent"] is True
        assert res0b["hint_command"] == ":h Follow all RP rules!"
        # Reset engine for main sequence below
        setattr(cfg, "last_session_state", None)
        bot.erlc_automation_engine.reset_guild(42)  # type: ignore[attr-defined]
        bot.erlc.run_command.reset_mock()

        # 2. Active server with 12 players and only 1 staff -> sends hint #1 and ratio alert
        players_low_staff = [
            {"Player": "Mod1:1", "Permission": "Server Moderator"},
            *[
                {"Player": f"Civ{i}:{100 + i}", "Permission": "Normal"}
                for i in range(11)
            ],
        ]
        res1 = await run_erlc_automation_tick(
            bot,
            guild,
            cfg,
            {"CurrentPlayers": 12, "JoinKey": "PCRP1"},
            players_low_staff,
            now=t0 + 60,
        )
        assert res1["hint_sent"] is True
        assert res1["hint_command"] == ":h Follow all RP rules!"
        assert res1["ratio_alert_sent"] is True
        assert bot.erlc.run_command.await_count == 1
        assert alert_channel.send.await_count == 1
        assert alert_channel.send.call_args.kwargs["content"] == "<@&999>"

        # 3. 5 minutes later -> hint interval (10m) & alert cooldown (30m) suppress both
        res2 = await run_erlc_automation_tick(
            bot,
            guild,
            cfg,
            {"CurrentPlayers": 12},
            players_low_staff,
            now=t0 + 360,
        )
        assert res2["hint_sent"] is False
        assert res2["ratio_alert_sent"] is False

        # 4. 11 minutes after first hint, switch mode to "message" -> rotates to hint #2 with :m
        setattr(cfg, "auto_hint_mode", "message")
        res3 = await run_erlc_automation_tick(
            bot,
            guild,
            cfg,
            {"CurrentPlayers": 12},
            players_low_staff,
            now=t0 + 60 + 660,
        )
        assert res3["hint_sent"] is True
        assert res3["hint_command"] == ":m Join our Discord!"
        assert res3["ratio_alert_sent"] is False  # still within 30m cooldown

        # 5. After 31 minutes cooldown, ratio alert fires again
        res4 = await run_erlc_automation_tick(
            bot,
            guild,
            cfg,
            {"CurrentPlayers": 14},
            players_low_staff,
            now=t0 + 60 + 31 * 60,
        )
        assert res4["ratio_alert_sent"] is True
        assert alert_channel.send.await_count == 2

        # 6. With healthy staff count (2 staff for 12 players), no ratio alert even after cooldown
        players_ok_staff = [
            {"Player": "Mod1:1", "Permission": "Server Moderator"},
            {"Player": "Admin1:2", "Permission": "Server Administrator"},
            *[
                {"Player": f"Civ{i}:{100 + i}", "Permission": "Normal"}
                for i in range(10)
            ],
        ]
        res5 = await run_erlc_automation_tick(
            bot,
            guild,
            cfg,
            {"CurrentPlayers": 12},
            players_ok_staff,
            now=t0 + 60 + 70 * 60,
        )
        assert res5["ratio_alert_sent"] is False

        await bot.close()

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 3. Scheduled SSU Tick: 30m/5m Reminders, Auto-SSV Hook & Weekly Rollover
# ---------------------------------------------------------------------------


def test_scheduled_ssu_tick_reminders_auto_ssv_and_weekly_recurrence(
    tmp_path: Path,
) -> None:
    async def _run() -> None:
        bot = ErlcBot(config_path=tmp_path / "guilds.json", enable_dashboard=False)
        store = ErlcIntelStore(bot.db)
        bot.erlc_intel_store = store  # type: ignore[attr-defined]

        session_ch = MagicMock(spec=discord.TextChannel)
        session_ch.id = 700
        session_ch.send = AsyncMock()

        guild = SimpleNamespace(
            id=42,
            name="Pinal County RP",
            me=SimpleNamespace(guild_permissions=SimpleNamespace(manage_events=True)),
            get_channel=lambda cid: session_ch if cid == 700 else None,
            create_scheduled_event=AsyncMock(return_value=SimpleNamespace(id=55501)),
        )
        bot.get_guild = lambda gid: guild if gid == 42 else None  # type: ignore[method-assign]
        bot.config_store.set(42, GuildConfig(session_channel_id=700, ping_role_ids=[333]))

        start_ts = 1_760_010_000.0
        ssu = store.create_scheduled_ssu(
            42,
            "Weekly Friday SSU",
            1001,
            start_ts,
            recurrence="weekly",
            channel_id=None,  # falls back to cfg.session_channel_id
            auto_ssv=True,
            now=start_ts - 7200,
        )

        # T-45m: too early for reminders
        s0 = await run_scheduled_ssu_tick(bot, now=start_ts - 45 * 60)
        assert s0 == {"reminders_30": 0, "reminders_5": 0, "triggered": 0, "rolled_weekly": 0}
        session_ch.send.assert_not_awaited()

        # T-25m: sends 30-min reminder once
        s1 = await run_scheduled_ssu_tick(bot, now=start_ts - 25 * 60)
        assert s1["reminders_30"] == 1
        assert session_ch.send.await_count == 1
        assert "30 Minutes" in session_ch.send.call_args.kwargs["embed"].title

        # T-20m: does not re-send 30-min reminder
        s2 = await run_scheduled_ssu_tick(bot, now=start_ts - 20 * 60)
        assert s2["reminders_30"] == 0
        assert session_ch.send.await_count == 1

        # T-4m: sends 5-min reminder once
        s3 = await run_scheduled_ssu_tick(bot, now=start_ts - 4 * 60)
        assert s3["reminders_5"] == 1
        assert session_ch.send.await_count == 2
        assert "5 Minutes" in session_ch.send.call_args.kwargs["embed"].title

        # T+0s: triggers pluggable auto_ssv hook & rolls weekly schedule forward +7d
        hook = AsyncMock()
        s4 = await run_scheduled_ssu_tick(bot, now=start_ts + 5, auto_ssv_hook=hook)
        assert s4["triggered"] == 1
        assert s4["rolled_weekly"] == 1
        hook.assert_awaited_once()
        guild.create_scheduled_event.assert_awaited_once()

        refreshed = store.get_scheduled_ssu(42, ssu.id)
        assert refreshed is not None
        assert refreshed.status == "scheduled"
        assert refreshed.scheduled_at == pytest.approx(start_ts + WEEKLY_SECONDS)
        assert refreshed.reminder_30_sent is False
        assert refreshed.reminder_5_sent is False
        assert refreshed.discord_event_id == "55501"

        # Also verify default auto_ssv announcement (without custom hook) & one-time completion
        one_time = store.create_scheduled_ssu(
            42,
            "Pop-up SSU",
            1002,
            start_ts + 100,
            recurrence="none",
            channel_id=None,
            auto_ssv=True,
            now=start_ts,
        )
        session_ch.send.reset_mock()
        s5 = await run_scheduled_ssu_tick(bot, now=start_ts + 105)
        assert s5["triggered"] == 1
        assert s5["rolled_weekly"] == 0
        session_ch.send.assert_awaited_once()
        assert "Scheduled SSU Vote" in session_ch.send.call_args.kwargs["embed"].title
        done_ot = store.get_scheduled_ssu(42, one_time.id)
        assert done_ot is not None and done_ot.status == "completed" and done_ot.triggered is True

        await bot.close()

    asyncio.run(_run())


def test_discord_scheduled_event_helpers_best_effort_without_permissions() -> None:
    async def _run() -> None:
        guild_no_perm = SimpleNamespace(
            id=42,
            me=SimpleNamespace(guild_permissions=SimpleNamespace(manage_events=False)),
            create_scheduled_event=AsyncMock(),
        )
        evt_id = await create_discord_scheduled_event_best_effort(
            guild_no_perm,  # type: ignore[arg-type]
            title="Test SSU",
            scheduled_at=time.time() + 3600,
        )
        assert evt_id is None
        guild_no_perm.create_scheduled_event.assert_not_awaited()

        fake_event = SimpleNamespace(delete=AsyncMock())
        guild_with_event = SimpleNamespace(
            id=42,
            get_scheduled_event=lambda eid: fake_event if eid == 12345 else None,
        )
        assert await delete_discord_scheduled_event_best_effort(
            guild_with_event,  # type: ignore[arg-type]
            "12345",
        ) is True
        fake_event.delete.assert_awaited_once()

    asyncio.run(_run())


def test_parse_ssu_schedule_time_and_sanitize_console_action() -> None:
    now = 1_760_000_000.0
    assert parse_ssu_schedule_time("60m", now=now) == pytest.approx(now + 3600)
    assert parse_ssu_schedule_time("2h", now=now) == pytest.approx(now + 7200)
    assert parse_ssu_schedule_time("1h30m", now=now) == pytest.approx(now + 5400)
    assert parse_ssu_schedule_time("in 45m", now=now) == pytest.approx(now + 2700)

    future_dt = datetime.fromtimestamp(now + 86400, tz=timezone.utc).strftime("%Y-%m-%d %H:%M")
    parsed = parse_ssu_schedule_time(future_dt, now=now)
    assert parsed > now

    with pytest.raises(ValueError):
        parse_ssu_schedule_time("2020-01-01 00:00", now=now)
    with pytest.raises(ValueError):
        parse_ssu_schedule_time("not-a-time", now=now)

    assert sanitize_console_action("hint", message="Stay in character!") == (":h Stay in character!", None)
    assert sanitize_console_action("message", message="SSU Active") == (":m SSU Active", None)
    assert sanitize_console_action("pm", target="Officer_1", message="Check radio") == (
        ":pm Officer_1 Check radio",
        None,
    )
    assert sanitize_console_action("kick", target="Troll99", message="FRP") == (
        ":kick Troll99 FRP",
        None,
    )
    assert sanitize_console_action("shutdown", message="bye")[0] is None
    assert sanitize_console_action("hint", message="line1\n:shutdown")[0] is None
    assert sanitize_console_action("kick", target="bad target; :ban all")[0] is None
    assert "</script>" not in safe_json({"x": "</script><script>alert(1)</script>"})


# ---------------------------------------------------------------------------
# 4. Slash Commands: /erlc history & /ssu schedule|schedules|cancel|automation
# ---------------------------------------------------------------------------


def test_slash_commands_erlc_history_and_ssu_group(tmp_path: Path) -> None:
    async def _run() -> None:
        bot = ErlcBot(config_path=tmp_path / "guilds.json", enable_dashboard=False)
        store = ErlcIntelStore(bot.db)
        bot.erlc_intel_store = store  # type: ignore[attr-defined]

        cfg = GuildConfig(
            allowed_role_ids=[10],
            mod_role_ids=[20],
            mod_manager_role_ids=[30],
            session_channel_id=700,
        )
        bot.config_store.set(42, cfg)

        now = time.time()
        store.record_log_entries(
            42,
            "joinlogs",
            [{"Player": "DriverMax:555", "Join": True, "Timestamp": now - 120}],
            now=now,
        )
        store.record_log_entries(
            42,
            "killlogs",
            [{"Killer": "DriverMax:555", "Killed": "SuspectX:666", "Timestamp": now - 60}],
            now=now,
        )

        erlc_group = app_commands.Group(name="erlc", description="ER:LC", guild_only=True)
        attach_erlc_history_command(erlc_group, bot)
        ssu_group = build_ssu_schedule_group(bot)

        fake_event = SimpleNamespace(id=99001, delete=AsyncMock())
        guild = SimpleNamespace(
            id=42,
            name="Pinal County RP",
            me=SimpleNamespace(guild_permissions=SimpleNamespace(manage_events=True)),
            create_scheduled_event=AsyncMock(return_value=fake_event),
            get_scheduled_event=lambda eid: fake_event if eid == 99001 else None,
        )
        mod = _make_member(4001, "ModUser", role_ids=[20])
        manager = _make_member(4002, "ManagerUser", role_ids=[30])
        civ = _make_member(4003, "RegularCiv")

        # 1. /erlc history rejects unauthorized civilian
        hist_cmd = erlc_group.get_command("history")
        assert hist_cmd is not None
        ix_deny = _make_interaction(guild, civ)
        await hist_cmd.callback(ix_deny, "DriverMax", 30)  # type: ignore[misc]
        ix_deny.response.send_message.assert_awaited_once()
        assert "not authorized" in ix_deny.response.send_message.call_args.args[0].lower()

        # 2. /erlc history returns categorized embed with Discord relative timestamps
        ix_hist = _make_interaction(guild, mod)
        await hist_cmd.callback(ix_hist, "drivermax", 30)  # type: ignore[misc]
        hist_embed = ix_hist.edit_original_response.call_args.kwargs["embed"]
        field_map = {f.name: f.value for f in hist_embed.fields}
        assert any("Join / Leave" in k for k in field_map)
        assert any("Kills" in k for k in field_map)
        assert any("<t:" in v and ":R>" in v for v in field_map.values())

        # 3. /ssu schedule creates DB record + Discord Scheduled Event
        sched_cmd = ssu_group.get_command("schedule")
        assert sched_cmd is not None
        ix_sched = _make_interaction(guild, manager)
        await sched_cmd.callback(ix_sched, "Night Patrol", "90m", "weekly", True, None, None)  # type: ignore[misc]
        sched_embed = ix_sched.edit_original_response.call_args.kwargs["embed"]
        assert "Night Patrol" in (sched_embed.title or "")
        upcoming = store.list_upcoming_ssus(42)
        assert len(upcoming) == 1
        sched_id = upcoming[0].id
        assert upcoming[0].discord_event_id == "99001"

        # 4. /ssu schedules lists upcoming SSUs
        list_cmd = ssu_group.get_command("schedules")
        assert list_cmd is not None
        ix_list = _make_interaction(guild, civ)
        await list_cmd.callback(ix_list)  # type: ignore[misc]
        list_embed = ix_list.response.send_message.call_args.kwargs["embed"]
        assert "Night Patrol" in (list_embed.description or "")
        assert "Weekly" in (list_embed.description or "")

        # 5. /ssu cancel marks cancelled & deletes Discord Scheduled Event
        cancel_cmd = ssu_group.get_command("cancel")
        assert cancel_cmd is not None
        ix_cancel = _make_interaction(guild, manager)
        await cancel_cmd.callback(ix_cancel, sched_id)  # type: ignore[misc]
        assert store.list_upcoming_ssus(42) == []
        fake_event.delete.assert_awaited_once()

        # 6. /ssu automation updates settings and persists via config_store
        auto_cmd = ssu_group.get_command("automation")
        assert auto_cmd is not None
        ix_auto = _make_interaction(guild, manager)
        await auto_cmd.callback(  # type: ignore[misc]
            ix_auto,
            auto_hints=True,
            hint_interval_minutes=20,
            hint_mode="message",
            add_hint="Obey traffic laws!",
            staff_ratio_alerts=True,
            min_players=12,
            min_staff=3,
        )
        auto_embed = ix_auto.response.send_message.call_args.kwargs["embed"]
        assert "Updated" in (auto_embed.title or "")
        assert getattr(cfg, "auto_hint_enabled") is True
        assert getattr(cfg, "auto_hint_interval_minutes") == 20
        assert getattr(cfg, "auto_hint_messages") == ["Obey traffic laws!"]
        assert getattr(cfg, "staff_ratio_min_players") == 12

        await bot.close()

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 5. Web Dashboard Routes: Auth, CSRF, Console Actions, Telemetry & History
# ---------------------------------------------------------------------------


def test_dashboard_erlc_intel_routes_auth_csrf_and_actions(tmp_path: Path) -> None:
    async def _run() -> None:
        bot = ErlcBot(config_path=tmp_path / "guilds.json", enable_dashboard=False)
        store = ErlcIntelStore(bot.db)
        bot.erlc_intel_store = store  # type: ignore[attr-defined]

        log_channel = MagicMock(spec=discord.TextChannel)
        log_channel.id = 777
        log_channel.send = AsyncMock()

        cfg = GuildConfig(
            allowed_role_ids=[100],
            mod_role_ids=[200],
            server_key="srv-key",
            authorization="auth-key",
            server_name="Liberty County RP",
            log_channel_id=777,
        )
        bot.config_store.set(42, cfg)

        now = time.time()
        store.record_telemetry_snapshot(42, 18, 60, 2, 3, recorded_at=now - 3600)
        store.record_telemetry_snapshot(42, 24, 60, 4, 3, recorded_at=now - 1800)
        store.record_telemetry_snapshot(42, 12, 60, 0, 2, recorded_at=now - 3 * 86400)
        store.record_log_entries(
            42,
            "joinlogs",
            [{"Player": "PatrolOne:111", "Join": True, "Timestamp": now - 600}],
            now=now,
        )
        store.create_scheduled_ssu(
            42, "Weekend SSU", 4001, now + 7200, recurrence="weekly", auto_ssv=True
        )

        bot.erlc.fetch_server_status = AsyncMock(  # type: ignore[method-assign]
            return_value={
                "Name": "Liberty County RP",
                "CurrentPlayers": 2,
                "MaxPlayers": 60,
                "Queue": [901],
                "Players": [
                    {
                        "Player": "PatrolOne:111",
                        "Team": "Police",
                        "Permission": "Server Moderator",
                        "Callsign": "1A-10",
                    },
                    {
                        "Player": "CivilianTwo:222",
                        "Team": "Civilian",
                        "Permission": "Normal",
                    },
                ],
            }
        )
        bot.erlc.run_command = AsyncMock(return_value=(True, ""))  # type: ignore[method-assign]

        staff_member = _make_member(4001, "StaffOne", role_ids=[200])
        regular_member = _make_member(4002, "RegularOne")
        guild = MagicMock(spec=discord.Guild)
        guild.id = 42
        guild.name = "Liberty County RP"
        guild.get_member = MagicMock(
            side_effect=lambda uid: staff_member if uid == 4001 else (regular_member if uid == 4002 else None)
        )
        guild.get_channel = MagicMock(
            side_effect=lambda cid: log_channel if cid == 777 else None
        )
        bot.get_guild = MagicMock(return_value=guild)  # type: ignore[method-assign]

        server = TicketDashboardServer(
            bot,
            host="127.0.0.1",
            port=0,
            base_url="https://vector.joeysamf.dev",
        )
        register_erlc_intel_routes(server, server.app)

        staff_session = DashboardSession(
            session_id="sess-staff",
            user_id=4001,
            username="staffone",
            global_name="StaffOne",
            avatar_url=None,
            guilds=[{"id": "42", "name": "Liberty County RP", "owner": False, "permissions": 0}],
            expires_at=now + 3600,
        )
        member_session = DashboardSession(
            session_id="sess-member",
            user_id=4002,
            username="regularone",
            global_name="RegularOne",
            avatar_url=None,
            guilds=[{"id": "42", "name": "Liberty County RP", "owner": False, "permissions": 0}],
            expires_at=now + 3600,
        )
        server._sessions[staff_session.session_id] = staff_session
        server._sessions[member_session.session_id] = member_session
        staff_cookie = {SESSION_COOKIE_NAME: server._sign_token(staff_session.session_id)}
        member_cookie = {SESSION_COOKIE_NAME: server._sign_token(member_session.session_id)}

        async with TestClient(TestServer(server.app)) as client:
            # 1. Unauthenticated requests rejected
            r_unauth_page = await client.get("/dashboard/42/erlc", allow_redirects=False)
            assert r_unauth_page.status == 302
            r_unauth_api = await client.get("/api/dashboard/42/erlc/telemetry")
            assert r_unauth_api.status == 401
            r_unauth_post = await client.post(
                "/api/dashboard/42/erlc/action",
                json={"action": "hint", "message": "Hi"},
            )
            assert r_unauth_post.status == 401

            # 2. Regular non-staff member rejected (403)
            r_forbid_page = await client.get("/dashboard/42/erlc", cookies=member_cookie)
            assert r_forbid_page.status == 403
            r_forbid_api = await client.get(
                "/api/dashboard/42/erlc/history?player=PatrolOne", cookies=member_cookie
            )
            assert r_forbid_api.status == 403
            r_forbid_post = await client.post(
                "/api/dashboard/42/erlc/action",
                cookies=member_cookie,
                headers={"X-CSRF-Token": member_session.csrf_token},
                json={"action": "hint", "message": "Hi"},
            )
            assert r_forbid_post.status == 403

            # 3. Staff HTML page renders SVG, live players, CSRF token, and upcoming SSUs
            r_page = await client.get("/dashboard/42/erlc", cookies=staff_cookie)
            assert r_page.status == 200
            html_body = await r_page.text()
            assert "<svg" in html_body
            assert "PatrolOne" in html_body
            assert "Weekend SSU" in html_body
            assert staff_session.csrf_token in html_body

            # 4. Telemetry API (24h and 7d)
            r_t24 = await client.get(
                "/api/dashboard/42/erlc/telemetry?range=24h", cookies=staff_cookie
            )
            assert r_t24.status == 200
            t24_data = await r_t24.json()
            assert t24_data["range"] == "24h"
            assert len(t24_data["snapshots"]) == 2
            assert t24_data["stats"]["peak_players"] == 24
            assert t24_data["stats"]["peak_queue"] == 4

            r_t7d = await client.get(
                "/api/dashboard/42/erlc/telemetry?range=7d", cookies=staff_cookie
            )
            assert r_t7d.status == 200
            t7d_data = await r_t7d.json()
            assert t7d_data["range"] == "7d"
            assert len(t7d_data["snapshots"]) == 3

            # 5. History API
            r_hist_missing = await client.get(
                "/api/dashboard/42/erlc/history", cookies=staff_cookie
            )
            assert r_hist_missing.status == 400
            r_hist = await client.get(
                "/api/dashboard/42/erlc/history?player=patrol&days=30",
                cookies=staff_cookie,
            )
            assert r_hist.status == 200
            hist_data = await r_hist.json()
            assert hist_data["count"] == 1
            assert hist_data["entries"][0]["feed"] == "joinlogs"

            # 6. Action API: CSRF rejection
            r_bad_csrf = await client.post(
                "/api/dashboard/42/erlc/action",
                cookies=staff_cookie,
                headers={"X-CSRF-Token": "wrong-token"},
                json={"action": "hint", "message": "Hello"},
            )
            assert r_bad_csrf.status == 403

            # 7. Action API: Disallowed action & injection rejection
            r_bad_act = await client.post(
                "/api/dashboard/42/erlc/action",
                cookies=staff_cookie,
                headers={"X-CSRF-Token": staff_session.csrf_token},
                json={"action": "shutdown", "message": "bye"},
            )
            assert r_bad_act.status == 400

            r_inj = await client.post(
                "/api/dashboard/42/erlc/action",
                cookies=staff_cookie,
                headers={"X-CSRF-Token": staff_session.csrf_token},
                json={"action": "pm", "target": "PatrolOne", "message": "Hi\n:shutdown"},
            )
            assert r_inj.status == 400

            # 8. Action API: Valid allowlisted action executes & records audit log + Discord log
            r_ok = await client.post(
                "/api/dashboard/42/erlc/action",
                cookies=staff_cookie,
                headers={"X-CSRF-Token": staff_session.csrf_token},
                json={"action": "pm", "target": "PatrolOne", "message": "Check CAD"},
            )
            assert r_ok.status == 200
            ok_data = await r_ok.json()
            assert ok_data["ok"] is True
            assert ok_data["command"] == ":pm PatrolOne Check CAD"
            bot.erlc.run_command.assert_awaited_once_with(
                "auth-key", "srv-key", ":pm PatrolOne Check CAD"
            )

            audits = bot.db.list_license_audit(guild_id=42, action="dashboard_erlc_action")
            assert len(audits) == 1
            assert audits[0]["details"]["command"] == ":pm PatrolOne Check CAD"
            assert audits[0]["details"]["ok"] is True
            log_channel.send.assert_awaited_once()

            # 9. Action API also supports form-encoded POST with csrf_token field
            r_form = await client.post(
                "/api/dashboard/42/erlc/action",
                cookies=staff_cookie,
                data={
                    "csrf_token": staff_session.csrf_token,
                    "action": "kick",
                    "target": "CivilianTwo",
                    "message": "FailRP",
                },
            )
            assert r_form.status == 200
            form_data = await r_form.json()
            assert form_data["command"] == ":kick CivilianTwo FailRP"

        await bot.close()

    asyncio.run(_run())


def test_dashboard_erlc_schedule_pickers_and_crud_api(tmp_path: Path) -> None:
    async def _run() -> None:
        bot = ErlcBot(config_path=tmp_path / "guilds.json", enable_dashboard=False)
        store = ErlcIntelStore(bot.db)
        bot.erlc_intel_store = store  # type: ignore[attr-defined]

        cfg = GuildConfig(
            allowed_role_ids=[100],
            mod_role_ids=[200],
            server_key="srv-key",
            authorization="auth-key",
            server_name="Liberty County RP",
        )
        bot.config_store.set(42, cfg)
        bot.erlc.fetch_server_status = AsyncMock(return_value=None)  # type: ignore[method-assign]

        ch_ssu = SimpleNamespace(
            id=601,
            name="session-announcements",
            type=discord.ChannelType.news,
            position=0,
        )
        ch_gen = SimpleNamespace(
            id=602,
            name="general-chat",
            type=discord.ChannelType.text,
            position=1,
        )
        ch_vc = SimpleNamespace(
            id=603,
            name="patrol-vc",
            type=discord.ChannelType.voice,
            position=2,
        )
        role_everyone = SimpleNamespace(
            id=42,
            name="@everyone",
            position=0,
            is_default=lambda: True,
        )
        role_ping = SimpleNamespace(
            id=801,
            name="SSU Ping",
            position=10,
            is_default=lambda: False,
        )
        role_cmd = SimpleNamespace(
            id=802,
            name="Command Staff",
            position=30,
            is_default=lambda: False,
        )

        fake_event = SimpleNamespace(id=77001, delete=AsyncMock())
        staff_member = _make_member(4001, "StaffOne", role_ids=[200])
        regular_member = _make_member(4002, "RegularOne")
        guild = MagicMock(spec=discord.Guild)
        guild.id = 42
        guild.name = "Liberty County RP"
        guild.me = SimpleNamespace(guild_permissions=SimpleNamespace(manage_events=True))
        guild.text_channels = [ch_gen]
        guild.channels = [ch_ssu, ch_gen, ch_vc]
        guild.roles = [role_everyone, role_ping, role_cmd]
        guild.create_scheduled_event = AsyncMock(return_value=fake_event)
        guild.get_scheduled_event = MagicMock(
            side_effect=lambda eid: fake_event if eid == 77001 else None
        )
        guild.get_member = MagicMock(
            side_effect=lambda uid: staff_member if uid == 4001 else (regular_member if uid == 4002 else None)
        )
        bot.get_guild = MagicMock(return_value=guild)  # type: ignore[method-assign]

        server = TicketDashboardServer(
            bot,
            host="127.0.0.1",
            port=0,
            base_url="https://vector.joeysamf.dev",
        )
        register_erlc_intel_routes(server, server.app)

        now = time.time()
        staff_session = DashboardSession(
            session_id="sess-ssu-staff",
            user_id=4001,
            username="staffone",
            global_name="StaffOne",
            avatar_url=None,
            guilds=[{"id": "42", "name": "Liberty County RP", "owner": False, "permissions": 0}],
            expires_at=now + 3600,
        )
        member_session = DashboardSession(
            session_id="sess-ssu-member",
            user_id=4002,
            username="regularone",
            global_name="RegularOne",
            avatar_url=None,
            guilds=[{"id": "42", "name": "Liberty County RP", "owner": False, "permissions": 0}],
            expires_at=now + 3600,
        )
        server._sessions[staff_session.session_id] = staff_session
        server._sessions[member_session.session_id] = member_session
        staff_cookie = {SESSION_COOKIE_NAME: server._sign_token(staff_session.session_id)}
        member_cookie = {SESSION_COOKIE_NAME: server._sign_token(member_session.session_id)}

        async with TestClient(TestServer(server.app)) as client:
            # 1. GET /dashboard/42/erlc renders Schedule SSU dropdowns with real #channels & @roles
            r_page = await client.get("/dashboard/42/erlc", cookies=staff_cookie)
            assert r_page.status == 200
            html_body = await r_page.text()
            assert "Schedule SSU" in html_body
            assert "(Default session channel)" in html_body
            assert "(Default ping roles)" in html_body
            assert "#session-announcements" in html_body
            assert "#general-chat" in html_body
            assert "#patrol-vc" not in html_body
            assert "@Command Staff" in html_body
            assert "@SSU Ping" in html_body
            assert "@everyone" not in html_body
            assert html_body.index("#session-announcements") < html_body.index("#general-chat")
            assert html_body.index("@Command Staff") < html_body.index("@SSU Ping")

            # 2. Unauthenticated, non-staff, and bad CSRF rejected on POST
            r_unauth = await client.post(
                "/api/dashboard/42/erlc/schedules",
                json={"title": "Patrol", "when": "60m"},
            )
            assert r_unauth.status == 401

            r_forbid = await client.post(
                "/api/dashboard/42/erlc/schedules",
                cookies=member_cookie,
                headers={"X-CSRF-Token": member_session.csrf_token},
                json={"title": "Patrol", "when": "60m"},
            )
            assert r_forbid.status == 403

            r_bad_csrf = await client.post(
                "/api/dashboard/42/erlc/schedules",
                cookies=staff_cookie,
                headers={"X-CSRF-Token": "wrong"},
                json={"title": "Patrol", "when": "60m"},
            )
            assert r_bad_csrf.status == 403

            # 3. Validation errors return 400
            r_bad_time = await client.post(
                "/api/dashboard/42/erlc/schedules",
                cookies=staff_cookie,
                headers={"X-CSRF-Token": staff_session.csrf_token},
                json={"title": "Patrol", "when": "not-a-time"},
            )
            assert r_bad_time.status == 400

            r_bad_ch = await client.post(
                "/api/dashboard/42/erlc/schedules",
                cookies=staff_cookie,
                headers={"X-CSRF-Token": staff_session.csrf_token},
                json={"title": "Patrol", "when": "60m", "channel_id": "invalid"},
            )
            assert r_bad_ch.status == 400

            # 4. Valid POST creates scheduled SSU + Discord Scheduled Event
            r_create = await client.post(
                "/api/dashboard/42/erlc/schedules",
                cookies=staff_cookie,
                headers={"X-CSRF-Token": staff_session.csrf_token},
                json={
                    "title": "Friday Night Patrol",
                    "when": "90m",
                    "recurrence": "weekly",
                    "auto_ssv": True,
                    "channel_id": "601",
                    "role_id": "801",
                },
            )
            assert r_create.status == 201
            created = await r_create.json()
            assert created["ok"] is True
            sched = created["schedule"]
            sched_id = sched["id"]
            assert sched["title"] == "Friday Night Patrol"
            assert sched["recurrence"] == "weekly"
            assert sched["auto_ssv"] is True
            assert sched["channel_id"] == "601"
            assert sched["role_id"] == "801"
            assert sched["discord_event_id"] == "77001"
            guild.create_scheduled_event.assert_awaited_once()

            # Re-fetching page shows human-readable #channel and @role in upcoming list
            r_page2 = await client.get("/dashboard/42/erlc", cookies=staff_cookie)
            assert r_page2.status == 200
            html_body2 = await r_page2.text()
            assert "Friday Night Patrol" in html_body2
            assert "#session-announcements · @SSU Ping" in html_body2

            # 5. DELETE enforces auth & CSRF, then cancels scheduled SSU + deletes event
            r_del_unauth = await client.delete(f"/api/dashboard/42/erlc/schedules/{sched_id}")
            assert r_del_unauth.status == 401

            r_del_member = await client.delete(
                f"/api/dashboard/42/erlc/schedules/{sched_id}",
                cookies=member_cookie,
                headers={"X-CSRF-Token": member_session.csrf_token},
            )
            assert r_del_member.status == 403

            r_del_csrf = await client.delete(
                f"/api/dashboard/42/erlc/schedules/{sched_id}",
                cookies=staff_cookie,
                headers={"X-CSRF-Token": "wrong"},
            )
            assert r_del_csrf.status == 403

            r_del_ok = await client.delete(
                f"/api/dashboard/42/erlc/schedules/{sched_id}",
                cookies=staff_cookie,
                headers={"X-CSRF-Token": staff_session.csrf_token},
            )
            assert r_del_ok.status == 200
            del_data = await r_del_ok.json()
            assert del_data["ok"] is True
            assert del_data["deleted"] is True
            assert del_data["schedule"]["status"] == "cancelled"
            fake_event.delete.assert_awaited_once()
            assert store.list_upcoming_ssus(42) == []

            # Cancelling again returns 404
            r_del_again = await client.delete(
                f"/api/dashboard/42/erlc/schedules/{sched_id}",
                cookies=staff_cookie,
                headers={"X-CSRF-Token": staff_session.csrf_token},
            )
            assert r_del_again.status == 404

        await bot.close()

    asyncio.run(_run())


def test_auto_join_pm_and_mixed_mh_prefix_hints(tmp_path: Path) -> None:
    from erlc_bot.erlc_intel import ErlcAutomationEngine

    async def _run() -> None:
        engine = ErlcAutomationEngine()
        ran_commands: list[str] = []

        async def _fake_run_command(auth: str, key: str, cmd: str) -> tuple[bool, str]:
            ran_commands.append(cmd)
            return True, "ok"

        bot = SimpleNamespace(erlc=SimpleNamespace(run_command=_fake_run_command))
        guild = SimpleNamespace(id=77, name="Pinal County Roleplay", get_channel=lambda cid: None)
        cfg = GuildConfig(
            server_key="srv-key",
            authorization="auth-key",
            server_name="Pinal County Roleplay",
            session_join_key="pcrp",
            auto_join_pm_enabled=True,
            auto_join_pm_message=(
                "Thank you for joining {server}, {player}! Our community code is {code}"
            ),
            auto_hint_enabled=True,
            auto_hint_interval_minutes=10,
            auto_hint_mode="hint",
            auto_hint_messages=[
                ":m Welcome to {server}! Code: {code}",
                ":h Type !mod if you need help!",
                "Keep RP realistic in {server}!",
            ],
        )
        server_info = {"CurrentPlayers": 1, "MaxPlayers": 40, "JoinKey": "pcrp"}

        # Tick 1: seeds already-online player Alice (no join PM spam), sends first :m message
        t0 = 10_000.0
        res1 = await engine.tick(
            bot,
            guild,  # type: ignore[arg-type]
            cfg,
            server_info,
            [{"Player": "Alice:101", "Permission": "Normal"}],
            now=t0,
        )
        assert res1["join_pms_sent"] == []
        assert res1["hint_sent"] is True
        assert res1["hint_command"] == ":m Welcome to Pinal County Roleplay! Code: pcrp"

        # Tick 2 (30s later): Bob joins -> gets :pm immediately; hint still on cooldown
        res2 = await engine.tick(
            bot,
            guild,  # type: ignore[arg-type]
            cfg,
            {"CurrentPlayers": 2, "MaxPlayers": 40, "JoinKey": "pcrp"},
            [
                {"Player": "Alice:101", "Permission": "Normal"},
                {"Player": "Bob_RP:202", "Permission": "Normal"},
            ],
            now=t0 + 30.0,
        )
        assert res2["join_pms_sent"] == ["Bob_RP"]
        assert res2["hint_sent"] is False
        assert ran_commands[-1] == (
            ":pm Bob_RP Thank you for joining Pinal County Roleplay, Bob_RP! "
            "Our community code is pcrp"
        )

        # Tick 3 (Bob leaves & rejoins within 5m cooldown -> no duplicate PM)
        await engine.tick(
            bot,
            guild,  # type: ignore[arg-type]
            cfg,
            server_info,
            [{"Player": "Alice:101", "Permission": "Normal"}],
            now=t0 + 60.0,
        )
        res3 = await engine.tick(
            bot,
            guild,  # type: ignore[arg-type]
            cfg,
            {"CurrentPlayers": 2, "MaxPlayers": 40, "JoinKey": "pcrp"},
            [
                {"Player": "Alice:101", "Permission": "Normal"},
                {"Player": "Bob_RP:202", "Permission": "Normal"},
            ],
            now=t0 + 90.0,
        )
        assert res3["join_pms_sent"] == []

        # Tick 4 (+10m): sends second message (:h prefix)
        res4 = await engine.tick(
            bot,
            guild,  # type: ignore[arg-type]
            cfg,
            server_info,
            [{"Player": "Alice:101", "Permission": "Normal"}],
            now=t0 + 601.0,
        )
        assert res4["hint_sent"] is True
        assert res4["hint_command"] == ":h Type !mod if you need help!"

        # Tick 5 (+20m): third message has no prefix -> falls back to default :h + expands {server}
        res5 = await engine.tick(
            bot,
            guild,  # type: ignore[arg-type]
            cfg,
            server_info,
            [{"Player": "Alice:101", "Permission": "Normal"}],
            now=t0 + 1202.0,
        )
        assert res5["hint_sent"] is True
        assert res5["hint_command"] == ":h Keep RP realistic in Pinal County Roleplay!"

    asyncio.run(_run())
