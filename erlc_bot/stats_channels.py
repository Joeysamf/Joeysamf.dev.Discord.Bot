"""Rate-limit-aware live server stats channel updaters for V4."""

from __future__ import annotations

import logging
import re
import time
from typing import TYPE_CHECKING

import discord

if TYPE_CHECKING:
    from erlc_bot.config import GuildConfig

logger = logging.getLogger(__name__)

# Discord caps channel renames at 2 per 10 minutes per channel; 310s keeps a safe buffer.
STATS_CHANNEL_RENAME_COOLDOWN_SECONDS: float = 310.0
MAX_CHANNEL_NAME_LENGTH = 100
DEFAULT_MEMBER_COUNT_TEMPLATE = "Members: {count}"
DEFAULT_JOIN_CODE_TEMPLATE = "Join Code: {code}"

_LAST_RENAME_AT: dict[int, float] = {}
_MEMBER_TEMPLATE_RE = re.compile(r"\{(count|count:,|server)\}")
_JOIN_CODE_TEMPLATE_RE = re.compile(r"\{(code|join_key)\}")

__all__ = [
    "DEFAULT_JOIN_CODE_TEMPLATE",
    "DEFAULT_MEMBER_COUNT_TEMPLATE",
    "MAX_CHANNEL_NAME_LENGTH",
    "STATS_CHANNEL_RENAME_COOLDOWN_SECONDS",
    "_LAST_RENAME_AT",
    "clear_stats_channel_cooldowns",
    "format_join_code_name",
    "format_member_count_name",
    "update_join_code_channel",
    "update_member_count_channel",
]


def clear_stats_channel_cooldowns() -> None:
    """Reset the in-memory channel rename cooldown tracker (primarily for tests)."""
    _LAST_RENAME_AT.clear()


def format_member_count_name(
    guild: discord.Guild,
    template: str | None = None,
) -> str:
    """Format a member-count stats channel name, clamped to Discord's 100-char limit."""
    raw_count = getattr(guild, "member_count", None)
    if isinstance(raw_count, int) and not isinstance(raw_count, bool):
        count = max(0, raw_count)
    else:
        members = getattr(guild, "members", None)
        count = len(members) if isinstance(members, (list, tuple, set)) else 0

    active_template = (
        template.strip()
        if isinstance(template, str) and template.strip()
        else DEFAULT_MEMBER_COUNT_TEMPLATE
    )
    guild_name = str(getattr(guild, "name", "") or "")

    replacements = {
        "count": str(count),
        "count:,": f"{count:,}",
        "server": guild_name,
    }
    rendered = _MEMBER_TEMPLATE_RE.sub(
        lambda m: replacements[m.group(1)],
        active_template,
    ).strip()
    if not rendered:
        rendered = DEFAULT_MEMBER_COUNT_TEMPLATE.replace("{count}", str(count))
    return rendered[:MAX_CHANNEL_NAME_LENGTH]


def format_join_code_name(
    join_key: str | None,
    template: str | None = None,
) -> str:
    """Format an ER:LC join-code stats channel name, defaulting to ``Offline`` when empty."""
    cleaned_key = join_key.strip() if isinstance(join_key, str) else ""
    if not cleaned_key or cleaned_key.lower() == "unavailable":
        code = "Offline"
    else:
        code = cleaned_key

    active_template = (
        template.strip()
        if isinstance(template, str) and template.strip()
        else DEFAULT_JOIN_CODE_TEMPLATE
    )
    rendered = _JOIN_CODE_TEMPLATE_RE.sub(lambda _m: code, active_template).strip()
    if not rendered:
        rendered = DEFAULT_JOIN_CODE_TEMPLATE.replace("{code}", code)
    return rendered[:MAX_CHANNEL_NAME_LENGTH]


async def _rename_stats_channel(
    guild: discord.Guild,
    channel_id: object,
    target_name: str,
    *,
    reason: str,
    force: bool = False,
) -> bool:
    if not isinstance(channel_id, int) or isinstance(channel_id, bool):
        return False

    channel = guild.get_channel(channel_id) if hasattr(guild, "get_channel") else None
    if channel is None or not hasattr(channel, "edit"):
        return False

    if getattr(channel, "name", None) == target_name:
        return False

    now = time.monotonic()
    last_renamed = _LAST_RENAME_AT.get(channel_id)
    if (
        not force
        and last_renamed is not None
        and (now - last_renamed) < STATS_CHANNEL_RENAME_COOLDOWN_SECONDS
    ):
        return False

    try:
        await channel.edit(name=target_name, reason=reason)
    except discord.HTTPException as exc:
        if getattr(exc, "status", None) == 429:
            _LAST_RENAME_AT[channel_id] = time.monotonic()
        logger.warning(
            "Failed to rename stats channel %s in guild %s to %r: %s",
            channel_id,
            getattr(guild, "id", None),
            target_name,
            exc,
        )
        return False

    _LAST_RENAME_AT[channel_id] = time.monotonic()
    return True


async def update_member_count_channel(
    guild: discord.Guild,
    config: GuildConfig,
    *,
    force: bool = False,
) -> bool:
    """Rename ``config.member_count_channel_id`` if the count changed and cooldown allows."""
    channel_id = getattr(config, "member_count_channel_id", None)
    template = getattr(config, "member_count_format", None)
    target_name = format_member_count_name(guild, template)
    return await _rename_stats_channel(
        guild,
        channel_id,
        target_name,
        reason="Updated member count stats channel",
        force=force,
    )


async def update_join_code_channel(
    guild: discord.Guild,
    config: GuildConfig,
    join_key: str | None,
    *,
    force: bool = False,
) -> bool:
    """Rename ``config.join_code_channel_id`` if the join code changed and cooldown allows."""
    channel_id = getattr(config, "join_code_channel_id", None)
    template = getattr(config, "join_code_format", None)
    target_name = format_join_code_name(join_key, template)
    return await _rename_stats_channel(
        guild,
        channel_id,
        target_name,
        reason="Updated ER:LC join code stats channel",
        force=force,
    )
