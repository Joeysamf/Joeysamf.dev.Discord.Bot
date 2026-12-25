"""Birb-style Staff Management module: promotions, demotions, and infractions."""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

import discord
from discord import app_commands

from erlc_bot.config import resolve_embed_colour
from erlc_bot.emojis import em
from erlc_bot.utils import is_bot_owner, resolve_text_channel, safe_http_url

if TYPE_CHECKING:
    from erlc_bot.config import GuildConfig
    from erlc_bot.main import ErlcBot

logger = logging.getLogger(__name__)

INFRACTION_TYPES: tuple[str, ...] = (
    "Notice",
    "Warning",
    "Strike",
    "Suspension",
    "Termination",
)

PROMOTION_COLOUR = discord.Colour.from_rgb(46, 204, 113)
DEMOTION_COLOUR = discord.Colour.from_rgb(230, 126, 34)
HISTORY_COLOUR = discord.Colour.from_rgb(88, 101, 242)

INFRACTION_COLOURS: dict[str, discord.Colour] = {
    "Notice": discord.Colour.from_rgb(52, 152, 219),
    "Warning": discord.Colour.from_rgb(241, 196, 15),
    "Strike": discord.Colour.from_rgb(230, 126, 34),
    "Suspension": discord.Colour.from_rgb(231, 76, 60),
    "Termination": discord.Colour.from_rgb(153, 45, 34),
}

_INFRACTION_TYPE_LOOKUP: dict[str, str] = {t.lower(): t for t in INFRACTION_TYPES}

MAX_REASON_LENGTH = 1000
MAX_NOTES_LENGTH = 1000
MAX_FIELD_LENGTH = 1024

__all__ = [
    "DEMOTION_COLOUR",
    "HISTORY_COLOUR",
    "INFRACTION_COLOURS",
    "INFRACTION_TYPES",
    "PROMOTION_COLOUR",
    "build_demotion_embed",
    "build_history_embed",
    "build_infraction_embed",
    "build_infraction_group",
    "build_promotion_embed",
    "get_infraction_colour",
    "is_staff_mod_manager",
    "register_staff_management_commands",
]


def _truncate(text: str, limit: int) -> str:
    cleaned = text.strip()
    if len(cleaned) <= limit:
        return cleaned
    return f"{cleaned[: max(1, limit - 3)].rstrip()}..."


def _normalize_infraction_type(action_type: str) -> str | None:
    return _INFRACTION_TYPE_LOOKUP.get(action_type.strip().lower())


def get_infraction_colour(action_type: str) -> discord.Colour:
    """Return the severity accent colour for a given infraction type."""
    canonical = _normalize_infraction_type(action_type)
    if canonical is not None:
        return INFRACTION_COLOURS[canonical]
    return INFRACTION_COLOURS["Warning"]


def _extract_id_set(value: object) -> set[int]:
    if not isinstance(value, (list, tuple, set, frozenset)):
        return set()
    return {
        item for item in value if isinstance(item, int) and not isinstance(item, bool)
    }


def _member_role_ids(member: object) -> set[int]:
    roles = getattr(member, "roles", None)
    if not isinstance(roles, (list, tuple, set)):
        return set()
    result: set[int] = set()
    for role in roles:
        rid = getattr(role, "id", None)
        if isinstance(rid, int) and not isinstance(rid, bool):
            result.add(rid)
    return result


def is_staff_mod_manager(
    member: object,
    config: GuildConfig | Any | None,
    bot: Any = None,
) -> bool:
    """Return True if ``member`` has Mod Manager authority for staff actions.

    Uses ``erlc_bot.permissions.is_mod_manager`` when available (post-V4 merge),
    and falls back to an equivalent safe ``getattr`` check so this module also
    works standalone before the core RBAC module is merged.
    """
    try:
        from erlc_bot.permissions import is_mod_manager as _core_is_mod_manager
    except ImportError:
        pass
    else:
        return bool(_core_is_mod_manager(member, config, bot=bot))

    if is_bot_owner(member, bot):
        return True

    perms = getattr(member, "guild_permissions", None)
    if perms is None:
        return False
    if bool(getattr(perms, "administrator", False)) or bool(
        getattr(perms, "manage_guild", False)
    ):
        return True

    if config is None:
        return False

    member_id = getattr(member, "id", None)
    if isinstance(member_id, int) and not isinstance(member_id, bool):
        if member_id in _extract_id_set(getattr(config, "mod_manager_user_ids", None)):
            return True

    mm_role_ids = _extract_id_set(getattr(config, "mod_manager_role_ids", None))
    if mm_role_ids and (mm_role_ids & _member_role_ids(member)):
        return True

    return False


