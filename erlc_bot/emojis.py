from __future__ import annotations

import logging
from collections.abc import Iterable
from typing import Any, overload

import discord

logger = logging.getLogger(__name__)

_APP_EMOJIS: dict[str, discord.PartialEmoji] = {}

_EMOJI_ALIASES: dict[str, tuple[str, ...]] = {
    "thumbsup": ("whitethumbsup", "thumbsup"),
    "thumbsdown": ("whitethumbsdown", "thumbsdown"),
}


def _lookup_emoji(name: str) -> discord.PartialEmoji | None:
    key = name.strip().lower()
    direct = _APP_EMOJIS.get(key)
    if direct is not None:
        return direct
    for alias in _EMOJI_ALIASES.get(key, ()):
        found = _APP_EMOJIS.get(alias)
        if found is not None:
            return found
    return None


def set_application_emojis(emojis: Iterable[Any]) -> int:
    """Replace the in-memory registry of Discord Application Emojis."""
    _APP_EMOJIS.clear()
    for emoji in emojis:
        name = getattr(emoji, "name", None)
        emoji_id = getattr(emoji, "id", None)
        if not name or not isinstance(emoji_id, int):
            continue
        animated = bool(getattr(emoji, "animated", False))
        _APP_EMOJIS[str(name).strip().lower()] = discord.PartialEmoji(
            name=str(name),
            id=emoji_id,
            animated=animated,
        )
    return len(_APP_EMOJIS)


def clear_application_emojis() -> None:
    """Clear all cached Application Emojis (primarily for tests)."""
    _APP_EMOJIS.clear()


def loaded_application_emojis() -> dict[str, discord.PartialEmoji]:
    """Return a shallow copy of the currently loaded Application Emojis."""
    return dict(_APP_EMOJIS)


async def load_application_emojis(client: Any) -> int:
    """Fetch and cache the bot's Discord Application Emojis on startup."""
    fetcher = getattr(client, "fetch_application_emojis", None)
    if not callable(fetcher):
        return 0
    try:
        emojis = await fetcher()
    except discord.HTTPException as exc:
        logger.warning("Could not fetch Discord application emojis: %s", exc)
        return 0
    except Exception as exc:
        logger.warning("Unexpected error fetching application emojis: %s", exc)
        return 0

    count = set_application_emojis(emojis or ())
    if count:
        names = ", ".join(sorted(e.name for e in _APP_EMOJIS.values()))
        logger.info("Loaded %d Discord application emoji(s): %s", count, names)
    return count


def em(name: str, fallback: str) -> str:
    """Return ``<:Name:ID>`` markup for a loaded Application Emoji, or ``fallback``."""
    partial = _lookup_emoji(name)
    if partial is not None:
        return str(partial)
    return fallback


def em_prefix(name: str, fallback: str = "") -> str:
    """Return ``'<:Name:ID> '`` (or ``'<fallback> '``) when non-empty, else ``''``."""
    rendered = em(name, fallback)
    return f"{rendered} " if rendered else ""


@overload
def btn_emoji(name: str, fallback: str) -> discord.PartialEmoji | str: ...


@overload
def btn_emoji(name: str, fallback: None = None) -> discord.PartialEmoji | None: ...


def btn_emoji(
    name: str, fallback: str | None = None
) -> discord.PartialEmoji | str | None:
    """Return a ``PartialEmoji`` for Discord buttons/select options, or ``fallback``."""
    partial = _lookup_emoji(name)
    if partial is not None:
        return partial
    return fallback
