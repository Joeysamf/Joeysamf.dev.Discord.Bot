from __future__ import annotations

import asyncio
import logging
import re
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

import discord
from discord import app_commands, ui

from erlc_bot.config import GuildConfig
from erlc_bot.transcripts import build_transcript_url
from erlc_bot.views import is_valid_http_url

if TYPE_CHECKING:
    from erlc_bot.main import ErlcBot

logger = logging.getLogger(__name__)

TICKET_ACCENT_COLOUR = discord.Colour.from_rgb(235, 88, 22)

_TICKET_OWNER_RE = re.compile(r"ticket_owner:(?P<owner_id>\d+)")
_TICKET_CATEGORY_RE = re.compile(r"category:(?P<category>[a-z0-9_]+)")
_CHANNEL_SANITIZE_RE = re.compile(r"[^a-z0-9]+")

_TICKET_CREATION_LOCKS: dict[tuple[int, int], asyncio.Lock] = defaultdict(asyncio.Lock)


@dataclass(frozen=True)
class TicketCategoryInfo:
    key: str
    short_slug: str
    label: str
    emoji: str
    description: str
    select_description: str


TICKET_CATEGORIES: dict[str, TicketCategoryInfo] = {
    "general": TicketCategoryInfo(
        key="general",
        short_slug="general",
        label="General Support",
        emoji="🏠",
        description=(
            "For in-game issues, general questions, or Discord help, "
            "and to **report players or members**."
        ),
        select_description="In-game issues, general questions, Discord help, or reports",
    ),
    "internal_affairs": TicketCategoryInfo(
        key="internal_affairs",
        short_slug="ia",
        label="Internal Affairs Support",
        emoji="🔨",
        description="For staff reports, inquiries in-game when a higher rank is needed.",
        select_description="Staff reports or inquiries requiring a higher rank",
    ),
    "executive": TicketCategoryInfo(
        key="executive",
        short_slug="exec",
        label="Executive Support",
        emoji="🛒",
        description=(
            "For store issues, senior high rank + report, purchases, perks, or affiliations. "
            "**Include** order info, usernames, and proof. Refunds and perks are reviewed "
            "**case-by-case** by SHR's."
        ),
        select_description="Store issues, SHR+ reports, purchases, perks, or affiliations",
    ),
}


def sanitize_username(username: str, fallback: str = "user") -> str:
    """Convert a Discord username into a safe lowercase channel-name segment."""
    cleaned = _CHANNEL_SANITIZE_RE.sub("-", username.lower()).strip("-")
    if not cleaned:
        cleaned = _CHANNEL_SANITIZE_RE.sub("-", fallback.lower()).strip("-") or "user"
    return cleaned[:48].rstrip("-") or "user"


def build_ticket_channel_name(category_key: str, user: discord.abc.User) -> str:
    category = TICKET_CATEGORIES.get(category_key)
    short = category.short_slug if category else sanitize_username(category_key, "support")
    raw_name = getattr(user, "name", None) or getattr(user, "display_name", None) or str(user.id)
    user_slug = sanitize_username(str(raw_name), fallback=str(user.id))
    return f"ticket-{short}-{user_slug}"[:100]


def format_ticket_topic(owner_id: int, category_key: str) -> str:
    return f"ticket_owner:{owner_id} | category:{category_key}"


def parse_ticket_topic(topic: str | None) -> tuple[int, str] | None:
    """Parse ``(owner_id, category_key)`` from a ticket channel topic, or return ``None``."""
    if not topic:
        return None
    owner_match = _TICKET_OWNER_RE.search(topic)
    if owner_match is None:
        return None
    owner_id = int(owner_match.group("owner_id"))
    cat_match = _TICKET_CATEGORY_RE.search(topic)
    category_key = cat_match.group("category") if cat_match else "general"
    return (owner_id, category_key)


def find_existing_ticket_channel(
    guild: discord.Guild, user_id: int
) -> discord.TextChannel | None:
    """Return an existing open ticket channel owned by ``user_id``, if any."""
    text_channels = getattr(guild, "text_channels", None) or []
    for channel in text_channels:
        parsed = parse_ticket_topic(getattr(channel, "topic", None))
        if parsed is not None and parsed[0] == user_id:
            return channel
    return None