def _is_staff_or_mod_manager(
    member: object,
    config: GuildConfig | Any | None,
    bot: Any = None,
) -> bool:
    """Return True if ``member`` is Mod Manager, ER:LC Admin/Mod, or legacy authorized staff."""
    if is_staff_mod_manager(member, config, bot=bot):
        return True

    try:
        from erlc_bot.permissions import is_erlc_mod as _core_is_erlc_mod
    except ImportError:
        pass
    else:
        return bool(_core_is_erlc_mod(member, config, bot=bot))

    if config is None:
        return False

    member_id = getattr(member, "id", None)
    if isinstance(member_id, int) and not isinstance(member_id, bool):
        staff_user_ids = _extract_id_set(getattr(config, "admin_user_ids", None)) | _extract_id_set(
            getattr(config, "mod_user_ids", None)
        )
        if member_id in staff_user_ids:
            return True

    staff_role_ids = (
        _extract_id_set(getattr(config, "admin_role_ids", None))
        | _extract_id_set(getattr(config, "mod_role_ids", None))
        | _extract_id_set(getattr(config, "allowed_role_ids", None))
    )
    if staff_role_ids and (staff_role_ids & _member_role_ids(member)):
        return True

    is_authorized = getattr(config, "is_authorized", None)
    if callable(is_authorized) and isinstance(member, discord.Member):
        return bool(is_authorized(member))

    return False


def _resolve_avatar_url(user: object) -> str | None:
    avatar = getattr(user, "display_avatar", None)
    url = getattr(avatar, "url", None)
    if url:
        return safe_http_url(str(url))
    return None


def _resolve_guild_icon_url(guild: discord.Guild | None) -> str | None:
    if guild is None:
        return None
    icon = getattr(guild, "icon", None)
    url = getattr(icon, "url", None)
    if url:
        return safe_http_url(str(url))
    return None


def _format_user_label(user: discord.abc.User | Any) -> str:
    mention = getattr(user, "mention", None)
    uid = getattr(user, "id", None)
    if mention and uid is not None:
        return f"{mention} (`{uid}`)"
    if mention:
        return str(mention)
    return str(user)


def _format_timestamp(value: object, style: str = "d") -> str:
    if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0:
        return f"<t:{int(value)}:{style}>"
    if isinstance(value, str) and value.strip():
        try:
            numeric = float(value.strip())
            if numeric > 0:
                return f"<t:{int(numeric)}:{style}>"
        except ValueError:
            try:
                parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
                return f"<t:{int(parsed.timestamp())}:{style}>"
            except ValueError:
                return value.strip()
    return "Unknown date"


def _is_voided_record(record: dict[str, Any]) -> bool:
    if bool(record.get("voided")):
        return True
    if record.get("voided_at") is not None:
        return True
    if record.get("voided_by") is not None:
        return True
    return False


def _check_license_access(
    bot: Any,
    interaction: discord.Interaction,
) -> str | None:
    """Return a denial reason if the guild fails a configured license check."""
    if interaction.guild is None:
        return "This command can only be used inside a server."
    license_gate = getattr(bot, "license", None)
    if license_gate is not None and not is_bot_owner(interaction.user, bot):
        checker = getattr(license_gate, "check_guild_access", None)
        if callable(checker):
            decision = checker(interaction.guild.id, feature="staff_management")
            if not getattr(decision, "allowed", True):
                return str(
                    getattr(
                        decision,
                        "reason",
                        "This server does not have access to Staff Management.",
                    )
                )
    return None


def _resolve_output_channel(
    bot: Any,
    guild: discord.Guild,
    fallback_channel: Any,
    *channel_ids: int | None,
) -> Any | None:
    """Resolve the first valid configured channel ID, falling back to ``fallback_channel``."""
    for channel_id in channel_ids:
        resolved = resolve_text_channel(guild, channel_id, bot=bot)
        if resolved is not None:
            return resolved
    if (
        fallback_channel is not None
        and hasattr(fallback_channel, "send")
        and not isinstance(
            fallback_channel, (discord.CategoryChannel, discord.ForumChannel)
        )
    ):
        return fallback_channel
    return None


def _format_joined_lines(lines: list[str], *, limit: int = MAX_FIELD_LENGTH) -> str:
    """Join lines without exceeding Discord's 1024-character field limit."""
    if not lines:
        return "None"
    kept: list[str] = []
    total = 0
    for idx, line in enumerate(lines):
        remaining = len(lines) - idx
        suffix = f"\n...and {remaining} more"
        add_len = len(line) + (1 if kept else 0)
        if total + add_len > limit:
            if not kept:
                return _truncate(line, limit)
            if total + len(suffix) <= limit:
                kept.append(f"...and {remaining} more")
            else:
                while kept and sum(len(x) for x in kept) + len(kept) + len(suffix) > limit:
                    kept.pop()
                    remaining += 1
                    suffix = f"\n...and {remaining} more"
                if kept:
                    kept.append(f"...and {remaining} more")
                else:
                    return _truncate(line, limit)
            break
        kept.append(line)
        total += add_len
    return "\n".join(kept)


# ----------------------------------------------------------------------
# Clean Birb-style Embed Builders (NO custom emojis in titles/footers!)
# ----------------------------------------------------------------------


