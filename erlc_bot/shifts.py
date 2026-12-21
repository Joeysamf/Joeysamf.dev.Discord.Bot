"""Staff shift & activity tracking slash commands backed by SQLite."""

from __future__ import annotations

import logging
import time
from datetime import datetime, timezone
from typing import TYPE_CHECKING

import discord
from discord import app_commands

from erlc_bot.config import GuildConfig
from erlc_bot.utils import is_bot_owner, resolve_text_channel

if TYPE_CHECKING:
    from erlc_bot.main import ErlcBot

logger = logging.getLogger(__name__)

SHIFT_ACCENT_COLOUR = discord.Colour.from_rgb(235, 88, 22)


def format_duration(seconds: float) -> str:
    """Format a duration in seconds as a compact human-readable string."""
    total = max(0, int(round(seconds)))
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    parts: list[str] = []
    if hours:
        parts.append(f"{hours}h")
    if minutes or hours:
        parts.append(f"{minutes}m")
    parts.append(f"{secs}s")
    return " ".join(parts)


def _is_shift_authorized(member: object, config: GuildConfig | None) -> bool:
    if is_bot_owner(member):
        return True
    if not isinstance(member, discord.Member):
        return False
    if config is not None:
        return config.is_authorized(member)
    return bool(member.guild_permissions.manage_guild)


async def _post_shift_log(
    bot: ErlcBot,
    guild: discord.Guild,
    config: GuildConfig | None,
    embed: discord.Embed,
) -> None:
    if config is None:
        return
    channel_id = config.shift_log_channel_id or config.log_channel_id
    channel = resolve_text_channel(guild, channel_id, bot=bot)
    if channel is None:
        return
    try:
        await channel.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
    except discord.HTTPException as exc:
        logger.warning("Could not send shift log in guild %s: %s", guild.id, exc)