def _get_category_ticket_role_ids(
    config: GuildConfig | None, category_key: str
) -> list[int]:
    """Return the configured role IDs specific to ``category_key``, if any."""
    if config is None:
        return []
    getter = getattr(config, "ticket_roles_for_category", None)
    if callable(getter):
        roles = getter(category_key)
        if isinstance(roles, list):
            return [rid for rid in roles if isinstance(rid, int) and not isinstance(rid, bool)]
    attr_map = {
        "general": "ticket_general_role_ids",
        "internal_affairs": "ticket_ia_role_ids",
        "executive": "ticket_executive_role_ids",
    }
    attr = attr_map.get(category_key)
    raw = getattr(config, attr, None) if attr else None
    if isinstance(raw, list):
        return [rid for rid in raw if isinstance(rid, int) and not isinstance(rid, bool)]
    return []


def _is_staff_authorized(
    member: discord.abc.User,
    config: GuildConfig | None,
    category_key: str | None = None,
) -> bool:
    if not isinstance(member, discord.Member):
        return False
    if bool(member.guild_permissions.manage_guild):
        return True
    if config is not None and category_key is not None:
        cat_roles = _get_category_ticket_role_ids(config, category_key)
        if cat_roles:
            return any(role.id in cat_roles for role in member.roles)
    if config is not None:
        return config.is_authorized(member)
    return False


def _resolve_server_name(
    config: GuildConfig | None,
    guild: discord.Guild | None,
    override: str | None = None,
) -> str:
    if override and override.strip():
        return override.strip()
    cfg_name = getattr(config, "server_name", None) if config is not None else None
    if isinstance(cfg_name, str) and cfg_name.strip():
        return cfg_name.strip()
    guild_name = getattr(guild, "name", None) if guild is not None else None
    if isinstance(guild_name, str) and guild_name.strip():
        return guild_name.strip()
    return "Support"


def _resolve_server_icon(
    config: GuildConfig | None,
    guild: discord.Guild | None,
    override: str | None = None,
) -> str | None:
    if is_valid_http_url(override):
        return str(override).strip()
    guild_icon = getattr(guild, "icon", None) if guild is not None else None
    guild_icon_url = getattr(guild_icon, "url", None) if guild_icon is not None else None
    if isinstance(guild_icon_url, str) and is_valid_http_url(guild_icon_url):
        return guild_icon_url.strip()
    cfg_icon = getattr(config, "game_icon_url", None) if config is not None else None
    if isinstance(cfg_icon, str) and is_valid_http_url(cfg_icon):
        return cfg_icon.strip()
    return None


def _resolve_log_channel(
    bot: ErlcBot, guild: discord.Guild, config: GuildConfig | None
) -> discord.TextChannel | None:
    if config is None:
        return None
    channel_id = getattr(config, "log_channel_id", None)
    if not isinstance(channel_id, int):
        return None
    channel = guild.get_channel(channel_id) if hasattr(guild, "get_channel") else None
    if channel is None and hasattr(bot, "get_channel"):
        channel = bot.get_channel(channel_id)
    return channel if hasattr(channel, "send") else None  # type: ignore[return-value]


def _resolve_ticket_category(
    guild: discord.Guild,
    config: GuildConfig | None,
    fallback_channel: Any,
) -> discord.CategoryChannel | None:
    category_id = getattr(config, "ticket_category_id", None) if config is not None else None
    if isinstance(category_id, int) and hasattr(guild, "get_channel"):
        configured = guild.get_channel(category_id)
        if configured is not None and (
            isinstance(configured, discord.CategoryChannel)
            or getattr(configured, "type", None) == discord.ChannelType.category
        ):
            return configured  # type: ignore[return-value]
    fallback = getattr(fallback_channel, "category", None)
    if fallback is not None and (
        isinstance(fallback, discord.CategoryChannel)
        or getattr(fallback, "type", None) == discord.ChannelType.category
    ):
        return fallback  # type: ignore[return-value]
    return None


