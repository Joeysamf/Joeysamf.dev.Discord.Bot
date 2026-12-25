"""Interactive Melonly-style Staff Shift Management (/shift) and Leave of Absence (/loa)."""

from __future__ import annotations

import logging
import re
import time
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

import discord
from discord import app_commands, ui

from erlc_bot.config import (
    DEFAULT_EMBED_ACCENT_COLOUR,
    GuildConfig,
    guild_embed_colour,
    resolve_embed_colour,
)
from erlc_bot.database import ShiftRecord
from erlc_bot.emojis import em
from erlc_bot.permissions import is_erlc_mod, is_mod_manager
from erlc_bot.utils import is_bot_owner, resolve_log_channel, resolve_text_channel, safe_http_url

if TYPE_CHECKING:
    from erlc_bot.main import ErlcBot

logger = logging.getLogger(__name__)

OFFLINE_COLOUR = discord.Colour.from_rgb(237, 66, 69)
ONDUTY_COLOUR = discord.Colour.from_rgb(46, 204, 113)
ONBREAK_COLOUR = discord.Colour.from_rgb(241, 196, 15)
LEADERBOARD_COLOUR = DEFAULT_EMBED_ACCENT_COLOUR
LOA_PENDING_COLOUR = discord.Colour.from_rgb(241, 196, 15)
LOA_APPROVED_COLOUR = discord.Colour.from_rgb(46, 204, 113)
LOA_DENIED_COLOUR = discord.Colour.from_rgb(237, 66, 69)

DEFAULT_SHIFT_QUOTA_MINUTES = 240
QUOTA_WINDOW_SECONDS = 7 * 24 * 60 * 60
RECENT_SHIFTS_LIMIT = 7


def format_duration_human(seconds: float) -> str:
    """Format a duration in human-friendly form like '9 hours 6 minutes', '2 hours', or '0 seconds'."""
    total = max(0, int(round(seconds)))
    if total < 60:
        return f"{total} second{'s' if total != 1 else ''}"
    total_minutes = total // 60
    hours, minutes = divmod(total_minutes, 60)
    parts: list[str] = []
    if hours:
        parts.append(f"{hours} hour{'s' if hours != 1 else ''}")
    if minutes:
        parts.append(f"{minutes} minute{'s' if minutes != 1 else ''}")
    return " ".join(parts) if parts else "0 seconds"


def _resolve_bot_icon_url(bot: Any, guild: discord.Guild | None) -> str | None:
    bot_user = getattr(bot, "user", None)
    avatar = getattr(bot_user, "display_avatar", None)
    url = getattr(avatar, "url", None)
    if isinstance(url, str) and safe_http_url(url):
        return url
    icon = getattr(guild, "icon", None) if guild is not None else None
    g_url = getattr(icon, "url", None)
    if isinstance(g_url, str) and safe_http_url(g_url):
        return g_url
    return None


def _is_shift_staff(member: object, config: GuildConfig | None, bot: Any) -> bool:
    if is_erlc_mod(member, config, bot=bot):
        return True
    if config is not None and isinstance(member, discord.Member):
        return config.is_authorized(member)
    return False


def _resolve_shift_log_channel(
    bot: Any, guild: discord.Guild, config: GuildConfig | None
) -> discord.TextChannel | None:
    if config is not None:
        ch = resolve_text_channel(guild, getattr(config, "staff_shifts_channel_id", None), bot=bot)
        if ch is not None:
            return ch
    return resolve_log_channel(bot, guild, config)


