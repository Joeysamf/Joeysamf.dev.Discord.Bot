"""Music player slash commands (/play, /playlist, /skip, /shuffle, /pause, /resume, /volume, /queue, /stop, /remove, /clear, /nowplaying, /loop)."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import discord
from discord import app_commands

from erlc_bot.config import guild_embed_colour
from erlc_bot.emojis import em
from erlc_bot.music import (
    LOOP_LABELS,
    MAX_VOLUME_PERCENT,
    MIN_VOLUME_PERCENT,
    QueuePaginationView,
    is_music_controller,
)
from erlc_bot.music_sources import MusicSourceError, detect_source

if TYPE_CHECKING:
    from erlc_bot.main import ErlcBot


def register_music_commands(bot: ErlcBot) -> None:
    async def _require_same_vc(
        interaction: discord.Interaction,
        *,
        require_dj: bool = True,
    ) -> tuple[bool, Any]:
        assert interaction.guild is not None
        player = bot.music.get_player(interaction.guild.id)
        vc = player.voice_client
        if vc is None or not vc.is_connected():
            await interaction.response.send_message(
                "Nothing is currently playing in a voice channel.",
                ephemeral=True,
            )
            return False, player
        if (
            not isinstance(interaction.user, discord.Member)
            or interaction.user.voice is None
            or interaction.user.voice.channel != vc.channel
        ):
            await interaction.response.send_message(
                f"Join **{vc.channel.name}** to control playback.",
                ephemeral=True,
            )
            return False, player
        if require_dj and not is_music_controller(interaction.user, player):
            await interaction.response.send_message(
                "You need a configured **DJ** or staff role to control playback while others are listening.",
                ephemeral=True,
            )
            return False, player
        return True, player

    async def _handle_music_enqueue(
        interaction: discord.Interaction,
        query: str,
        *,
        shuffle: bool = False,
        require_link: bool = False,
    ) -> None:
        assert interaction.guild is not None
        if (
            not isinstance(interaction.user, discord.Member)
            or interaction.user.voice is None
            or interaction.user.voice.channel is None
        ):
            await interaction.response.send_message(
                "Join a voice channel first before playing music.",
                ephemeral=True,
            )
            return

        if require_link and detect_source(query) == "search":
            await interaction.response.send_message(
                "Please provide an **Apple Music**, **Spotify**, or **YouTube** playlist/album link (or use `/play` to search by song name).",
                ephemeral=True,
            )
            return

        voice_channel = interaction.user.voice.channel
        bot_member = interaction.guild.me
        if bot_member is not None:
            perms = voice_channel.permissions_for(bot_member)
            if not (perms.connect and perms.speak):
                await interaction.response.send_message(
                    f"I need **Connect** and **Speak** permissions in **{voice_channel.name}**.",
                    ephemeral=True,
                )
                return

        await interaction.response.defer(ephemeral=True, thinking=True)

        try:
            resolved = await bot.music.resolve_query(query, requester=interaction.user)
        except MusicSourceError as exc:
            await interaction.edit_original_response(content=f"{em('failure', '❌')} {exc}")
            return

        player = bot.music.get_player(interaction.guild.id)
        fallback = (
            interaction.channel
            if isinstance(interaction.channel, discord.abc.Messageable)
            else None
        )
        try:
            await player.ensure_connected(voice_channel, fallback_channel=fallback)
        except MusicSourceError as exc:
            await interaction.edit_original_response(content=f"{em('failure', '❌')} {exc}")
            return

        count = await player.enqueue(resolved.tracks, shuffle=shuffle)

        if count > 1 or resolved.playlist_title:
            label = resolved.playlist_title or f"{resolved.source} Playlist"
            extras: list[str] = []
            if shuffle:
                extras.append("shuffled")
            if resolved.truncated:
                extras.append(f"capped at first {count} tracks")
            suffix = f" ({', '.join(extras)})" if extras else ""
            await interaction.edit_original_response(
                content=(
                    f"{em('headset', '🎶')} Queued **{count}** track{'s' if count != 1 else ''} from "
                    f"**{label}** ({resolved.source}){suffix} in **{voice_channel.name}**.\n"
                    "Controls will appear in the voice channel chat."
                )
            )
        else:
            track = resolved.tracks[0]
            await interaction.edit_original_response(
                content=(
                    f"{em('headset', '🎶')} Queued **{track.display_title}** ({track.source}) in **{voice_channel.name}**.\n"
                    "Controls will appear in the voice channel chat."
                )
            )

    @bot.tree.command(
        name="play",
        description="Play a song or playlist from Apple Music, Spotify, YouTube, or search",
    )
    @app_commands.describe(
        query="Apple Music, Spotify, or YouTube link — or a song name to search",
        shuffle="Shuffle tracks when adding a playlist or album",
    )
    @app_commands.guild_only()
    async def play_cmd(
        interaction: discord.Interaction,
        query: str,
        shuffle: bool = False,
    ) -> None:
        await _handle_music_enqueue(interaction, query, shuffle=shuffle, require_link=False)

    @bot.tree.command(
        name="playlist",
        description="Queue a playlist or album from Apple Music, Spotify, or YouTube",
    )
    @app_commands.describe(
        url="Apple Music, Spotify, or YouTube playlist/album link",
        shuffle="Shuffle the playlist before queueing",
    )
    @app_commands.guild_only()
    async def playlist_cmd(
        interaction: discord.Interaction,
        url: str,
        shuffle: bool = False,
    ) -> None:
        await _handle_music_enqueue(interaction, url, shuffle=shuffle, require_link=True)

    @bot.tree.command(name="skip", description="Skip the currently playing song")
    @app_commands.guild_only()
    async def skip_cmd(interaction: discord.Interaction) -> None:
        ok, player = await _require_same_vc(interaction)
        if not ok:
            return
        skipped = player.skip()
        if skipped is None:
            await interaction.response.send_message(
                "Nothing is currently playing to skip.",
                ephemeral=True,
            )
            return
        await interaction.response.send_message(
            f"⏭️ Skipped **{skipped.display_title}**.",
            ephemeral=True,
        )

    @bot.tree.command(name="shuffle", description="Shuffle the upcoming songs in the queue")
    @app_commands.guild_only()
    async def shuffle_cmd(interaction: discord.Interaction) -> None:
        ok, player = await _require_same_vc(interaction)
        if not ok:
            return
        count = await player.shuffle_queue()
        if count < 2:
            await interaction.response.send_message(
                "Need at least 2 upcoming tracks in the queue to shuffle.",
                ephemeral=True,
            )
            return
        await interaction.response.send_message(
            f"🔀 Shuffled **{count}** upcoming tracks in the queue!",
            ephemeral=True,
        )

    @bot.tree.command(name="pause", description="Pause the currently playing song")
    @app_commands.guild_only()
    async def pause_cmd(interaction: discord.Interaction) -> None:
        ok, player = await _require_same_vc(interaction)
        if not ok:
            return
        if not player.pause():
            await interaction.response.send_message(
                "Playback is already paused or nothing is playing.",
                ephemeral=True,
            )
            return
        await player.refresh_now_playing()
        await interaction.response.send_message("⏸️ Playback paused.", ephemeral=True)

    @bot.tree.command(name="resume", description="Resume the paused song")
    @app_commands.guild_only()
    async def resume_cmd(interaction: discord.Interaction) -> None:
        ok, player = await _require_same_vc(interaction)
        if not ok:
            return
        if not player.resume():
            await interaction.response.send_message(
                "Playback is not paused.",
                ephemeral=True,
            )
            return
        await player.refresh_now_playing()
        await interaction.response.send_message("▶️ Playback resumed.", ephemeral=True)

    @bot.tree.command(
        name="volume",
        description="Set the music playback volume (0-200%)",
    )
    @app_commands.describe(level="Volume percentage from 0 to 200")
    @app_commands.guild_only()
    async def volume_cmd(
        interaction: discord.Interaction,
        level: app_commands.Range[int, MIN_VOLUME_PERCENT, MAX_VOLUME_PERCENT],
    ) -> None:
        ok, player = await _require_same_vc(interaction)
        if not ok:
            return
        actual = await player.set_volume(level)
        await interaction.response.send_message(
            f"🔊 Volume set to **{actual}%**.",
            ephemeral=True,
        )

    @bot.tree.command(name="queue", description="Show the current song and upcoming queue")
    @app_commands.guild_only()
    async def queue_cmd(interaction: discord.Interaction) -> None:
        assert interaction.guild is not None
        player = bot.music.get_player(interaction.guild.id)
        if player.current is None and not player.queue:
            await interaction.response.send_message(
                "The music queue is currently empty.",
                ephemeral=True,
            )
            return

        view = QueuePaginationView(player, author_id=interaction.user.id, page=1)
        embed = view._sync_buttons()
        await interaction.response.send_message(embed=embed, view=view, ephemeral=True)

    @bot.tree.command(
        name="remove",
        description="Remove a specific track from the upcoming queue by its position",
    )
    @app_commands.describe(position="1-based position in the upcoming queue (see /queue)")
    @app_commands.guild_only()
    async def remove_cmd(
        interaction: discord.Interaction,
        position: app_commands.Range[int, 1, 500],
    ) -> None:
        ok, player = await _require_same_vc(interaction)
        if not ok:
            return
        removed = await player.remove_track(position - 1)
        if removed is None:
            await interaction.response.send_message(
                f"No track at queue position **#{position}** (queue has {len(player.queue)} upcoming track{'s' if len(player.queue) != 1 else ''}).",
                ephemeral=True,
            )
            return
        await interaction.response.send_message(
            f"{em('trashcan', '🗑️')} Removed **#{position}: {removed.display_title}** from the queue.",
            ephemeral=True,
        )

    @bot.tree.command(
        name="clear",
        description="Clear all upcoming tracks from the queue (keeps current track playing)",
    )
    @app_commands.guild_only()
    async def clear_cmd(interaction: discord.Interaction) -> None:
        ok, player = await _require_same_vc(interaction)
        if not ok:
            return
        cleared = await player.clear_queue()
        if cleared == 0:
            await interaction.response.send_message(
                "The upcoming queue is already empty.",
                ephemeral=True,
            )
            return
        await interaction.response.send_message(
            f"{em('trashcan', '🧹')} Cleared **{cleared}** upcoming track{'s' if cleared != 1 else ''} from the queue.",
            ephemeral=True,
        )

    @bot.tree.command(
        name="nowplaying",
        description="Repost the live Now Playing card with interactive controls",
    )
    @app_commands.guild_only()
    async def nowplaying_cmd(interaction: discord.Interaction) -> None:
        assert interaction.guild is not None
        player = bot.music.get_player(interaction.guild.id)
        if player.current is None:
            await interaction.response.send_message(
                "Nothing is currently playing.",
                ephemeral=True,
            )
            return
        await interaction.response.defer(ephemeral=True)
        fallback = (
            interaction.channel
            if isinstance(interaction.channel, discord.abc.Messageable)
            else None
        )
        msg = await player.repost_now_playing(target_channel=fallback)
        if msg is not None:
            await interaction.edit_original_response(
                content=f"{em('headset', '🎵')} Reposted the Now Playing controls for **{player.current.display_title}**."
            )
        else:
            await interaction.edit_original_response(
                content="Could not post the Now Playing embed in the voice channel."
            )

    @bot.tree.command(
        name="loop",
        description="Set the music repeat/loop mode (off, track, or queue)",
    )
    @app_commands.describe(mode="Loop mode: off, track (repeat current song), or queue (repeat all)")
    @app_commands.choices(
        mode=[
            app_commands.Choice(name="Off", value="off"),
            app_commands.Choice(name="Track (Repeat Current)", value="track"),
            app_commands.Choice(name="Queue (Repeat All)", value="queue"),
        ]
    )
    @app_commands.guild_only()
    async def loop_cmd(
        interaction: discord.Interaction,
        mode: str,
    ) -> None:
        ok, player = await _require_same_vc(interaction)
        if not ok:
            return
        actual = await player.set_loop_mode(mode)
        label, emoji = LOOP_LABELS.get(actual, LOOP_LABELS["off"])
        await interaction.response.send_message(
            f"{emoji} Set **{label}**.",
            ephemeral=True,
        )

    @bot.tree.command(
        name="stop",
        description="Stop music playback, clear the queue, and leave the voice channel",
    )
    @app_commands.guild_only()
    async def stop_cmd(interaction: discord.Interaction) -> None:
        ok, player = await _require_same_vc(interaction)
        if not ok:
            return
        await interaction.response.defer(ephemeral=True)
        await player.stop_and_disconnect()
        await interaction.edit_original_response(
            content="⏹️ Stopped playback, cleared the queue, and disconnected."
        )

    @bot.tree.command(name="replay", description="Restart the currently playing song from the beginning")
    @app_commands.guild_only()
    async def replay_cmd(interaction: discord.Interaction) -> None:
        ok, player = await _require_same_vc(interaction)
        if not ok:
            return
        replayed = await player.replay_current()
        if replayed is None:
            await interaction.response.send_message(
                "Nothing is currently playing to replay.", ephemeral=True
            )
            return
        await interaction.response.send_message(
            f"⏮️ Replaying **{replayed.display_title}**.", ephemeral=True
        )

    @bot.tree.command(
        name="247",
        description="Toggle 24/7 mode (keep the bot connected to the voice channel when idle)",
    )
    @app_commands.guild_only()
    async def mode_247_cmd(interaction: discord.Interaction) -> None:
        ok, player = await _require_same_vc(interaction)
        if not ok:
            return
        player.stay_247 = not player.stay_247
        status_text = "**enabled** (will stay in VC when idle)" if player.stay_247 else "**disabled**"
        await interaction.response.send_message(
            f"📻 24/7 voice mode is now {status_text}.", ephemeral=True
        )

    saved_group = app_commands.Group(
        name="savedplaylist",
        description="Save, load, list, and delete reusable server music playlists",
        guild_only=True,
    )

    @saved_group.command(name="save", description="Save the current playing track + queue as a named server playlist")
    @app_commands.describe(name="Playlist name (e.g. Patrol Vibes)")
    async def savedplaylist_save_cmd(interaction: discord.Interaction, name: str) -> None:
        assert interaction.guild is not None
        player = bot.music.get_player(interaction.guild.id)
        if not is_music_controller(interaction.user, player):
            await interaction.response.send_message(
                "You need a configured **DJ** or staff role to save playlists.", ephemeral=True
            )
            return
        all_tracks = []
        if player.current is not None:
            all_tracks.append(player.current)
        all_tracks.extend(list(player.queue))
        if not all_tracks:
            await interaction.response.send_message(
                "Nothing is currently playing or queued to save.", ephemeral=True
            )
            return
        serialized = [
            {
                "title": t.title,
                "artist": t.artist,
                "duration": t.duration,
                "webpage_url": t.webpage_url,
                "search_query": t.search_query,
                "thumbnail_url": t.thumbnail_url,
                "source": t.source,
            }
            for t in all_tracks[:100]
        ]
        saved = await bot.db.run(
            bot.db.save_playlist,
            interaction.guild.id,
            name.strip(),
            interaction.user.id,
            serialized,
        )
        await interaction.response.send_message(
            f"{em('checkmark', '✅')} Saved playlist **{saved['name']}** with **{len(saved['tracks'])}** track{'s' if len(saved['tracks']) != 1 else ''}.",
            ephemeral=True,
        )

    @saved_group.command(name="load", description="Queue a previously saved server playlist into your voice channel")
    @app_commands.describe(
        name="Name of the saved playlist",
        shuffle="Shuffle tracks when loading",
    )
    async def savedplaylist_load_cmd(
        interaction: discord.Interaction,
        name: str,
        shuffle: bool = False,
    ) -> None:
        assert interaction.guild is not None
        if (
            not isinstance(interaction.user, discord.Member)
            or interaction.user.voice is None
            or interaction.user.voice.channel is None
        ):
            await interaction.response.send_message(
                "Join a voice channel first before loading a playlist.", ephemeral=True
            )
            return
        playlist = await bot.db.run(bot.db.get_playlist, interaction.guild.id, name.strip())
        if playlist is None or not playlist.get("tracks"):
            await interaction.response.send_message(
                f"{em('failure', '❌')} Saved playlist `{name.strip()}` was not found.",
                ephemeral=True,
            )
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        from erlc_bot.music_sources import Track

        tracks = [
            Track(
                title=str(item.get("title") or "Unknown"),
                artist=item.get("artist"),
                duration=item.get("duration"),
                webpage_url=item.get("webpage_url"),
                search_query=item.get("search_query"),
                thumbnail_url=item.get("thumbnail_url"),
                source=str(item.get("source") or "YouTube"),
                playlist_title=str(playlist["name"]),
                requester_id=interaction.user.id,
                requester_name=interaction.user.display_name,
            )
            for item in playlist["tracks"]
            if isinstance(item, dict)
        ]
        player = bot.music.get_player(interaction.guild.id)
        fallback = (
            interaction.channel
            if isinstance(interaction.channel, discord.abc.Messageable)
            else None
        )
        try:
            await player.ensure_connected(interaction.user.voice.channel, fallback_channel=fallback)
        except MusicSourceError as exc:
            await interaction.edit_original_response(content=f"{em('failure', '❌')} {exc}")
            return
        count = await player.enqueue(tracks, shuffle=shuffle)
        await interaction.edit_original_response(
            content=f"{em('headset', '🎶')} Loaded saved playlist **{playlist['name']}** ({count} track{'s' if count != 1 else ''})."
        )

    @saved_group.command(name="list", description="List all saved playlists in this server")
    async def savedplaylist_list_cmd(interaction: discord.Interaction) -> None:
        assert interaction.guild is not None
        rows = await bot.db.run(bot.db.list_playlists, interaction.guild.id)
        if not rows:
            await interaction.response.send_message(
                "No saved playlists exist yet. Use `/savedplaylist save` while music is queued.",
                ephemeral=True,
            )
            return
        lines = [
            f"• **{r['name']}** — {r['track_count']} track{'s' if r['track_count'] != 1 else ''} (by <@{r['created_by']}>)"
            for r in rows[:25]
        ]
        embed = discord.Embed(
            title=f"🎶 Saved Server Playlists ({len(rows)})",
            description="\n".join(lines)[:4096],
            colour=guild_embed_colour(bot, interaction.guild.id),
        )
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @saved_group.command(name="delete", description="Delete a saved server playlist")
    @app_commands.describe(name="Name of the saved playlist to delete")
    async def savedplaylist_delete_cmd(interaction: discord.Interaction, name: str) -> None:
        assert interaction.guild is not None
        player = bot.music.get_player(interaction.guild.id)
        if not is_music_controller(interaction.user, player):
            await interaction.response.send_message(
                "You need a configured **DJ** or staff role to delete saved playlists.",
                ephemeral=True,
            )
            return
        deleted = await bot.db.run(bot.db.delete_playlist, interaction.guild.id, name.strip())
        if not deleted:
            await interaction.response.send_message(
                f"Saved playlist `{name.strip()}` was not found.", ephemeral=True
            )
            return
        await interaction.response.send_message(
            f"{em('trashcan', '🗑️')} Deleted saved playlist **{name.strip()}**.",
            ephemeral=True,
        )

    bot.tree.add_command(saved_group)