def build_ticket_overwrites(
    guild: discord.Guild,
    creator: discord.abc.User,
    config: GuildConfig | None,
    category_key: str = "general",
) -> dict[discord.Role | discord.Member, discord.PermissionOverwrite]:
    """Build channel permission overwrites for a private support ticket."""
    overwrites: dict[discord.Role | discord.Member, discord.PermissionOverwrite] = {}

    default_role = getattr(guild, "default_role", None)
    if default_role is not None:
        overwrites[default_role] = discord.PermissionOverwrite(view_channel=False)

    overwrites[creator] = discord.PermissionOverwrite(  # type: ignore[index]
        view_channel=True,
        send_messages=True,
        read_message_history=True,
        attach_files=True,
    )

    bot_member = getattr(guild, "me", None)
    if bot_member is not None:
        overwrites[bot_member] = discord.PermissionOverwrite(
            view_channel=True,
            send_messages=True,
            manage_channels=True,
            manage_messages=True,
        )

    # Use category-specific ticket roles if configured; otherwise fall back to general staff roles
    category_role_ids = _get_category_ticket_role_ids(config, category_key)
    staff_role_ids = (
        category_role_ids
        if category_role_ids
        else (getattr(config, "allowed_role_ids", None) if config is not None else None)
    )
    if staff_role_ids and hasattr(guild, "get_role"):
        for role_id in staff_role_ids:
            role = guild.get_role(role_id)
            if role is not None:
                overwrites[role] = discord.PermissionOverwrite(
                    view_channel=True,
                    send_messages=True,
                    read_message_history=True,
                )

    return overwrites


def build_ticket_welcome_embed(
    *,
    user: discord.abc.User,
    category: TicketCategoryInfo,
    server_name: str,
    icon_url: str | None = None,
) -> discord.Embed:
    extra_hint = (
        "\n\nPlease include your **order info, usernames, and proof** so Senior High Ranks can review your request."
        if category.key == "executive"
        else ""
    )
    embed = discord.Embed(
        title=f"{category.emoji} {category.label}",
        description=(
            f"Welcome {user.mention}! Thank you for contacting **{server_name}** support.\n"
            f"Please describe your issue in detail and a staff member will assist you shortly.{extra_hint}"
        ),
        colour=TICKET_ACCENT_COLOUR,
        timestamp=datetime.now(timezone.utc),
    )
    if icon_url and is_valid_http_url(icon_url):
        embed.set_author(name=server_name, icon_url=icon_url)
    else:
        embed.set_author(name=server_name)

    embed.add_field(name="Opened By", value=user.mention, inline=True)
    embed.add_field(name="Category", value=f"{category.emoji} {category.label}", inline=True)
    embed.add_field(name="Status", value="Open (Unclaimed)", inline=True)
    embed.set_footer(text=f"{server_name} Support")
    return embed


