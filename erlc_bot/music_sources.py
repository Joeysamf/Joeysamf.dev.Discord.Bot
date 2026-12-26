from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

import aiohttp
from bs4 import BeautifulSoup

logger = logging.getLogger(__name__)

MAX_PLAYLIST_TRACKS = 100
MAX_LOCAL_CACHE_DURATION_SECONDS = 3600
AUDIO_CACHE_DIR = Path(tempfile.gettempdir()) / "erlc_audio_cache"
BROWSER_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)


def cleanup_stale_audio_cache(
    cache_dir: Path = AUDIO_CACHE_DIR, *, max_age_seconds: float = 0.0
) -> int:
    """Remove leftover temporary audio cache files from previous runs.

    When ``max_age_seconds`` is 0 (default on startup), removes all files inside
    ``cache_dir``. Returns the count of deleted files.
    """
    if not cache_dir.is_dir():
        return 0
    now = time.time()
    removed = 0
    for entry in cache_dir.iterdir():
        if not entry.is_file():
            continue
        try:
            if max_age_seconds > 0 and (now - entry.stat().st_mtime) < max_age_seconds:
                continue
            entry.unlink(missing_ok=True)
            removed += 1
        except OSError:
            pass
    return removed

# Fast YouTube client profiles for yt-dlp:
# 1. visionos with HLS/DASH skipped avoids JS challenge solver & ad-sleep (~0.8-1.9s).
# 2. visionos full handles livestreams (HLS-only) and retries transient 403s (~1.2s).
# 3. Default yt-dlp clients (None) fall back to full JS challenge solver for edge cases.
_FAST_YT_EXTRACTOR_ARGS: dict[str, dict[str, list[str]]] = {
    "youtube": {
        "player_client": ["visionos"],
        "skip": ["hls", "dash", "translated_subs"],
    }
}
_LIVE_YT_EXTRACTOR_ARGS: dict[str, dict[str, list[str]]] = {
    "youtube": {
        "player_client": ["visionos"],
    }
}


def _resolve_ytdlp_cookies_file() -> str | None:
    """Return the configured yt-dlp cookies file path if it exists on disk."""
    cookies_path = os.getenv("YTDLP_COOKIES_FILE", "").strip()
    if not cookies_path:
        return None
    if Path(cookies_path).is_file():
        return cookies_path
    logger.warning(
        "YTDLP_COOKIES_FILE is set to %r, but the file does not exist.",
        cookies_path,
    )
    return None


@contextlib.contextmanager
def _ytdlp_cookiefile_copy(cookies_file: str | None) -> Iterator[str | None]:
    """Yield a temporary per-call copy of *cookies_file* so yt-dlp never overwrites the source."""
    if not cookies_file:
        yield None
        return
    src = Path(cookies_file)
    if not src.is_file():
        yield None
        return
    tmp_path: Path | None = None
    try:
        AUDIO_CACHE_DIR.mkdir(parents=True, exist_ok=True)
        tmp_path = AUDIO_CACHE_DIR / f"cookies_{uuid.uuid4().hex}.txt"
        shutil.copyfile(src, tmp_path)
        yield str(tmp_path)
    except OSError:
        logger.debug(
            "Could not create temporary cookiefile copy; falling back to original path",
            exc_info=True,
        )
        yield cookies_file
    finally:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass


class _DownloadCancelled(Exception):
    """Internal sentinel raised inside yt-dlp hooks when a preparation is cancelled."""


class _YdlDebugLogger:
    """Routes yt-dlp internal messages to module debug logs to avoid noisy stderr on fallbacks."""

    def debug(self, msg: str) -> None:
        pass

    def warning(self, msg: str) -> None:
        logger.debug("yt-dlp warning: %s", msg)

    def error(self, msg: str) -> None:
        logger.debug("yt-dlp error: %s", msg)


_YDL_LOGGER = _YdlDebugLogger()

_SPOTIFY_URL_RE = re.compile(
    r"(?:https?://open\.spotify\.com/(?:intl-[a-z-]+/)?|spotify:)"
    r"(?P<kind>track|playlist|album)[/:](?P<id>[A-Za-z0-9]+)",
    re.IGNORECASE,
)
_ISO_DURATION_RE = re.compile(
    r"^PT(?:(?P<hours>\d+)H)?(?:(?P<minutes>\d+)M)?(?:(?P<seconds>\d+)S)?$",
    re.IGNORECASE,
)


class MusicSourceError(RuntimeError):
    """User-facing error raised when a link or query cannot be resolved."""


@dataclass(slots=True)
class Track:
    """Metadata for a queued or playing audio track."""

    title: str
    artist: str | None = None
    duration: int | None = None
    webpage_url: str | None = None
    search_query: str | None = None
    thumbnail_url: str | None = None
    source: str = "YouTube"
    playlist_title: str | None = None
    requester_id: int | None = None
    requester_name: str | None = None

    @property
    def display_title(self) -> str:
        if self.artist and self.artist.lower() not in self.title.lower():
            return f"{self.artist} — {self.title}"
        return self.title

    @property
    def formatted_duration(self) -> str:
        if self.duration is None or self.duration <= 0:
            return "Live / Unknown"
        hours, remainder = divmod(int(self.duration), 3600)
        minutes, seconds = divmod(remainder, 60)
        if hours:
            return f"{hours}:{minutes:02d}:{seconds:02d}"
        return f"{minutes}:{seconds:02d}"

    def youtube_target(self) -> str:
        if self.source == "YouTube" and self.webpage_url:
            return self.webpage_url
        if self.search_query:
            return self.search_query
        query = f"{self.artist} - {self.title} audio" if self.artist else f"{self.title} audio"
        return f"ytsearch1:{query}"


@dataclass(slots=True)
class ResolvedPlaylist:
    """Result of resolving a track URL, playlist URL, or search query."""

    tracks: list[Track]
    source: str
    playlist_title: str | None = None
    playlist_url: str | None = None
    truncated: bool = False


