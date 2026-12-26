import asyncio
import json
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import discord

from erlc_bot.main import ErlcBot
from erlc_bot.music import (
    GuildMusicPlayer,
    NowPlayingView,
    build_now_playing_embed,
)
from erlc_bot.music_sources import (
    MusicSourceResolver,
    ResolvedPlaylist,
    Track,
    _extract_apple_music_html,
    _extract_spotify_embed_data,
    detect_source,
    find_ffmpeg_executable,
    parse_iso8601_duration,
    parse_spotify_ref,
)


def test_detect_source_and_spotify_ref() -> None:
    assert detect_source("https://open.spotify.com/playlist/37i9dQZF1DXcBWIGoYBM5M?si=abc") == "spotify"
    assert detect_source("https://open.spotify.com/intl-en/album/12345") == "spotify"
    assert detect_source("spotify:track:4cOdK2wGLETKBW3PvgPWqT") == "spotify"
    assert detect_source("https://music.apple.com/us/playlist/todays-hits/pl.f4d106fed2bd41149aaacabb233eb5eb") == "apple_music"
    assert detect_source("https://music.apple.com/us/album/midnights/1649434004?i=1649434007") == "apple_music"
    assert detect_source("https://www.youtube.com/playlist?list=PL12345") == "youtube"
    assert detect_source("https://youtu.be/dQw4w9WgXcQ") == "youtube"
    assert detect_source("https://music.youtube.com/watch?v=dQw4w9WgXcQ") == "youtube"
    assert detect_source("lofi hip hop beats") == "search"

    assert parse_spotify_ref("https://open.spotify.com/playlist/37i9dQZF1DXcBWIGoYBM5M?si=1") == (
        "playlist",
        "37i9dQZF1DXcBWIGoYBM5M",
    )
    assert parse_spotify_ref("https://open.spotify.com/intl-en/track/abc123") == ("track", "abc123")
    assert parse_iso8601_duration("PT3M45S") == 225
    assert parse_iso8601_duration("PT1H2M3S") == 3723
    assert parse_iso8601_duration("invalid") is None


def test_spotify_embed_playlist_parser() -> None:
    payload = {
        "props": {
            "pageProps": {
                "state": {
                    "data": {
                        "entity": {
                            "name": "Road Trip Mix",
                            "coverArt": {"sources": [{"url": "https://i.scdn.co/image/cover.jpg"}]},
                            "trackList": [
                                {
                                    "title": "Blinding Lights",
                                    "subtitle": "The\xa0Weeknd",
                                    "duration": 200040,
                                    "uri": "spotify:track:0VjIjW4GlUZAMYd2vXMi3b",
                                },
                                {
                                    "title": "Levitating",
                                    "subtitle": "Dua Lipa",
                                    "duration": 203064,
                                    "uri": "spotify:track:463CkQjx2Zk1yXoBuierM9",
                                },
                            ],
                        }
                    }
                }
            }
        }
    }
    html = f'<html><script id="__NEXT_DATA__" type="application/json">{json.dumps(payload)}</script></html>'
    resolved = _extract_spotify_embed_data(
        html, "playlist", "https://open.spotify.com/playlist/test123"
    )
    assert resolved.source == "Spotify"
    assert resolved.playlist_title == "Road Trip Mix"
    assert len(resolved.tracks) == 2
    assert resolved.tracks[0].title == "Blinding Lights"
    assert resolved.tracks[0].artist == "The Weeknd"
    assert resolved.tracks[0].duration == 200
    assert resolved.tracks[0].webpage_url == "https://open.spotify.com/track/0VjIjW4GlUZAMYd2vXMi3b"
    assert resolved.tracks[0].thumbnail_url == "https://i.scdn.co/image/cover.jpg"


def test_apple_music_playlist_parsers() -> None:
    # 1. Serialized server data format
    server_data = [
        {
            "data": {
                "sections": [
                    {
                        "items": [
                            {
                                "title": "Cruel Summer",
                                "artistName": "Taylor Swift",
                                "duration": 178426,
                                "contentDescriptor": {
                                    "kind": "song",
                                    "url": "https://music.apple.com/us/song/cruel-summer/1468058171",
                                },
                                "artwork": {
                                    "dictionary": {
                                        "url": "https://is1-ssl.mzstatic.com/image/thumb/art/{w}x{h}bb.jpg"
                                    }
                                },
                            },
                            {
                                "title": "As It Was",
                                "subtitleLinks": [{"title": "Harry Styles"}],
                                "durationInMillis": 167303,
                                "trackNumber": 2,
                            },
                        ]
                    }
                ]
            }
        }
    ]
    html = (
        '<html><head><meta property="og:title" content="Top Hits on Apple Music" />'
        '<meta property="og:image" content="https://is1-ssl.mzstatic.com/cover/100x100bb.jpg" /></head>'
        f'<script id="serialized-server-data" type="application/json">{json.dumps(server_data)}</script></html>'
    )
    resolved = _extract_apple_music_html(
        html, "https://music.apple.com/us/playlist/top-hits/pl.123"
    )
    assert resolved.source == "Apple Music"
    assert resolved.playlist_title == "Top Hits"
    assert len(resolved.tracks) == 2
    assert resolved.tracks[0].display_title == "Taylor Swift — Cruel Summer"
    assert resolved.tracks[0].duration == 178
    assert resolved.tracks[0].thumbnail_url == "https://is1-ssl.mzstatic.com/image/thumb/art/512x512bb.jpg"
    assert resolved.tracks[1].artist == "Harry Styles"

    # 2. JSON-LD fallback format
    ld_json = {
        "@type": "MusicPlaylist",
        "name": "Chill Vibes",
        "track": [
            {
                "@type": "MusicRecording",
                "name": "Sunset Lover",
                "byArtist": {"name": "Petit Biscuit"},
                "duration": "PT3M57S",
                "url": "https://music.apple.com/us/song/sunset-lover/1",
            }
        ],
    }
    html_ld = f'<html><script type="application/ld+json">{json.dumps(ld_json)}</script></html>'
    resolved_ld = _extract_apple_music_html(
        html_ld, "https://music.apple.com/us/playlist/chill-vibes/pl.456"
    )
    assert resolved_ld.playlist_title == "Chill Vibes"
    assert len(resolved_ld.tracks) == 1
    assert resolved_ld.tracks[0].display_title == "Petit Biscuit — Sunset Lover"
    assert resolved_ld.tracks[0].duration == 237