async def create_ticket_for_interaction(
    bot: ErlcBot,
    interaction: discord.Interaction,
    guild_id: int,
    category_key: str,
) -> None:
    if interaction.guild is None or interaction.guild.id != guild_id:
        await interaction.response.send_message(
            "This ticket panel belongs to another server.",
            ephemeral=True,
        )
        return

    category = TICKET_CATEGORIES.get(category_key)
    if category is None:
        await interaction.response.send_message(
            "Unknown ticket category selected. Please try again.",
            ephemeral=True,
        )
        return

    await interaction.response.defer(ephemeral=True, thinking=True)

    guild = interaction.guild
    user = interaction.user
    lock = _TICKET_CREATION_LOCKS[(guild.id, user.id)]

    async with lock:
        existing = find_existing_ticket_channel(guild, user.id)
        if existing is not None:
            await interaction.edit_original_response(
                content=(
                    f"You already have an open ticket: {existing.mention}. "
                    "Please use your existing ticket channel."
                )
            )
            return

        config = bot.config_store.get(guild.id)
        target_category = _resolve_ticket_category(guild, config, interaction.channel)
        channel_name = build_ticket_channel_name(category.key, user)
        topic = format_ticket_topic(user.id, category.key)
        overwrites = build_ticket_overwrites(guild, user, config, category_key=category.key)

        try:
            ticket_channel = await guild.create_text_channel(
                name=channel_name,
                category=target_category,
                topic=topic,
                overwrites=overwrites,
                reason=f"Support ticket ({category.label}) opened by {user} ({user.id})",
            )
        except discord.Forbidden:
            await interaction.edit_original_response(
                content=(
                    "I don't have permission to create a ticket channel. "
                    "Please ask an administrator to grant me **Manage Channels**."
                )
            )
            return
        except discord.HTTPException as exc:
            logger.warning(
                "Failed to create ticket channel in guild %s for user %s: %s",
                guild.id,
                user.id,
                exc,
            )
            await interaction.edit_original_response(
                content="Could not create your ticket channel right now. Please try again shortly."
            )
            return

        server_name = _resolve_server_name(config, guild)
        icon_url = _resolve_server_icon(config, guild)
        welcome_embed = build_ticket_welcome_embed(
            user=user,
            category=category,
            server_name=server_name,
            icon_url=icon_url,
        )
        controls = TicketControlsView(guild_id=guild.id)

        ping_role_ids = _get_category_ticket_role_ids(config, category.key)
        if ping_role_ids:
            role_pings = " ".join(f"<@&{rid}>" for rid in ping_role_ids)
            welcome_content = (
                f"{user.mention} {role_pings} — your **{category.label}** ticket is now open."
            )
            allowed_mentions = discord.AllowedMentions(
                users=True,
                roles=[discord.Object(id=rid) for rid in ping_role_ids],
            )
        else:
            welcome_content = f"{user.mention} — your **{category.label}** ticket is now open."
            allowed_mentions = discord.AllowedMentions(users=True, roles=False)

        try:
            await ticket_channel.send(
                content=welcome_content,
                embed=welcome_embed,
                view=controls,
                allowed_mentions=allowed_mentions,
            )
        except discord.HTTPException as exc:
            logger.warning(
                "Created ticket channel %s in guild %s but failed to post welcome message: %s",
                getattr(ticket_channel, "id", None),
                guild.id,
                exc,
            )

        await interaction.edit_original_response(
            content=f"✅ Your **{category.label}** ticket has been created: {ticket_channel.mention}"
        )


async def claim_ticket_for_interaction(
    bot: ErlcBot,
    interaction: discord.Interaction,
    guild_id: int,
    already_disabled: bool = False,
) -> None:
    if interaction.guild is None or interaction.guild.id != guild_id:
        await interaction.response.send_message(
            "This ticket button belongs to another server.",
            ephemeral=True,
        )
        return

    config = bot.config_store.get(guild_id)
    parsed_topic = parse_ticket_topic(getattr(interaction.channel, "topic", None))
    category_key = parsed_topic[1] if parsed_topic is not None else None
    if not _is_staff_authorized(interaction.user, config, category_key=category_key):
        await interaction.response.send_message(
            "Only authorized staff can claim tickets.",
            ephemeral=True,
        )
        return

    if already_disabled:
        await interaction.response.send_message(
            "This ticket has already been claimed.",
            ephemeral=True,
        )
        return

    updated_embed: discord.Embed | None = None
    message = interaction.message
    if message is not None and getattr(message, "embeds", None):
        updated_embed = message.embeds[0].copy()
        status_updated = False
        for idx, field in enumerate(updated_embed.fields):
            if field.name == "Status":
                updated_embed.set_field_at(
                    idx,
                    name="Status",
                    value=f"Claimed by {interaction.user.mention}",
                    inline=True,
                )
                status_updated = True
                break
        if not status_updated:
            updated_embed.add_field(
                name="Claimed By",
                value=interaction.user.mention,
                inline=True,
            )

    updated_view = TicketControlsView(guild_id=guild_id, claimed=True)
    if updated_embed is not None:
        await interaction.response.edit_message(embed=updated_embed, view=updated_view)
    else:
        await interaction.response.edit_message(view=updated_view)

    try:
        await interaction.followup.send(
            f"✋ Ticket claimed by {interaction.user.mention}."
        )
    except discord.HTTPException:
        pass