def detect_source(query: str) -> str:
    """Classify user input as 'spotify', 'apple_music', 'youtube', or 'search'."""
    stripped = query.strip()
    lower = stripped.lower()
    if lower.startswith("spotify:"):
        return "spotify"

    parsed = urlparse(stripped)
    host = parsed.netloc.lower()
    if host.startswith("www."):
        host = host[4:]

    if host in {"open.spotify.com", "play.spotify.com", "spotify.link", "spoti.fi"}:
        return "spotify"
    if host in {"music.apple.com", "itunes.apple.com"}:
        return "apple_music"
    if host in {
        "youtube.com",
        "m.youtube.com",
        "music.youtube.com",
        "youtu.be",
    }:
        return "youtube"
    return "search"


def parse_spotify_ref(url: str) -> tuple[str, str] | None:
    """Extract (kind, id) from a Spotify URL or URI."""
    match = _SPOTIFY_URL_RE.search(url.strip())
    if not match:
        return None
    return match.group("kind").lower(), match.group("id")


def parse_iso8601_duration(value: str | None) -> int | None:
    """Parse an ISO-8601 duration like 'PT3M45S' into whole seconds."""
    if not value or not isinstance(value, str):
        return None
    match = _ISO_DURATION_RE.match(value.strip())
    if not match:
        return None
    hours = int(match.group("hours") or 0)
    minutes = int(match.group("minutes") or 0)
    seconds = int(match.group("seconds") or 0)
    total = hours * 3600 + minutes * 60 + seconds
    return total if total > 0 else None


_RESOLVED_FFMPEG: str | None = None
_FFMPEG_LOCK = threading.Lock()


def _probe_ffmpeg(executable: str, *, timeout: float = 2.5) -> bool:
    """Return True if ``executable -version`` responds cleanly as FFmpeg within ``timeout``."""
    try:
        proc = subprocess.Popen(
            [executable, "-version"],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL,
        )
    except OSError:
        return False

    try:
        stdout, _ = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        try:
            proc.communicate(timeout=1.0)
        except Exception:
            pass
        return False
    except Exception:
        proc.kill()
        return False

    return proc.returncode == 0 and b"ffmpeg version" in (stdout or b"").lower()


def find_ffmpeg_executable() -> str:
    """Return a verified working ffmpeg executable from FFMPEG_PATH, PATH, or imageio-ffmpeg."""
    global _RESOLVED_FFMPEG

    env_override = os.getenv("FFMPEG_PATH", "").strip()
    if env_override:
        if _probe_ffmpeg(env_override):
            return env_override
        logger.warning("FFMPEG_PATH=%s failed health check; trying fallbacks.", env_override)

    with _FFMPEG_LOCK:
        if _RESOLVED_FFMPEG is not None:
            return _RESOLVED_FFMPEG

        candidates: list[str] = []
        system_ffmpeg = shutil.which("ffmpeg")
        if system_ffmpeg:
            candidates.append(system_ffmpeg)
        try:
            import imageio_ffmpeg

            bundled = imageio_ffmpeg.get_ffmpeg_exe()
            if bundled and bundled not in candidates:
                candidates.append(bundled)
        except Exception:
            pass

        for candidate in candidates:
            if _probe_ffmpeg(candidate):
                _RESOLVED_FFMPEG = candidate
                return candidate
            logger.warning(
                "Skipping unusable/hanging FFmpeg binary %s; trying next fallback.",
                candidate,
            )

    raise MusicSourceError(
        "No working FFmpeg binary found. Install a working `ffmpeg` on PATH or `pip install imageio-ffmpeg`."
    )


