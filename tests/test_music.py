import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord

from erlc_bot.main import ErlcBot
from erlc_bot.music import (
    GuildMusicPlayer,
    NowPlayingView,
    build_now_playing_embed,
)
from erlc_bot.music_sources import (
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