async def close_ticket_for_interaction(
    bot: ErlcBot,
    interaction: discord.Interaction,
    expected_guild_id: int | None = None,
) -> None:
    if interaction.guild is None:
        await interaction.response.send_message(
            "This action can only be used inside a server.",
            ephemeral=True,
        )
        return

    if expected_guild_id is not None and interaction.guild.id != expected_guild_id:
        await interaction.response.send_message(
            "This ticket button belongs to another server.",
            ephemeral=True,
        )
        return

    channel = interaction.channel
    parsed = parse_ticket_topic(getattr(channel, "topic", None))
    if channel is None or parsed is None or not hasattr(channel, "delete"):
        await interaction.response.send_message(
            "This can only be used inside an open ticket channel.",
            ephemeral=True,
        )
        return

    owner_id, category_key = parsed
    guild = interaction.guild
    config = bot.config_store.get(guild.id)

    is_owner = interaction.user.id == owner_id
    is_staff = _is_staff_authorized(interaction.user, config, category_key=category_key)
    if not (is_owner or is_staff):
        await interaction.response.send_message(
            "Only authorized staff or the ticket owner can close this ticket.",
            ephemeral=True,
        )
        return

    await interaction.response.send_message(
        "🔒 Saving transcript and closing this ticket channel...",
        ephemeral=True,
    )

    category = TICKET_CATEGORIES.get(category_key)
    category_label = category.label if category else category_key
    category_emoji = category.emoji if category else "🎫"

    owner_user: Any = None
    if hasattr(guild, "get_member"):
        owner_user = guild.get_member(owner_id)
    if owner_user is None and hasattr(bot, "get_user"):
        owner_user = bot.get_user(owner_id)
    if owner_user is None and hasattr(bot, "fetch_user"):
        try:
            owner_user = await bot.fetch_user(owner_id)
        except Exception:
            owner_user = None

    owner_name = (
        str(getattr(owner_user, "display_name", None) or str(owner_user))
        if owner_user is not None
        else f"User {owner_id}"
    )

    transcript_url: str | None = None
    message_count: int | None = None
    transcript_store = getattr(bot, "transcript_store", None)
    if transcript_store is not None:
        try:
            transcript = await transcript_store.capture_and_save(
                guild=guild,
                channel=channel,
                owner_id=owner_id,
                owner_name=owner_name,
                category_key=category_key,
                category_label=category_label,
                category_emoji=category_emoji,
                closed_by=interaction.user,
            )
            transcript_url = build_transcript_url(transcript.transcript_id)
            message_count = transcript.message_count
        except Exception:
            logger.exception(
                "Failed capturing transcript for ticket channel %s in guild %s",
                getattr(channel, "id", None),
                guild.id,
            )

    channel_name = str(getattr(channel, "name", "ticket"))
    await _log_ticket_closure(
        bot=bot,
        guild=guild,
        config=config,
        channel_name=channel_name,
        owner_id=owner_id,
        category_key=category_key,
        closed_by=interaction.user,
        transcript_url=transcript_url,
        message_count=message_count,
    )

    if transcript_url and owner_user is not None:
        await _dm_ticket_transcript(
            owner_user=owner_user,
            guild=guild,
            config=config,
            channel_name=channel_name,
            category_key=category_key,
            closed_by=interaction.user,
            transcript_url=transcript_url,
            message_count=message_count,
        )

    try:
        await channel.delete(
            reason=f"Ticket closed by {interaction.user} ({interaction.user.id})"
        )
    except discord.NotFound:
        return
    except discord.Forbidden:
        try:
            await interaction.followup.send(
                "I couldn't delete this ticket channel. Please check my **Manage Channels** permission.",
                ephemeral=True,
            )
        except discord.HTTPException:
            pass
    except discord.HTTPException as exc:
        logger.warning(
            "Failed to delete ticket channel %s in guild %s: %s",
            getattr(channel, "id", None),
            guild.id,
            exc,
        )