def test_ffmpeg_executable_available() -> None:
    exe = find_ffmpeg_executable()
    assert exe
    assert Path(exe).exists()


def test_now_playing_embed_controls_and_commands(tmp_path: Path) -> None:
    async def _run() -> None:
        bot = ErlcBot(config_path=tmp_path / "guilds.json")
        bot._register_app_commands()

        for name in ("play", "playlist", "skip", "shuffle", "pause", "resume", "volume", "queue", "stop"):
            assert bot.tree.get_command(name) is not None, f"Missing slash command /{name}"

        player: GuildMusicPlayer = bot.music.get_player(101)
        vc_channel = MagicMock(spec=discord.VoiceChannel)
        vc_channel.id = 5050
        vc_channel.name = "Lounge VC"
        vc_channel.edit = AsyncMock()
        sent_msg = MagicMock(spec=discord.Message)
        sent_msg.channel = vc_channel
        sent_msg.edit = AsyncMock()
        sent_msg.delete = AsyncMock()
        vc_channel.send = AsyncMock(return_value=sent_msg)

        vc = MagicMock(spec=discord.VoiceClient)
        vc.channel = vc_channel
        vc.is_connected.return_value = True
        vc.is_playing.return_value = True
        vc.is_paused.return_value = False
        vc.source = MagicMock(spec=discord.PCMVolumeTransformer)
        vc.source.volume = 0.75

        def _pause() -> None:
            vc.is_playing.return_value = False
            vc.is_paused.return_value = True

        def _resume() -> None:
            vc.is_playing.return_value = True
            vc.is_paused.return_value = False

        vc.pause.side_effect = _pause
        vc.resume.side_effect = _resume
        vc.stop = MagicMock()
        vc.disconnect = AsyncMock()

        player.voice_client = vc
        player.current = Track(
            title="Never Gonna Give You Up",
            artist="Rick Astley",
            duration=213,
            webpage_url="https://www.youtube.com/watch?v=dQw4w9WgXcQ",
            thumbnail_url="https://i.ytimg.com/vi/dQw4w9WgXcQ/hqdefault.jpg",
            source="YouTube",
            playlist_title="Classics",
            requester_id=777,
        )
        player.queue.append(Track(title="Take On Me", artist="a-ha", duration=225, source="Spotify"))

        # Post Now Playing embed directly to the voice channel's chat & set voice status
        await player._post_now_playing()
        vc_channel.send.assert_awaited_once()
        vc_channel.edit.assert_awaited_once_with(
            status="🎵 Never Gonna Give You Up — Rick Astley"
        )
        sent_kwargs = vc_channel.send.call_args.kwargs
        embed: discord.Embed = sent_kwargs["embed"]
        view: NowPlayingView = sent_kwargs["view"]
        assert embed.title == "🎵 Now Playing"
        assert "Rick Astley — Never Gonna Give You Up" in (embed.description or "")
        assert view.pause_button.disabled is False
        assert view.play_button.disabled is True
        assert view.volume_modal_button.label == "Volume (75%)"

        # Test Pause -> Play -> Volume adjustments via commands & player methods
        assert player.pause() is True
        await player.sync_voice_status()
        vc_channel.edit.assert_awaited_with(
            status="⏸️ Never Gonna Give You Up — Rick Astley"
        )
        view.sync_button_states()
        assert view.pause_button.disabled is True
        assert view.play_button.disabled is False
        paused_embed = build_now_playing_embed(player)
        assert paused_embed.title == "⏸️ Paused"

        assert player.resume() is True
        await player.sync_voice_status()
        vc_channel.edit.assert_awaited_with(
            status="🎵 Never Gonna Give You Up — Rick Astley"
        )
        view.sync_button_states()
        assert view.pause_button.disabled is False
        assert view.play_button.disabled is True

        new_vol = await player.set_volume(120)
        assert new_vol == 120
        assert player.volume_percent == 120
        assert vc.source.volume == 1.2
        assert view.volume_modal_button.label == "Volume (120%)"

        # Test /playlist rejects non-link search text while accepting playlist links
        playlist_cmd = bot.tree.get_command("playlist")
        assert playlist_cmd is not None

        member = MagicMock(spec=discord.Member)
        member.id = 777
        member.display_name = "Joey"
        member.voice = SimpleNamespace(channel=vc_channel)

        bad_interaction = MagicMock(spec=discord.Interaction)
        bad_interaction.guild = SimpleNamespace(id=101, me=None)
        bad_interaction.user = member
        bad_interaction.response = SimpleNamespace(send_message=AsyncMock(), defer=AsyncMock())
        await playlist_cmd.callback(bad_interaction, "not a url", False)
        bad_interaction.response.send_message.assert_awaited_once()
        assert "Apple Music" in bad_interaction.response.send_message.call_args.args[0]

        # Test /playlist queues tracks with mocked resolver
        bot.music.resolve_query = AsyncMock(  # type: ignore[method-assign]
            return_value=ResolvedPlaylist(
                tracks=[
                    Track(title="Song A", artist="Artist A", source="Spotify", playlist_title="My Mix"),
                    Track(title="Song B", artist="Artist B", source="Spotify", playlist_title="My Mix"),
                ],
                source="Spotify",
                playlist_title="My Mix",
            )
        )
        player._ensure_worker = MagicMock()  # type: ignore[method-assign]

        good_interaction = MagicMock(spec=discord.Interaction)
        good_interaction.guild = SimpleNamespace(id=101, me=None)
        good_interaction.channel = vc_channel
        good_interaction.user = member
        good_interaction.response = SimpleNamespace(send_message=AsyncMock(), defer=AsyncMock())
        good_interaction.edit_original_response = AsyncMock()

        await playlist_cmd.callback(
            good_interaction,
            "https://open.spotify.com/playlist/37i9dQZF1DXcBWIGoYBM5M",
            False,
        )
        good_interaction.edit_original_response.assert_awaited_once()
        assert "Queued **2** tracks" in good_interaction.edit_original_response.call_args.kwargs["content"]
        assert len(player.queue) == 3

        # Test /shuffle command & shuffle button state
        view.sync_button_states()
        assert view.shuffle_button.disabled is False
        shuffle_cmd = bot.tree.get_command("shuffle")
        assert shuffle_cmd is not None
        shuffle_interaction = MagicMock(spec=discord.Interaction)
        shuffle_interaction.guild = SimpleNamespace(id=101)
        shuffle_interaction.user = member
        shuffle_interaction.response = SimpleNamespace(send_message=AsyncMock())
        await shuffle_cmd.callback(shuffle_interaction)
        shuffle_interaction.response.send_message.assert_awaited_once()
        assert "Shuffled **3**" in shuffle_interaction.response.send_message.call_args.args[0]

        # Test Shuffle button callback (uses followup.send without unsupported delete_after)
        btn_interaction = MagicMock(spec=discord.Interaction)
        btn_interaction.response = SimpleNamespace(edit_message=AsyncMock(), send_message=AsyncMock())
        btn_interaction.followup = SimpleNamespace(send=AsyncMock())
        await view.shuffle_button.callback(btn_interaction)
        btn_interaction.response.edit_message.assert_awaited_once()
        btn_interaction.followup.send.assert_awaited_once_with(
            "🔀 Shuffled **3** upcoming tracks!",
            ephemeral=True,
        )

        # Test advancing / skipping updates the existing embed in-place instead of sending a new one
        sent_msg.edit.reset_mock()
        player.current = player.queue.popleft()
        await player._post_now_playing()
        assert vc_channel.send.await_count == 1
        sent_msg.edit.assert_awaited_once()
        updated_embed: discord.Embed = sent_msg.edit.call_args.kwargs["embed"]
        assert player.current.display_title in (updated_embed.description or "")

        # Test bot automatically leaves when the last human leaves the VC (even without member cache)
        bot_id = 9999
        bot_user = SimpleNamespace(id=bot_id, bot=True)
        bot._connection.user = bot_user

        guild = MagicMock(spec=discord.Guild)
        guild.id = 101
        guild.voice_client = vc
        guild.get_channel.return_value = vc_channel
        guild.get_member.side_effect = lambda uid: bot_user if uid == bot_id else None
        vc_channel.guild = guild
        vc_channel.members = []
        vc_channel.voice_states = {bot_id: SimpleNamespace(channel=vc_channel)}

        leaving_member = MagicMock(spec=discord.Member)
        leaving_member.id = 777
        leaving_member.bot = False
        leaving_member.guild = guild

        await bot.on_voice_state_update(
            leaving_member,
            SimpleNamespace(channel=vc_channel),
            SimpleNamespace(channel=None),
        )
        vc.disconnect.assert_awaited_once_with(force=True)
        vc_channel.edit.assert_awaited_with(status=None)
        assert player.voice_client is None
        assert len(player.queue) == 0

        await bot.close()

    asyncio.run(_run())


