from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord

from erlc_bot.config import GuildConfig
from erlc_bot.erlc_logs import poll_guild_erlc_logs
from erlc_bot.main import ErlcBot
from erlc_bot.shifts import format_duration


def _make_member(
    user_id: int,
    name: str,
    *,
    role_ids: list[int] | None = None,
    manage_guild: bool = False,
) -> discord.Member:
    member = MagicMock(spec=discord.Member)
    member.id = user_id
    member.name = name
    member.display_name = name
    member.mention = f"<@{user_id}>"
    member.bot = False
    member.guild_permissions = SimpleNamespace(manage_guild=manage_guild)
    member.roles = [SimpleNamespace(id=rid) for rid in (role_ids or [])]
    member.__str__ = MagicMock(return_value=name)
    return member


def _make_interaction(guild: object, user: object, channel: object | None = None) -> discord.Interaction:
    ix = MagicMock(spec=discord.Interaction)
    ix.guild = guild
    ix.user = user
    ix.channel = channel
    ix.response = SimpleNamespace(
        send_message=AsyncMock(),
        defer=AsyncMock(),
        edit_message=AsyncMock(),
    )
    ix.edit_original_response = AsyncMock()
    ix.followup = SimpleNamespace(send=AsyncMock())
    return ix


def test_erlc_live_log_feed_polling_seeds_and_deduplicates(tmp_path: Path) -> None:
    async def _run() -> None:
        bot = ErlcBot(config_path=tmp_path / "guilds.json", enable_dashboard=False)
        cfg = GuildConfig(
            allowed_role_ids=[10],
            server_key="srv-key",
            authorization="auth-key",
            erlc_log_channel_id=777,
            erlc_log_feeds=["joinlogs", "killlogs", "modcalls"],
        )
        bot.config_store.set(42, cfg)

        log_channel = SimpleNamespace(id=777, send=AsyncMock())
        guild = SimpleNamespace(
            id=42,
            get_channel=lambda cid: log_channel if cid == 777 else None,
        )
        bot.get_guild = lambda gid: guild if gid == 42 else None  # type: ignore[method-assign]

        # Poll 1: initial historical entries only seed cursors (0 messages posted)
        bot.erlc.fetch_server_logs = AsyncMock(  # type: ignore[method-assign]
            return_value={
                "joinlogs": [{"Player": "Alice:101", "Join": True, "Timestamp": 1000}],
                "killlogs": [{"Killer": "Bob:102", "Killed": "Carl:103", "Timestamp": 1001}],
                "modcalls": [{"Caller": "Dan:104", "Moderator": None, "Timestamp": 1002}],
            }
        )
        posted1 = await poll_guild_erlc_logs(bot, 42, cfg)
        assert posted1 == 0
        log_channel.send.assert_not_awaited()

        # Poll 2: new entries arrive -> only the new ones are posted
        bot.erlc.fetch_server_logs = AsyncMock(  # type: ignore[method-assign]
            return_value={
                "joinlogs": [
                    {"Player": "Alice:101", "Join": True, "Timestamp": 1000},
                    {"Player": "Eve:105", "Join": False, "Timestamp": 1010},
                ],
                "killlogs": [{"Killer": "Bob:102", "Killed": "Carl:103", "Timestamp": 1001}],
                "modcalls": [
                    {"Caller": "Dan:104", "Moderator": None, "Timestamp": 1002},
                    {"Caller": "Frank:106", "Moderator": "Mod1:200", "Timestamp": 1015},
                ],
            }
        )
        posted2 = await poll_guild_erlc_logs(bot, 42, cfg)
        assert posted2 == 2
        assert log_channel.send.await_count == 2
        titles = [call.kwargs["embed"].title for call in log_channel.send.call_args_list]
        assert "🔴 Player Left" in titles
        assert "🚨 Mod Call" in titles

        # Poll 3: same data again -> 0 duplicates posted
        log_channel.send.reset_mock()
        posted3 = await poll_guild_erlc_logs(bot, 42, cfg)
        assert posted3 == 0
        log_channel.send.assert_not_awaited()

        await bot.close()

    asyncio.run(_run())


