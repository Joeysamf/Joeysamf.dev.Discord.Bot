"""Shared utility helpers for URL validation, bot-owner checks, and Discord channel resolution."""

from __future__ import annotations

import os
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse

import discord

if TYPE_CHECKING:
    from erlc_bot.config import GuildConfig


def get_configured_owner_ids() -> set[int]:
    """Return numeric Discord user IDs configured in ``BOT_OWNER_IDS``."""
    raw = os.getenv("BOT_OWNER_IDS", "")
    result: set[int] = set()
    for part in raw.replace(";", ",").split(","):
        cleaned = part.strip()
        if cleaned.isdigit():
            result.add(int(cleaned))
    return result


def is_bot_owner(user_or_id: object, bot: Any = None) -> bool:
    """Return True if ``user_or_id`` is a configured bot owner."""
    if isinstance(user_or_id, int) and not isinstance(user_or_id, bool):
        uid = user_or_id
    else:
        raw_id = getattr(user_or_id, "id", None)
        if not isinstance(raw_id, int) or isinstance(raw_id, bool):
            return False
        uid = raw_id

    if bot is not None:
        license_gate = getattr(bot, "license", None)
        if license_gate is not None and license_gate.is_owner(uid):
            return True
        app_owner = getattr(bot, "owner_id", None)
        if isinstance(app_owner, int) and uid == app_owner:
            return True
        app_owners = getattr(bot, "owner_ids", None)
        if app_owners and uid in app_owners:
            return True

    return uid in get_configured_owner_ids()


def is_valid_http_url(url: object) -> bool:
    """Return True if ``url`` is a non-empty ``http://`` or ``https://`` URL with a host."""
    if not isinstance(url, str):
        return False
    stripped = url.strip()
    if not stripped:
        return False
    parsed = urlparse(stripped)
    return parsed.scheme in {"http", "https"} and bool(parsed.netloc)


def safe_http_url(url: object) -> str | None:
    """Return a stripped HTTP(S) URL string if valid, otherwise ``None``."""
    if not isinstance(url, str):
        return None
    stripped = url.strip()
    if not stripped:
        return None
    parsed = urlparse(stripped)
    if parsed.scheme in {"http", "https"} and parsed.netloc:
        return stripped
    return None


def resolve_text_channel(
    guild: discord.Guild | None,
    channel_id: int | None,
    *,
    bot: Any = None,
) -> discord.TextChannel | None:
    """Resolve a sendable text channel or thread by ID from a guild or bot cache."""
    if not isinstance(channel_id, int) or isinstance(channel_id, bool):
        return None
    channel: Any = None
    if guild is not None and hasattr(guild, "get_channel"):
        channel = guild.get_channel(channel_id)
        if channel is None:
            get_thread = getattr(guild, "get_thread", None)
            if callable(get_thread):
                channel = get_thread(channel_id)
    if channel is None and bot is not None and hasattr(bot, "get_channel"):
        channel = bot.get_channel(channel_id)
    if (
        channel is not None
        and hasattr(channel, "send")
        and not isinstance(channel, (discord.CategoryChannel, discord.ForumChannel))
    ):
        return channel  # type: ignore[return-value]
    return None


def resolve_log_channel(
    bot: Any,
    guild: discord.Guild | None,
    config: GuildConfig | None,
) -> discord.TextChannel | None:
    """Resolve a guild's configured log channel, if any."""
    if config is None:
        return None
    return resolve_text_channel(guild, getattr(config, "log_channel_id", None), bot=bot)