def test_temp_audio_file_cleaned_up_on_disconnect(tmp_path: Path) -> None:
    async def _run() -> None:
        bot = ErlcBot(config_path=tmp_path / "guilds.json")
        player = bot.music.get_player(202)
        fake_audio = tmp_path / "cached_track.webm"
        fake_audio.write_bytes(b"audio-bytes")
        player._current_temp_file = fake_audio

        await player.stop_and_disconnect()
        assert not fake_audio.exists()
        assert player._current_temp_file is None

        await bot.close()

    asyncio.run(_run())


def _make_player_harness(tmp_path: Path):
    """Build a GuildMusicPlayer with mocked VC/FFmpeg suitable for prefetch tests."""
    loop = asyncio.get_running_loop()
    bot = SimpleNamespace(loop=loop, user=SimpleNamespace(id=9999, bot=True))
    resolver = MagicMock()
    player = GuildMusicPlayer(bot, 303, resolver)

    vc_channel = MagicMock(spec=discord.VoiceChannel)
    vc_channel.id = 6060
    vc_channel.name = "Music VC"
    vc_channel.guild = None
    vc_channel.members = [SimpleNamespace(id=123, bot=False)]
    vc_channel.voice_states = {}
    vc_channel.edit = AsyncMock()
    sent_msg = MagicMock(spec=discord.Message)
    sent_msg.channel = vc_channel
    sent_msg.edit = AsyncMock()
    sent_msg.delete = AsyncMock()
    vc_channel.send = AsyncMock(return_value=sent_msg)

    vc = MagicMock(spec=discord.VoiceClient)
    vc.channel = vc_channel
    vc.is_connected.return_value = True
    vc.is_playing.return_value = False
    vc.is_paused.return_value = False
    vc.disconnect = AsyncMock()

    state: dict[str, object] = {
        "after": None,
        "started": [],
        "play_times": [],
        "ffmpeg_calls": [],
    }

    def _play(source, after=None) -> None:
        state["after"] = after
        vc.is_playing.return_value = True
        vc.source = source
        state["started"].append(player.current)
        state["play_times"].append(time.perf_counter())

    def _stop() -> None:
        vc.is_playing.return_value = False
        cb = state["after"]
        state["after"] = None
        if cb is not None:
            cb(None)

    vc.play.side_effect = _play
    vc.stop.side_effect = _stop
    player.voice_client = vc

    def _fake_ffmpeg(source_target, **kwargs):
        state["ffmpeg_calls"].append((source_target, kwargs))
        src = MagicMock()
        src.is_opus.return_value = False
        src.read.return_value = b""
        return src

    return player, resolver, vc, vc_channel, sent_msg, state, _fake_ffmpeg