async def _log_ticket_closure(
    *,
    bot: ErlcBot,
    guild: discord.Guild,
    config: GuildConfig | None,
    channel_name: str,
    owner_id: int,
    category_key: str,
    closed_by: discord.abc.User,
    transcript_url: str | None = None,
    message_count: int | None = None,
) -> None:
    log_channel = _resolve_log_channel(bot, guild, config)
    if log_channel is None:
        return

    category = TICKET_CATEGORIES.get(category_key)
    category_display = (
        f"{category.emoji} {category.label}" if category else category_key
    )
    now = datetime.now(timezone.utc)
    ts = int(now.timestamp())
    closer_mention = getattr(closed_by, "mention", f"<@{closed_by.id}>")

    embed = discord.Embed(
        title="🎫 Ticket Closed",
        colour=TICKET_ACCENT_COLOUR,
        timestamp=now,
    )
    embed.add_field(name="Channel", value=f"`#{channel_name}`", inline=True)
    embed.add_field(name="Category", value=category_display, inline=True)
    embed.add_field(name="Ticket Owner", value=f"<@{owner_id}>", inline=True)
    embed.add_field(
        name="Closed By",
        value=f"{closer_mention} (`{closed_by}`)",
        inline=True,
    )
    if transcript_url:
        count_note = (
            f" ({message_count} message{'s' if message_count != 1 else ''})"
            if message_count is not None
            else ""
        )
        embed.add_field(
            name="Transcript",
            value=f"[View Transcript]({transcript_url}){count_note}",
            inline=True,
        )
    embed.add_field(name="Timestamp", value=f"<t:{ts}:F> (<t:{ts}:R>)", inline=False)

    try:
        await log_channel.send(
            embed=embed,
            allowed_mentions=discord.AllowedMentions.none(),
        )
    except discord.HTTPException as exc:
        logger.warning(
            "Could not send ticket closure log to channel %s (guild %s): %s",
            getattr(config, "log_channel_id", None),
            guild.id,
            exc,
        )


async def _dm_ticket_transcript(
    *,
    owner_user: Any,
    guild: discord.Guild,
    config: GuildConfig | None,
    channel_name: str,
    category_key: str,
    closed_by: discord.abc.User,
    transcript_url: str,
    message_count: int | None = None,
) -> None:
    if not hasattr(owner_user, "send"):
        return

    category = TICKET_CATEGORIES.get(category_key)
    category_display = (
        f"{category.emoji} {category.label}" if category else category_key
    )
    server_name = _resolve_server_name(config, guild)
    now = datetime.now(timezone.utc)
    ts = int(now.timestamp())
    count_note = (
        f" ({message_count} message{'s' if message_count != 1 else ''})"
        if message_count is not None
        else ""
    )

    embed = discord.Embed(
        title="🎫 Ticket Closed — Transcript Ready",
        description=(
            f"Your **{category_display}** ticket (`#{channel_name}`) in **{server_name}** has been closed.\n\n"
            f"📄 **[View Ticket Transcript]({transcript_url})**{count_note}"
        ),
        colour=TICKET_ACCENT_COLOUR,
        timestamp=now,
    )
    embed.add_field(name="Closed By", value=f"`{closed_by}`", inline=True)
    embed.add_field(name="Closed At", value=f"<t:{ts}:F>", inline=True)
    embed.set_footer(text=f"{server_name} Support")

    try:
        await owner_user.send(embed=embed)
    except (discord.Forbidden, discord.HTTPException):
        logger.debug(
            "Could not DM ticket transcript to user %s (guild %s); DMs may be disabled.",
            getattr(owner_user, "id", None),
            guild.id,
        )


class TicketCategorySelect(
    ui.DynamicItem[ui.Select],
    template=r"erlc:ticket:select:(?P<guild_id>\d+)",
):
    """Persistent category dropdown for opening support tickets."""

    def __init__(self, guild_id: int) -> None:
        options = [
            discord.SelectOption(
                label=cat.label,
                value=cat.key,
                emoji=cat.emoji,
                description=cat.select_description,
            )
            for cat in TICKET_CATEGORIES.values()
        ]
        super().__init__(
            ui.Select(
                custom_id=f"erlc:ticket:select:{guild_id}",
                placeholder="How can we assist you today?",
                min_values=1,
                max_values=1,
                options=options,
            )
        )
        self.guild_id = guild_id

    @classmethod
    async def from_custom_id(
        cls,
        interaction: discord.Interaction,
        item: ui.Select,
        match: re.Match[str],
    ) -> TicketCategorySelect:
        return cls(guild_id=int(match["guild_id"]))

    async def callback(self, interaction: discord.Interaction) -> None:
        values = list(self.item.values) if self.item.values else []
        if not values and isinstance(interaction.data, dict):
            raw_values = interaction.data.get("values")
            if isinstance(raw_values, list):
                values = [str(v) for v in raw_values]

        if not values:
            await interaction.response.send_message(
                "Please select a support category.",
                ephemeral=True,
            )
            return

        bot: ErlcBot = interaction.client  # type: ignore[assignment]
        await create_ticket_for_interaction(bot, interaction, self.guild_id, values[0])