def build_shift_group(bot: ErlcBot) -> app_commands.Group:
    """Build the `/shift` slash command group for staff activity tracking."""
    group = app_commands.Group(
        name="shift",
        description="Track staff shifts and view activity leaderboards",
        guild_only=True,
    )

    @group.command(name="start", description="Start your staff shift")
    @app_commands.describe(note="Optional note (e.g. patrol department or assignment)")
    async def shift_start_cmd(
        interaction: discord.Interaction,
        note: str | None = None,
    ) -> None:
        if interaction.guild is None:
            await interaction.response.send_message("Use this inside a server.", ephemeral=True)
            return

        config = bot.config_store.get(interaction.guild.id)
        if not _is_shift_authorized(interaction.user, config):
            await interaction.response.send_message(
                "Only authorized staff can log shifts.",
                ephemeral=True,
            )
            return

        cleaned_note = (note or "").strip()[:200] or None
        username = getattr(interaction.user, "display_name", str(interaction.user))
        record = await bot.db.run(
            bot.db.start_shift,
            interaction.guild.id,
            interaction.user.id,
            username,
            note=cleaned_note,
        )
        if record is None:
            active = await bot.db.run(
                bot.db.get_active_shift, interaction.guild.id, interaction.user.id
            )
            since = f" (started <t:{int(active.started_at)}:R>)" if active else ""
            await interaction.response.send_message(
                f"You already have an active shift{since}. Use `/shift end` to finish it first.",
                ephemeral=True,
            )
            return

        ts = int(record.started_at)
        embed = discord.Embed(
            title="🟢 Shift Started",
            colour=discord.Colour.green(),
            timestamp=datetime.now(timezone.utc),
        )
        embed.add_field(name="Staff Member", value=interaction.user.mention, inline=True)
        embed.add_field(name="Started", value=f"<t:{ts}:F> (<t:{ts}:R>)", inline=True)
        if cleaned_note:
            embed.add_field(name="Note", value=cleaned_note, inline=False)
        await _post_shift_log(bot, interaction.guild, config, embed)

        await interaction.response.send_message(
            f"🟢 Shift started at <t:{ts}:t>! Run `/shift end` when you finish.",
            ephemeral=True,
        )

    @group.command(name="end", description="End your active staff shift")
    @app_commands.describe(note="Optional summary note for your shift")
    async def shift_end_cmd(
        interaction: discord.Interaction,
        note: str | None = None,
    ) -> None:
        if interaction.guild is None:
            await interaction.response.send_message("Use this inside a server.", ephemeral=True)
            return

        config = bot.config_store.get(interaction.guild.id)
        if not _is_shift_authorized(interaction.user, config):
            await interaction.response.send_message(
                "Only authorized staff can log shifts.",
                ephemeral=True,
            )
            return

        cleaned_note = (note or "").strip()[:200] or None
        record = await bot.db.run(
            bot.db.end_shift,
            interaction.guild.id,
            interaction.user.id,
            end_note=cleaned_note,
        )
        if record is None:
            await interaction.response.send_message(
                "You do not have an active shift. Use `/shift start` to begin one.",
                ephemeral=True,
            )
            return

        dur_str = format_duration(record.duration_seconds)
        embed = discord.Embed(
            title="🔴 Shift Ended",
            colour=SHIFT_ACCENT_COLOUR,
            timestamp=datetime.now(timezone.utc),
        )
        embed.add_field(name="Staff Member", value=interaction.user.mention, inline=True)
        embed.add_field(name="Duration", value=f"**{dur_str}**", inline=True)
        embed.add_field(
            name="Window",
            value=f"<t:{int(record.started_at)}:t> → <t:{int(record.ended_at or time.time())}:t>",
            inline=False,
        )
        if record.note:
            embed.add_field(name="Notes", value=record.note[:500], inline=False)
        await _post_shift_log(bot, interaction.guild, config, embed)

        await interaction.response.send_message(
            f"🔴 Shift ended! Logged **{dur_str}**.",
            ephemeral=True,
        )

    @group.command(name="status", description="View shift status and total hours for a staff member")
    @app_commands.describe(member="Staff member to inspect (defaults to yourself)")
    async def shift_status_cmd(
        interaction: discord.Interaction,
        member: discord.Member | None = None,
    ) -> None:
        if interaction.guild is None:
            await interaction.response.send_message("Use this inside a server.", ephemeral=True)
            return

        target = member or interaction.user
        active = await bot.db.run(
            bot.db.get_active_shift, interaction.guild.id, target.id
        )
        since_30d = time.time() - 30 * 86400
        count_30d, total_30d = await bot.db.run(
            bot.db.get_user_shift_stats,
            interaction.guild.id,
            target.id,
            since_ts=since_30d,
        )
        count_all, total_all = await bot.db.run(
            bot.db.get_user_shift_stats, interaction.guild.id, target.id
        )

        embed = discord.Embed(
            title="⏱️ Staff Shift Status",
            colour=discord.Colour.green() if active else SHIFT_ACCENT_COLOUR,
        )
        embed.add_field(name="Staff Member", value=target.mention, inline=True)
        if active is not None:
            elapsed = format_duration(time.time() - active.started_at)
            embed.add_field(
                name="Current Shift",
                value=f"🟢 Active ({elapsed}, started <t:{int(active.started_at)}:R>)",
                inline=True,
            )
        else:
            embed.add_field(name="Current Shift", value="⚪ Off Duty", inline=True)

        embed.add_field(
            name="Last 30 Days",
            value=f"**{format_duration(total_30d)}** ({count_30d} shift{'s' if count_30d != 1 else ''})",
            inline=True,
        )
        embed.add_field(
            name="All-Time",
            value=f"**{format_duration(total_all)}** ({count_all} shift{'s' if count_all != 1 else ''})",
            inline=True,
        )
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @group.command(name="active", description="List staff members currently on shift")
    async def shift_active_cmd(interaction: discord.Interaction) -> None:
        if interaction.guild is None:
            await interaction.response.send_message("Use this inside a server.", ephemeral=True)
            return

        active_shifts = await bot.db.run(bot.db.list_active_shifts, interaction.guild.id)
        if not active_shifts:
            await interaction.response.send_message(
                "No staff members are currently on shift.",
                ephemeral=True,
            )
            return

        now = time.time()
        lines = []
        for s in active_shifts:
            elapsed = format_duration(now - s.started_at)
            note_suffix = f" — _{s.note}_" if s.note else ""
            lines.append(
                f"🟢 <@{s.user_id}> • **{elapsed}** (since <t:{int(s.started_at)}:R>){note_suffix}"
            )
        embed = discord.Embed(
            title=f"🛡️ Active Staff Shifts ({len(active_shifts)})",
            description="\n".join(lines),
            colour=discord.Colour.green(),
        )
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @group.command(name="leaderboard", description="Show top staff members by logged shift time")
    @app_commands.choices(
        period=[
            app_commands.Choice(name="Last 7 Days", value="7d"),
            app_commands.Choice(name="Last 30 Days", value="30d"),
            app_commands.Choice(name="All Time", value="all"),
        ]
    )
    async def shift_leaderboard_cmd(
        interaction: discord.Interaction,
        period: str = "30d",
    ) -> None:
        if interaction.guild is None:
            await interaction.response.send_message("Use this inside a server.", ephemeral=True)
            return

        now = time.time()
        since_ts: float | None = None
        label = "All Time"
        if period == "7d":
            since_ts = now - 7 * 86400
            label = "Last 7 Days"
        elif period == "30d":
            since_ts = now - 30 * 86400
            label = "Last 30 Days"

        entries = await bot.db.run(
            bot.db.get_shift_leaderboard,
            interaction.guild.id,
            since_ts=since_ts,
            limit=15,
        )
        if not entries:
            await interaction.response.send_message(
                f"No completed shifts recorded for **{label}**.",
                ephemeral=True,
            )
            return

        medals = {1: "🥇", 2: "🥈", 3: "🥉"}
        lines = []
        for idx, entry in enumerate(entries, start=1):
            prefix = medals.get(idx, f"`#{idx}`")
            lines.append(
                f"{prefix} <@{entry.user_id}> — **{format_duration(entry.total_seconds)}** "
                f"({entry.shift_count} shift{'s' if entry.shift_count != 1 else ''})"
            )

        embed = discord.Embed(
            title=f"🏆 Staff Shift Leaderboard ({label})",
            description="\n".join(lines),
            colour=SHIFT_ACCENT_COLOUR,
        )
        await interaction.response.send_message(embed=embed, ephemeral=True)

    return group