def test_prefetch_and_instant_skip_transition(tmp_path: Path) -> None:
    async def _run() -> None:
        player, resolver, _vc, vc_channel, sent_msg, state, fake_ffmpeg = _make_player_harness(
            tmp_path
        )

        t1 = Track(title="Song One", artist="Artist 1", source="YouTube")
        t2 = Track(title="Song Two", artist="Artist 2", source="Spotify")
        t3 = Track(title="Song Three", artist="Artist 3", source="Spotify")

        prepare_calls: list[str] = []
        created_files: dict[str, Path] = {}

        async def _fake_prepare(track: Track):
            prepare_calls.append(track.title)
            await asyncio.sleep(0.05)
            audio_file = tmp_path / f"{track.title.replace(' ', '_').lower()}.webm"
            audio_file.write_bytes(b"fake-opus-data")
            created_files[track.title] = audio_file
            return str(audio_file), {}, audio_file

        resolver.prepare_audio = AsyncMock(side_effect=_fake_prepare)

        with (
            patch("erlc_bot.music.find_ffmpeg_executable", return_value="/usr/bin/ffmpeg"),
            patch("erlc_bot.music.discord.FFmpegPCMAudio", side_effect=fake_ffmpeg),
            patch("erlc_bot.music.discord.PCMVolumeTransformer", side_effect=lambda src, volume: src),
        ):
            await player.enqueue([t1, t2, t3])

            # Wait for Track 1 to start AND Track 2 to finish prefetching in the background
            for _ in range(100):
                if (
                    len(state["started"]) >= 1
                    and player._prefetched_audio is not None
                    and player._prefetched_audio.track is t2
                ):
                    break
                await asyncio.sleep(0.01)

            assert player.current is t1
            assert player._prefetched_audio is not None
            assert player._prefetched_audio.track is t2
            assert created_files["Song Two"].exists()
            assert prepare_calls == ["Song One", "Song Two"]

            # Skip Track 1 -> Track 2 should start nearly instantaneously from prefetched cache
            t_skip = time.perf_counter()
            skipped = player.skip()
            assert skipped is t1

            for _ in range(100):
                if len(state["started"]) >= 2:
                    break
                await asyncio.sleep(0.005)

            transition_elapsed = state["play_times"][1] - t_skip
            assert player.current is t2
            assert transition_elapsed < 0.5
            # Track 2 must NOT have been prepared a second time
            assert prepare_calls.count("Song Two") == 1
            # Track 1's temp file must be unlinked after playback ended
            assert not created_files["Song One"].exists()
            # Voice status & Now Playing embed were updated in-place for Track 2
            vc_channel.edit.assert_awaited_with(status="🎵 Song Two — Artist 2")
            assert sent_msg.edit.await_count >= 1

            # Wait for Track 3 prefetch to complete, then stop_and_disconnect
            for _ in range(100):
                if player._prefetched_audio is not None and player._prefetched_audio.track is t3:
                    break
                await asyncio.sleep(0.01)

            assert created_files["Song Three"].exists()
            await player.stop_and_disconnect()

            # Zero leaked temp files after stop/disconnect
            assert not created_files["Song Two"].exists()
            assert not created_files["Song Three"].exists()
            assert player._prefetched_audio is None
            assert player._prefetch_task is None
            assert player._current_temp_file is None

    asyncio.run(_run())