def build_shift_manage_embed(
    bot: Any,
    guild: discord.Guild | None,
    target: discord.abc.User,
    summary: dict[str, Any],
    *,
    quota_minutes: int = DEFAULT_SHIFT_QUOTA_MINUTES,
    viewing_self: bool = True,
) -> discord.Embed:
    """Build the Melonly-style interactive /shift manage embed card."""
    active: ShiftRecord | None = summary.get("active_shift")
    total_shift_secs = float(summary.get("total_shift_seconds") or 0.0)
    total_break_secs = float(summary.get("total_break_seconds") or 0.0)
    period_shift_secs = float(summary.get("period_shift_seconds") or 0.0)
    last_ended_at: float | None = summary.get("last_ended_at")
    recent_shifts: list[ShiftRecord] = list(summary.get("recent_shifts") or [])

    target_name = getattr(target, "display_name", None) or getattr(target, "name", "Staff")

    if active is not None and active.break_started_at is not None:
        header = "You're On Break" if viewing_self else f"{target_name} is On Break"
        colour = ONBREAK_COLOUR
        desc = (
            f"Shift started <t:{int(active.started_at)}:R>\n"
            f"On break since <t:{int(active.break_started_at)}:R>"
        )
    elif active is not None:
        header = "You're On Duty" if viewing_self else f"{target_name} is On Duty"
        colour = ONDUTY_COLOUR
        desc = f"Shift started <t:{int(active.started_at)}:R>"
    else:
        header = "You're Offline" if viewing_self else f"{target_name} is Offline"
        colour = OFFLINE_COLOUR
        if last_ended_at is not None:
            pronoun = "Your" if viewing_self else f"{target_name}'s"
            desc = f"{pronoun} last shift ended <t:{int(last_ended_at)}:R>"
        else:
            desc = "No shifts recorded yet."

    embed = discord.Embed(
        description=desc,
        colour=guild_embed_colour(bot, getattr(guild, "id", None), colour),
    )
    icon_url = _resolve_bot_icon_url(bot, guild)
    if icon_url:
        embed.set_author(name=header, icon_url=icon_url)
    else:
        embed.set_author(name=header)

    embed.add_field(
        name="Total Shift Time",
        value=format_duration_human(total_shift_secs),
        inline=True,
    )
    embed.add_field(
        name="Total Break Time",
        value=format_duration_human(total_break_secs),
        inline=True,
    )

    if quota_minutes > 0:
        pct = round((period_shift_secs / (quota_minutes * 60.0)) * 100)
        quota_val = f"{pct}% {em('checkmark', '✅')}" if pct >= 100 else f"{pct}%"
    else:
        quota_val = "No Quota"
    embed.add_field(
        name="Activity Quota",
        value=quota_val,
        inline=True,
    )

    if recent_shifts:
        lines = [
            f"<t:{int(s.started_at)}:t> — {format_duration_human(s.duration_seconds)}"
            for s in recent_shifts[:RECENT_SHIFTS_LIMIT]
        ]
        recent_val = ">>> " + "\n".join(lines)
    else:
        recent_val = "> No completed shifts yet."

    embed.add_field(
        name=f"Recent Shifts [{len(recent_shifts)}]",
        value=recent_val[:1024],
        inline=False,
    )
    return embed


async def _load_shift_panel_state(
    bot: ErlcBot,
    guild: discord.Guild,
    target: discord.abc.User,
    *,
    viewing_self: bool,
) -> tuple[discord.Embed, ShiftManageView]:
    config = bot.config_store.get(guild.id)
    quota_minutes = (
        getattr(config, "shift_quota_minutes", DEFAULT_SHIFT_QUOTA_MINUTES)
        if config is not None
        else DEFAULT_SHIFT_QUOTA_MINUTES
    )
    since_ts = time.time() - QUOTA_WINDOW_SECONDS
    summary = await bot.db.run(
        bot.db.get_user_shift_summary,
        guild.id,
        target.id,
        quota_since_ts=since_ts,
        recent_limit=RECENT_SHIFTS_LIMIT,
    )
    active: ShiftRecord | None = summary.get("active_shift")
    if active is None:
        state = "offline"
    elif active.break_started_at is not None:
        state = "break"
    else:
        state = "onduty"

    embed = build_shift_manage_embed(
        bot,
        guild,
        target,
        summary,
        quota_minutes=quota_minutes,
        viewing_self=viewing_self,
    )
    view = ShiftManageView(guild_id=guild.id, target_user_id=target.id, state=state)
    return embed, view


