from __future__ import annotations

import asyncio
import logging
import re
from collections import defaultdict
from typing import TYPE_CHECKING, Any

import discord

if TYPE_CHECKING:
    from erlc_bot.config import GuildConfig
    from erlc_bot.main import ErlcBot

logger = logging.getLogger(__name__)

SCENE_NAME_PREFIX = "Mod Scene"
_SCENE_NAME_RE = re.compile(r"^Mod Scene (\d+)$")


def _get_lobby_vc_id(config: GuildConfig) -> int | None:
    value = getattr(config, "mod_scene_lobby_vc_id", None)
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    return None


def _get_active_scene_ids(config: GuildConfig) -> list[int]:
    raw = getattr(config, "active_mod_scene_vc_ids", None)
    if isinstance(raw, list):
        return raw
    active: list[int] = []
    try:
        setattr(config, "active_mod_scene_vc_ids", active)
    except AttributeError:
        pass
    return active


def _is_channel_empty(channel: Any) -> bool:
    """Return True if no members are currently connected to the voice channel.

    Checks both ``voice_states`` (authoritative even without the Members intent)
    and ``members`` (fallback / mock compatibility), deleting only when zero
    members remain in the channel.
    """
    if channel is None:
        return True

    guild = getattr(channel, "guild", None)
    channel_id = getattr(channel, "id", None)
    if guild is not None and isinstance(channel_id, int) and hasattr(guild, "get_channel"):
        fresh = guild.get_channel(channel_id)
        if fresh is not None and (
            isinstance(fresh, (discord.VoiceChannel, discord.StageChannel))
            or hasattr(fresh, "voice_states")
            or hasattr(fresh, "members")
        ):
            channel = fresh

    voice_states = getattr(channel, "voice_states", None)
    if isinstance(voice_states, dict) and voice_states:
        return False

    members = getattr(channel, "members", None)
    if isinstance(members, (list, tuple, set)) and members:
        return False

    return True