def test_skip_reuses_inflight_prefetch_without_duplicate_prepare(tmp_path: Path) -> None:
    async def _run() -> None:
        player, resolver, _vc, _vc_channel, _sent_msg, state, fake_ffmpeg = _make_player_harness(
            tmp_path
        )

        t1 = Track(title="First", source="YouTube")
        t2 = Track(title="Second", source="Spotify")

        t2_started = asyncio.Event()
        t2_release = asyncio.Event()
        prepare_calls: list[str] = []

        async def _fake_prepare(track: Track):
            prepare_calls.append(track.title)
            audio_file = tmp_path / f"{track.title.lower()}.webm"
            if track is t2:
                t2_started.set()
                await t2_release.wait()
            audio_file.write_bytes(b"audio")
            return str(audio_file), {}, audio_file

        resolver.prepare_audio = AsyncMock(side_effect=_fake_prepare)

        with (
            patch("erlc_bot.music.find_ffmpeg_executable", return_value="/usr/bin/ffmpeg"),
            patch("erlc_bot.music.discord.FFmpegPCMAudio", side_effect=fake_ffmpeg),
            patch("erlc_bot.music.discord.PCMVolumeTransformer", side_effect=lambda src, volume: src),
        ):
            await player.enqueue([t1, t2])
            await asyncio.wait_for(t2_started.wait(), timeout=2.0)

            # Skip while t2 prefetch is STILL in-flight
            player.skip()
            await asyncio.sleep(0.02)
            t2_release.set()

            for _ in range(100):
                if len(state["started"]) >= 2:
                    break
                await asyncio.sleep(0.01)

            assert player.current is t2
            assert prepare_calls == ["First", "Second"]
            await player.stop_and_disconnect()

    asyncio.run(_run())


def test_prefetch_temp_files_cleaned_up_on_shuffle_removal_and_clear(tmp_path: Path) -> None:
    async def _run() -> None:
        player, resolver, _vc, _vc_channel, _sent_msg, state, fake_ffmpeg = _make_player_harness(
            tmp_path
        )

        t1 = Track(title="NowPlaying", source="YouTube")
        t2 = Track(title="UpNextA", source="Spotify")
        t3 = Track(title="UpNextB", source="Spotify")
        t4 = Track(title="UpNextC", source="Spotify")

        created: dict[str, Path] = {}

        async def _fake_prepare(track: Track):
            path = tmp_path / f"{track.title.lower()}.webm"
            path.write_bytes(b"bytes")
            created[track.title] = path
            return str(path), {}, path

        resolver.prepare_audio = AsyncMock(side_effect=_fake_prepare)

        with (
            patch("erlc_bot.music.find_ffmpeg_executable", return_value="/usr/bin/ffmpeg"),
            patch("erlc_bot.music.discord.FFmpegPCMAudio", side_effect=fake_ffmpeg),
            patch("erlc_bot.music.discord.PCMVolumeTransformer", side_effect=lambda src, volume: src),
        ):
            await player.enqueue([t1, t2, t3, t4])

            for _ in range(100):
                if player._prefetched_audio is not None and player._prefetched_audio.track is t2:
                    break
                await asyncio.sleep(0.01)

            assert created["UpNextA"].exists()

            # 1. Deterministic shuffle that moves UpNextA away from index 0
            with patch("erlc_bot.music.random.shuffle", side_effect=lambda items: items.reverse()):
                await player.shuffle_queue(refresh_message=False)

            assert not created["UpNextA"].exists(), "Old prefetched file must be unlinked on shuffle"
            assert player.queue[0] is t4

            # New queue head (UpNextC) should be prefetched automatically
            for _ in range(100):
                if player._prefetched_audio is not None and player._prefetched_audio.track is t4:
                    break
                await asyncio.sleep(0.01)
            assert created["UpNextC"].exists()

            # 2. Removing queue[0] (UpNextC) must unlink its prefetched file and prefetch UpNextB
            removed = await player.remove_track(0, refresh_message=False)
            assert removed is t4
            assert not created["UpNextC"].exists(), "Removed head track's prefetched file must be unlinked"
            assert player.queue[0] is t3

            for _ in range(100):
                if player._prefetched_audio is not None and player._prefetched_audio.track is t3:
                    break
                await asyncio.sleep(0.01)
            assert created["UpNextB"].exists()

            # 3. Clearing the queue must unlink the prefetched file
            cleared = await player.clear_queue(refresh_message=False)
            assert cleared == 2
            assert not created["UpNextB"].exists(), "Prefetched file must be unlinked on queue clear"
            assert player._prefetched_audio is None

            await player.stop_and_disconnect()
            assert not created["NowPlaying"].exists()

    asyncio.run(_run())