def build_promotion_embed(
    guild: discord.Guild | None,
    target: discord.abc.User | Any,
    issuer: discord.abc.User | Any,
    *,
    old_role: discord.Role | None = None,
    new_role: discord.Role | Any,
    reason: str,
    case_number: int,
    config: GuildConfig | None = None,
) -> discord.Embed:
    """Build a Birb-style Staff Promotion embed."""
    guild_name = getattr(guild, "name", None) or "Staff Management"
    embed = discord.Embed(
        title="Staff Promotion",
        colour=resolve_embed_colour(config, PROMOTION_COLOUR),
        timestamp=datetime.now(timezone.utc),
    )

    avatar_url = _resolve_avatar_url(target)
    if avatar_url:
        embed.set_thumbnail(url=avatar_url)

    embed.add_field(
        name="Staff Member",
        value=_format_user_label(target),
        inline=True,
    )
    embed.add_field(
        name="New Rank",
        value=getattr(new_role, "mention", str(new_role)),
        inline=True,
    )
    if old_role is not None:
        embed.add_field(
            name="Previous Rank",
            value=getattr(old_role, "mention", str(old_role)),
            inline=True,
        )
    embed.add_field(
        name="Reason",
        value=_truncate(reason or "No reason provided.", MAX_REASON_LENGTH),
        inline=False,
    )
    embed.add_field(
        name="Issued By",
        value=_format_user_label(issuer),
        inline=True,
    )
    embed.set_footer(
        text=f"{guild_name} • Case #{case_number}",
        icon_url=_resolve_guild_icon_url(guild),
    )
    return embed


def build_demotion_embed(
    guild: discord.Guild | None,
    target: discord.abc.User | Any,
    issuer: discord.abc.User | Any,
    *,
    old_role: discord.Role | None = None,
    new_role: discord.Role | None = None,
    reason: str,
    case_number: int,
    config: GuildConfig | None = None,
) -> discord.Embed:
    """Build a Birb-style Staff Demotion embed."""
    guild_name = getattr(guild, "name", None) or "Staff Management"
    embed = discord.Embed(
        title="Staff Demotion",
        colour=resolve_embed_colour(config, DEMOTION_COLOUR),
        timestamp=datetime.now(timezone.utc),
    )

    avatar_url = _resolve_avatar_url(target)
    if avatar_url:
        embed.set_thumbnail(url=avatar_url)

    embed.add_field(
        name="Staff Member",
        value=_format_user_label(target),
        inline=True,
    )
    embed.add_field(
        name="Previous Rank",
        value=getattr(old_role, "mention", str(old_role))
        if old_role is not None
        else "Not specified",
        inline=True,
    )
    embed.add_field(
        name="New Rank",
        value=getattr(new_role, "mention", str(new_role))
        if new_role is not None
        else "None",
        inline=True,
    )
    embed.add_field(
        name="Reason",
        value=_truncate(reason or "No reason provided.", MAX_REASON_LENGTH),
        inline=False,
    )
    embed.add_field(
        name="Issued By",
        value=_format_user_label(issuer),
        inline=True,
    )
    embed.set_footer(
        text=f"{guild_name} • Case #{case_number}",
        icon_url=_resolve_guild_icon_url(guild),
    )
    return embed


def build_infraction_embed(
    guild: discord.Guild | None,
    target: discord.abc.User | Any,
    issuer: discord.abc.User | Any,
    *,
    action_type: str,
    reason: str,
    notes: str | None = None,
    case_number: int,
    config: GuildConfig | None = None,
) -> discord.Embed:
    """Build a Birb-style Staff Infraction embed coloured by severity."""
    canonical_type = _normalize_infraction_type(action_type) or action_type.strip() or "Warning"
    guild_name = getattr(guild, "name", None) or "Staff Management"
    embed = discord.Embed(
        title=f"Staff Infraction — {canonical_type}",
        colour=resolve_embed_colour(config, get_infraction_colour(canonical_type)),
        timestamp=datetime.now(timezone.utc),
    )

    avatar_url = _resolve_avatar_url(target)
    if avatar_url:
        embed.set_thumbnail(url=avatar_url)

    embed.add_field(
        name="Staff Member",
        value=_format_user_label(target),
        inline=True,
    )
    embed.add_field(
        name="Infraction Type",
        value=canonical_type,
        inline=True,
    )
    embed.add_field(
        name="Reason",
        value=_truncate(reason or "No reason provided.", MAX_REASON_LENGTH),
        inline=False,
    )
    cleaned_notes = (notes or "").strip()
    if cleaned_notes:
        embed.add_field(
            name="Notes",
            value=_truncate(cleaned_notes, MAX_NOTES_LENGTH),
            inline=False,
        )
    embed.add_field(
        name="Issued By",
        value=_format_user_label(issuer),
        inline=True,
    )
    embed.set_footer(
        text=f"{guild_name} • Case #{case_number}",
        icon_url=_resolve_guild_icon_url(guild),
    )
    return embed