async def _log_shift_event(
    bot: ErlcBot,
    guild: discord.Guild,
    target: discord.abc.User,
    action: str,
    *,
    shift: ShiftRecord | None = None,
    actor: discord.abc.User | None = None,
) -> None:
    config = bot.config_store.get(guild.id)
    if config is None or not getattr(config, "staff_shifts_channel_id", None):
        return
    channel = _resolve_shift_log_channel(bot, guild, config)
    if channel is None:
        return

    now = datetime.now(timezone.utc)
    if action == "start":
        title = "🟢 Staff Shift Started"
        colour = ONDUTY_COLOUR
    elif action == "break":
        title = "☕ Staff Shift Break Started"
        colour = ONBREAK_COLOUR
    elif action == "resume":
        title = "▶️ Staff Shift Resumed"
        colour = ONDUTY_COLOUR
    else:
        title = "🔴 Staff Shift Ended"
        colour = OFFLINE_COLOUR

    embed = discord.Embed(
        title=title,
        colour=resolve_embed_colour(config, colour),
        timestamp=now,
    )
    embed.add_field(name="Staff Member", value=f"<@{target.id}>", inline=True)
    if actor is not None and actor.id != target.id:
        embed.add_field(name="Action By", value=f"<@{actor.id}>", inline=True)
    if shift is not None and action == "end":
        embed.add_field(
            name="Shift Duration",
            value=format_duration_human(shift.duration_seconds),
            inline=True,
        )
        if shift.break_seconds > 0:
            embed.add_field(
                name="Break Time",
                value=format_duration_human(shift.break_seconds),
                inline=True,
            )
    try:
        await channel.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
    except discord.HTTPException:
        pass