def test_staff_shifts_start_end_status_active_and_leaderboard(tmp_path: Path) -> None:
    assert format_duration(3665) == "1h 1m 5s"
    assert format_duration(45) == "45s"

    async def _run() -> None:
        bot = ErlcBot(config_path=tmp_path / "guilds.json", enable_dashboard=False)
        bot._register_app_commands()
        bot.config_store.set(
            42,
            GuildConfig(
                allowed_role_ids=[10],
                shift_log_channel_id=888,
            ),
        )
        shift_log = SimpleNamespace(id=888, send=AsyncMock())
        guild = SimpleNamespace(
            id=42,
            get_channel=lambda cid: shift_log if cid == 888 else None,
        )
        staff = _make_member(5001, "OfficerSam", role_ids=[10])
        regular = _make_member(5002, "Civilian")

        shift_group = bot.tree.get_command("shift")
        assert isinstance(shift_group, discord.app_commands.Group)
        start_cmd = shift_group.get_command("start")
        end_cmd = shift_group.get_command("end")
        status_cmd = shift_group.get_command("status")
        active_cmd = shift_group.get_command("active")
        lb_cmd = shift_group.get_command("leaderboard")
        assert all(c is not None for c in (start_cmd, end_cmd, status_cmd, active_cmd, lb_cmd))

        # Unauthorized rejected
        ix_unauth = _make_interaction(guild, regular)
        await start_cmd.callback(ix_unauth, None)  # type: ignore[misc,union-attr]
        assert "Only authorized staff" in ix_unauth.response.send_message.call_args.args[0]

        # Start shift
        ix_start = _make_interaction(guild, staff)
        await start_cmd.callback(ix_start, "Patrolling downtown")  # type: ignore[misc,union-attr]
        assert "Shift started" in ix_start.response.send_message.call_args.args[0]
        shift_log.send.assert_awaited_once()

        # Starting a second shift while active is rejected
        ix_dup = _make_interaction(guild, staff)
        await start_cmd.callback(ix_dup, None)  # type: ignore[misc,union-attr]
        assert "already have an active shift" in ix_dup.response.send_message.call_args.args[0]

        # /shift active lists OfficerSam
        ix_active = _make_interaction(guild, staff)
        await active_cmd.callback(ix_active)  # type: ignore[misc,union-attr]
        active_embed = ix_active.response.send_message.call_args.kwargs["embed"]
        assert "<@5001>" in (active_embed.description or "")

        # End shift
        ix_end = _make_interaction(guild, staff)
        await end_cmd.callback(ix_end, "All quiet")  # type: ignore[misc,union-attr]
        assert "Shift ended" in ix_end.response.send_message.call_args.args[0]
        assert shift_log.send.await_count == 2

        # Status & leaderboard show completed shift
        ix_status = _make_interaction(guild, staff)
        await status_cmd.callback(ix_status, None)  # type: ignore[misc,union-attr]
        st_embed = ix_status.response.send_message.call_args.kwargs["embed"]
        assert any("1 shift" in f.value for f in st_embed.fields)

        ix_lb = _make_interaction(guild, staff)
        await lb_cmd.callback(ix_lb, "30d")  # type: ignore[misc,union-attr]
        lb_embed = ix_lb.response.send_message.call_args.kwargs["embed"]
        assert "<@5001>" in (lb_embed.description or "")

        await bot.close()

    asyncio.run(_run())