def test_livestream_fallback_works_with_prefetch(tmp_path: Path) -> None:
    async def _run() -> None:
        player, resolver, _vc, _vc_channel, _sent_msg, state, fake_ffmpeg = _make_player_harness(
            tmp_path
        )

        t1 = Track(title="Normal Song", source="YouTube")
        t_live = Track(
            title="Lofi Radio Live",
            webpage_url="https://www.youtube.com/watch?v=live123",
            source="YouTube",
        )

        song_file = tmp_path / "normal.webm"

        async def _fake_prepare(track: Track):
            if track is t1:
                song_file.write_bytes(b"opus")
                return str(song_file), {}, song_file
            return (
                "https://manifest.googlevideo.com/api/manifest/hls_playlist/live",
                {"User-Agent": "TestAgent/1.0"},
                None,
            )

        resolver.prepare_audio = AsyncMock(side_effect=_fake_prepare)

        with (
            patch("erlc_bot.music.find_ffmpeg_executable", return_value="/usr/bin/ffmpeg"),
            patch("erlc_bot.music.discord.FFmpegPCMAudio", side_effect=fake_ffmpeg),
            patch("erlc_bot.music.discord.PCMVolumeTransformer", side_effect=lambda src, volume: src),
        ):
            await player.enqueue([t1, t_live])

            for _ in range(100):
                if (
                    player._prefetched_audio is not None
                    and player._prefetched_audio.track is t_live
                ):
                    break
                await asyncio.sleep(0.01)

            assert player._prefetched_audio is not None
            assert player._prefetched_audio.temp_path is None

            player.skip()
            for _ in range(100):
                if len(state["started"]) >= 2:
                    break
                await asyncio.sleep(0.01)

            assert player.current is t_live
            # Verify livestream was launched with reconnect before_options
            live_target, live_kwargs = state["ffmpeg_calls"][1]
            assert live_target.startswith("https://manifest.googlevideo.com/")
            assert "-reconnect 1" in live_kwargs["before_options"]
            assert '-user_agent "TestAgent/1.0"' in live_kwargs["before_options"]

            await player.stop_and_disconnect()
            assert not song_file.exists()

    asyncio.run(_run())


