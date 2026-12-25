from __future__ import annotations

import asyncio
import logging
import random
import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

import discord
from discord import ui

from erlc_bot.config import guild_embed_colour
from erlc_bot.emojis import em
from erlc_bot.music_sources import (
    MusicSourceError,
    MusicSourceResolver,
    ResolvedPlaylist,
    Track,
    find_ffmpeg_executable,
)
from erlc_bot.utils import is_bot_owner

if TYPE_CHECKING:
    from erlc_bot.main import ErlcBot

logger = logging.getLogger(__name__)

DEFAULT_VOLUME = 0.75
MIN_VOLUME_PERCENT = 0
MAX_VOLUME_PERCENT = 200
VOLUME_STEP_PERCENT = 10
IDLE_DISCONNECT_SECONDS = 180
PREFETCH_STREAM_MAX_AGE_SECONDS = 3600
LOOP_MODES = ("off", "track", "queue")
LOOP_LABELS: dict[str, tuple[str, str]] = {
    "off": ("Loop: Off", "🔁"),
    "track": ("Loop: Track", "🔂"),
    "queue": ("Loop: Queue", "🔁"),
}


@dataclass(slots=True)
class _PrefetchedAudio:
    """Cached audio preparation result for the next track in the queue."""

    track: Track
    source_target: str
    headers: dict[str, str]
    temp_path: Path | None
    prepared_at: float

SOURCE_COLOURS: dict[str, discord.Colour] = {
    "Spotify": discord.Colour.from_rgb(29, 185, 84),
    "Apple Music": discord.Colour.from_rgb(250, 36, 60),
    "YouTube": discord.Colour.from_rgb(255, 0, 0),
}
PAUSED_COLOUR = discord.Colour.from_rgb(241, 196, 15)


def _count_human_listeners(
    channel: discord.VoiceChannel | discord.StageChannel | None,
    bot_user: discord.abc.User | None,
) -> int:
    if channel is None:
        return 0
    guild = getattr(channel, "guild", None)
    fresh = guild.get_channel(channel.id) if guild is not None else None
    if isinstance(fresh, (discord.VoiceChannel, discord.StageChannel)):
        channel = fresh

    bot_id = bot_user.id if bot_user is not None else None
    voice_states = getattr(channel, "voice_states", None)
    if isinstance(voice_states, dict) and voice_states:
        count = 0
        for user_id in voice_states:
            if bot_id is not None and user_id == bot_id:
                continue
            member = guild.get_member(user_id) if guild is not None else None
            if member is None or not member.bot:
                count += 1
        return count

    members = getattr(channel, "members", None)
    if isinstance(members, list):
        return sum(1 for m in members if not m.bot and (bot_id is None or m.id != bot_id))
    return 0


def _has_human_listeners(
    channel: discord.VoiceChannel | discord.StageChannel | None,
    bot_user: discord.abc.User | None,
) -> bool:
    """Return True if at least one non-bot user is currently in the voice channel."""
    return _count_human_listeners(channel, bot_user) > 0


def is_music_controller(
    member: discord.abc.User,
    player: GuildMusicPlayer,
) -> bool:
    """Return True if ``member`` is allowed to control music playback (respects DJ roles)."""
    if is_bot_owner(member, player.bot):
        return True
    if not isinstance(member, discord.Member):
        return False
    config = player.bot.config_store.get(player.guild_id)
    if config is None or not getattr(config, "dj_role_ids", None):
        return True
    if config.is_dj(member):
        return True
    # Allow sole human listener in the VC to control playback even without DJ role
    vc = player.voice_client
    if vc is not None and _count_human_listeners(vc.channel, player.bot.user) <= 1:
        return True
    return False


def build_now_playing_embed(player: GuildMusicPlayer) -> discord.Embed:
    """Build a compact Now Playing embed for the voice channel chat."""
    track = player.current
    if track is None:
        return discord.Embed(
            title="🎵 Music Player",
            description="Nothing is currently playing.",
            colour=guild_embed_colour(player.bot, player.guild_id, discord.Colour.dark_grey()),
        )

    is_paused = player.is_paused()
    default_colour = PAUSED_COLOUR if is_paused else SOURCE_COLOURS.get(
        track.source, discord.Colour.blurple()
    )
    colour = guild_embed_colour(player.bot, player.guild_id, default_colour)
    status_title = "⏸️ Paused" if is_paused else "🎵 Now Playing"

    if track.webpage_url and track.webpage_url.startswith(("http://", "https://")):
        title_line = f"**[{track.display_title}]({track.webpage_url})**"
    else:
        title_line = f"**{track.display_title}**"

    embed = discord.Embed(
        title=status_title,
        description=title_line,
        colour=colour,
    )

    if track.thumbnail_url and track.thumbnail_url.startswith(("http://", "https://")):
        embed.set_thumbnail(url=track.thumbnail_url)

    embed.add_field(name="Duration", value=track.formatted_duration, inline=True)
    embed.add_field(name="Volume", value=f"{player.volume_percent}%", inline=True)
    embed.add_field(name="Source", value=track.source, inline=True)

    requester = (
        f"<@{track.requester_id}>"
        if track.requester_id
        else (track.requester_name or "Unknown")
    )
    embed.add_field(name="Requested By", value=requester, inline=True)

    up_next_count = len(player.queue)
    if up_next_count > 0:
        next_track = player.queue[0]
        next_label = next_track.display_title
        if len(next_label) > 60:
            next_label = f"{next_label[:57]}..."
        queue_value = f"{up_next_count} remaining\nNext: {next_label}"
    else:
        queue_value = "Empty"
    embed.add_field(name="Up Next", value=queue_value, inline=True)
    loop_label, loop_emoji = LOOP_LABELS.get(player.loop_mode, LOOP_LABELS["off"])
    embed.add_field(name="Loop", value=f"{loop_emoji} {loop_label.split(': ', 1)[-1]}", inline=True)

    footer_parts: list[str] = []
    if track.playlist_title:
        footer_parts.append(f"Playlist: {track.playlist_title}")
    if player.voice_client and player.voice_client.channel:
        footer_parts.append(f"Voice: #{player.voice_client.channel.name}")
    if footer_parts:
        embed.set_footer(text=" • ".join(footer_parts))

    return embed


