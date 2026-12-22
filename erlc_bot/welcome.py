"""Welcome messages for member joins."""

from __future__ import annotations

import logging
import re
from typing import TYPE_CHECKING, Any

import discord

from erlc_bot.utils import resolve_text_channel

if TYPE_CHECKING:
    from erlc_bot.config import GuildConfig

logger = logging.getLogger(__name__)

_PLACEHOLDER_RE = re.compile(r"\{(user|username|server|member_count)\}")

__all__ = [
    "WelcomeMemberCountView",
    "build_welcome_message",
    "handle_member_join_welcome",
]


class WelcomeMemberCountView(discord.ui.View):
    """Disabled button row displaying the server's member count under a welcome message."""

    def __init__(self, member_count: int) -> None:
        super().__init__(timeout=None)
        self.add_item(
            discord.ui.Button(
                label=f"Members: {member_count}",
                style=discord.ButtonStyle.secondary,
                disabled=True,
            )
        )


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


def build_welcome_message(
    member: discord.Member,
    config: GuildConfig | None = None,
) -> tuple[str, WelcomeMemberCountView | None]:
    """Build a plain-text welcome message and disabled member-count button view."""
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
    mention = getattr(member, "mention", f"<@{getattr(member, 'id', 0)}>")
    member_count = _resolve_member_count(guild)

    raw_custom = getattr(config, "welcome_message", None) if config is not None else None
    custom_template = (
        str(raw_custom).strip()
        if isinstance(raw_custom, str) and raw_custom.strip()
        else None
    )

    if custom_template:
        content = _render_welcome_template(
            custom_template,
            user_mention=mention,
            username=display_name,
            server_name=server_name,
            member_count=member_count,
        )
    elif member_count is not None:
        content = f"Welcome to {server_name}, {mention}! You're member **#{member_count}**."
    else:
        content = f"Welcome to {server_name}, {mention}!"

    if len(content) > 2000:
        content = f"{content[:1997]}..."

    view = WelcomeMemberCountView(member_count) if member_count is not None else None
    return content, view


async def handle_member_join_welcome(
    member: discord.Member,
    config: GuildConfig,
) -> discord.Message | None:
    """Send a plain-text welcome message to ``config.welcome_channel_id`` when a human member joins."""
    if getattr(member, "bot", False):
        return None

    guild = getattr(member, "guild", None)
    if guild is None:
        return None

    channel_id = getattr(config, "welcome_channel_id", None)
    channel = resolve_text_channel(guild, channel_id)
    if channel is None:
        return None

    content, view = build_welcome_message(member, config)
    send_kwargs: dict[str, Any] = {
        "content": content,
        "allowed_mentions": discord.AllowedMentions(
            everyone=False,
            roles=False,
            users=True,
        ),
    }
    if view is not None:
        send_kwargs["view"] = view

    try:
        return await channel.send(**send_kwargs)
    except discord.HTTPException as exc:
        logger.warning(
            "Failed to send welcome message for member %s in guild %s: %s",
            getattr(member, "id", None),
            getattr(guild, "id", None),
            exc,
        )
        return None