class TicketClaimButton(
    ui.DynamicItem[ui.Button],
    template=r"erlc:ticket:claim:(?P<guild_id>\d+)",
):
    """Persistent Claim button on ticket welcome messages (authorized staff only)."""

    def __init__(self, guild_id: int, *, claimed: bool = False) -> None:
        super().__init__(
            ui.Button(
                label="Claimed" if claimed else "Claim Ticket",
                emoji="✋",
                style=(
                    discord.ButtonStyle.secondary
                    if claimed
                    else discord.ButtonStyle.primary
                ),
                disabled=claimed,
                custom_id=f"erlc:ticket:claim:{guild_id}",
            )
        )
        self.guild_id = guild_id

    @classmethod
    async def from_custom_id(
        cls,
        interaction: discord.Interaction,
        item: ui.Button,
        match: re.Match[str],
    ) -> TicketClaimButton:
        return cls(guild_id=int(match["guild_id"]), claimed=item.disabled)

    async def callback(self, interaction: discord.Interaction) -> None:
        bot: ErlcBot = interaction.client  # type: ignore[assignment]
        await claim_ticket_for_interaction(
            bot,
            interaction,
            self.guild_id,
            already_disabled=self.item.disabled,
        )


class TicketCloseButton(
    ui.DynamicItem[ui.Button],
    template=r"erlc:ticket:close:(?P<guild_id>\d+)",
):
    """Persistent Close button on ticket welcome messages (staff or ticket owner)."""

    def __init__(self, guild_id: int) -> None:
        super().__init__(
            ui.Button(
                label="Close Ticket",
                emoji="🔒",
                style=discord.ButtonStyle.danger,
                custom_id=f"erlc:ticket:close:{guild_id}",
            )
        )
        self.guild_id = guild_id

    @classmethod
    async def from_custom_id(
        cls,
        interaction: discord.Interaction,
        item: ui.Button,
        match: re.Match[str],
    ) -> TicketCloseButton:
        return cls(guild_id=int(match["guild_id"]))

    async def callback(self, interaction: discord.Interaction) -> None:
        bot: ErlcBot = interaction.client  # type: ignore[assignment]
        await close_ticket_for_interaction(
            bot,
            interaction,
            expected_guild_id=self.guild_id,
        )


TICKET_DYNAMIC_ITEMS = (
    TicketCategorySelect,
    TicketClaimButton,
    TicketCloseButton,
)


class TicketControlsView(ui.View):
    """Persistent Claim + Close button controls posted inside new ticket channels."""

    def __init__(self, guild_id: int, *, claimed: bool = False) -> None:
        super().__init__(timeout=None)
        self.add_item(TicketClaimButton(guild_id=guild_id, claimed=claimed))
        self.add_item(TicketCloseButton(guild_id=guild_id))