class VolumeModal(ui.Modal, title="Set Playback Volume"):
    """Modal allowing users to type an exact volume percentage (0-200%)."""

    def __init__(self, player: GuildMusicPlayer) -> None:
        super().__init__(timeout=120)
        self.player = player
        self.volume_input: ui.TextInput[VolumeModal] = ui.TextInput(
            label=f"Volume ({MIN_VOLUME_PERCENT} - {MAX_VOLUME_PERCENT}%)",
            default=str(player.volume_percent),
            placeholder="75",
            required=True,
            max_length=3,
        )
        self.add_item(self.volume_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        try:
            level = int(self.volume_input.value.strip().rstrip("%"))
            if not MIN_VOLUME_PERCENT <= level <= MAX_VOLUME_PERCENT:
                raise ValueError
        except ValueError:
            await interaction.response.send_message(
                f"Enter a whole number between **{MIN_VOLUME_PERCENT}** and **{MAX_VOLUME_PERCENT}**.",
                ephemeral=True,
            )
            return

        actual = await self.player.set_volume(level)
        await interaction.response.send_message(
            f"🔊 Volume set to **{actual}%**.",
            ephemeral=True,
            delete_after=6,
        )


class NowPlayingView(ui.View):
    """Interactive controls attached to the voice channel chat Now Playing embed."""

    def __init__(self, player: GuildMusicPlayer) -> None:
        super().__init__(timeout=None)
        self.player = player
        self.sync_button_states()

    def sync_button_states(self) -> None:
        paused = self.player.is_paused()
        playing = self.player.is_playing()
        vol = self.player.volume_percent

        self.pause_button.disabled = paused or not playing
        self.play_button.disabled = not paused
        self.shuffle_button.disabled = len(self.player.queue) < 2
        self.vol_down_button.disabled = vol <= MIN_VOLUME_PERCENT
        self.vol_up_button.disabled = vol >= MAX_VOLUME_PERCENT
        self.volume_modal_button.label = f"Volume ({vol}%)"

        loop_label, loop_emoji = LOOP_LABELS.get(self.player.loop_mode, LOOP_LABELS["off"])
        self.loop_button.label = loop_label
        self.loop_button.emoji = loop_emoji
        self.loop_button.style = (
            discord.ButtonStyle.success
            if self.player.loop_mode != "off"
            else discord.ButtonStyle.secondary
        )

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        vc = self.player.voice_client
        if vc is None or not vc.is_connected():
            await interaction.response.send_message(
                "The bot is no longer connected to a voice channel.",
                ephemeral=True,
            )
            return False

        if (
            not isinstance(interaction.user, discord.Member)
            or interaction.user.voice is None
            or interaction.user.voice.channel != vc.channel
        ):
            await interaction.response.send_message(
                f"Join **{vc.channel.name}** to control playback.",
                ephemeral=True,
            )
            return False

        if not is_music_controller(interaction.user, self.player):
            await interaction.response.send_message(
                "You need a configured **DJ** or staff role to control playback while others are listening.",
                ephemeral=True,
            )
            return False
        return True

    @ui.button(label="Pause", emoji="⏸️", style=discord.ButtonStyle.secondary, row=0)
    async def pause_button(
        self, interaction: discord.Interaction, button: ui.Button[NowPlayingView]
    ) -> None:
        self.player.pause()
        self.sync_button_states()
        await interaction.response.edit_message(
            embed=build_now_playing_embed(self.player),
            view=self,
        )
        await self.player.sync_voice_status()

    @ui.button(label="Play", emoji="▶️", style=discord.ButtonStyle.success, row=0)
    async def play_button(
        self, interaction: discord.Interaction, button: ui.Button[NowPlayingView]
    ) -> None:
        self.player.resume()
        self.sync_button_states()
        await interaction.response.edit_message(
            embed=build_now_playing_embed(self.player),
            view=self,
        )
        await self.player.sync_voice_status()

    @ui.button(label="Skip", emoji="⏭️", style=discord.ButtonStyle.primary, row=0)
    async def skip_button(
        self, interaction: discord.Interaction, button: ui.Button[NowPlayingView]
    ) -> None:
        skipped = self.player.skip()
        if skipped:
            await interaction.response.send_message(
                f"⏭️ Skipped **{skipped.display_title}**.",
                ephemeral=True,
                delete_after=4,
            )
        else:
            await interaction.response.send_message(
                "Nothing is currently playing to skip.",
                ephemeral=True,
                delete_after=4,
            )

    @ui.button(label="Shuffle", emoji="🔀", style=discord.ButtonStyle.secondary, row=0)
    async def shuffle_button(
        self, interaction: discord.Interaction, button: ui.Button[NowPlayingView]
    ) -> None:
        count = await self.player.shuffle_queue(refresh_message=False)
        if count < 2:
            await interaction.response.send_message(
                "Need at least 2 upcoming tracks in the queue to shuffle.",
                ephemeral=True,
                delete_after=5,
            )
            return
        self.sync_button_states()
        await interaction.response.edit_message(
            embed=build_now_playing_embed(self.player),
            view=self,
        )
        await interaction.followup.send(
            f"🔀 Shuffled **{count}** upcoming tracks!",
            ephemeral=True,
        )

    @ui.button(label="Stop", emoji="⏹️", style=discord.ButtonStyle.danger, row=0)
    async def stop_button(
        self, interaction: discord.Interaction, button: ui.Button[NowPlayingView]
    ) -> None:
        await interaction.response.send_message(
            "⏹️ Stopped playback and cleared the queue.",
            ephemeral=True,
            delete_after=6,
        )
        await self.player.stop_and_disconnect()

    @ui.button(label="-10%", emoji="🔉", style=discord.ButtonStyle.secondary, row=1)
    async def vol_down_button(
        self, interaction: discord.Interaction, button: ui.Button[NowPlayingView]
    ) -> None:
        await self.player.adjust_volume(-VOLUME_STEP_PERCENT, refresh_message=False)
        self.sync_button_states()
        await interaction.response.edit_message(
            embed=build_now_playing_embed(self.player),
            view=self,
        )

    @ui.button(label="+10%", emoji="🔊", style=discord.ButtonStyle.secondary, row=1)
    async def vol_up_button(
        self, interaction: discord.Interaction, button: ui.Button[NowPlayingView]
    ) -> None:
        await self.player.adjust_volume(VOLUME_STEP_PERCENT, refresh_message=False)
        self.sync_button_states()
        await interaction.response.edit_message(
            embed=build_now_playing_embed(self.player),
            view=self,
        )

    @ui.button(label="Volume (75%)", emoji="🎚️", style=discord.ButtonStyle.secondary, row=1)
    async def volume_modal_button(
        self, interaction: discord.Interaction, button: ui.Button[NowPlayingView]
    ) -> None:
        await interaction.response.send_modal(VolumeModal(self.player))

    @ui.button(label="Loop: Off", emoji="🔁", style=discord.ButtonStyle.secondary, row=1)
    async def loop_button(
        self, interaction: discord.Interaction, button: ui.Button[NowPlayingView]
    ) -> None:
        await self.player.cycle_loop_mode(refresh_message=False)
        self.sync_button_states()
        await interaction.response.edit_message(
            embed=build_now_playing_embed(self.player),
            view=self,
        )


def build_queue_page_embed(
    player: GuildMusicPlayer, page: int = 1, per_page: int = 10
) -> tuple[discord.Embed, int, int]:
    """Build a paginated queue embed and return ``(embed, clamped_page, total_pages)``."""
    upcoming = list(player.queue)
    total_pages = max(1, (len(upcoming) + per_page - 1) // per_page)
    clamped_page = max(1, min(page, total_pages))

    lines: list[str] = []
    if player.current is not None:
        state = "⏸️ Paused" if player.is_paused() else f"{em('headset', '🎵')} Now Playing"
        lines.append(
            f"**{state}:** {player.current.display_title} "
            f"(`{player.current.formatted_duration}` • {player.current.source})"
        )

    if upcoming:
        start = (clamped_page - 1) * per_page
        page_items = upcoming[start : start + per_page]
        lines.append(f"\n**Up Next ({len(upcoming)} track{'s' if len(upcoming) != 1 else ''}):**")
        for offset, track in enumerate(page_items, start=start + 1):
            lines.append(f"`{offset}.` {track.display_title} (`{track.formatted_duration}`)")

    loop_label, loop_emoji = LOOP_LABELS.get(player.loop_mode, LOOP_LABELS["off"])
    embed = discord.Embed(
        title="📜 Music Queue",
        description="\n".join(lines) or "The music queue is currently empty.",
        colour=guild_embed_colour(player.bot, player.guild_id, discord.Colour.blurple()),
    )
    embed.set_footer(
        text=(
            f"Page {clamped_page}/{total_pages} • Volume: {player.volume_percent}% • "
            f"{loop_emoji} {loop_label}"
        )
    )
    return embed, clamped_page, total_pages


class QueuePaginationView(ui.View):
    """Interactive pagination buttons for viewing long music queues."""

    def __init__(
        self,
        player: GuildMusicPlayer,
        *,
        author_id: int,
        page: int = 1,
        per_page: int = 10,
    ) -> None:
        super().__init__(timeout=180)
        self.player = player
        self.author_id = author_id
        self.page = page
        self.per_page = per_page
        self._sync_buttons()

    def _sync_buttons(self) -> discord.Embed:
        embed, clamped, total = build_queue_page_embed(
            self.player, page=self.page, per_page=self.per_page
        )
        self.page = clamped
        self.prev_button.disabled = clamped <= 1
        self.next_button.disabled = clamped >= total
        return embed

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message(
                "Run `/queue` yourself to browse pages.", ephemeral=True
            )
            return False
        return True

    @ui.button(label="Previous", emoji="⬅️", style=discord.ButtonStyle.secondary)
    async def prev_button(
        self, interaction: discord.Interaction, button: ui.Button[QueuePaginationView]
    ) -> None:
        self.page = max(1, self.page - 1)
        embed = self._sync_buttons()
        await interaction.response.edit_message(embed=embed, view=self)

    @ui.button(label="Next", emoji="➡️", style=discord.ButtonStyle.secondary)
    async def next_button(
        self, interaction: discord.Interaction, button: ui.Button[QueuePaginationView]
    ) -> None:
        self.page += 1
        embed = self._sync_buttons()
        await interaction.response.edit_message(embed=embed, view=self)


class GuildMusicPlayer:
    """Manages audio playback, queue, volume, and VC chat embed for a single guild."""

    def __init__(
        self,
        bot: ErlcBot,
        guild_id: int,
        resolver: MusicSourceResolver,
    ) -> None:
        self.bot = bot
        self.guild_id = guild_id
        self.resolver = resolver

        self.queue: deque[Track] = deque()
        self.current: Track | None = None
        self.volume: float = DEFAULT_VOLUME
        self.loop_mode: str = "off"
        self.voice_client: discord.VoiceClient | None = None
        self.fallback_channel: discord.abc.Messageable | None = None
        self.now_playing_message: discord.Message | None = None
        self.now_playing_view: NowPlayingView | None = None

        self._queue_event = asyncio.Event()
        self._worker_task: asyncio.Task[None] | None = None
        self._connect_lock = asyncio.Lock()
        self._current_temp_file: Path | None = None
        self._prefetch_track: Track | None = None
        self._prefetch_task: asyncio.Task[None] | None = None
        self._prefetched_audio: _PrefetchedAudio | None = None
        self._last_voice_channel: discord.VoiceChannel | None = None
        self._last_voice_status: str | None = None
        self._skip_requested: bool = False
        self.stay_247: bool = False

    @staticmethod
    def _format_voice_status(track: Track, *, paused: bool = False) -> str:
        prefix = "⏸️" if paused else "🎵"
        if track.artist and track.artist.lower() not in track.title.lower():
            label = f"{track.title} — {track.artist}"
        else:
            label = track.title
        return f"{prefix} {label}"[:500]

    async def _set_voice_status(
        self,
        status: str | None,
        *,
        channel: discord.VoiceChannel | discord.StageChannel | None = None,
    ) -> None:
        target = channel
        if target is None and self.voice_client is not None:
            target = self.voice_client.channel
        if target is None:
            target = self._last_voice_channel
        if not isinstance(target, discord.VoiceChannel):
            return

        if status == self._last_voice_status and target == self._last_voice_channel:
            return

        try:
            await target.edit(status=status)
            self._last_voice_channel = target
            self._last_voice_status = status
        except discord.HTTPException as exc:
            logger.debug(
                "Could not update voice channel status in guild %s: %s",
                self.guild_id,
                exc,
            )

    async def sync_voice_status(self) -> None:
        if self.current is None:
            await self._set_voice_status(None)
            return
        status = self._format_voice_status(self.current, paused=self.is_paused())
        await self._set_voice_status(status)

    @staticmethod
    def _cleanup_temp_file(path: Path | None) -> None:
        if path is None:
            return
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass

    @staticmethod
    def _is_prefetched_valid(prepared: _PrefetchedAudio) -> bool:
        if prepared.temp_path is not None:
            return prepared.temp_path.is_file() and prepared.temp_path.stat().st_size > 0
        return (time.monotonic() - prepared.prepared_at) < PREFETCH_STREAM_MAX_AGE_SECONDS

    def _is_worker_active(self) -> bool:
        return self._worker_task is not None and not self._worker_task.done()

    def _clear_prefetched_audio(self) -> None:
        prepared = self._prefetched_audio
        self._prefetched_audio = None
        if prepared is not None:
            self._cleanup_temp_file(prepared.temp_path)

    def _cancel_prefetch(self) -> asyncio.Task[None] | None:
        task = self._prefetch_task
        self._prefetch_task = None
        self._prefetch_track = None
        if task is not None and not task.done():
            task.cancel()
        self._clear_prefetched_audio()
        return task

    async def _cancel_prefetch_and_wait(self) -> None:
        task = self._cancel_prefetch()
        if task is not None and not task.done():
            try:
                await asyncio.wait_for(asyncio.shield(task), timeout=1.0)
            except (asyncio.CancelledError, asyncio.TimeoutError, Exception):
                pass
        self._clear_prefetched_audio()

    def _schedule_prefetch(self) -> None:
        if not self.queue:
            self._cancel_prefetch()
            return

        next_track = self.queue[0]
        if (
            self._prefetched_audio is not None
            and self._prefetched_audio.track is next_track
            and self._is_prefetched_valid(self._prefetched_audio)
        ):
            return

        if (
            self._prefetch_task is not None
            and not self._prefetch_task.done()
            and self._prefetch_track is next_track
        ):
            return

        self._cancel_prefetch()
        self._prefetch_track = next_track
        self._prefetch_task = asyncio.create_task(
            self._run_prefetch(next_track),
            name=f"music-prefetch-{self.guild_id}",
        )

    async def _run_prefetch(self, track: Track) -> None:
        temp_path: Path | None = None
        try:
            source_target, headers, temp_path = await self.resolver.prepare_audio(track)
            still_needed = self._prefetch_track is track and (
                self.current is track
                or (bool(self.queue) and self.queue[0] is track)
            )
            if not still_needed:
                self._cleanup_temp_file(temp_path)
                return

            self._clear_prefetched_audio()
            self._prefetched_audio = _PrefetchedAudio(
                track=track,
                source_target=source_target,
                headers=headers,
                temp_path=temp_path,
                prepared_at=time.monotonic(),
            )
            logger.debug(
                "Prefetched next track in guild %s: %s (buffered=%s)",
                self.guild_id,
                track.display_title,
                temp_path is not None,
            )
        except asyncio.CancelledError:
            self._cleanup_temp_file(temp_path)
            raise
        except Exception as exc:
            self._cleanup_temp_file(temp_path)
            logger.debug(
                "Background prefetch failed for %s in guild %s: %s",
                track.display_title,
                self.guild_id,
                exc,
            )
        finally:
            if self._prefetch_task is asyncio.current_task():
                self._prefetch_task = None
                if self._prefetch_track is track and (
                    self._prefetched_audio is None
                    or self._prefetched_audio.track is not track
                ):
                    self._prefetch_track = None

    async def _consume_or_prepare_audio(
        self, track: Track
    ) -> tuple[str, dict[str, str], Path | None]:
        # 1. If this exact track is currently prefetching in the background, wait for it
        if (
            self._prefetch_task is not None
            and not self._prefetch_task.done()
            and self._prefetch_track is track
        ):
            task = self._prefetch_task
            try:
                await task
            except asyncio.CancelledError:
                self._cancel_prefetch()
                raise
            except Exception:
                pass

        # 2. Consume ready prefetched audio if it matches this exact track and is valid
        prepared = self._prefetched_audio
        if prepared is not None and prepared.track is track:
            self._prefetched_audio = None
            if self._prefetch_track is track:
                self._prefetch_track = None
            if self._is_prefetched_valid(prepared):
                return prepared.source_target, prepared.headers, prepared.temp_path
            self._cleanup_temp_file(prepared.temp_path)

        # 3. Clean up any stale prefetch for a different track and prepare fresh
        self._cancel_prefetch()
        return await self.resolver.prepare_audio(track)

    @property
    def volume_percent(self) -> int:
        return round(self.volume * 100)

    def is_connected(self) -> bool:
        return self.voice_client is not None and self.voice_client.is_connected()

    def is_playing(self) -> bool:
        return self.voice_client is not None and self.voice_client.is_playing()

    def is_paused(self) -> bool:
        return self.voice_client is not None and self.voice_client.is_paused()

    def _ensure_worker(self) -> None:
        if self._worker_task is None or self._worker_task.done():
            self._worker_task = asyncio.create_task(
                self._player_loop(), name=f"music-player-{self.guild_id}"
            )

    async def ensure_connected(
        self,
        voice_channel: discord.VoiceChannel | discord.StageChannel,
        *,
        fallback_channel: discord.abc.Messageable | None = None,
    ) -> discord.VoiceClient:
        if fallback_channel is not None:
            self.fallback_channel = fallback_channel

        async with self._connect_lock:
            vc = self.voice_client
            if vc is not None and vc.is_connected():
                if vc.channel != voice_channel:
                    if vc.is_playing() or vc.is_paused():
                        raise MusicSourceError(
                            f"I'm already playing music in **{vc.channel.name}**. Join that channel or stop playback first."
                        )
                    await vc.move_to(voice_channel)
                return vc

            guild = voice_channel.guild
            existing_vc = guild.voice_client
            if isinstance(existing_vc, discord.VoiceClient) and existing_vc.is_connected():
                self.voice_client = existing_vc
                if existing_vc.channel != voice_channel:
                    await existing_vc.move_to(voice_channel)
                return existing_vc

            try:
                vc = await voice_channel.connect(self_deaf=True)
            except discord.ClientException as exc:
                raise MusicSourceError(f"Could not connect to voice channel: {exc}") from exc
            except RuntimeError as exc:
                raise MusicSourceError(
                    f"Voice dependency missing ({exc}). Make sure `PyNaCl` and `davey` are installed."
                ) from exc

            self.voice_client = vc
            return vc

    async def enqueue(
        self,
        tracks: list[Track],
        *,
        shuffle: bool = False,
    ) -> int:
        items = list(tracks)
        if shuffle and len(items) > 1:
            random.shuffle(items)
        self.queue.extend(items)
        self._ensure_worker()
        self._queue_event.set()
        if self.current is not None:
            if self._is_worker_active():
                self._schedule_prefetch()
            await self.refresh_now_playing()
        return len(items)

    def pause(self) -> bool:
        if self.voice_client and self.voice_client.is_playing():
            self.voice_client.pause()
            return True
        return False

    def resume(self) -> bool:
        if self.voice_client and self.voice_client.is_paused():
            self.voice_client.resume()
            return True
        return False

    def skip(self) -> Track | None:
        skipped = self.current
        if self.voice_client and (self.voice_client.is_playing() or self.voice_client.is_paused()):
            self._skip_requested = True
            self.voice_client.stop()
            return skipped
        return None

    async def replay_current(self) -> Track | None:
        """Restart the currently playing track from the beginning."""
        if self.current is None:
            return None
        track = self.current
        self.queue.appendleft(track)
        if self.voice_client and (self.voice_client.is_playing() or self.voice_client.is_paused()):
            self._skip_requested = True
            self.voice_client.stop()
        self._queue_event.set()
        return track

    async def set_loop_mode(self, mode: str, *, refresh_message: bool = True) -> str:
        normalized = mode.strip().lower()
        if normalized not in LOOP_MODES:
            normalized = "off"
        self.loop_mode = normalized
        if refresh_message and self.current is not None:
            await self.refresh_now_playing()
        return self.loop_mode

    async def cycle_loop_mode(self, *, refresh_message: bool = True) -> str:
        try:
            idx = LOOP_MODES.index(self.loop_mode)
        except ValueError:
            idx = 0
        next_mode = LOOP_MODES[(idx + 1) % len(LOOP_MODES)]
        return await self.set_loop_mode(next_mode, refresh_message=refresh_message)

    async def repost_now_playing(
        self, target_channel: discord.abc.Messageable | None = None
    ) -> discord.Message | None:
        """Delete the old Now Playing message (if any) and post a fresh one."""
        if self.current is None:
            return None
        old_msg = self.now_playing_message
        self.now_playing_message = None
        if old_msg is not None:
            try:
                await old_msg.delete()
            except discord.HTTPException:
                pass
        if target_channel is not None:
            self.fallback_channel = target_channel
        await self._post_now_playing()
        return self.now_playing_message

    async def shuffle_queue(self, *, refresh_message: bool = True) -> int:
        if len(self.queue) < 2:
            return 0
        items = list(self.queue)
        random.shuffle(items)
        self.queue = deque(items)
        next_track = self.queue[0] if self.queue else None
        if (
            self._prefetch_track is not None and self._prefetch_track is not next_track
        ) or (
            self._prefetched_audio is not None
            and self._prefetched_audio.track is not next_track
        ):
            self._cancel_prefetch()
        if self.current is not None and self._is_worker_active():
            self._schedule_prefetch()
        if refresh_message and self.current is not None:
            await self.refresh_now_playing()
        return len(items)

    async def remove_track(
        self, index: int, *, refresh_message: bool = True
    ) -> Track | None:
        """Remove a queued track by 0-based index, cleaning up its prefetch if needed."""
        if index < 0 or index >= len(self.queue):
            return None
        items = list(self.queue)
        removed = items.pop(index)
        self.queue = deque(items)
        if (
            self._prefetch_track is removed
            or (
                self._prefetched_audio is not None
                and self._prefetched_audio.track is removed
            )
            or (
                self._prefetch_track is not None
                and (not self.queue or self.queue[0] is not self._prefetch_track)
            )
        ):
            self._cancel_prefetch()
        if self.current is not None and self._is_worker_active():
            self._schedule_prefetch()
        if refresh_message and self.current is not None:
            await self.refresh_now_playing()
        return removed

    async def clear_queue(self, *, refresh_message: bool = True) -> int:
        """Clear all upcoming tracks and cancel/unlink any prefetched audio."""
        count = len(self.queue)
        self.queue.clear()
        self._cancel_prefetch()
        if refresh_message and self.current is not None:
            await self.refresh_now_playing()
        return count

    async def set_volume(self, percent: int, *, refresh_message: bool = True) -> int:
        clamped = max(MIN_VOLUME_PERCENT, min(MAX_VOLUME_PERCENT, percent))
        self.volume = clamped / 100.0
        if self.voice_client and isinstance(
            self.voice_client.source, discord.PCMVolumeTransformer
        ):
            self.voice_client.source.volume = self.volume
        if refresh_message and self.current is not None:
            await self.refresh_now_playing()
        return clamped

    async def adjust_volume(self, delta_percent: int, *, refresh_message: bool = True) -> int:
        return await self.set_volume(
            self.volume_percent + delta_percent, refresh_message=refresh_message
        )

    async def refresh_now_playing(self) -> None:
        if self.now_playing_message is None or self.current is None:
            return
        await self.sync_voice_status()
        view = self.now_playing_view or NowPlayingView(self)
        view.sync_button_states()
        self.now_playing_view = view
        try:
            await self.now_playing_message.edit(
                embed=build_now_playing_embed(self),
                view=view,
            )
        except discord.HTTPException:
            pass

    async def _clear_now_playing(
        self, *, finished_note: str | None = None, keep_message: bool = False
    ) -> None:
        await self._set_voice_status(None)
        msg = self.now_playing_message
        if not keep_message:
            self.now_playing_message = None
        self.now_playing_view = None
        if msg is None:
            return

        if finished_note:
            logger.info(
                "Updating Now Playing embed to Playback Ended in guild %s: %s",
                self.guild_id,
                finished_note,
            )
            try:
                await msg.edit(
                    embed=discord.Embed(
                        title="🎵 Playback Ended",
                        description=finished_note,
                        colour=guild_embed_colour(
                            self.bot, self.guild_id, discord.Colour.dark_grey()
                        ),
                    ),
                    view=None,
                )
                return
            except discord.HTTPException:
                self.now_playing_message = None
                pass

        if not keep_message:
            try:
                await msg.delete()
            except discord.HTTPException:
                pass

    async def _post_now_playing(self) -> None:
        if self.current is None:
            await self._clear_now_playing()
            return

        await self.sync_voice_status()
        embed = build_now_playing_embed(self)
        view = self.now_playing_view or NowPlayingView(self)
        view.sync_button_states()
        self.now_playing_view = view

        channels: list[discord.abc.Messageable] = []
        if self.voice_client and isinstance(
            self.voice_client.channel, (discord.VoiceChannel, discord.StageChannel)
        ):
            channels.append(self.voice_client.channel)
        if self.fallback_channel is not None and self.fallback_channel not in channels:
            channels.append(self.fallback_channel)

        # Update the existing embed in-place when still in the same channel
        if self.now_playing_message is not None:
            target_channel_id = getattr(channels[0], "id", None) if channels else None
            msg_channel_id = getattr(self.now_playing_message.channel, "id", None)
            if target_channel_id is None or msg_channel_id == target_channel_id:
                try:
                    await self.now_playing_message.edit(embed=embed, view=view)
                    return
                except discord.HTTPException:
                    self.now_playing_message = None
            else:
                await self._clear_now_playing()

        for channel in channels:
            try:
                self.now_playing_message = await channel.send(embed=embed, view=view)
                return
            except discord.HTTPException:
                logger.warning(
                    "Could not send Now Playing embed in channel %r (guild %s); trying fallback",
                    getattr(channel, "name", channel),
                    self.guild_id,
                )

    async def _send_vc_notice(self, text: str) -> None:
        target: discord.abc.Messageable | None = None
        if self.voice_client and isinstance(
            self.voice_client.channel, (discord.VoiceChannel, discord.StageChannel)
        ):
            target = self.voice_client.channel
        elif self.fallback_channel is not None:
            target = self.fallback_channel

        if target is None:
            return
        try:
            await target.send(text, delete_after=15)
        except discord.HTTPException:
            pass

    async def _player_loop(self) -> None:
        try:
            while True:
                if not self.queue:
                    self._queue_event.clear()
                    try:
                        await asyncio.wait_for(
                            self._queue_event.wait(), timeout=IDLE_DISCONNECT_SECONDS
                        )
                    except asyncio.TimeoutError:
                        if self.is_playing() or self.is_paused() or self.stay_247:
                            continue
                        await self.stop_and_disconnect(
                            finished_note="Left the voice channel after being idle."
                        )
                        return
                    if not self.queue:
                        continue

                if self.voice_client is None or not self.voice_client.is_connected():
                    self.queue.clear()
                    self.current = None
                    await self._clear_now_playing()
                    return

                if not _has_human_listeners(self.voice_client.channel, self.bot.user):
                    await self.stop_and_disconnect(
                        finished_note="Everyone left the voice channel, so playback stopped."
                    )
                    return

                track = self.queue.popleft()
                self.current = track

                temp_path: Path | None = None
                try:
                    ffmpeg_exe = await asyncio.to_thread(find_ffmpeg_executable)
                    source_target, headers, temp_path = await self._consume_or_prepare_audio(track)
                except MusicSourceError as exc:
                    logger.warning("Skipping track %s: %s", track.display_title, exc)
                    await self._send_vc_notice(f"⚠️ Skipped **{track.display_title}**: {exc}")
                    self.current = None
                    continue

                self._current_temp_file = temp_path
                try:
                    if self.voice_client is None or not self.voice_client.is_connected():
                        self.current = None
                        return

                    # Wait briefly for Discord's DAVE E2EE handshake to finish if still negotiating
                    conn = getattr(self.voice_client, "_connection", None)
                    if conn is not None and getattr(conn, "dave_protocol_version", 0) > 0:
                        for _ in range(30):
                            if getattr(conn, "can_encrypt", False):
                                break
                            await asyncio.sleep(0.05)

                    if temp_path is not None:
                        audio_source = discord.FFmpegPCMAudio(
                            source_target,
                            executable=ffmpeg_exe,
                            options="-vn",
                        )
                    else:
                        before_opts = "-reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5"
                        user_agent = (
                            headers.get("User-Agent", "")
                            .replace("\r", "")
                            .replace("\n", "")
                            .replace('"', "")
                        )
                        if user_agent:
                            before_opts = f'{before_opts} -user_agent "{user_agent}"'

                        audio_source = discord.FFmpegPCMAudio(
                            source_target,
                            executable=ffmpeg_exe,
                            before_options=before_opts,
                            options="-vn",
                        )
                    transformed = discord.PCMVolumeTransformer(audio_source, volume=self.volume)

                    track_done = asyncio.Event()

                    def _after_playback(
                        error: Exception | None,
                        *,
                        done_event: asyncio.Event = track_done,
                        track_title: str = track.display_title,
                    ) -> None:
                        if error:
                            logger.error(
                                "Audio playback error in guild %s (%s): %s",
                                self.guild_id,
                                track_title,
                                error,
                            )
                        else:
                            logger.info(
                                "Finished track in guild %s: %s",
                                self.guild_id,
                                track_title,
                            )
                        self.bot.loop.call_soon_threadsafe(done_event.set)

                    self._skip_requested = False
                    try:
                        self.voice_client.play(transformed, after=_after_playback)
                    except discord.ClientException:
                        logger.exception("Failed to start playback in guild %s", self.guild_id)
                        self.current = None
                        continue

                    logger.info(
                        "Started track in guild %s: %s (buffered=%s)",
                        self.guild_id,
                        track.display_title,
                        temp_path is not None,
                    )
                    self._schedule_prefetch()
                    await self._post_now_playing()
                    await track_done.wait()
                    was_skipped = self._skip_requested
                    self._skip_requested = False
                    self.current = None

                    if not was_skipped and self.is_connected():
                        if self.loop_mode == "track":
                            self.queue.appendleft(track)
                        elif self.loop_mode == "queue":
                            self.queue.append(track)
                finally:
                    self._cleanup_temp_file(temp_path)
                    if self._current_temp_file == temp_path:
                        self._current_temp_file = None

                if not self.queue and not self.is_playing() and not self.is_paused():
                    await self._clear_now_playing(
                        finished_note="Queue finished! Use `/play` or `/playlist` to queue more tracks.",
                        keep_message=True,
                    )
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Unexpected error in music player loop for guild %s", self.guild_id)
            self.current = None
            await self._clear_now_playing()
        finally:
            self._cancel_prefetch()

    async def stop_and_disconnect(self, *, finished_note: str | None = None) -> None:
        self.queue.clear()
        self.current = None
        self.loop_mode = "off"
        self._skip_requested = False
        await self._cancel_prefetch_and_wait()

        current_task = asyncio.current_task()
        worker = self._worker_task
        if worker is not None and not worker.done() and worker is not current_task:
            worker.cancel()
            try:
                await asyncio.wait_for(asyncio.shield(worker), timeout=1.0)
            except (asyncio.CancelledError, asyncio.TimeoutError, Exception):
                pass
            if self._worker_task is worker:
                self._worker_task = None

        async with self._connect_lock:
            vc = self.voice_client
            self.voice_client = None
            if vc is not None:
                if isinstance(vc.channel, discord.VoiceChannel):
                    self._last_voice_channel = vc.channel
                try:
                    if vc.is_playing() or vc.is_paused():
                        vc.stop()
                    await vc.disconnect(force=True)
                except Exception:
                    logger.debug("Ignoring error disconnecting voice client in guild %s", self.guild_id, exc_info=True)

        self._cleanup_temp_file(self._current_temp_file)
        self._current_temp_file = None
        self._clear_prefetched_audio()

        await self._clear_now_playing(
            finished_note=finished_note or "Stopped playback and disconnected from voice."
        )


class MusicManager:
    """Coordinates per-guild music players and shared source resolution."""

    def __init__(self, bot: ErlcBot) -> None:
        self.bot = bot
        self.resolver = MusicSourceResolver()
        self.players: dict[int, GuildMusicPlayer] = {}

    def get_player(self, guild_id: int) -> GuildMusicPlayer:
        player = self.players.get(guild_id)
        if player is None:
            player = GuildMusicPlayer(self.bot, guild_id, self.resolver)
            self.players[guild_id] = player
        return player

    async def resolve_query(
        self,
        query: str,
        *,
        requester: discord.abc.User,
    ) -> ResolvedPlaylist:
        return await self.resolver.resolve(
            query,
            requester_id=requester.id,
            requester_name=getattr(requester, "display_name", str(requester)),
        )

    async def handle_voice_state_update(
        self,
        member: discord.Member,
        before: discord.VoiceState,
        after: discord.VoiceState,
    ) -> None:
        player = self.players.get(member.guild.id)
        guild_vc = member.guild.voice_client
        if player is None:
            if (
                isinstance(guild_vc, discord.VoiceClient)
                and guild_vc.channel is not None
                and not _has_human_listeners(guild_vc.channel, self.bot.user)
            ):
                try:
                    await guild_vc.disconnect(force=True)
                except Exception:
                    pass
            return

        # Bot itself was disconnected or moved to an empty VC
        if self.bot.user is not None and member.id == self.bot.user.id:
            if before.channel is not None and after.channel is None:
                await player.stop_and_disconnect(
                    finished_note="Disconnected from the voice channel."
                )
            elif (
                after.channel is not None
                and (before.channel is None or before.channel.id != after.channel.id)
                and not _has_human_listeners(after.channel, self.bot.user)
            ):
                await player.stop_and_disconnect(
                    finished_note="No one is in the voice channel, so playback stopped."
                )
            return

        vc = player.voice_client or (
            guild_vc if isinstance(guild_vc, discord.VoiceClient) else None
        )
        if vc is None or vc.channel is None:
            return

        # Only trigger when someone actually left or moved out of the bot's voice channel
        left_bot_channel = (
            before.channel is not None
            and before.channel.id == vc.channel.id
            and (after.channel is None or after.channel.id != vc.channel.id)
        )
        if not left_bot_channel:
            return

        if not _has_human_listeners(vc.channel, self.bot.user):
            player.voice_client = vc
            await player.stop_and_disconnect(
                finished_note="Everyone left the voice channel, so playback stopped."
            )

    async def close(self) -> None:
        for player in list(self.players.values()):
            try:
                await player.stop_and_disconnect()
            except Exception:
                logger.exception("Error stopping music player for guild %s", player.guild_id)
        self.players.clear()
        await self.resolver.close()