def build_history_embed(
    guild: discord.Guild | None,
    target: discord.abc.User | Any,
    *,
    infractions: list[dict[str, Any]],
    rank_changes: list[dict[str, Any]],
    include_voided: bool = True,
    config: GuildConfig | None = None,
) -> discord.Embed:
    """Build a clean Staff Record embed combining infractions and rank changes."""
    guild_name = getattr(guild, "name", None) or "Staff Management"
    active_infractions = sum(1 for row in infractions if not _is_voided_record(row))
    voided_infractions = len(infractions) - active_infractions

    summary_parts = [
        f"Active Infractions: **{active_infractions}**",
        f"Rank Changes: **{len(rank_changes)}**",
    ]
    if include_voided and voided_infractions:
        summary_parts.insert(1, f"Voided: **{voided_infractions}**")

    embed = discord.Embed(
        title="Staff Record",
        description=(
            f"Staff history for {_format_user_label(target)}\n"
            + " • ".join(summary_parts)
        ),
        colour=resolve_embed_colour(config, HISTORY_COLOUR),
        timestamp=datetime.now(timezone.utc),
    )

    avatar_url = _resolve_avatar_url(target)
    if avatar_url:
        embed.set_thumbnail(url=avatar_url)

    infraction_lines: list[str] = []
    for row in infractions:
        case_num = row.get("case_number") or row.get("id") or "?"
        action_type = str(row.get("action_type") or "Infraction")
        reason = _truncate(str(row.get("reason") or "No reason provided."), 140)
        ts = _format_timestamp(row.get("created_at") or row.get("timestamp"), "d")
        voided = _is_voided_record(row)
        if voided:
            void_reason = str(row.get("void_reason") or "").strip()
            void_suffix = f" ({_truncate(void_reason, 60)})" if void_reason else ""
            infraction_lines.append(
                f"`[VOIDED]` ~~Case #{case_num} • **{action_type}**~~ ({ts}) — {reason}{void_suffix}"
            )
        else:
            infraction_lines.append(
                f"• **Case #{case_num}** • **{action_type}** ({ts}) — {reason}"
            )

    rank_lines: list[str] = []
    for row in rank_changes:
        case_num = row.get("case_number") or row.get("id") or "?"
        raw_type = str(row.get("change_type") or "rank change").strip().lower()
        if raw_type == "promotion":
            badge = "⬆️ Promotion"
        elif raw_type == "demotion":
            badge = "⬇️ Demotion"
        else:
            badge = raw_type.title()
        old_rid = row.get("old_role_id")
        new_rid = row.get("new_role_id")
        role_parts: list[str] = []
        if isinstance(old_rid, int) and not isinstance(old_rid, bool):
            role_parts.append(f"<@&{old_rid}>")
        if isinstance(new_rid, int) and not isinstance(new_rid, bool):
            if role_parts:
                role_parts.append(f"→ <@&{new_rid}>")
            else:
                role_parts.append(f"<@&{new_rid}>")
        role_text = f" ({' '.join(role_parts)})" if role_parts else ""
        reason = _truncate(str(row.get("reason") or "No reason provided."), 140)
        ts = _format_timestamp(row.get("created_at") or row.get("timestamp"), "d")
        rank_lines.append(
            f"• **Case #{case_num}** • **{badge}**{role_text} ({ts}) — {reason}"
        )

    embed.add_field(
        name=f"Infractions ({len(infractions)})",
        value=_format_joined_lines(infraction_lines)
        if infraction_lines
        else "No infractions on record.",
        inline=False,
    )
    embed.add_field(
        name=f"Rank Changes ({len(rank_changes)})",
        value=_format_joined_lines(rank_lines)
        if rank_lines
        else "No promotions or demotions on record.",
        inline=False,
    )
    embed.set_footer(
        text=f"{guild_name} • Staff Management",
        icon_url=_resolve_guild_icon_url(guild),
    )
    return embed


# ----------------------------------------------------------------------
# DB Bridge Helpers (compatible before & after core-schema merges)
# ----------------------------------------------------------------------


async def _db_create_infraction(
    bot: ErlcBot,
    guild_id: int,
    target_user_id: int,
    issuer_user_id: int,
    action_type: str,
    reason: str,
    *,
    notes: str | None = None,
) -> dict[str, Any]:
    db: Any = bot.db
    result: dict[str, Any] = await db.run(
        db.create_infraction,
        guild_id,
        target_user_id,
        issuer_user_id,
        action_type,
        reason,
        notes=notes,
    )
    return result


async def _db_list_infractions(
    bot: ErlcBot,
    guild_id: int,
    *,
    target_user_id: int | None = None,
    include_voided: bool = True,
    limit: int = 25,
) -> list[dict[str, Any]]:
    db: Any = bot.db
    result: list[dict[str, Any]] = await db.run(
        db.list_infractions,
        guild_id,
        target_user_id=target_user_id,
        include_voided=include_voided,
        limit=limit,
    )
    return result


async def _db_void_infraction(
    bot: ErlcBot,
    guild_id: int,
    case_number: int,
    voided_by: int,
    *,
    void_reason: str | None = None,
) -> dict[str, Any] | None:
    db: Any = bot.db
    result: dict[str, Any] | None = await db.run(
        db.void_infraction,
        guild_id,
        case_number,
        voided_by,
        void_reason=void_reason,
    )
    return result


async def _db_create_rank_change(
    bot: ErlcBot,
    guild_id: int,
    target_user_id: int,
    issuer_user_id: int,
    change_type: str,
    old_role_id: int | None,
    new_role_id: int | None,
    reason: str,
) -> dict[str, Any]:
    db: Any = bot.db
    result: dict[str, Any] = await db.run(
        db.create_rank_change,
        guild_id,
        target_user_id,
        issuer_user_id,
        change_type,
        old_role_id,
        new_role_id,
        reason,
    )
    return result


async def _db_list_rank_changes(
    bot: ErlcBot,
    guild_id: int,
    *,
    target_user_id: int | None = None,
    limit: int = 25,
) -> list[dict[str, Any]]:
    db: Any = bot.db
    result: list[dict[str, Any]] = await db.run(
        db.list_rank_changes,
        guild_id,
        target_user_id=target_user_id,
        limit=limit,
    )
    return result