def _clean_text(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    return " ".join(value.replace("\xa0", " ").split()).strip()


def _format_apple_artwork(template: Any, size: int = 512) -> str | None:
    if not isinstance(template, str) or not template.strip():
        return None
    url = template.strip()
    url = url.replace("{w}", str(size)).replace("{h}", str(size))
    url = url.replace("{f}", "jpg").replace("{c}", "bb")
    if "100x100bb" in url:
        url = url.replace("100x100bb", f"{size}x{size}bb")
    return url if url.startswith(("http://", "https://")) else None


def _extract_spotify_embed_data(html: str, kind: str, original_url: str) -> ResolvedPlaylist:
    """Parse Spotify's public embed page __NEXT_DATA__ payload."""
    soup = BeautifulSoup(html, "html.parser")
    script = soup.find("script", id="__NEXT_DATA__")
    if script is None or not script.string:
        raise MusicSourceError("Could not read track list from Spotify link.")

    try:
        payload = json.loads(script.string)
    except json.JSONDecodeError as exc:
        raise MusicSourceError("Spotify returned malformed metadata.") from exc

    entity = (
        payload.get("props", {})
        .get("pageProps", {})
        .get("state", {})
        .get("data", {})
        .get("entity")
    )
    if not isinstance(entity, dict):
        raise MusicSourceError("Spotify link did not contain playable tracks.")

    cover_url: str | None = None
    for candidate in (
        entity.get("coverArt", {}).get("sources", []),
        entity.get("visualIdentity", {}).get("image", []),
    ):
        if isinstance(candidate, list) and candidate:
            first = candidate[0]
            if isinstance(first, dict) and isinstance(first.get("url"), str):
                cover_url = first["url"]
                break

    if kind == "track":
        title = _clean_text(entity.get("name") or entity.get("title"))
        if not title:
            raise MusicSourceError("Could not find track title on Spotify.")
        artists_raw = entity.get("artists")
        if isinstance(artists_raw, list):
            artist = ", ".join(
                _clean_text(a.get("name"))
                for a in artists_raw
                if isinstance(a, dict) and _clean_text(a.get("name"))
            ) or None
        else:
            artist = _clean_text(entity.get("subtitle")) or None
        duration_ms = entity.get("duration")
        duration = int(duration_ms // 1000) if isinstance(duration_ms, (int, float)) else None
        return ResolvedPlaylist(
            tracks=[
                Track(
                    title=title,
                    artist=artist,
                    duration=duration,
                    webpage_url=original_url,
                    thumbnail_url=cover_url,
                    source="Spotify",
                )
            ],
            source="Spotify",
        )

    playlist_title = _clean_text(entity.get("name") or entity.get("title")) or "Spotify Playlist"
    track_list = entity.get("trackList")
    if not isinstance(track_list, list) or not track_list:
        raise MusicSourceError("No tracks found in that Spotify playlist or album.")

    tracks: list[Track] = []
    for entry in track_list[:MAX_PLAYLIST_TRACKS]:
        if not isinstance(entry, dict):
            continue
        title = _clean_text(entry.get("title") or entry.get("name"))
        if not title:
            continue
        artist = _clean_text(entry.get("subtitle")) or None
        duration_ms = entry.get("duration")
        duration = int(duration_ms // 1000) if isinstance(duration_ms, (int, float)) else None
        uri = entry.get("uri")
        track_url = original_url
        if isinstance(uri, str) and uri.startswith("spotify:track:"):
            track_id = uri.rsplit(":", 1)[-1]
            track_url = f"https://open.spotify.com/track/{track_id}"

        tracks.append(
            Track(
                title=title,
                artist=artist,
                duration=duration,
                webpage_url=track_url,
                thumbnail_url=cover_url,
                source="Spotify",
                playlist_title=playlist_title,
            )
        )

    if not tracks:
        raise MusicSourceError("No playable tracks found in that Spotify link.")

    return ResolvedPlaylist(
        tracks=tracks,
        source="Spotify",
        playlist_title=playlist_title,
        playlist_url=original_url,
        truncated=len(track_list) > MAX_PLAYLIST_TRACKS,
    )


def _walk_apple_serialized_tracks(
    node: Any,
    collected: list[Track],
    seen: set[tuple[str, str]],
    default_artwork: str | None,
    playlist_title: str | None,
) -> None:
    if len(collected) >= MAX_PLAYLIST_TRACKS:
        return

    if isinstance(node, list):
        for item in node:
            _walk_apple_serialized_tracks(
                item, collected, seen, default_artwork, playlist_title
            )
        return

    if not isinstance(node, dict):
        return

    # Apple Music track lockup items typically carry title + artistName/subtitleLinks + duration
    title = _clean_text(node.get("title"))
    descriptor = node.get("contentDescriptor")
    kind = descriptor.get("kind") if isinstance(descriptor, dict) else None
    duration_ms = node.get("duration") or node.get("durationInMillis")
    artist = _clean_text(node.get("artistName"))

    if not artist and isinstance(node.get("subtitleLinks"), list):
        names = [
            _clean_text(link.get("title"))
            for link in node["subtitleLinks"]
            if isinstance(link, dict) and _clean_text(link.get("title"))
        ]
        artist = ", ".join(names)

    is_song_item = bool(title) and (
        kind == "song"
        or (
            isinstance(duration_ms, (int, float))
            and duration_ms > 0
            and bool(artist)
            and (
                "trackNumber" in node
                or "playAction" in node
                or "tertiaryLinks" in node
                or "contentDescriptor" in node
            )
        )
    )

    if is_song_item:
        dedupe_key = (title.lower(), artist.lower())
        if dedupe_key not in seen:
            seen.add(dedupe_key)
            artwork = default_artwork
            art_obj = node.get("artwork")
            if isinstance(art_obj, dict):
                art_dict = art_obj.get("dictionary")
                template = (
                    art_dict.get("url")
                    if isinstance(art_dict, dict)
                    else art_obj.get("template") or art_obj.get("url")
                )
                artwork = _format_apple_artwork(template) or artwork
            url = descriptor.get("url") if isinstance(descriptor, dict) else None
            duration = (
                int(duration_ms // 1000)
                if isinstance(duration_ms, (int, float)) and duration_ms > 0
                else None
            )
            collected.append(
                Track(
                    title=title,
                    artist=artist or None,
                    duration=duration,
                    webpage_url=url if isinstance(url, str) else None,
                    thumbnail_url=artwork,
                    source="Apple Music",
                    playlist_title=playlist_title,
                )
            )
        return

    for value in node.values():
        if isinstance(value, (dict, list)):
            _walk_apple_serialized_tracks(
                value, collected, seen, default_artwork, playlist_title
            )


def _extract_apple_artist_from_ld(raw_artist: Any) -> str | None:
    if isinstance(raw_artist, str):
        return _clean_text(raw_artist) or None
    if isinstance(raw_artist, dict):
        return _clean_text(raw_artist.get("name")) or None
    if isinstance(raw_artist, list):
        names = [
            _clean_text(item.get("name") if isinstance(item, dict) else item)
            for item in raw_artist
        ]
        joined = ", ".join(name for name in names if name)
        return joined or None
    return None


def _extract_apple_music_html(html: str, original_url: str) -> ResolvedPlaylist:
    """Parse an Apple Music playlist, album, or song HTML page."""
    soup = BeautifulSoup(html, "html.parser")

    og_title_tag = soup.find("meta", property="og:title")
    og_image_tag = soup.find("meta", property="og:image")
    page_title = (
        _clean_text(og_title_tag.get("content")) if og_title_tag else ""
    ) or None
    if page_title:
        page_title = re.sub(r"\s+on Apple Music$", "", page_title, flags=re.IGNORECASE).strip()
    default_artwork = (
        _format_apple_artwork(og_image_tag.get("content")) if og_image_tag else None
    )

    tracks: list[Track] = []
    seen: set[tuple[str, str]] = set()
    playlist_title = page_title

    # 1. Preferred: Apple Music's embedded serialized-server-data JSON
    serialized = soup.find("script", id="serialized-server-data")
    if serialized and serialized.string:
        try:
            server_data = json.loads(serialized.string)
            _walk_apple_serialized_tracks(
                server_data, tracks, seen, default_artwork, playlist_title
            )
        except json.JSONDecodeError:
            logger.debug("Could not parse Apple Music serialized-server-data JSON")

    # 2. Fallback / supplement: JSON-LD structured data (MusicPlaylist / MusicAlbum / MusicRecording)
    if not tracks:
        for script in soup.find_all("script", type="application/ld+json"):
            if not script.string:
                continue
            try:
                ld = json.loads(script.string)
            except json.JSONDecodeError:
                continue

            items = ld if isinstance(ld, list) else [ld]
            for obj in items:
                if not isinstance(obj, dict):
                    continue
                obj_type = obj.get("@type")
                if isinstance(obj.get("name"), str) and not playlist_title:
                    playlist_title = _clean_text(obj["name"]) or playlist_title
                obj_image = obj.get("image")
                if isinstance(obj_image, str) and not default_artwork:
                    default_artwork = _format_apple_artwork(obj_image)

                if obj_type == "MusicRecording":
                    title = _clean_text(obj.get("name"))
                    artist = _extract_apple_artist_from_ld(obj.get("byArtist"))
                    if title:
                        tracks.append(
                            Track(
                                title=title,
                                artist=artist,
                                duration=parse_iso8601_duration(obj.get("duration")),
                                webpage_url=obj.get("url") or original_url,
                                thumbnail_url=default_artwork,
                                source="Apple Music",
                            )
                        )
                    continue

                raw_tracks = obj.get("track") or obj.get("tracks")
                if isinstance(raw_tracks, dict):
                    raw_tracks = raw_tracks.get("itemListElement") or [raw_tracks]
                if not isinstance(raw_tracks, list):
                    continue

                fallback_artist = _extract_apple_artist_from_ld(obj.get("byArtist"))
                for entry in raw_tracks:
                    if len(tracks) >= MAX_PLAYLIST_TRACKS:
                        break
                    if isinstance(entry, dict) and isinstance(entry.get("item"), dict):
                        entry = entry["item"]
                    if not isinstance(entry, dict):
                        continue
                    title = _clean_text(entry.get("name"))
                    if not title:
                        continue
                    artist = (
                        _extract_apple_artist_from_ld(entry.get("byArtist"))
                        or fallback_artist
                    )
                    dedupe_key = (title.lower(), (artist or "").lower())
                    if dedupe_key in seen:
                        continue
                    seen.add(dedupe_key)
                    tracks.append(
                        Track(
                            title=title,
                            artist=artist,
                            duration=parse_iso8601_duration(entry.get("duration")),
                            webpage_url=entry.get("url") or original_url,
                            thumbnail_url=default_artwork,
                            source="Apple Music",
                            playlist_title=playlist_title,
                        )
                    )

    if not tracks:
        raise MusicSourceError(
            "Could not extract tracks from that Apple Music link. Make sure the playlist or album is public."
        )

    is_single = len(tracks) == 1 and "/playlist/" not in original_url.lower()
    return ResolvedPlaylist(
        tracks=tracks,
        source="Apple Music",
        playlist_title=None if is_single else (playlist_title or "Apple Music Playlist"),
        playlist_url=None if is_single else original_url,
    )


class MusicSourceResolver:
    """Resolves YouTube, Spotify, Apple Music, and search queries into playable tracks."""

    def __init__(self, session: aiohttp.ClientSession | None = None) -> None:
        self._session = session
        self._owns_session = session is None
        self._spotify_token: str | None = None
        self._spotify_token_expires_at: float = 0.0

    async def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=20),
                headers={"User-Agent": BROWSER_USER_AGENT},
            )
            self._owns_session = True
        return self._session

    async def close(self) -> None:
        if self._owns_session and self._session is not None and not self._session.closed:
            await self._session.close()
            self._session = None

    async def resolve(
        self,
        query: str,
        *,
        requester_id: int | None = None,
        requester_name: str | None = None,
    ) -> ResolvedPlaylist:
        cleaned = query.strip()
        if not cleaned:
            raise MusicSourceError("Please provide a song name or playlist URL.")

        source_kind = detect_source(cleaned)
        if source_kind == "spotify":
            result = await self._resolve_spotify(cleaned)
        elif source_kind == "apple_music":
            result = await self._resolve_apple_music(cleaned)
        elif source_kind == "youtube":
            result = await self._resolve_youtube(cleaned)
        else:
            result = await self._resolve_youtube(f"ytsearch1:{cleaned}", is_search=True)

        for track in result.tracks:
            track.requester_id = requester_id
            track.requester_name = requester_name
        return result

    async def _get_spotify_api_token(self) -> str | None:
        client_id = os.getenv("SPOTIFY_CLIENT_ID", "").strip()
        client_secret = os.getenv("SPOTIFY_CLIENT_SECRET", "").strip()
        if not client_id or not client_secret:
            return None

        now = time.monotonic()
        if self._spotify_token and now < self._spotify_token_expires_at:
            return self._spotify_token

        session = await self._get_session()
        creds = base64.b64encode(f"{client_id}:{client_secret}".encode("utf-8")).decode("ascii")
        try:
            async with session.post(
                "https://accounts.spotify.com/api/token",
                headers={"Authorization": f"Basic {creds}"},
                data={"grant_type": "client_credentials"},
            ) as resp:
                if resp.status != 200:
                    return None
                data = await resp.json(content_type=None)
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
            return None

        token = data.get("access_token") if isinstance(data, dict) else None
        expires_in = data.get("expires_in", 3600) if isinstance(data, dict) else 3600
        if isinstance(token, str) and token:
            self._spotify_token = token
            self._spotify_token_expires_at = now + max(60, int(expires_in) - 60)
            return token
        return None

    async def _resolve_spotify_via_api(
        self, kind: str, item_id: str, original_url: str, token: str
    ) -> ResolvedPlaylist | None:
        session = await self._get_session()
        headers = {"Authorization": f"Bearer {token}"}
        endpoint = f"https://api.spotify.com/v1/{kind}s/{item_id}"
        try:
            async with session.get(endpoint, headers=headers) as resp:
                if resp.status != 200:
                    return None
                data = await resp.json(content_type=None)
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
            return None

        if not isinstance(data, dict):
            return None

        if kind == "track":
            title = _clean_text(data.get("name"))
            if not title:
                return None
            artists = ", ".join(
                _clean_text(a.get("name"))
                for a in data.get("artists", [])
                if isinstance(a, dict) and _clean_text(a.get("name"))
            ) or None
            images = data.get("album", {}).get("images", [])
            thumb = images[0].get("url") if images and isinstance(images[0], dict) else None
            duration_ms = data.get("duration_ms")
            return ResolvedPlaylist(
                tracks=[
                    Track(
                        title=title,
                        artist=artists,
                        duration=int(duration_ms // 1000) if isinstance(duration_ms, int) else None,
                        webpage_url=original_url,
                        thumbnail_url=thumb,
                        source="Spotify",
                    )
                ],
                source="Spotify",
            )

        playlist_title = _clean_text(data.get("name")) or f"Spotify {kind.title()}"
        images = data.get("images", [])
        cover = images[0].get("url") if images and isinstance(images[0], dict) else None
        tracks: list[Track] = []
        tracks_page = data.get("tracks")
        truncated = False

        while isinstance(tracks_page, dict):
            for entry in tracks_page.get("items", []):
                if len(tracks) >= MAX_PLAYLIST_TRACKS:
                    truncated = True
                    break
                item = entry.get("track") if kind == "playlist" and isinstance(entry, dict) else entry
                if not isinstance(item, dict):
                    continue
                title = _clean_text(item.get("name"))
                if not title:
                    continue
                artists = ", ".join(
                    _clean_text(a.get("name"))
                    for a in item.get("artists", [])
                    if isinstance(a, dict) and _clean_text(a.get("name"))
                ) or None
                album_images = (
                    item.get("album", {}).get("images", [])
                    if isinstance(item.get("album"), dict)
                    else []
                )
                thumb = (
                    album_images[0].get("url")
                    if album_images and isinstance(album_images[0], dict)
                    else cover
                )
                duration_ms = item.get("duration_ms")
                ext_url = (
                    item.get("external_urls", {}).get("spotify")
                    if isinstance(item.get("external_urls"), dict)
                    else None
                )
                tracks.append(
                    Track(
                        title=title,
                        artist=artists,
                        duration=int(duration_ms // 1000) if isinstance(duration_ms, int) else None,
                        webpage_url=ext_url or original_url,
                        thumbnail_url=thumb,
                        source="Spotify",
                        playlist_title=playlist_title,
                    )
                )

            next_url = tracks_page.get("next") if not truncated else None
            if not isinstance(next_url, str) or not next_url:
                break
            try:
                async with session.get(next_url, headers=headers) as resp:
                    if resp.status != 200:
                        break
                    tracks_page = await resp.json(content_type=None)
            except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
                break

        if not tracks:
            return None
        return ResolvedPlaylist(
            tracks=tracks,
            source="Spotify",
            playlist_title=playlist_title,
            playlist_url=original_url,
            truncated=truncated,
        )

    async def _resolve_spotify(self, url: str) -> ResolvedPlaylist:
        session = await self._get_session()
        resolved_url = url
        ref = parse_spotify_ref(resolved_url)

        if ref is None:
            # Follow short links such as spotify.link/...
            try:
                async with session.get(resolved_url, allow_redirects=True) as resp:
                    resolved_url = str(resp.url)
            except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                raise MusicSourceError("Could not reach that Spotify link.") from exc
            ref = parse_spotify_ref(resolved_url)

        if ref is None:
            raise MusicSourceError(
                "Unsupported Spotify link. Please share a Spotify track, album, or playlist URL."
            )

        kind, item_id = ref
        canonical_url = f"https://open.spotify.com/{kind}/{item_id}"

        # Optional Spotify API path if credentials are configured
        token = await self._get_spotify_api_token()
        if token:
            api_result = await self._resolve_spotify_via_api(kind, item_id, canonical_url, token)
            if api_result is not None:
                return api_result

        # Keyless embed page path (works for public playlists, albums, and tracks)
        embed_url = f"https://open.spotify.com/embed/{kind}/{item_id}"
        try:
            async with session.get(embed_url) as resp:
                if resp.status != 200:
                    raise MusicSourceError(
                        f"Spotify returned HTTP {resp.status}. Make sure the link is public."
                    )
                html = await resp.text()
        except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
            raise MusicSourceError("Could not contact Spotify. Please try again shortly.") from exc

        return _extract_spotify_embed_data(html, kind, canonical_url)

    async def _resolve_itunes_lookup(
        self, item_id: str, *, include_songs: bool, original_url: str
    ) -> ResolvedPlaylist | None:
        session = await self._get_session()
        params: dict[str, str] = {"id": item_id}
        if include_songs:
            params["entity"] = "song"
        try:
            async with session.get("https://itunes.apple.com/lookup", params=params) as resp:
                if resp.status != 200:
                    return None
                data = await resp.json(content_type=None)
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
            return None

        results = data.get("results") if isinstance(data, dict) else None
        if not isinstance(results, list) or not results:
            return None

        collection_title: str | None = None
        tracks: list[Track] = []
        for entry in results:
            if not isinstance(entry, dict):
                continue
            wrapper = entry.get("wrapperType")
            if wrapper == "collection":
                collection_title = _clean_text(entry.get("collectionName")) or collection_title
                continue
            if wrapper == "track" and entry.get("kind") in {"song", "music-video", None}:
                title = _clean_text(entry.get("trackName"))
                if not title:
                    continue
                artist = _clean_text(entry.get("artistName")) or None
                duration_ms = entry.get("trackTimeMillis")
                duration = (
                    int(duration_ms // 1000) if isinstance(duration_ms, (int, float)) else None
                )
                artwork = _format_apple_artwork(
                    entry.get("artworkUrl100") or entry.get("artworkUrl60")
                )
                tracks.append(
                    Track(
                        title=title,
                        artist=artist,
                        duration=duration,
                        webpage_url=entry.get("trackViewUrl") or original_url,
                        thumbnail_url=artwork,
                        source="Apple Music",
                        playlist_title=collection_title if include_songs else None,
                    )
                )

        if not tracks:
            return None
        return ResolvedPlaylist(
            tracks=tracks[:MAX_PLAYLIST_TRACKS],
            source="Apple Music",
            playlist_title=collection_title if include_songs and len(tracks) > 1 else None,
            playlist_url=original_url if include_songs and len(tracks) > 1 else None,
            truncated=len(tracks) > MAX_PLAYLIST_TRACKS,
        )

    async def _resolve_apple_music(self, url: str) -> ResolvedPlaylist:
        parsed = urlparse(url)
        query_params = parse_qs(parsed.query)
        path_parts = [part for part in parsed.path.split("/") if part]

        # Single song inside an album (?i=123456789) or /song/.../123456789
        song_id = (query_params.get("i") or [""])[0]
        if song_id and song_id.isdigit():
            lookup = await self._resolve_itunes_lookup(
                song_id, include_songs=False, original_url=url
            )
            if lookup is not None:
                return lookup

        if "song" in path_parts and path_parts[-1].isdigit():
            lookup = await self._resolve_itunes_lookup(
                path_parts[-1], include_songs=False, original_url=url
            )
            if lookup is not None:
                return lookup

        # Full album lookup via keyless iTunes API
        if "album" in path_parts and path_parts[-1].isdigit():
            lookup = await self._resolve_itunes_lookup(
                path_parts[-1], include_songs=True, original_url=url
            )
            if lookup is not None:
                return lookup

        # Playlists (and any fallback albums/songs): fetch public Apple Music page
        session = await self._get_session()
        try:
            async with session.get(url) as resp:
                if resp.status != 200:
                    raise MusicSourceError(
                        f"Apple Music returned HTTP {resp.status}. Make sure the link is public."
                    )
                html = await resp.text()
        except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
            raise MusicSourceError("Could not contact Apple Music. Please try again shortly.") from exc

        return _extract_apple_music_html(html, url)

    async def _resolve_youtube(self, target: str, *, is_search: bool = False) -> ResolvedPlaylist:
        def _extract() -> dict[str, Any]:
            import yt_dlp

            base_opts: dict[str, Any] = {
                "quiet": True,
                "no_warnings": True,
                "logger": _YDL_LOGGER,
                "skip_download": True,
                "ignoreerrors": True,
                "extract_flat": "in_playlist",
                "playlistend": MAX_PLAYLIST_TRACKS + 1,
                "default_search": "ytsearch1",
                "source_address": "0.0.0.0",
            }
            cookies_file = _resolve_ytdlp_cookies_file()
            is_flat_target = (
                is_search
                or target.startswith("ytsearch")
                or "list=" in target
                or "/playlist" in target
            )
            attempts: list[dict[str, Any] | None] = (
                [None]
                if is_flat_target or cookies_file is not None
                else [_FAST_YT_EXTRACTOR_ARGS, _LIVE_YT_EXTRACTOR_ARGS, None]
            )
            last_error: Exception | None = None
            for extractor_args in attempts:
                opts = dict(base_opts)
                if extractor_args is not None:
                    opts["extractor_args"] = extractor_args
                try:
                    with _ytdlp_cookiefile_copy(cookies_file) as cookie_copy:
                        if cookie_copy:
                            opts["cookiefile"] = cookie_copy
                        with yt_dlp.YoutubeDL(opts) as ydl:
                            info = ydl.extract_info(target, download=False)
                    if isinstance(info, dict):
                        return info
                except Exception as exc:
                    last_error = exc
                    logger.debug(
                        "YouTube metadata extraction attempt failed for %s: %s",
                        target,
                        exc,
                    )

            if last_error is not None:
                raise last_error
            raise MusicSourceError("No YouTube results found for that query.")

        try:
            info = await asyncio.to_thread(_extract)
        except MusicSourceError:
            raise
        except Exception as exc:
            logger.exception("yt-dlp failed extracting %s", target)
            raise MusicSourceError("Could not load that YouTube link or search query.") from exc

        if "entries" in info and isinstance(info["entries"], list):
            raw_entries = [entry for entry in info["entries"] if isinstance(entry, dict)]
            if not raw_entries:
                raise MusicSourceError("No playable videos found in that YouTube playlist or search.")

            is_playlist = not is_search and info.get("_type") == "playlist" and not target.startswith(
                "ytsearch"
            )
            playlist_title = (
                _clean_text(info.get("title")) or "YouTube Playlist"
                if is_playlist
                else None
            )
            truncated = len(raw_entries) > MAX_PLAYLIST_TRACKS

            tracks: list[Track] = []
            for entry in raw_entries[:MAX_PLAYLIST_TRACKS]:
                title = _clean_text(entry.get("title"))
                if not title or title in {"[Deleted video]", "[Private video]"}:
                    continue
                video_id = entry.get("id")
                webpage_url = entry.get("webpage_url") or entry.get("url")
                if isinstance(webpage_url, str) and not webpage_url.startswith("http"):
                    webpage_url = f"https://www.youtube.com/watch?v={webpage_url}"
                elif not webpage_url and isinstance(video_id, str):
                    webpage_url = f"https://www.youtube.com/watch?v={video_id}"

                thumbs = entry.get("thumbnails")
                thumb_url = entry.get("thumbnail")
                if not thumb_url and isinstance(thumbs, list) and thumbs:
                    last_thumb = thumbs[-1]
                    if isinstance(last_thumb, dict):
                        thumb_url = last_thumb.get("url")
                if not thumb_url and isinstance(video_id, str):
                    thumb_url = f"https://i.ytimg.com/vi/{video_id}/hqdefault.jpg"

                duration_raw = entry.get("duration")
                duration = (
                    int(duration_raw)
                    if isinstance(duration_raw, (int, float)) and duration_raw > 0
                    else None
                )
                artist = _clean_text(entry.get("uploader") or entry.get("channel")) or None

                tracks.append(
                    Track(
                        title=title,
                        artist=artist,
                        duration=duration,
                        webpage_url=webpage_url if isinstance(webpage_url, str) else None,
                        thumbnail_url=thumb_url if isinstance(thumb_url, str) else None,
                        source="YouTube",
                        playlist_title=playlist_title,
                    )
                )

            if not tracks:
                raise MusicSourceError("All videos in that YouTube playlist were unavailable.")

            return ResolvedPlaylist(
                tracks=tracks,
                source="YouTube",
                playlist_title=playlist_title,
                playlist_url=target if is_playlist else None,
                truncated=truncated,
            )

        title = _clean_text(info.get("title"))
        if not title:
            raise MusicSourceError("Could not read video details from YouTube.")
        duration_raw = info.get("duration")
        duration = (
            int(duration_raw)
            if isinstance(duration_raw, (int, float)) and duration_raw > 0
            else None
        )
        return ResolvedPlaylist(
            tracks=[
                Track(
                    title=title,
                    artist=_clean_text(info.get("uploader") or info.get("channel")) or None,
                    duration=duration,
                    webpage_url=info.get("webpage_url") or target,
                    thumbnail_url=info.get("thumbnail"),
                    source="YouTube",
                )
            ],
            source="YouTube",
        )

    async def resolve_stream(self, track: Track) -> tuple[str, dict[str, str]]:
        """Resolve a Track into a direct audio stream URL and HTTP headers via yt-dlp."""
        target = track.youtube_target()

        def _extract_audio() -> dict[str, Any]:
            import yt_dlp

            base_opts: dict[str, Any] = {
                "format": "bestaudio/best",
                "quiet": True,
                "no_warnings": True,
                "logger": _YDL_LOGGER,
                "noplaylist": True,
                "default_search": "ytsearch1",
                "source_address": "0.0.0.0",
            }
            cookies_file = _resolve_ytdlp_cookies_file()
            attempts: tuple[dict[str, Any] | None, ...] = (
                (None,) if cookies_file is not None else (_LIVE_YT_EXTRACTOR_ARGS, None)
            )
            last_error: Exception | None = None
            for extractor_args in attempts:
                opts = dict(base_opts)
                if extractor_args is not None:
                    opts["extractor_args"] = extractor_args
                try:
                    with _ytdlp_cookiefile_copy(cookies_file) as cookie_copy:
                        if cookie_copy:
                            opts["cookiefile"] = cookie_copy
                        with yt_dlp.YoutubeDL(opts) as ydl:
                            info = ydl.extract_info(target, download=False)
                    if not isinstance(info, dict):
                        continue
                    if "entries" in info and isinstance(info["entries"], list):
                        entries = [e for e in info["entries"] if isinstance(e, dict)]
                        if not entries:
                            raise MusicSourceError(
                                f"Could not find a playable match for '{track.display_title}'."
                            )
                        return entries[0]
                    return info
                except MusicSourceError:
                    raise
                except Exception as exc:
                    last_error = exc
                    logger.debug(
                        "Stream extraction attempt failed for %s: %s",
                        track.display_title,
                        exc,
                    )

            if last_error is not None:
                raise last_error
            raise MusicSourceError(f"Could not find audio stream for '{track.display_title}'.")

        try:
            info = await asyncio.to_thread(_extract_audio)
        except MusicSourceError:
            raise
        except Exception as exc:
            logger.exception("Failed resolving stream for %s", track.display_title)
            raise MusicSourceError(
                f"Failed to stream '{track.display_title}'."
            ) from exc

        stream_url = info.get("url")
        if not isinstance(stream_url, str) or not stream_url:
            raise MusicSourceError(f"No audio stream URL available for '{track.display_title}'.")

        if track.duration is None:
            dur = info.get("duration")
            if isinstance(dur, (int, float)) and dur > 0:
                track.duration = int(dur)
        if not track.thumbnail_url and isinstance(info.get("thumbnail"), str):
            track.thumbnail_url = info["thumbnail"]
        if not track.webpage_url and isinstance(info.get("webpage_url"), str):
            track.webpage_url = info["webpage_url"]

        headers = info.get("http_headers")
        clean_headers = (
            {str(k): str(v) for k, v in headers.items()}
            if isinstance(headers, dict)
            else {}
        )
        return stream_url, clean_headers

    async def prepare_audio(
        self, track: Track
    ) -> tuple[str, dict[str, str], Path | None]:
        """Prepare a Track for fast, stutter-free playback.

        Uses a single-pass yt-dlp extraction + local download for standard tracks
        (non-live and <= 60 min) with fast YouTube client selection and automatic
        fallback for livestreams, transient 403s, or restricted videos.
        Falls back to direct URL streaming for livestreams and >60 min tracks.
        Returns ``(ffmpeg_input, http_headers, temp_file_path)``.
        """
        target = track.youtube_target()
        file_stem = uuid.uuid4().hex
        cancel_event = threading.Event()

        def _cleanup_leftovers() -> None:
            if not AUDIO_CACHE_DIR.exists():
                return
            for leftover in AUDIO_CACHE_DIR.glob(f"{file_stem}.*"):
                try:
                    leftover.unlink(missing_ok=True)
                except OSError:
                    pass

        def _run_attempt(
            extractor_args: dict[str, Any] | None,
            cookies_file: str | None,
        ) -> tuple[dict[str, Any], Path | None]:
            import yt_dlp

            AUDIO_CACHE_DIR.mkdir(parents=True, exist_ok=True)
            outtmpl = str(AUDIO_CACHE_DIR / f"{file_stem}.%(ext)s")
            skipped_entry: dict[str, Any] | None = None

            def _match_filter(
                info: dict[str, Any], *, incomplete: bool = False
            ) -> str | None:
                nonlocal skipped_entry
                if cancel_event.is_set():
                    raise _DownloadCancelled()
                if info.get("is_live"):
                    skipped_entry = info
                    return "livestream - stream directly"
                dur = info.get("duration")
                if isinstance(dur, (int, float)) and dur > MAX_LOCAL_CACHE_DURATION_SECONDS:
                    skipped_entry = info
                    return "track exceeds max local cache duration"
                return None

            def _progress_hook(_status: dict[str, Any]) -> None:
                if cancel_event.is_set():
                    raise _DownloadCancelled()

            opts: dict[str, Any] = {
                "format": "bestaudio/best",
                "quiet": True,
                "no_warnings": True,
                "logger": _YDL_LOGGER,
                "noprogress": True,
                "noplaylist": True,
                "default_search": "ytsearch1",
                "source_address": "0.0.0.0",
                "outtmpl": outtmpl,
                "match_filter": _match_filter,
                "progress_hooks": [_progress_hook],
                "retries": 2,
                "fragment_retries": 2,
            }
            if extractor_args is not None:
                opts["extractor_args"] = extractor_args

            with _ytdlp_cookiefile_copy(cookies_file) as cookie_copy:
                if cookie_copy:
                    opts["cookiefile"] = cookie_copy
                with yt_dlp.YoutubeDL(opts) as ydl:
                    info = ydl.extract_info(target, download=True)
                    if cancel_event.is_set():
                        raise _DownloadCancelled()

                    # Livestream or >60 min track: match_filter skipped downloading;
                    # resolve the direct stream URL from already-extracted formats.
                    if skipped_entry is not None:
                        ydl.params["match_filter"] = None
                        selected = ydl.process_video_result(skipped_entry, download=False)
                        if isinstance(selected, dict):
                            return selected, None
                        return skipped_entry, None

                    if not isinstance(info, dict):
                        raise MusicSourceError(
                            f"Could not find audio stream for '{track.display_title}'."
                        )

                    if "entries" in info and isinstance(info["entries"], list):
                        entries = [e for e in info["entries"] if isinstance(e, dict)]
                        if not entries:
                            raise MusicSourceError(
                                f"Could not find a playable match for '{track.display_title}'."
                            )
                        entry = entries[0]
                    else:
                        entry = info

                    local_path: Path | None = None
                    requested = entry.get("requested_downloads")
                    candidate: str | None = None
                    if (
                        isinstance(requested, list)
                        and requested
                        and isinstance(requested[0], dict)
                    ):
                        fp = requested[0].get("filepath")
                        if isinstance(fp, str) and fp:
                            candidate = fp
                    if not candidate:
                        candidate = ydl.prepare_filename(entry)
                    if candidate:
                        resolved_path = Path(candidate)
                        if resolved_path.is_file() and resolved_path.stat().st_size > 0:
                            local_path = resolved_path

                    return entry, local_path

        def _extract_and_buffer() -> tuple[dict[str, Any], Path | None]:
            cookies_file = _resolve_ytdlp_cookies_file()
            attempts: tuple[dict[str, Any] | None, ...] = (
                (None,)
                if cookies_file is not None
                else (_FAST_YT_EXTRACTOR_ARGS, _LIVE_YT_EXTRACTOR_ARGS, None)
            )
            last_error: Exception | None = None
            try:
                for idx, extractor_args in enumerate(attempts):
                    if cancel_event.is_set():
                        raise _DownloadCancelled()
                    try:
                        entry, local_path = _run_attempt(extractor_args, cookies_file)
                        if cancel_event.is_set():
                            raise _DownloadCancelled()
                        # Ensure we either buffered a local file or have a playable URL
                        if local_path is not None or (
                            isinstance(entry.get("url"), str) and entry["url"]
                        ):
                            return entry, local_path
                        last_error = MusicSourceError(
                            f"No audio stream URL available for '{track.display_title}'."
                        )
                    except (_DownloadCancelled, MusicSourceError):
                        raise
                    except Exception as exc:
                        last_error = exc
                        _cleanup_leftovers()
                        logger.debug(
                            "Audio prepare attempt %d/%d failed for %s: %s",
                            idx + 1,
                            len(attempts),
                            track.display_title,
                            exc,
                        )
                if last_error is not None:
                    raise last_error
                raise MusicSourceError(
                    f"Could not find audio stream for '{track.display_title}'."
                )
            finally:
                if cancel_event.is_set():
                    _cleanup_leftovers()

        try:
            info, local_path = await asyncio.to_thread(_extract_and_buffer)
        except _DownloadCancelled:
            _cleanup_leftovers()
            raise asyncio.CancelledError
        except MusicSourceError:
            _cleanup_leftovers()
            raise
        except asyncio.CancelledError:
            cancel_event.set()
            _cleanup_leftovers()
            raise
        except Exception as exc:
            _cleanup_leftovers()
            logger.exception("Failed preparing audio for %s", track.display_title)
            raise MusicSourceError(
                f"Failed to stream '{track.display_title}'."
            ) from exc

        if track.duration is None:
            dur = info.get("duration")
            if isinstance(dur, (int, float)) and dur > 0:
                track.duration = int(dur)
        if not track.thumbnail_url and isinstance(info.get("thumbnail"), str):
            track.thumbnail_url = info["thumbnail"]
        if not track.webpage_url and isinstance(info.get("webpage_url"), str):
            track.webpage_url = info["webpage_url"]

        if local_path is not None:
            return str(local_path), {}, local_path

        stream_url = info.get("url")
        if not isinstance(stream_url, str) or not stream_url:
            raise MusicSourceError(
                f"No audio stream URL available for '{track.display_title}'."
            )
        headers = info.get("http_headers")
        clean_headers = (
            {str(k): str(v) for k, v in headers.items()}
            if isinstance(headers, dict)
            else {}
        )
        return stream_url, clean_headers, None