class ModSceneManager:
    """Manages Join-to-Create temporary 'Mod Scene N' voice channels."""

    def __init__(self, bot: ErlcBot) -> None:
        self.bot = bot
        self._locks: dict[int, asyncio.Lock] = defaultdict(asyncio.Lock)

    @staticmethod
    def _next_scene_number(used_numbers: set[int]) -> int:
        number = 1
        while number in used_numbers:
            number += 1
        return number

    @staticmethod
    def _prune_and_collect_used_numbers(
        guild: discord.Guild,
        active_ids: list[int],
    ) -> tuple[bool, set[int]]:
        """Prune deleted/duplicate tracked IDs in place and collect used scene numbers."""
        valid_ids: list[int] = []
        seen: set[int] = set()
        used_numbers: set[int] = set()

        for channel_id in active_ids:
            if not isinstance(channel_id, int) or isinstance(channel_id, bool):
                continue
            if channel_id in seen:
                continue
            seen.add(channel_id)

            channel = guild.get_channel(channel_id)
            if channel is None:
                continue

            valid_ids.append(channel_id)
            name = getattr(channel, "name", "")
            if isinstance(name, str):
                match = _SCENE_NAME_RE.fullmatch(name.strip())
                if match is not None:
                    num = int(match.group(1))
                    if num >= 1:
                        used_numbers.add(num)

        dirty = valid_ids != active_ids
        if dirty:
            active_ids[:] = valid_ids
        return dirty, used_numbers

    @staticmethod
    def _build_create_kwargs(
        guild: discord.Guild,
        lobby: Any,
        member: discord.Member,
    ) -> dict[str, Any]:
        kwargs: dict[str, Any] = {
            "category": getattr(lobby, "category", None),
            "reason": f"Created temporary Mod Scene voice channel for {member}",
        }

        overwrites = getattr(lobby, "overwrites", None)
        if isinstance(overwrites, dict) and overwrites:
            kwargs["overwrites"] = dict(overwrites)

        bitrate = getattr(lobby, "bitrate", None)
        if isinstance(bitrate, int) and not isinstance(bitrate, bool) and bitrate > 0:
            guild_limit = getattr(guild, "bitrate_limit", None)
            if isinstance(guild_limit, (int, float)) and guild_limit > 0:
                bitrate = min(bitrate, int(guild_limit))
            kwargs["bitrate"] = bitrate

        user_limit = getattr(lobby, "user_limit", None)
        if isinstance(user_limit, int) and not isinstance(user_limit, bool) and user_limit >= 0:
            kwargs["user_limit"] = user_limit

        return kwargs

    async def _safe_delete_channel(self, channel: Any, *, reason: str) -> bool:
        """Delete a temporary voice channel. Returns True if deleted or already gone."""
        try:
            await channel.delete(reason=reason)
            return True
        except discord.NotFound:
            return True
        except discord.HTTPException as exc:
            logger.warning(
                "Could not delete temporary Mod Scene VC %s (guild %s): %s",
                getattr(channel, "id", None),
                getattr(getattr(channel, "guild", None), "id", None),
                exc,
            )
            return False

    async def handle_voice_state_update(
        self,
        member: discord.Member,
        before: discord.VoiceState,
        after: discord.VoiceState,
    ) -> None:
        before_channel = before.channel
        after_channel = after.channel
        before_id = before_channel.id if before_channel is not None else None
        after_id = after_channel.id if after_channel is not None else None
        if before_id == after_id:
            return

        guild = getattr(member, "guild", None)
        if guild is None:
            return

        config = self.bot.config_store.get(guild.id)
        if config is None:
            return

        lobby_vc_id = _get_lobby_vc_id(config)
        active_ids_preview = _get_active_scene_ids(config)
        if lobby_vc_id is None and not active_ids_preview:
            return

        async with self._locks[guild.id]:
            config = self.bot.config_store.get(guild.id)
            if config is None:
                return

            lobby_vc_id = _get_lobby_vc_id(config)
            active_ids = _get_active_scene_ids(config)
            dirty = False

            # 1. Clean up a tracked Mod Scene VC if the member just left it and it is now empty.
            if before_channel is not None and before_id is not None and before_id in active_ids:
                if _is_channel_empty(before_channel):
                    deleted = await self._safe_delete_channel(
                        before_channel,
                        reason="Temporary Mod Scene voice channel is empty",
                    )
                    if deleted:
                        active_ids[:] = [cid for cid in active_ids if cid != before_id]
                        dirty = True

            # 2. Create a new Mod Scene VC if a human member joined the configured lobby VC.
            if (
                after_channel is not None
                and lobby_vc_id is not None
                and after_id == lobby_vc_id
                and not member.bot
            ):
                pruned, used_numbers = self._prune_and_collect_used_numbers(guild, active_ids)
                if pruned:
                    dirty = True

                scene_number = self._next_scene_number(used_numbers)
                scene_name = f"{SCENE_NAME_PREFIX} {scene_number}"
                create_kwargs = self._build_create_kwargs(guild, after_channel, member)
                had_voice = getattr(member, "voice", None) is not None

                try:
                    new_vc = await guild.create_voice_channel(scene_name, **create_kwargs)
                except discord.HTTPException as exc:
                    logger.warning(
                        "Failed to create %s in guild %s: %s",
                        scene_name,
                        guild.id,
                        exc,
                    )
                    if dirty:
                        await self.bot.config_store.save_async()
                    return

                if new_vc.id not in active_ids:
                    active_ids.append(new_vc.id)
                await self.bot.config_store.save_async()
                dirty = False

                try:
                    await member.move_to(
                        new_vc,
                        reason="Created temporary Mod Scene voice channel",
                    )
                except discord.HTTPException as exc:
                    logger.warning(
                        "Failed to move member %s into %s (%s) in guild %s: %s",
                        member.id,
                        scene_name,
                        new_vc.id,
                        guild.id,
                        exc,
                    )
                    deleted = await self._safe_delete_channel(
                        new_vc,
                        reason="Failed to move creator into temporary Mod Scene voice channel",
                    )
                    if deleted and new_vc.id in active_ids:
                        active_ids[:] = [cid for cid in active_ids if cid != new_vc.id]
                        await self.bot.config_store.save_async()
                    return

                # If the member disconnected or moved elsewhere during creation/move and
                # the newly created channel is empty, delete it immediately.
                current_voice = getattr(member, "voice", None)
                current_channel = (
                    getattr(current_voice, "channel", None)
                    if current_voice is not None
                    else None
                )
                current_channel_id = (
                    getattr(current_channel, "id", None)
                    if current_channel is not None
                    else None
                )
                member_left_target = had_voice and (
                    current_channel_id is None
                    or current_channel_id not in {lobby_vc_id, new_vc.id}
                )
                if member_left_target and _is_channel_empty(new_vc):
                    deleted = await self._safe_delete_channel(
                        new_vc,
                        reason="Temporary Mod Scene voice channel is empty",
                    )
                    if deleted and new_vc.id in active_ids:
                        active_ids[:] = [cid for cid in active_ids if cid != new_vc.id]
                        await self.bot.config_store.save_async()
                    return

            if dirty:
                await self.bot.config_store.save_async()

    async def cleanup_empty_scenes(self) -> None:
        """Delete leftover empty tracked Mod Scene VCs and prune missing IDs on startup."""
        for guild_id_str, _ in self.bot.config_store.items():
            try:
                guild_id = int(guild_id_str)
            except ValueError:
                continue

            async with self._locks[guild_id]:
                config = self.bot.config_store.get(guild_id)
                if config is None:
                    continue

                active_ids = _get_active_scene_ids(config)
                if not active_ids:
                    continue

                guild = self.bot.get_guild(guild_id)
                if guild is None:
                    continue

                kept_ids: list[int] = []
                seen: set[int] = set()

                for channel_id in list(active_ids):
                    if not isinstance(channel_id, int) or isinstance(channel_id, bool):
                        continue
                    if channel_id in seen:
                        continue
                    seen.add(channel_id)

                    channel = guild.get_channel(channel_id)
                    if channel is None:
                        continue

                    if _is_channel_empty(channel):
                        deleted = await self._safe_delete_channel(
                            channel,
                            reason="Temporary Mod Scene voice channel is empty",
                        )
                        if not deleted:
                            kept_ids.append(channel_id)
                    else:
                        kept_ids.append(channel_id)

                if kept_ids != active_ids:
                    active_ids[:] = kept_ids
                    await self.bot.config_store.save_async()