async def _best_effort_dm(
    member: discord.Member,
    *,
    content: str,
    embed: discord.Embed,
) -> bool:
    try:
        await member.send(content=content, embed=embed)
        return True
    except (discord.Forbidden, discord.HTTPException):
        return False


# ----------------------------------------------------------------------
# Slash Commands
# ----------------------------------------------------------------------


def build_infraction_group(bot: ErlcBot) -> app_commands.Group:
    """Build the ``/infraction`` slash command group."""
    group = app_commands.Group(
        name="infraction",
        description="Issue, inspect, and void staff infractions",
        guild_only=True,
    )

    @group.command(name="issue", description="Issue a staff infraction to a member")
    @app_commands.choices(
        infraction_type=[
            app_commands.Choice(name=kind, value=kind) for kind in INFRACTION_TYPES
        ]
    )
    @app_commands.describe(
        member="Staff member receiving the infraction",
        infraction_type="Severity level of the infraction",
        reason="Reason for issuing this infraction",
        notes="Optional additional notes or evidence details",
        expires_in_days="Optional number of days until this infraction expires (1-365)",
    )
    async def infraction_issue_cmd(
        interaction: discord.Interaction,
        member: discord.Member,
        infraction_type: str,
        reason: str,
        notes: str | None = None,
        expires_in_days: app_commands.Range[int, 1, 365] | None = None,
    ) -> None:
        if interaction.guild is None:
            await interaction.response.send_message(
                f"{em('failure', '❌')} This command can only be used inside a server.",
                ephemeral=True,
            )
            return

        license_error = _check_license_access(bot, interaction)
        if license_error is not None:
            await interaction.response.send_message(license_error, ephemeral=True)
            return

        config = bot.config_store.get(interaction.guild.id)
        if not is_staff_mod_manager(interaction.user, config, bot=bot):
            await interaction.response.send_message(
                f"{em('failure', '❌')} Only Mod Managers or server administrators can issue staff infractions.",
                ephemeral=True,
            )
            return

        if getattr(member, "bot", False):
            await interaction.response.send_message(
                f"{em('failure', '❌')} You cannot issue an infraction to a bot account.",
                ephemeral=True,
            )
            return

        canonical_type = _normalize_infraction_type(infraction_type)
        if canonical_type is None:
            await interaction.response.send_message(
                f"{em('failure', '❌')} Invalid infraction type. Choose from: {', '.join(INFRACTION_TYPES)}.",
                ephemeral=True,
            )
            return

        cleaned_reason = _truncate(reason, MAX_REASON_LENGTH)
        if not cleaned_reason:
            await interaction.response.send_message(
                f"{em('failure', '❌')} Please provide a reason for this infraction.",
                ephemeral=True,
            )
            return

        cleaned_notes = _truncate(notes, MAX_NOTES_LENGTH) if notes and notes.strip() else None

        await interaction.response.defer(ephemeral=True, thinking=True)

        from erlc_bot.staff_apps import (
            count_active_infractions,
            create_infraction_with_expiry,
            maybe_post_strike_escalation,
        )

        if hasattr(bot.db, "_conn") and hasattr(bot.db, "_lock"):
            record = await bot.db.run(
                create_infraction_with_expiry,
                bot.db,
                interaction.guild.id,
                member.id,
                interaction.user.id,
                canonical_type,
                cleaned_reason,
                notes=cleaned_notes,
                expires_in_days=expires_in_days,
            )
        else:
            record = await _db_create_infraction(
                bot,
                interaction.guild.id,
                member.id,
                interaction.user.id,
                canonical_type,
                cleaned_reason,
                notes=cleaned_notes,
            )
        case_number = int(record.get("case_number") or 1)

        embed = build_infraction_embed(
            interaction.guild,
            member,
            interaction.user,
            action_type=canonical_type,
            reason=cleaned_reason,
            notes=cleaned_notes,
            case_number=case_number,
            config=config,
        )
        expires_at = record.get("expires_at")
        if isinstance(expires_at, (int, float)) and expires_at > 0:
            embed.add_field(
                name="Expires",
                value=f"<t:{int(expires_at)}:D> (<t:{int(expires_at)}:R>)",
                inline=True,
            )

        infraction_channel_id = (
            getattr(config, "staff_infractions_channel_id", None)
            if config is not None
            else None
        )
        target_channel = _resolve_output_channel(
            bot,
            interaction.guild,
            interaction.channel,
            infraction_channel_id,
        )

        sent_msg: Any = None
        post_note: str | None = None
        if target_channel is not None:
            try:
                sent_msg = await target_channel.send(
                    content=member.mention,
                    embed=embed,
                    allowed_mentions=discord.AllowedMentions(
                        users=True, roles=False, everyone=False
                    ),
                )
            except discord.HTTPException as exc:
                logger.warning(
                    "Could not post infraction Case #%s in guild %s: %s",
                    case_number,
                    interaction.guild.id,
                    exc,
                )
                post_note = "Could not post the infraction log in the target channel (check channel permissions)."
        else:
            post_note = "No sendable channel was available to post the infraction log."

        guild_name = getattr(interaction.guild, "name", "your server")
        dm_sent = await _best_effort_dm(
            member,
            content=f"You have received a **{canonical_type}** infraction in **{guild_name}** (Case #{case_number}).",
            embed=embed,
        )

        try:
            if hasattr(bot.db, "_conn") and hasattr(bot.db, "_lock"):
                active_count = await bot.db.run(
                    count_active_infractions,
                    bot.db,
                    interaction.guild.id,
                    member.id,
                )
            else:
                active_rows = await _db_list_infractions(
                    bot,
                    interaction.guild.id,
                    target_user_id=member.id,
                    include_voided=False,
                    limit=100,
                )
                active_count = len(active_rows)
            await maybe_post_strike_escalation(
                bot,
                interaction.guild,
                config,
                member,
                active_count,
                record,
            )
        except Exception:
            logger.debug(
                "Could not evaluate infraction escalation for guild %s",
                interaction.guild.id,
                exc_info=True,
            )

        lines = [
            f"{em('thumbsup', '✅')} Issued **{canonical_type}** to {member.mention} (**Case #{case_number}**)."
        ]
        jump_url = getattr(sent_msg, "jump_url", None)
        if jump_url:
            channel_mention = getattr(target_channel, "mention", "the log channel")
            lines.append(f"Logged in {channel_mention}: [View Message]({jump_url})")
        if post_note:
            lines.append(f"⚠️ {post_note}")
        if not dm_sent:
            lines.append("ℹ️ Could not DM the member (their DMs may be closed).")

        await interaction.followup.send("\n".join(lines), ephemeral=True)

    @group.command(
        name="history",
        description="View infractions and rank changes for a staff member",
    )
    @app_commands.describe(
        member="Staff member to look up",
        include_voided="Whether to include voided infractions (default: True)",
    )
    async def infraction_history_cmd(
        interaction: discord.Interaction,
        member: discord.Member,
        include_voided: bool = True,
    ) -> None:
        if interaction.guild is None:
            await interaction.response.send_message(
                f"{em('failure', '❌')} This command can only be used inside a server.",
                ephemeral=True,
            )
            return

        license_error = _check_license_access(bot, interaction)
        if license_error is not None:
            await interaction.response.send_message(license_error, ephemeral=True)
            return

        config = bot.config_store.get(interaction.guild.id)
        is_self = interaction.user.id == member.id
        if not is_self and not _is_staff_or_mod_manager(
            interaction.user, config, bot=bot
        ):
            await interaction.response.send_message(
                f"{em('failure', '❌')} You can only view your own staff record unless you are staff or a Mod Manager.",
                ephemeral=True,
            )
            return

        infractions = await _db_list_infractions(
            bot,
            interaction.guild.id,
            target_user_id=member.id,
            include_voided=include_voided,
            limit=25,
        )
        rank_changes = await _db_list_rank_changes(
            bot,
            interaction.guild.id,
            target_user_id=member.id,
            limit=25,
        )

        embed = build_history_embed(
            interaction.guild,
            member,
            infractions=infractions,
            rank_changes=rank_changes,
            include_voided=include_voided,
            config=config,
        )
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @group.command(name="void", description="Void an existing staff infraction by case number")
    @app_commands.describe(
        case_number="Case number of the infraction to void",
        reason="Optional reason for voiding the infraction",
    )
    async def infraction_void_cmd(
        interaction: discord.Interaction,
        case_number: app_commands.Range[int, 1],
        reason: str | None = None,
    ) -> None:
        if interaction.guild is None:
            await interaction.response.send_message(
                f"{em('failure', '❌')} This command can only be used inside a server.",
                ephemeral=True,
            )
            return

        license_error = _check_license_access(bot, interaction)
        if license_error is not None:
            await interaction.response.send_message(license_error, ephemeral=True)
            return

        config = bot.config_store.get(interaction.guild.id)
        if not is_staff_mod_manager(interaction.user, config, bot=bot):
            await interaction.response.send_message(
                f"{em('failure', '❌')} Only Mod Managers or server administrators can void infractions.",
                ephemeral=True,
            )
            return

        if case_number < 1:
            await interaction.response.send_message(
                f"{em('failure', '❌')} Case number must be a positive integer.",
                ephemeral=True,
            )
            return

        cleaned_reason = _truncate(reason, MAX_REASON_LENGTH) if reason and reason.strip() else None
        voided = await _db_void_infraction(
            bot,
            interaction.guild.id,
            case_number,
            interaction.user.id,
            void_reason=cleaned_reason,
        )
        if voided is None:
            await interaction.response.send_message(
                f"{em('failure', '❌')} Infraction **Case #{case_number}** was not found or is already voided.",
                ephemeral=True,
            )
            return

        target_id = voided.get("target_user_id")
        action_type = voided.get("action_type") or "Infraction"
        target_part = f" for <@{target_id}>" if isinstance(target_id, int) else ""
        reason_part = f"\nReason: {cleaned_reason}" if cleaned_reason else ""
        await interaction.response.send_message(
            f"{em('thumbsup', '✅')} Voided **{action_type}** **Case #{case_number}**{target_part}.{reason_part}",
            ephemeral=True,
        )

    return group


