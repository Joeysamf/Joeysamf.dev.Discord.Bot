"""Welcome messages and member-join greeting embeds for V4."""

from __future__ import annotations

import logging
import re
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

import discord

from erlc_bot.utils import resolve_text_channel

if TYPE_CHECKING:
    from erlc_bot.config import GuildConfig

logger = logging.getLogger(__name__)

WELCOME_ACCENT_COLOUR = discord.Colour.from_rgb(87, 242, 135)
_PLACEHOLDER_RE = re.compile(r"\{(user|username|server|member_count)\}")

__all__ = [
    "WELCOME_ACCENT_COLOUR",
    "build_welcome_embed",
    "handle_member_join_welcome",
]


def _resolve_member_count(guild: Any) -> int | None:
    if guild is None:
        return None
    count = getattr(guild, "member_count", None)
    if isinstance(count, int) and not isinstance(count, bool) and count >= 0:
        return count
    members = getattr(guild, "members", None)
    if isinstance(members, (list, tuple, set)):
        return len(members)
    return None


def _render_welcome_template(
    template: str,
    *,
    user_mention: str,
    username: str,
    server_name: str,
    member_count: int | None,
) -> str:
    replacements = {
        "user": user_mention,
        "username": username,
        "server": server_name,
        "member_count": str(member_count) if member_count is not None else "0",
    }
    return _PLACEHOLDER_RE.sub(lambda m: replacements[m.group(1)], template)


def build_welcome_embed(
    member: discord.Member,
    config: GuildConfig | None = None,
) -> discord.Embed:
    """Build a welcome embed featuring the member's username, mention, count, and avatar."""
    guild = getattr(member, "guild", None)
    server_name = (
        getattr(guild, "name", None)
        or (getattr(config, "server_name", None) if config is not None else None)
        or "the server"
    )
    server_name = str(server_name).strip() or "the server"

    display_name = (
        getattr(member, "display_name", None)
        or getattr(member, "name", None)
        or str(member)
    )
    display_name = str(display_name)
    raw_name = str(getattr(member, "name", display_name) or display_name)
    mention = getattr(member, "mention", f"<@{getattr(member, 'id', 0)}>")
    member_count = _resolve_member_count(guild)

    raw_custom = getattr(config, "welcome_message", None) if config is not None else None
    custom_template = (
        str(raw_custom).strip()
        if isinstance(raw_custom, str) and raw_custom.strip()
        else None
    )

    if custom_template:
        description = _render_welcome_template(
            custom_template,
            user_mention=mention,
            username=display_name,
            server_name=server_name,
            member_count=member_count,
        )
    else:
        count_line = (
            f"\nYou are member **#{member_count:,}** in **{server_name}**."
            if member_count is not None
            else ""
        )
        description = (
            f"Welcome to **{server_name}**, {mention} (**{display_name}**)!"
            f"{count_line}"
        )

    if len(description) > 4096:
        description = f"{description[:4093]}..."

    title = f"Welcome to {server_name}!"
    if len(title) > 256:
        title = f"{title[:253]}..."

    embed = discord.Embed(
        title=title,
        description=description,
        colour=WELCOME_ACCENT_COLOUR,
        timestamp=datetime.now(timezone.utc),
    )

    user_label = (
        f"{display_name} (@{raw_name})"
        if raw_name and raw_name != display_name
        else display_name
    )
    embed.add_field(name="Member", value=f"{mention}\n`{user_label}`", inline=True)
    if member_count is not None:
        embed.add_field(name="Member Count", value=f"**{member_count:,}**", inline=True)

    avatar = getattr(member, "display_avatar", None)
    avatar_url = getattr(avatar, "url", None) if avatar is not None else None
    if avatar_url:
        embed.set_thumbnail(url=str(avatar_url))

    guild_icon = getattr(guild, "icon", None) if guild is not None else None
    guild_icon_url = (
        str(guild_icon.url)
        if guild_icon is not None and getattr(guild_icon, "url", None)
        else None
    )
    footer_text = (
        f"{server_name} • Member #{member_count:,}"
        if member_count is not None
        else server_name
    )
    embed.set_footer(text=footer_text[:2048], icon_url=guild_icon_url)
    return embed


async def handle_member_join_welcome(
    member: discord.Member,
    config: GuildConfig,
) -> discord.Message | None:
    """Send a welcome embed to ``config.welcome_channel_id`` when a human member joins."""
    if getattr(member, "bot", False):
        return None

    guild = getattr(member, "guild", None)
    if guild is None:
        return None

    channel_id = getattr(config, "welcome_channel_id", None)
    channel = resolve_text_channel(guild, channel_id)
    if channel is None:
        return None

    embed = build_welcome_embed(member, config)
    try:
        return await channel.send(embed=embed)
    except discord.HTTPException as exc:
        logger.warning(
            "Failed to send welcome message for member %s in guild %s: %s",
            getattr(member, "id", None),
            getattr(guild, "id", None),
            exc,
        )
        return None