def test_erlc_players_serverinfo_moderation_and_cohost_sessions(tmp_path: Path) -> None:
    async def _run() -> None:
        bot = ErlcBot(config_path=tmp_path / "guilds.json", enable_dashboard=False)
        bot._register_app_commands()
        status_ch = MagicMock(spec=discord.TextChannel)
        status_ch.id = 100
        status_ch.mention = "<#100>"
        status_ch.send = AsyncMock(
            return_value=SimpleNamespace(id=555, jump_url="https://discord.com/channels/42/100/555")
        )
        log_ch = SimpleNamespace(id=777, send=AsyncMock())

        guild = SimpleNamespace(
            id=42,
            name="PCRP",
            get_channel=lambda cid: status_ch if cid == 100 else (log_ch if cid == 777 else None),
        )
        bot.config_store.set(
            42,
            GuildConfig(
                allowed_role_ids=[10],
                server_key="srv-key",
                authorization="auth-key",
                status_channel_id=100,
                log_channel_id=777,
            ),
        )

        staff = _make_member(4001, "HostStaff", role_ids=[10])
        cohost = _make_member(4002, "CoHostStaff", role_ids=[10])

        # 1. /players filters by team and staff
        bot.erlc.fetch_server_status = AsyncMock(  # type: ignore[method-assign]
            return_value={
                "Name": "Pinal County RP",
                "CurrentPlayers": 2,
                "MaxPlayers": 60,
                "JoinKey": "PCRP1",
                "OwnerId": 1,
                "Players": [
                    {"Player": "OfficerA:10", "Team": "Police", "Permission": "Server Moderator", "Callsign": "1A-1"},
                    {"Player": "CivB:20", "Team": "Civilian", "Permission": "Normal", "WantedStars": 3},
                ],
            }
        )
        players_cmd = bot.tree.get_command("players")
        assert players_cmd is not None
        ix_pl = _make_interaction(guild, staff)
        await players_cmd.callback(ix_pl, "staff")  # type: ignore[misc]
        pl_embed = ix_pl.edit_original_response.call_args.kwargs["embed"]
        assert "OfficerA" in (pl_embed.description or "")
        assert "CivB" not in (pl_embed.description or "")

        # 2. /serverinfo displays expanded stats
        bot.erlc.fetch_server_details = AsyncMock(  # type: ignore[method-assign]
            return_value={
                "Name": "Pinal County RP",
                "OwnerId": 1,
                "JoinKey": "PCRP1",
                "CurrentPlayers": 2,
                "MaxPlayers": 60,
                "Queue": [99],
                "Players": [{"Player": "OwnerOne:1", "Permission": "Server Owner"}],
                "Vehicles": [{"Name": "Charger"}],
                "Bans": {"123": "RDM"},
                "ModCalls": [{"Caller": "CivB:20"}],
            }
        )
        info_cmd = bot.tree.get_command("serverinfo")
        assert info_cmd is not None
        ix_info = _make_interaction(guild, staff)
        await info_cmd.callback(ix_info)  # type: ignore[misc]
        info_embed = ix_info.edit_original_response.call_args.kwargs["embed"]
        info_fields = {f.name: f.value for f in info_embed.fields}
        assert info_fields["Owner"] == "OwnerOne"
        assert info_fields["Active Vehicles"] == "1"
        assert info_fields["Server Bans"] == "1"

        # 3. /erlc kick logs command
        bot.erlc.run_command = AsyncMock(return_value=(True, ""))  # type: ignore[method-assign]
        erlc_group = bot.tree.get_command("erlc")
        assert isinstance(erlc_group, discord.app_commands.Group)
        kick_cmd = erlc_group.get_command("kick")
        assert kick_cmd is not None
        ix_kick = _make_interaction(guild, staff)
        await kick_cmd.callback(ix_kick, "TrollPlayer", "RDM")  # type: ignore[misc]
        bot.erlc.run_command.assert_awaited_once_with("auth-key", "srv-key", ":kick TrollPlayer RDM")
        log_ch.send.assert_awaited_once()

        # 4. /ss with co_host saves cohost_id and immediately refreshes live status panel
        bot.update_guild_status = AsyncMock()  # type: ignore[method-assign]
        ss_cmd = bot.tree.get_command("ss")
        assert ss_cmd is not None
        ix_ss = _make_interaction(guild, staff)
        await ss_cmd.callback(ix_ss, cohost)  # type: ignore[misc]
        assert bot.config_store.get(42).session_cohost_id == 4002  # type: ignore[union-attr]
        bot.update_guild_status.assert_awaited_once()

        # Verify Co-Host appears in posted SessionView
        sent_view = status_ch.send.call_args.kwargs["view"]
        texts = "\n".join(
            item.content
            for item in sent_view.walk_children()
            if isinstance(item, discord.ui.TextDisplay)
        )
        assert "<@4002>" in texts

        await bot.close()

    asyncio.run(_run())