def test_prepare_audio_single_pass_and_fallback(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.delenv("YTDLP_COOKIES_FILE", raising=False)

    async def _run() -> None:
        resolver = MusicSourceResolver()
        extract_calls: list[tuple[bool, dict | None]] = []

        class FakeYDL:
            def __init__(self, opts):
                self.params = dict(opts)

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def extract_info(self, target, download=False):
                ext_args = self.params.get("extractor_args")
                extract_calls.append((download, ext_args))
                # Simulate transient 403 on first fast attempt, success on second attempt
                if len(extract_calls) == 1:
                    raise RuntimeError("HTTP Error 403: Forbidden")
                outtmpl = self.params["outtmpl"]
                filepath = Path(outtmpl.replace("%(ext)s", "webm"))
                filepath.write_bytes(b"opus-bytes")
                return {
                    "title": "Test Song",
                    "duration": 180,
                    "webpage_url": "https://www.youtube.com/watch?v=abc123",
                    "requested_downloads": [{"filepath": str(filepath)}],
                }

            def prepare_filename(self, entry):
                return entry["requested_downloads"][0]["filepath"]

        fake_yt_dlp = SimpleNamespace(YoutubeDL=FakeYDL)
        track = Track(title="Test Song", webpage_url="https://www.youtube.com/watch?v=abc123")

        with (
            patch("erlc_bot.music_sources.AUDIO_CACHE_DIR", tmp_path),
            patch.dict("sys.modules", {"yt_dlp": fake_yt_dlp}),
        ):
            src, headers, temp_path = await resolver.prepare_audio(track)

        assert temp_path is not None and temp_path.exists()
        assert src == str(temp_path)
        assert headers == {}
        assert track.duration == 180
        # Every attempt is single-pass download=True (never redundant 2-pass extract_info(False)+process_ie_result)
        assert all(download is True for download, _ in extract_calls)
        assert len(extract_calls) == 2
        temp_path.unlink(missing_ok=True)

        # Now verify livestream match_filter skips download and selects stream URL
        live_calls: list[bool] = []

        class FakeLiveYDL:
            def __init__(self, opts):
                self.params = dict(opts)

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def extract_info(self, target, download=False):
                live_calls.append(download)
                info = {
                    "title": "24/7 Radio",
                    "is_live": True,
                    "formats": [{"url": "https://manifest.googlevideo.com/live.m3u8"}],
                }
                mf = self.params.get("match_filter")
                if mf is not None:
                    reason = mf(info, incomplete=False)
                    if reason:
                        return info
                return info

            def process_video_result(self, entry, download=False):
                assert download is False
                return {
                    **entry,
                    "url": "https://manifest.googlevideo.com/live.m3u8",
                    "http_headers": {"User-Agent": "LiveUA/1.0"},
                }

        live_track = Track(title="24/7 Radio", webpage_url="https://www.youtube.com/watch?v=live1")
        with (
            patch("erlc_bot.music_sources.AUDIO_CACHE_DIR", tmp_path),
            patch.dict("sys.modules", {"yt_dlp": SimpleNamespace(YoutubeDL=FakeLiveYDL)}),
        ):
            live_src, live_headers, live_path = await resolver.prepare_audio(live_track)

        assert live_path is None
        assert live_src == "https://manifest.googlevideo.com/live.m3u8"
        assert live_headers == {"User-Agent": "LiveUA/1.0"}
        assert list(tmp_path.glob("*")) == []
        await resolver.close()

    asyncio.run(_run())


def test_music_loop_modes_dj_roles_queue_pagination_and_cache_cleanup(tmp_path: Path) -> None:
    from erlc_bot.config import GuildConfig
    from erlc_bot.music import (
        NowPlayingView,
        QueuePaginationView,
        build_now_playing_embed,
        is_music_controller,
    )
    from erlc_bot.music_sources import cleanup_stale_audio_cache

    async def _run() -> None:
        # 1. Stale audio cache cleanup
        cache_dir = tmp_path / "audio_cache"
        cache_dir.mkdir()
        (cache_dir / "old1.webm").write_bytes(b"123")
        (cache_dir / "old2.m4a").write_bytes(b"456")
        assert cleanup_stale_audio_cache(cache_dir) == 2
        assert list(cache_dir.iterdir()) == []

        bot = ErlcBot(config_path=tmp_path / "guilds.json", enable_dashboard=False)
        bot._register_app_commands()
        bot.config_store.set(
            42,
            GuildConfig(
                allowed_role_ids=[100],
                dj_role_ids=[200],
                server_key="k",
                authorization="a",
            ),
        )

        player = bot.music.get_player(42)
        vc_channel = SimpleNamespace(
            id=501,
            name="Music VC",
            members=[
                SimpleNamespace(id=1, bot=False),
                SimpleNamespace(id=2, bot=False),
            ],
            voice_states={},
            guild=None,
        )
        vc = MagicMock(spec=discord.VoiceClient)
        vc.channel = vc_channel
        vc.is_connected.return_value = True
        vc.is_playing.return_value = True
        vc.is_paused.return_value = False
        player.voice_client = vc

        # 2. DJ role enforcement when >1 listener in VC
        regular_member = MagicMock(spec=discord.Member)
        regular_member.id = 1
        regular_member.bot = False
        regular_member.voice = SimpleNamespace(channel=vc_channel)
        regular_member.guild_permissions = SimpleNamespace(manage_guild=False)
        regular_member.roles = [SimpleNamespace(id=999)]

        dj_member = MagicMock(spec=discord.Member)
        dj_member.id = 2
        dj_member.bot = False
        dj_member.voice = SimpleNamespace(channel=vc_channel)
        dj_member.guild_permissions = SimpleNamespace(manage_guild=False)
        dj_member.roles = [SimpleNamespace(id=200)]

        assert is_music_controller(regular_member, player) is False
        assert is_music_controller(dj_member, player) is True

        # Sole listener in VC can control even without DJ role
        vc_channel.members = [SimpleNamespace(id=1, bot=False)]
        assert is_music_controller(regular_member, player) is True
        vc_channel.members = [SimpleNamespace(id=1, bot=False), SimpleNamespace(id=2, bot=False)]

        # 3. Loop cycling & NowPlayingView Loop button
        player.current = Track(title="Song A", artist="Artist", duration=180, source="YouTube")
        for i in range(1, 13):
            player.queue.append(Track(title=f"Upcoming {i}", duration=120, source="YouTube"))

        assert player.loop_mode == "off"
        assert await player.cycle_loop_mode(refresh_message=False) == "track"
        assert await player.cycle_loop_mode(refresh_message=False) == "queue"
        assert await player.cycle_loop_mode(refresh_message=False) == "off"

        np_view = NowPlayingView(player)
        assert np_view.loop_button.label == "Loop: Off"
        emb = build_now_playing_embed(player)
        assert any(f.name == "Loop" for f in emb.fields)

        # 4. Paginated /queue view
        q_view = QueuePaginationView(player, author_id=2, page=1, per_page=10)
        e1 = q_view._sync_buttons()
        assert "Page 1/2" in (e1.footer.text or "")
        assert q_view.prev_button.disabled is True
        assert q_view.next_button.disabled is False

        next_ix = MagicMock(spec=discord.Interaction)
        next_ix.user = dj_member
        next_ix.response = SimpleNamespace(edit_message=AsyncMock(), send_message=AsyncMock())
        await q_view.next_button.callback(next_ix)
        next_ix.response.edit_message.assert_awaited_once()
        e2 = next_ix.response.edit_message.call_args.kwargs["embed"]
        assert "Page 2/2" in (e2.footer.text or "")
        assert q_view.prev_button.disabled is False
        assert q_view.next_button.disabled is True

        # 5. /remove, /clear, /loop slash commands
        remove_cmd = bot.tree.get_command("remove")
        clear_cmd = bot.tree.get_command("clear")
        loop_cmd = bot.tree.get_command("loop")
        assert remove_cmd is not None and clear_cmd is not None and loop_cmd is not None

        def _make_music_ix(user):
            ix = MagicMock(spec=discord.Interaction)
            ix.guild = SimpleNamespace(id=42)
            ix.user = user
            ix.response = SimpleNamespace(send_message=AsyncMock(), defer=AsyncMock())
            ix.edit_original_response = AsyncMock()
            return ix

        # Non-DJ blocked on /loop
        ix_blocked = _make_music_ix(regular_member)
        await loop_cmd.callback(ix_blocked, "track")  # type: ignore[misc]
        assert "DJ" in ix_blocked.response.send_message.call_args.args[0]

        # DJ allowed on /loop, /remove, /clear
        ix_loop = _make_music_ix(dj_member)
        await loop_cmd.callback(ix_loop, "queue")  # type: ignore[misc]
        assert player.loop_mode == "queue"

        ix_rem = _make_music_ix(dj_member)
        await remove_cmd.callback(ix_rem, 1)  # type: ignore[misc]
        assert len(player.queue) == 11
        assert "Upcoming 1" in ix_rem.response.send_message.call_args.args[0]

        ix_clr = _make_music_ix(dj_member)
        await clear_cmd.callback(ix_clr)  # type: ignore[misc]
        assert len(player.queue) == 0
        assert "11" in ix_clr.response.send_message.call_args.args[0]

        await bot.close()

    asyncio.run(_run())


def test_ytdlp_cookies_file_applied_across_all_extractors(
    tmp_path: Path, monkeypatch
) -> None:
    cookies_file = tmp_path / "cookies.txt"
    original_cookie_content = "# Netscape HTTP Cookie File\n.youtube.com\tTRUE\t/\tTRUE\t0\tSID\ttest_val\n"
    cookies_file.write_text(original_cookie_content, encoding="utf-8")

    async def _run() -> None:
        resolver = MusicSourceResolver()
        captured_opts: list[dict[str, object]] = []
        seen_cookie_contents: list[str] = []

        class FakeYDL:
            def __init__(self, opts):
                self.params = dict(opts)
                captured_opts.append(dict(opts))

            def __enter__(self):
                cf = self.params.get("cookiefile")
                if isinstance(cf, str):
                    seen_cookie_contents.append(Path(cf).read_text(encoding="utf-8"))
                return self

            def __exit__(self, *args):
                # Simulate yt-dlp overwriting/truncating cookiefile on close()
                cf = self.params.get("cookiefile")
                if isinstance(cf, str) and Path(cf).exists():
                    Path(cf).write_text("# truncated by yt-dlp\n", encoding="utf-8")
                return False

            def extract_info(self, target, download=False):
                if download:
                    outtmpl = self.params["outtmpl"]
                    filepath = Path(outtmpl.replace("%(ext)s", "webm"))
                    filepath.write_bytes(b"audio-bytes")
                    return {
                        "title": "Cookie Track",
                        "duration": 120,
                        "webpage_url": "https://www.youtube.com/watch?v=cookie1",
                        "requested_downloads": [{"filepath": str(filepath)}],
                    }
                return {
                    "title": "Cookie Track",
                    "uploader": "Artist",
                    "duration": 120,
                    "webpage_url": "https://www.youtube.com/watch?v=cookie1",
                    "url": "https://rr1.googlevideo.com/audio",
                    "http_headers": {"User-Agent": "TestUA/1.0"},
                }

            def prepare_filename(self, entry):
                return entry["requested_downloads"][0]["filepath"]

        fake_yt_dlp = SimpleNamespace(YoutubeDL=FakeYDL)
        track = Track(
            title="Cookie Track",
            webpage_url="https://www.youtube.com/watch?v=cookie1",
        )

        # 1. Existing cookies file is copied per-call for all 3 yt-dlp paths and never overwritten
        monkeypatch.setenv("YTDLP_COOKIES_FILE", str(cookies_file))
        with (
            patch("erlc_bot.music_sources.AUDIO_CACHE_DIR", tmp_path),
            patch.dict("sys.modules", {"yt_dlp": fake_yt_dlp}),
        ):
            resolved = await resolver._resolve_youtube(
                "https://www.youtube.com/watch?v=cookie1"
            )
            assert len(resolved.tracks) == 1
            stream_url, _headers = await resolver.resolve_stream(track)
            assert stream_url == "https://rr1.googlevideo.com/audio"
            _src, _h, temp_path = await resolver.prepare_audio(track)
            assert temp_path is not None and temp_path.exists()
            temp_path.unlink(missing_ok=True)

        assert len(captured_opts) == 3
        assert seen_cookie_contents == [original_cookie_content] * 3
        for opts in captured_opts:
            cf = opts.get("cookiefile")
            assert isinstance(cf, str) and cf != str(cookies_file)
            assert not Path(cf).exists()
            assert "extractor_args" not in opts
        # Source cookies.txt remains untouched even though FakeYDL truncated its copy
        assert cookies_file.read_text(encoding="utf-8") == original_cookie_content

        # 2. Missing cookies file is ignored and fast/live client profiles remain active
        captured_opts.clear()
        monkeypatch.setenv("YTDLP_COOKIES_FILE", str(tmp_path / "missing.txt"))
        with (
            patch("erlc_bot.music_sources.AUDIO_CACHE_DIR", tmp_path),
            patch.dict("sys.modules", {"yt_dlp": fake_yt_dlp}),
        ):
            await resolver._resolve_youtube("https://www.youtube.com/watch?v=cookie1")
            await resolver.resolve_stream(track)
            _src, _h, temp_path = await resolver.prepare_audio(track)
            assert temp_path is not None and temp_path.exists()
            temp_path.unlink(missing_ok=True)

        assert len(captured_opts) == 3
        for opts in captured_opts:
            assert "cookiefile" not in opts
            assert "extractor_args" in opts

        await resolver.close()

    asyncio.run(_run())
