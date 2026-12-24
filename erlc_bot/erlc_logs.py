"""Live ER:LC v2 server log feed polling (join/leave, kills, in-game commands, mod calls)."""

from __future__ import annotations

import hashlib
import json
import logging
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

import discord

from erlc_bot.config import GuildConfig
from erlc_bot.utils import resolve_text_channel

if TYPE_CHECKING:
    from erlc_bot.main import ErlcBot

logger = logging.getLogger(__name__)

MAX_ENTRIES_PER_POLL = 10


def _clean_player(raw: Any) -> str:
    if not isinstance(raw, str) or not raw.strip():
        return "Unknown"
    if ":" in raw:
        name, uid = raw.rsplit(":", 1)
        return f"**{name}** (`{uid}`)"
    return f"**{raw}**"


def _entry_key(feed: str, entry: dict[str, Any]) -> str:
    """Stable deduplication key for a single ER:LC log entry."""
    encoded = json.dumps(entry, sort_keys=True, separators=(",", ":"))
    digest = hashlib.sha256(f"{feed}:{encoded}".encode("utf-8")).hexdigest()[:24]
    ts = entry.get("Timestamp")
    return f"{ts}:{digest}" if ts is not None else digest


def _entry_timestamp(entry: dict[str, Any]) -> datetime:
    raw_ts = entry.get("Timestamp")
    if isinstance(raw_ts, (int, float)) and raw_ts > 0:
        return datetime.fromtimestamp(float(raw_ts), tz=timezone.utc)
    return datetime.now(timezone.utc)


def build_log_feed_embed(feed: str, entry: dict[str, Any]) -> discord.Embed:
    """Build a Discord embed for a single ER:LC v2 log event."""
    dt = _entry_timestamp(entry)
    ts = int(dt.timestamp())

    if feed == "joinlogs":
        joined = bool(entry.get("Join", True))
        player = _clean_player(entry.get("Player"))
        embed = discord.Embed(
            title="🟢 Player Joined" if joined else "🔴 Player Left",
            description=f"{player} {'joined' if joined else 'left'} the ER:LC server.",
            colour=discord.Colour.green() if joined else discord.Colour.red(),
            timestamp=dt,
        )
        embed.add_field(name="Time", value=f"<t:{ts}:F> (<t:{ts}:R>)", inline=False)
        return embed

    if feed == "killlogs":
        killer = _clean_player(entry.get("Killer"))
        killed = _clean_player(entry.get("Killed"))
        embed = discord.Embed(
            title="💀 Kill Log",
            description=f"{killer} killed {killed}",
            colour=discord.Colour.dark_red(),
            timestamp=dt,
        )
        embed.add_field(name="Time", value=f"<t:{ts}:F> (<t:{ts}:R>)", inline=False)
        return embed

    if feed == "commandlogs":
        player = _clean_player(entry.get("Player"))
        cmd = str(entry.get("Command") or "").replace("`", "'")
        embed = discord.Embed(
            title="⚙️ In-Game Command Log",
            colour=discord.Colour.from_rgb(235, 88, 22),
            timestamp=dt,
        )
        embed.add_field(name="Player", value=player, inline=True)
        embed.add_field(name="Command", value=f"`{cmd or 'Unknown'}`", inline=True)
        embed.add_field(name="Time", value=f"<t:{ts}:F> (<t:{ts}:R>)", inline=False)
        return embed

    # modcalls
    caller = _clean_player(entry.get("Caller"))
    moderator = _clean_player(entry.get("Moderator")) if entry.get("Moderator") else "Unclaimed"
    embed = discord.Embed(
        title="🚨 Mod Call",
        colour=discord.Colour.gold(),
        timestamp=dt,
    )
    embed.add_field(name="Caller", value=caller, inline=True)
    embed.add_field(name="Moderator", value=moderator, inline=True)
    embed.add_field(name="Time", value=f"<t:{ts}:F> (<t:{ts}:R>)", inline=False)
    return embed


HIGH_RISK_INGAME_COMMANDS = frozenset(
    {"ban", "banid", "admin", "mod", "shutdown", "kickall", "killall", "serverlock"}
)


def _extract_cmd_verb(raw_cmd: str) -> str:
    cleaned = raw_cmd.strip()
    while cleaned and cleaned[0] in {":", ";"}:
        cleaned = cleaned[1:].strip()
    return cleaned.split(None, 1)[0].lower() if cleaned else ""