class TicketPanelView(ui.LayoutView):
    """Discord Components V2 Ticket Support panel with customizable banner, info card, bottom logo, and dropdown."""

    def __init__(
        self,
        *,
        guild_id: int,
        config: GuildConfig | None = None,
        guild: discord.Guild | None = None,
        server_name: str | None = None,
        icon_url: str | None = None,
        banner_url: str | None = None,
        logo_url: str | None = None,
    ) -> None:
        super().__init__(timeout=None)

        resolved_name = _resolve_server_name(config, guild, override=server_name)
        resolved_icon = _resolve_server_icon(config, guild, override=icon_url)
        resolved_banner = (
            banner_url
            if banner_url is not None
            else getattr(config, "ticket_banner_url", None)
        )
        resolved_logo = (
            logo_url
            if logo_url is not None
            else getattr(config, "ticket_logo_url", None)
        )

        # 1. Optional top banner card (orange accent)
        if is_valid_http_url(resolved_banner):
            self.add_item(
                ui.Container(
                    ui.MediaGallery(
                        discord.MediaGalleryItem(str(resolved_banner).strip())
                    ),
                    accent_colour=TICKET_ACCENT_COLOUR,
                )
            )

        # 2. Main support info card (orange accent)
        main_children: list[ui.Item[Any]] = []
        intro_text = (
            f"### {resolved_name}\n"
            "**Need help?**\n"
            "Before opening a ticket, check **FAQ** and **Common Fixes** — many issues can be "
            f"solved without a ticket. Our team is here to ensure your experience with "
            f"**{resolved_name}** is smooth."
        )
        if resolved_icon is not None:
            main_children.append(
                ui.Section(
                    ui.TextDisplay(intro_text),
                    accessory=ui.Thumbnail(resolved_icon),
                )
            )
        else:
            main_children.append(ui.TextDisplay(intro_text))

        categories_body = "\n\n".join(
            f"{cat.emoji} **{cat.label}**\n{cat.description}"
            for cat in TICKET_CATEGORIES.values()
        )
        main_children.append(ui.TextDisplay(categories_body))

        if is_valid_http_url(resolved_logo):
            main_children.append(
                ui.MediaGallery(
                    discord.MediaGalleryItem(str(resolved_logo).strip())
                )
            )

        self.add_item(
            ui.Container(*main_children, accent_colour=TICKET_ACCENT_COLOUR)
        )

        # 3. Persistent category select menu underneath
        self.add_item(ui.ActionRow(TicketCategorySelect(guild_id=guild_id)))


def build_ticket_group(bot: ErlcBot) -> app_commands.Group:
    """Build the `/ticket` slash command group (`/ticket panel` and `/ticket close`)."""
    group = app_commands.Group(
        name="ticket",
        description="Ticket support commands",
        guild_only=True,
    )

    @group.command(
        name="panel",
        description="Post the Ticket Support panel in this or a specified channel",
    )
    @app_commands.describe(
        channel="Channel where the ticket support panel should be posted (defaults to current channel)"
    )
    async def ticket_panel_cmd(
        interaction: discord.Interaction,
        channel: discord.TextChannel | None = None,
    ) -> None:
        if interaction.guild is None:
            await interaction.response.send_message(
                "This command can only be used in a server.",
                ephemeral=True,
            )
            return

        config = bot.config_store.get(interaction.guild.id)
        if not _is_staff_authorized(interaction.user, config):
            await interaction.response.send_message(
                "You are not authorized to post the ticket support panel.",
                ephemeral=True,
            )
            return

        target = channel if channel is not None else interaction.channel
        if (
            target is None
            or not hasattr(target, "send")
            or isinstance(target, (discord.CategoryChannel, discord.ForumChannel))
        ):
            await interaction.response.send_message(
                "Please run this in a text channel or specify a valid text channel.",
                ephemeral=True,
            )
            return

        await interaction.response.defer(ephemeral=True, thinking=True)

        view = TicketPanelView(
            guild_id=interaction.guild.id,
            config=config,
            guild=interaction.guild,
        )
        try:
            sent = await target.send(view=view)
        except discord.HTTPException:
            mention = getattr(target, "mention", "that channel")
            await interaction.edit_original_response(
                content=(
                    f"Could not post the ticket support panel in {mention}. "
                    "Check my channel permissions."
                )
            )
            return

        jump_url = getattr(sent, "jump_url", None)
        mention = getattr(target, "mention", f"<#{getattr(target, 'id', '')}>")
        if jump_url:
            await interaction.edit_original_response(
                content=f"✅ [Ticket support panel]({jump_url}) posted in {mention}."
            )
        else:
            await interaction.edit_original_response(
                content=f"✅ Ticket support panel posted in {mention}."
            )

    @group.command(
        name="close",
        description="Close the current support ticket channel",
    )
    async def ticket_close_cmd(interaction: discord.Interaction) -> None:
        await close_ticket_for_interaction(bot, interaction)

    return group