class ShiftActionButton(
    ui.DynamicItem[ui.Button],
    template=r"erlc:shift:(?P<action>start|break|resume|end|refresh):(?P<guild_id>\d+):(?P<user_id>\d+)",
):
    """Persistent button powering the Melonly-style /shift manage control card."""

    def __init__(self, action: str, guild_id: int, user_id: int) -> None:
        meta: dict[str, tuple[str, discord.ButtonStyle, str | None]] = {
            "start": ("Start Shift", discord.ButtonStyle.success, None),
            "break": ("Take Break", discord.ButtonStyle.secondary, "☕"),
            "resume": ("Resume Shift", discord.ButtonStyle.success, None),
            "end": ("End Shift", discord.ButtonStyle.danger, None),
            "refresh": ("Refresh", discord.ButtonStyle.secondary, "🔄"),
        }
        label, style, emoji = meta[action]
        super().__init__(
            ui.Button(
                label=label,
                style=style,
                emoji=emoji,
                custom_id=f"erlc:shift:{action}:{guild_id}:{user_id}",
            )
        )
        self.action = action
        self.guild_id = guild_id
        self.target_user_id = user_id

    @classmethod
    async def from_custom_id(  # type: ignore[override]
        cls,
        interaction: discord.Interaction,
        item: ui.Button[Any],
        match: re.Match[str],
    ) -> ShiftActionButton:
        return cls(
            action=match["action"],
            guild_id=int(match["guild_id"]),
            user_id=int(match["user_id"]),
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        if interaction.guild is None or interaction.guild.id != self.guild_id:
            await interaction.response.send_message(
                "This shift panel belongs to another server.", ephemeral=True
            )
            return

        bot: ErlcBot = interaction.client  # type: ignore[assignment]
        license_gate = getattr(bot, "license", None)
        if license_gate is not None and not is_bot_owner(interaction.user, bot):
            decision = license_gate.check_guild_access(
                self.guild_id, feature="staff_management"
            )
            if not decision.allowed:
                await interaction.response.send_message(decision.reason, ephemeral=True)
                return

        config = bot.config_store.get(self.guild_id)
        is_owner_of_panel = interaction.user.id == self.target_user_id
        is_manager = is_mod_manager(interaction.user, config, bot=bot)
        if not is_owner_of_panel and not is_manager:
            await interaction.response.send_message(
                "You can only control your own shift panel (unless you are a Mod Manager).",
                ephemeral=True,
            )
            return
        if is_owner_of_panel and not _is_shift_staff(interaction.user, config, bot):
            await interaction.response.send_message(
                "You are not authorized as staff to manage shifts.",
                ephemeral=True,
            )
            return

        guild = interaction.guild
        target: discord.abc.User | None = (
            interaction.user
            if is_owner_of_panel
            else (guild.get_member(self.target_user_id) if hasattr(guild, "get_member") else None)
        )
        if target is None:
            target = bot.get_user(self.target_user_id) or interaction.user
        target_name = getattr(target, "display_name", None) or str(target)

        if self.action == "start":
            started = await bot.db.run(
                bot.db.start_shift, guild.id, self.target_user_id, target_name
            )
            if started is not None:
                await _log_shift_event(
                    bot, guild, target, "start", shift=started, actor=interaction.user
                )
        elif self.action == "break":
            brk = await bot.db.run(
                bot.db.start_shift_break, guild.id, self.target_user_id
            )
            if brk is not None:
                await _log_shift_event(
                    bot, guild, target, "break", shift=brk, actor=interaction.user
                )
        elif self.action == "resume":
            resumed = await bot.db.run(
                bot.db.end_shift_break, guild.id, self.target_user_id
            )
            if resumed is not None:
                await _log_shift_event(
                    bot, guild, target, "resume", shift=resumed, actor=interaction.user
                )
        elif self.action == "end":
            end_note = (
                f"Force-ended by {interaction.user}"
                if not is_owner_of_panel
                else None
            )
            ended = await bot.db.run(
                bot.db.end_shift, guild.id, self.target_user_id, end_note=end_note
            )
            if ended is not None:
                await _log_shift_event(
                    bot, guild, target, "end", shift=ended, actor=interaction.user
                )

        embed, view = await _load_shift_panel_state(
            bot, guild, target, viewing_self=is_owner_of_panel
        )
        await interaction.response.edit_message(embed=embed, view=view)


class ShiftManageView(ui.View):
    """Interactive control bar beneath the Melonly-style /shift manage card."""

    def __init__(self, guild_id: int, target_user_id: int, state: str = "offline") -> None:
        super().__init__(timeout=None)
        if state == "offline":
            self.add_item(ShiftActionButton("start", guild_id, target_user_id))
        elif state == "onduty":
            self.add_item(ShiftActionButton("break", guild_id, target_user_id))
            self.add_item(ShiftActionButton("end", guild_id, target_user_id))
            self.add_item(ShiftActionButton("refresh", guild_id, target_user_id))
        else:  # on break
            self.add_item(ShiftActionButton("resume", guild_id, target_user_id))
            self.add_item(ShiftActionButton("end", guild_id, target_user_id))
            self.add_item(ShiftActionButton("refresh", guild_id, target_user_id))


# ----------------------------------------------------------------------
# Staff Leave of Absence (LOA) Dynamic Buttons & Embeds
# ----------------------------------------------------------------------


def build_loa_embed(
    guild: discord.Guild | None,
    loa: dict[str, Any],
    *,
    requester: discord.abc.User | None = None,
    config: GuildConfig | None = None,
) -> discord.Embed:
    status = str(loa.get("status") or "pending").lower()
    colour_map = {
        "pending": LOA_PENDING_COLOUR,
        "approved": LOA_APPROVED_COLOUR,
        "denied": LOA_DENIED_COLOUR,
        "cancelled": discord.Colour.dark_grey(),
    }
    badge_map = {
        "pending": "⏳ Pending Review",
        "approved": "✅ Approved",
        "denied": "❌ Denied",
        "cancelled": "🚫 Cancelled",
    }
    embed = discord.Embed(
        title=f"Leave of Absence Request #{loa['id']}",
        colour=resolve_embed_colour(config, colour_map.get(status, LOA_PENDING_COLOUR)),
        timestamp=datetime.fromtimestamp(float(loa.get("created_at") or time.time()), tz=timezone.utc),
    )
    embed.add_field(name="Staff Member", value=f"<@{loa['user_id']}>", inline=True)
    embed.add_field(name="Duration", value=str(loa.get("duration_text") or "Unspecified"), inline=True)
    embed.add_field(name="Status", value=badge_map.get(status, status.title()), inline=True)
    embed.add_field(name="Reason", value=str(loa.get("reason") or "No reason provided.")[:1024], inline=False)
    if loa.get("reviewer_id"):
        embed.add_field(name="Reviewed By", value=f"<@{loa['reviewer_id']}>", inline=True)
    if loa.get("review_note"):
        embed.add_field(name="Review Note", value=str(loa["review_note"])[:500], inline=False)
    if requester is not None:
        avatar = getattr(requester, "display_avatar", None)
        if avatar is not None and getattr(avatar, "url", None):
            embed.set_thumbnail(url=str(avatar.url))
    guild_name = getattr(guild, "name", None) or "Staff Management"
    embed.set_footer(text=f"{guild_name} • LOA #{loa['id']}")
    return embed


class LoaReviewButton(
    ui.DynamicItem[ui.Button],
    template=r"erlc:loa:(?P<decision>approve|deny):(?P<guild_id>\d+):(?P<loa_id>\d+)",
):
    """Persistent Approve/Deny button on staff LOA request cards."""

    def __init__(
        self,
        decision: str,
        guild_id: int,
        loa_id: int,
        *,
        disabled: bool = False,
    ) -> None:
        is_approve = decision == "approve"
        super().__init__(
            ui.Button(
                label="Approve LOA" if is_approve else "Deny LOA",
                style=discord.ButtonStyle.success if is_approve else discord.ButtonStyle.danger,
                custom_id=f"erlc:loa:{decision}:{guild_id}:{loa_id}",
                disabled=disabled,
            )
        )
        self.decision = decision
        self.guild_id = guild_id
        self.loa_id = loa_id

    @classmethod
    async def from_custom_id(  # type: ignore[override]
        cls,
        interaction: discord.Interaction,
        item: ui.Button[Any],
        match: re.Match[str],
    ) -> LoaReviewButton:
        return cls(
            decision=match["decision"],
            guild_id=int(match["guild_id"]),
            loa_id=int(match["loa_id"]),
            disabled=bool(getattr(item, "disabled", False)),
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        if interaction.guild is None or interaction.guild.id != self.guild_id:
            await interaction.response.send_message(
                "This LOA request belongs to another server.", ephemeral=True
            )
            return

        bot: ErlcBot = interaction.client  # type: ignore[assignment]
        config = bot.config_store.get(self.guild_id)
        if not is_mod_manager(interaction.user, config, bot=bot):
            await interaction.response.send_message(
                "Only Mod Managers or server administrators can review LOA requests.",
                ephemeral=True,
            )
            return

        existing = await bot.db.run(bot.db.get_loa, self.loa_id)
        if existing is None or int(existing["guild_id"]) != self.guild_id:
            await interaction.response.send_message("LOA request not found.", ephemeral=True)
            return
        if existing["status"] != "pending":
            await interaction.response.send_message(
                f"LOA #{self.loa_id} has already been marked **{existing['status']}**.",
                ephemeral=True,
            )
            return

        new_status = "approved" if self.decision == "approve" else "denied"
        updated = await bot.db.run(
            bot.db.update_loa_status,
            self.loa_id,
            new_status,
            reviewer_id=interaction.user.id,
        )
        if updated is None:
            await interaction.response.send_message("Could not update LOA request.", ephemeral=True)
            return

        guild = interaction.guild
        requester = guild.get_member(int(updated["user_id"])) if hasattr(guild, "get_member") else None
        if new_status == "approved" and requester is not None:
            current_nick = getattr(requester, "display_name", "") or ""
            if not current_nick.startswith("[LOA] "):
                try:
                    await requester.edit(
                        nick=f"[LOA] {current_nick}"[:32],
                        reason=f"LOA #{self.loa_id} approved by {interaction.user}",
                    )
                except discord.HTTPException:
                    pass

        embed = build_loa_embed(guild, updated, requester=requester, config=config)
        disabled_view = LoaReviewView(self.guild_id, self.loa_id, disabled=True)
        await interaction.response.edit_message(embed=embed, view=disabled_view)

        if requester is not None and hasattr(requester, "send"):
            try:
                await requester.send(
                    content=(
                        f"Your LOA request **#{self.loa_id}** in **{guild.name}** has been "
                        f"**{new_status.upper()}** by {interaction.user.mention}."
                    ),
                    embed=embed,
                )
            except discord.HTTPException:
                pass


class LoaReviewView(ui.View):
    def __init__(self, guild_id: int, loa_id: int, *, disabled: bool = False) -> None:
        super().__init__(timeout=None)
        self.add_item(LoaReviewButton("approve", guild_id, loa_id, disabled=disabled))
        self.add_item(LoaReviewButton("deny", guild_id, loa_id, disabled=disabled))


SHIFT_AND_LOA_DYNAMIC_ITEMS = (
    ShiftActionButton,
    LoaReviewButton,
)


# ----------------------------------------------------------------------
# Slash Command Groups: /shift and /loa
# ----------------------------------------------------------------------


def build_shift_group(bot: ErlcBot) -> app_commands.Group:
    """Build the `/shift` slash command group featuring the interactive `/shift manage` panel."""
    group = app_commands.Group(
        name="shift",
        description="Manage staff shifts, breaks, active duty roster, and activity quotas",
        guild_only=True,
    )

    @group.command(
        name="manage",
        description="Open your interactive shift control panel (start, break, resume, end, quota)",
    )
    @app_commands.describe(
        member="Optional staff member to inspect or manage (Mod Managers only)"
    )
    async def shift_manage_cmd(
        interaction: discord.Interaction,
        member: discord.Member | None = None,
    ) -> None:
        assert interaction.guild is not None
        config = bot.config_store.get(interaction.guild.id)

        target: discord.abc.User = member if member is not None else interaction.user
        viewing_self = target.id == interaction.user.id

        if viewing_self:
            if not _is_shift_staff(interaction.user, config, bot):
                await interaction.response.send_message(
                    f"{em('failure', '❌')} Only authorized staff can manage shifts.",
                    ephemeral=True,
                )
                return
        else:
            if not is_mod_manager(interaction.user, config, bot=bot):
                await interaction.response.send_message(
                    f"{em('failure', '❌')} Only Mod Managers or server administrators can manage another member's shift.",
                    ephemeral=True,
                )
                return

        if getattr(target, "bot", False):
            await interaction.response.send_message(
                f"{em('failure', '❌')} Bots cannot log shifts.",
                ephemeral=True,
            )
            return

        embed, view = await _load_shift_panel_state(
            bot, interaction.guild, target, viewing_self=viewing_self
        )
        await interaction.response.send_message(embed=embed, view=view)

    @group.command(
        name="active",
        description="List all staff members currently on duty or on break",
    )
    async def shift_active_cmd(interaction: discord.Interaction) -> None:
        assert interaction.guild is not None
        config = bot.config_store.get(interaction.guild.id)
        if not _is_shift_staff(interaction.user, config, bot):
            await interaction.response.send_message(
                f"{em('failure', '❌')} Only authorized staff can view active shifts.",
                ephemeral=True,
            )
            return

        active_shifts = await bot.db.run(bot.db.list_active_shifts, interaction.guild.id)
        now = time.time()
        if not active_shifts:
            embed = discord.Embed(
                title="🟢 Active Staff Shifts (0)",
                description="No staff members are currently on duty.",
                colour=resolve_embed_colour(config, OFFLINE_COLOUR),
            )
            await interaction.response.send_message(embed=embed, ephemeral=True)
            return

        lines: list[str] = []
        for s in active_shifts:
            on_break = s.break_started_at is not None
            cur_break = s.break_seconds + (
                max(0.0, now - s.break_started_at) if s.break_started_at is not None else 0.0
            )
            elapsed = max(0.0, (now - s.started_at) - cur_break)
            status_tag = "☕ On Break" if on_break else "🟢 On Duty"
            lines.append(
                f"• <@{s.user_id}> — **{status_tag}** • {format_duration_human(elapsed)} (started <t:{int(s.started_at)}:R>)"
            )

        embed = discord.Embed(
            title=f"🟢 Active Staff Shifts ({len(active_shifts)})",
            description="\n".join(lines)[:4096],
            colour=resolve_embed_colour(config, ONDUTY_COLOUR),
        )
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @group.command(
        name="leaderboard",
        description="View top staff shift hours (default: last 7 days)",
    )
    @app_commands.describe(days="Number of days to include (default: 7, use 0 for all-time)")
    async def shift_leaderboard_cmd(
        interaction: discord.Interaction,
        days: app_commands.Range[int, 0, 365] = 7,
    ) -> None:
        assert interaction.guild is not None
        config = bot.config_store.get(interaction.guild.id)
        if not _is_shift_staff(interaction.user, config, bot):
            await interaction.response.send_message(
                f"{em('failure', '❌')} Only authorized staff can view the shift leaderboard.",
                ephemeral=True,
            )
            return

        since_ts = (time.time() - days * 86400) if days > 0 else None
        entries = await bot.db.run(
            bot.db.get_shift_leaderboard,
            interaction.guild.id,
            since_ts=since_ts,
            limit=15,
        )
        quota_minutes = (
            getattr(config, "shift_quota_minutes", DEFAULT_SHIFT_QUOTA_MINUTES)
            if config is not None
            else DEFAULT_SHIFT_QUOTA_MINUTES
        )
        period_label = f"Last {days} Day{'s' if days != 1 else ''}" if days > 0 else "All Time"
        if not entries:
            embed = discord.Embed(
                title=f"🏆 Shift Leaderboard — {period_label}",
                description="No completed shifts found for this period.",
                colour=resolve_embed_colour(config, LEADERBOARD_COLOUR),
            )
            await interaction.response.send_message(embed=embed, ephemeral=True)
            return

        lines: list[str] = []
        for idx, entry in enumerate(entries, start=1):
            medal = {1: "🥇", 2: "🥈", 3: "🥉"}.get(idx, f"`#{idx}`")
            quota_badge = ""
            if days == 7 and quota_minutes > 0:
                pct = round((entry.total_seconds / (quota_minutes * 60.0)) * 100)
                quota_badge = f" • {pct}%{' ✅' if pct >= 100 else ''}"
            lines.append(
                f"{medal} <@{entry.user_id}> — **{format_duration_human(entry.total_seconds)}** "
                f"({entry.shift_count} shift{'s' if entry.shift_count != 1 else ''}){quota_badge}"
            )

        embed = discord.Embed(
            title=f"🏆 Shift Leaderboard — {period_label}",
            description="\n".join(lines)[:4096],
            colour=resolve_embed_colour(config, LEADERBOARD_COLOUR),
        )
        if quota_minutes > 0:
            embed.set_footer(
                text=f"Weekly Activity Quota: {format_duration_human(quota_minutes * 60)}"
            )
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @group.command(
        name="quota",
        description="Set the weekly staff shift activity quota in minutes (Mod Managers only)",
    )
    @app_commands.describe(minutes="Weekly shift quota in minutes (e.g. 240 = 4 hours, 0 = disable)")
    async def shift_quota_cmd(
        interaction: discord.Interaction,
        minutes: app_commands.Range[int, 0, 10080],
    ) -> None:
        assert interaction.guild is not None
        config = bot.config_store.get(interaction.guild.id)
        if not is_mod_manager(interaction.user, config, bot=bot):
            await interaction.response.send_message(
                f"{em('failure', '❌')} Only Mod Managers or server administrators can set the shift quota.",
                ephemeral=True,
            )
            return

        cfg = config if config is not None else GuildConfig()
        cfg.shift_quota_minutes = int(minutes)
        await bot.config_store.set_async(interaction.guild.id, cfg)
        if minutes == 0:
            await interaction.response.send_message(
                f"{em('checkmark', '✅')} Weekly shift activity quota disabled.",
                ephemeral=True,
            )
        else:
            await interaction.response.send_message(
                f"{em('checkmark', '✅')} Weekly shift activity quota set to **{format_duration_human(minutes * 60)}** ({minutes} minutes).",
                ephemeral=True,
            )

    from erlc_bot.staff_apps import attach_shift_digest_command

    attach_shift_digest_command(group, bot)
    return group


def build_loa_group(bot: ErlcBot) -> app_commands.Group:
    """Build the `/loa` slash command group for Staff Leave of Absence requests."""
    group = app_commands.Group(
        name="loa",
        description="Submit, list, and manage Staff Leave of Absence (LOA) requests",
        guild_only=True,
    )

    @group.command(name="request", description="Submit a Leave of Absence request for Mod Manager review")
    @app_commands.describe(
        duration="Expected LOA duration or dates (e.g. '5 days' or 'Dec 24 - Jan 2')",
        reason="Reason for your Leave of Absence",
    )
    async def loa_request_cmd(
        interaction: discord.Interaction,
        duration: str,
        reason: str,
    ) -> None:
        assert interaction.guild is not None
        config = bot.config_store.get(interaction.guild.id)
        if not _is_shift_staff(interaction.user, config, bot):
            await interaction.response.send_message(
                f"{em('failure', '❌')} Only authorized staff can submit LOA requests.",
                ephemeral=True,
            )
            return

        cleaned_duration = duration.strip()[:120]
        cleaned_reason = reason.strip()[:1000]
        if not cleaned_duration or not cleaned_reason:
            await interaction.response.send_message(
                f"{em('failure', '❌')} Please provide both a duration and a reason.",
                ephemeral=True,
            )
            return

        loa = await bot.db.run(
            bot.db.create_loa,
            interaction.guild.id,
            interaction.user.id,
            getattr(interaction.user, "display_name", str(interaction.user)),
            cleaned_duration,
            cleaned_reason,
        )
        embed = build_loa_embed(
            interaction.guild, loa, requester=interaction.user, config=config
        )
        review_view = LoaReviewView(interaction.guild.id, int(loa["id"]))

        target_channel = _resolve_shift_log_channel(bot, interaction.guild, config)
        if target_channel is None and config is not None:
            target_channel = resolve_text_channel(
                interaction.guild, getattr(config, "staff_infractions_channel_id", None), bot=bot
            )

        jump_note = ""
        if target_channel is not None:
            try:
                sent = await target_channel.send(
                    embed=embed,
                    view=review_view,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
                jump_note = f" Posted in {target_channel.mention} for review ([View]({sent.jump_url}))."
            except discord.HTTPException:
                pass

        await interaction.response.send_message(
            f"{em('checkmark', '✅')} Submitted LOA request **#{loa['id']}** ({cleaned_duration}).{jump_note}",
            ephemeral=True,
        )

    @group.command(name="list", description="List staff Leave of Absence requests")
    @app_commands.choices(
        status=[
            app_commands.Choice(name="All", value="all"),
            app_commands.Choice(name="Pending", value="pending"),
            app_commands.Choice(name="Approved", value="approved"),
            app_commands.Choice(name="Denied", value="denied"),
        ]
    )
    async def loa_list_cmd(
        interaction: discord.Interaction,
        status: str = "all",
    ) -> None:
        assert interaction.guild is not None
        config = bot.config_store.get(interaction.guild.id)
        if not _is_shift_staff(interaction.user, config, bot):
            await interaction.response.send_message(
                f"{em('failure', '❌')} Only authorized staff can view LOA requests.",
                ephemeral=True,
            )
            return

        filter_status = None if status == "all" else status
        rows = await bot.db.run(
            bot.db.list_loas, interaction.guild.id, status=filter_status, limit=20
        )
        if not rows:
            await interaction.response.send_message(
                "No LOA requests found for that filter.", ephemeral=True
            )
            return

        lines: list[str] = []
        for r in rows:
            badge = {"pending": "⏳", "approved": "✅", "denied": "❌", "cancelled": "🚫"}.get(
                r["status"], "•"
            )
            lines.append(
                f"{badge} **#{r['id']}** <@{r['user_id']}> — `{r['duration_text']}` • {r['status'].title()} "
                f"(<t:{int(r['created_at'])}:d>)"
            )
        embed = discord.Embed(
            title=f"📋 Staff Leave of Absence ({len(rows)})",
            description="\n".join(lines)[:4096],
            colour=resolve_embed_colour(config, LEADERBOARD_COLOUR),
        )
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @group.command(name="cancel", description="Cancel an LOA request (yours or any if Mod Manager)")
    @app_commands.describe(loa_id="LOA request ID to cancel")
    async def loa_cancel_cmd(
        interaction: discord.Interaction,
        loa_id: app_commands.Range[int, 1],
    ) -> None:
        assert interaction.guild is not None
        config = bot.config_store.get(interaction.guild.id)
        existing = await bot.db.run(bot.db.get_loa, int(loa_id))
        if existing is None or int(existing["guild_id"]) != interaction.guild.id:
            await interaction.response.send_message(
                f"{em('failure', '❌')} LOA request **#{loa_id}** was not found.",
                ephemeral=True,
            )
            return

        is_self = int(existing["user_id"]) == interaction.user.id
        if not is_self and not is_mod_manager(interaction.user, config, bot=bot):
            await interaction.response.send_message(
                f"{em('failure', '❌')} Only the requester or a Mod Manager can cancel this LOA.",
                ephemeral=True,
            )
            return

        await bot.db.run(
            bot.db.update_loa_status,
            int(loa_id),
            "cancelled",
            reviewer_id=interaction.user.id,
        )
        member = interaction.guild.get_member(int(existing["user_id"]))
        if member is not None:
            nick = getattr(member, "nick", None) or ""
            if nick.startswith("[LOA] "):
                try:
                    await member.edit(
                        nick=nick[len("[LOA] "):] or None,
                        reason=f"LOA #{loa_id} cancelled",
                    )
                except discord.HTTPException:
                    pass

        await interaction.response.send_message(
            f"{em('checkmark', '✅')} Cancelled LOA request **#{loa_id}**.",
            ephemeral=True,
        )

    return group