async def _maybe_post_bolo_or_risk_alert(
    bot: ErlcBot,
    guild: discord.Guild | None,
    guild_id: int,
    config: GuildConfig,
    feed: str,
    entry: dict[str, Any],
    fallback_channel: discord.TextChannel,
) -> None:
    alert_channel = (
        resolve_text_channel(guild, getattr(config, "bolo_channel_id", None), bot=bot)
        or fallback_channel
    )
    dt = _entry_timestamp(entry)
    ts = int(dt.timestamp())

    if feed == "joinlogs" and bool(entry.get("Join", True)):
        raw_player = str(entry.get("Player") or "").strip()
        if not raw_player:
            return
        matches = await bot.db.run(bot.db.find_matching_bolos, guild_id, raw_player)
        if not matches:
            return
        bolo = matches[0]
        embed = discord.Embed(
            title="🚨 BOLO Watchlist Alert — Flagged Player Joined",
            description=f"{_clean_player(raw_player)} matched watchlist entry **`{bolo['identifier']}`**.",
            colour=discord.Colour.red(),
            timestamp=dt,
        )
        embed.add_field(name="BOLO Reason", value=str(bolo["reason"])[:500], inline=False)
        embed.add_field(name="Added By", value=f"<@{bolo['added_by']}>", inline=True)
        embed.add_field(name="Joined", value=f"<t:{ts}:F> (<t:{ts}:R>)", inline=True)
        try:
            await alert_channel.send(
                embed=embed,
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except discord.HTTPException:
            pass
    elif feed == "commandlogs" and getattr(config, "bolo_channel_id", None):
        raw_cmd = str(entry.get("Command") or "")
        verb = _extract_cmd_verb(raw_cmd)
        if verb not in HIGH_RISK_INGAME_COMMANDS:
            return
        player = _clean_player(entry.get("Player"))
        safe_cmd = raw_cmd.replace("`", "'")
        embed = discord.Embed(
            title="⚠️ High-Risk In-Game Command Alert",
            description=f"{player} executed `{safe_cmd}`",
            colour=discord.Colour.dark_orange(),
            timestamp=dt,
        )
        embed.add_field(name="Time", value=f"<t:{ts}:F> (<t:{ts}:R>)", inline=False)
        try:
            await alert_channel.send(
                embed=embed,
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except discord.HTTPException:
            pass


async def poll_guild_erlc_logs(
    bot: ErlcBot,
    guild_id: int,
    config: GuildConfig,
    *,
    prefetched_feeds: dict[str, list[dict[str, Any]]] | None = None,
) -> int:
    """Poll configured ER:LC log feeds for one guild and post new entries.

    Returns the number of newly posted log messages.
    """
    if not config.erlc_log_feeds or not config.has_credentials():
        return 0

    target_channel_id = config.erlc_log_channel_id or config.log_channel_id
    if not target_channel_id:
        return 0

    guild = bot.get_guild(guild_id)
    channel = resolve_text_channel(guild, target_channel_id, bot=bot)
    if channel is None:
        return 0

    feeds_data = (
        prefetched_feeds
        if prefetched_feeds is not None
        else await bot.erlc.fetch_server_logs(
            config.resolve_authorization(), config.server_key, list(config.erlc_log_feeds)
        )
    )
    if not feeds_data:
        return 0

    posted = 0
    for feed, raw_entries in feeds_data.items():
        if not raw_entries:
            continue

        # Sort oldest -> newest so messages post chronologically
        sorted_entries = sorted(
            raw_entries,
            key=lambda e: float(e.get("Timestamp") or 0),
        )
        keys = [_entry_key(feed, e) for e in sorted_entries]
        last_seen = await bot.db.run(bot.db.get_log_cursor, guild_id, feed)

        if last_seen is None:
            # Seed cursor on first poll without flooding historical events
            await bot.db.run(bot.db.set_log_cursor, guild_id, feed, keys[-1])
            continue

        if last_seen in keys:
            idx = keys.index(last_seen)
            new_entries = sorted_entries[idx + 1 :]
        else:
            # Cursor fell off window; send only the most recent entries
            new_entries = sorted_entries[-MAX_ENTRIES_PER_POLL:]

        if not new_entries:
            continue

        for entry in new_entries[-MAX_ENTRIES_PER_POLL:]:
            embed = build_log_feed_embed(feed, entry)
            try:
                await channel.send(
                    embed=embed,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
                posted += 1
            except discord.HTTPException as exc:
                logger.warning(
                    "Could not post ER:LC %s log in guild %s: %s",
                    feed,
                    guild_id,
                    exc,
                )
                break
            await _maybe_post_bolo_or_risk_alert(
                bot, guild, guild_id, config, feed, entry, channel
            )

        await bot.db.run(bot.db.set_log_cursor, guild_id, feed, keys[-1])

    return posted