def register_staff_management_commands(bot: ErlcBot) -> None:
    """Register ``/promote``, ``/demote``, and ``/infraction`` commands on ``bot.tree``."""

    @bot.tree.command(
        name="promote",
        description="Promote a staff member, update their roles, and log the promotion",
    )
    @app_commands.describe(
        member="Staff member to promote",
        new_role="New staff rank role to assign",
        reason="Reason for the promotion",
        old_role="Optional previous rank role to remove",
    )
    @app_commands.guild_only()
    async def promote_cmd(
        interaction: discord.Interaction,
        member: discord.Member,
        new_role: discord.Role,
        reason: str,
        old_role: discord.Role | None = None,
    ) -> None:
        if interaction.guild is None:
            await interaction.response.send_message(
                f"{em('failure', '❌')} This command can only be used inside a server.",
                ephemeral=True,
            )
            return

        license_error = _check_license_access(bot, interaction)
        if license_error is not None:
            await interaction.response.send_message(license_error, ephemeral=True)
            return

        config = bot.config_store.get(interaction.guild.id)
        if not is_staff_mod_manager(interaction.user, config, bot=bot):
            await interaction.response.send_message(
                f"{em('failure', '❌')} Only Mod Managers or server administrators can promote staff members.",
                ephemeral=True,
            )
            return

        if getattr(member, "bot", False):
            await interaction.response.send_message(
                f"{em('failure', '❌')} You cannot promote a bot account.",
                ephemeral=True,
            )
            return

        cleaned_reason = _truncate(reason, MAX_REASON_LENGTH)
        if not cleaned_reason:
            await interaction.response.send_message(
                f"{em('failure', '❌')} Please provide a reason for this promotion.",
                ephemeral=True,
            )
            return

        await interaction.response.defer(ephemeral=True, thinking=True)

        role_notes: list[str] = []
        audit_reason = f"Promoted by {interaction.user}: {cleaned_reason[:200]}"
        try:
            await member.add_roles(new_role, reason=audit_reason)
        except discord.Forbidden:
            role_notes.append(
                f"Could not add {new_role.mention} (missing permissions or role hierarchy)."
            )
        except discord.HTTPException as exc:
            logger.warning(
                "Failed adding promotion role %s to %s in guild %s: %s",
                new_role.id,
                member.id,
                interaction.guild.id,
                exc,
            )
            role_notes.append(f"Failed to add {new_role.mention} due to a Discord API error.")

        if old_role is not None and old_role.id != new_role.id:
            try:
                await member.remove_roles(old_role, reason=audit_reason)
            except discord.Forbidden:
                role_notes.append(
                    f"Could not remove {old_role.mention} (missing permissions or role hierarchy)."
                )
            except discord.HTTPException as exc:
                logger.warning(
                    "Failed removing old role %s from %s in guild %s: %s",
                    old_role.id,
                    member.id,
                    interaction.guild.id,
                    exc,
                )
                role_notes.append(
                    f"Failed to remove {old_role.mention} due to a Discord API error."
                )

        record = await _db_create_rank_change(
            bot,
            interaction.guild.id,
            member.id,
            interaction.user.id,
            "promotion",
            old_role.id if old_role is not None else None,
            new_role.id,
            cleaned_reason,
        )
        case_number = int(record.get("case_number") or 1)

        embed = build_promotion_embed(
            interaction.guild,
            member,
            interaction.user,
            old_role=old_role,
            new_role=new_role,
            reason=cleaned_reason,
            case_number=case_number,
            config=config,
        )

        promo_channel_id = (
            getattr(config, "staff_promotions_channel_id", None)
            if config is not None
            else None
        )
        target_channel = _resolve_output_channel(
            bot,
            interaction.guild,
            interaction.channel,
            promo_channel_id,
        )

        sent_msg: Any = None
        post_note: str | None = None
        if target_channel is not None:
            try:
                sent_msg = await target_channel.send(
                    content=member.mention,
                    embed=embed,
                    allowed_mentions=discord.AllowedMentions(
                        users=True, roles=False, everyone=False
                    ),
                )
            except discord.HTTPException as exc:
                logger.warning(
                    "Could not post promotion Case #%s in guild %s: %s",
                    case_number,
                    interaction.guild.id,
                    exc,
                )
                post_note = "Could not post the promotion announcement in the target channel."
        else:
            post_note = "No sendable channel was available to post the promotion announcement."

        guild_name = getattr(interaction.guild, "name", "your server")
        dm_sent = await _best_effort_dm(
            member,
            content=(
                f"Congratulations! You have been promoted to **{new_role.name}** "
                f"in **{guild_name}** (Case #{case_number})."
            ),
            embed=embed,
        )

        lines = [
            f"{em('thumbsup', '✅')} Promoted {member.mention} to {new_role.mention} (**Case #{case_number}**)."
        ]
        jump_url = getattr(sent_msg, "jump_url", None)
        if jump_url:
            channel_mention = getattr(target_channel, "mention", "the promotions channel")
            lines.append(f"Announcement posted in {channel_mention}: [View Message]({jump_url})")
        for note in role_notes:
            lines.append(f"⚠️ {note}")
        if post_note:
            lines.append(f"⚠️ {post_note}")
        if not dm_sent:
            lines.append("ℹ️ Could not DM the member (their DMs may be closed).")

        await interaction.followup.send("\n".join(lines), ephemeral=True)

    @bot.tree.command(
        name="demote",
        description="Demote a staff member, update their roles, and log the demotion",
    )
    @app_commands.describe(
        member="Staff member to demote",
        reason="Reason for the demotion",
        old_role="Optional previous rank role to remove",
        new_role="Optional new rank role to assign",
    )
    @app_commands.guild_only()
    async def demote_cmd(
        interaction: discord.Interaction,
        member: discord.Member,
        reason: str,
        old_role: discord.Role | None = None,
        new_role: discord.Role | None = None,
    ) -> None:
        if interaction.guild is None:
            await interaction.response.send_message(
                f"{em('failure', '❌')} This command can only be used inside a server.",
                ephemeral=True,
            )
            return

        license_error = _check_license_access(bot, interaction)
        if license_error is not None:
            await interaction.response.send_message(license_error, ephemeral=True)
            return

        config = bot.config_store.get(interaction.guild.id)
        if not is_staff_mod_manager(interaction.user, config, bot=bot):
            await interaction.response.send_message(
                f"{em('failure', '❌')} Only Mod Managers or server administrators can demote staff members.",
                ephemeral=True,
            )
            return

        if getattr(member, "bot", False):
            await interaction.response.send_message(
                f"{em('failure', '❌')} You cannot demote a bot account.",
                ephemeral=True,
            )
            return

        cleaned_reason = _truncate(reason, MAX_REASON_LENGTH)
        if not cleaned_reason:
            await interaction.response.send_message(
                f"{em('failure', '❌')} Please provide a reason for this demotion.",
                ephemeral=True,
            )
            return

        await interaction.response.defer(ephemeral=True, thinking=True)

        role_notes: list[str] = []
        audit_reason = f"Demoted by {interaction.user}: {cleaned_reason[:200]}"
        if old_role is not None:
            try:
                await member.remove_roles(old_role, reason=audit_reason)
            except discord.Forbidden:
                role_notes.append(
                    f"Could not remove {old_role.mention} (missing permissions or role hierarchy)."
                )
            except discord.HTTPException as exc:
                logger.warning(
                    "Failed removing old role %s from %s in guild %s: %s",
                    old_role.id,
                    member.id,
                    interaction.guild.id,
                    exc,
                )
                role_notes.append(
                    f"Failed to remove {old_role.mention} due to a Discord API error."
                )

        if new_role is not None and (old_role is None or new_role.id != old_role.id):
            try:
                await member.add_roles(new_role, reason=audit_reason)
            except discord.Forbidden:
                role_notes.append(
                    f"Could not add {new_role.mention} (missing permissions or role hierarchy)."
                )
            except discord.HTTPException as exc:
                logger.warning(
                    "Failed adding demotion role %s to %s in guild %s: %s",
                    new_role.id,
                    member.id,
                    interaction.guild.id,
                    exc,
                )
                role_notes.append(
                    f"Failed to add {new_role.mention} due to a Discord API error."
                )

        record = await _db_create_rank_change(
            bot,
            interaction.guild.id,
            member.id,
            interaction.user.id,
            "demotion",
            old_role.id if old_role is not None else None,
            new_role.id if new_role is not None else None,
            cleaned_reason,
        )
        case_number = int(record.get("case_number") or 1)

        embed = build_demotion_embed(
            interaction.guild,
            member,
            interaction.user,
            old_role=old_role,
            new_role=new_role,
            reason=cleaned_reason,
            case_number=case_number,
            config=config,
        )

        promo_channel_id = (
            getattr(config, "staff_promotions_channel_id", None)
            if config is not None
            else None
        )
        infraction_channel_id = (
            getattr(config, "staff_infractions_channel_id", None)
            if config is not None
            else None
        )
        target_channel = _resolve_output_channel(
            bot,
            interaction.guild,
            interaction.channel,
            infraction_channel_id,
            promo_channel_id,
        )

        sent_msg: Any = None
        post_note: str | None = None
        if target_channel is not None:
            try:
                sent_msg = await target_channel.send(
                    content=member.mention,
                    embed=embed,
                    allowed_mentions=discord.AllowedMentions(
                        users=True, roles=False, everyone=False
                    ),
                )
            except discord.HTTPException as exc:
                logger.warning(
                    "Could not post demotion Case #%s in guild %s: %s",
                    case_number,
                    interaction.guild.id,
                    exc,
                )
                post_note = "Could not post the demotion log in the target channel."
        else:
            post_note = "No sendable channel was available to post the demotion log."

        guild_name = getattr(interaction.guild, "name", "your server")
        dm_sent = await _best_effort_dm(
            member,
            content=f"Your staff rank has been updated (demotion) in **{guild_name}** (Case #{case_number}).",
            embed=embed,
        )

        rank_summary = f" to {new_role.mention}" if new_role is not None else ""
        lines = [
            f"{em('thumbsup', '✅')} Demoted {member.mention}{rank_summary} (**Case #{case_number}**)."
        ]
        jump_url = getattr(sent_msg, "jump_url", None)
        if jump_url:
            channel_mention = getattr(target_channel, "mention", "the log channel")
            lines.append(f"Logged in {channel_mention}: [View Message]({jump_url})")
        for note in role_notes:
            lines.append(f"⚠️ {note}")
        if post_note:
            lines.append(f"⚠️ {post_note}")
        if not dm_sent:
            lines.append("ℹ️ Could not DM the member (their DMs may be closed).")

        await interaction.followup.send("\n".join(lines), ephemeral=True)

    bot.tree.add_command(build_infraction_group(bot))
