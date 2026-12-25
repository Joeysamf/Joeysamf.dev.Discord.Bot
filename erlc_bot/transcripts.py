from __future__ import annotations

import asyncio
import html
import json
import logging
import os
import re
import secrets
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

import discord

from erlc_bot.utils import safe_http_url

if TYPE_CHECKING:
    from erlc_bot.database import BotDatabase, TranscriptIndexRow

logger = logging.getLogger(__name__)

DEFAULT_TRANSCRIPTS_DIR = Path(__file__).resolve().parent.parent / "data" / "transcripts"
DEFAULT_DASHBOARD_BASE_URL = "https://vector.joeysamf.dev"
MAX_TRANSCRIPT_MESSAGES = 500
MAX_ATTACHMENT_BYTES = 10 * 1024 * 1024  # 10 MB per archived attachment
MAX_TOTAL_ATTACHMENT_BYTES = 40 * 1024 * 1024  # 40 MB per transcript
_VALID_ID_RE = re.compile(r"^[A-Za-z0-9_-]{8,64}$")
_VALID_ASSET_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
_SAFE_FILENAME_RE = re.compile(r"[^A-Za-z0-9._-]+")
_IMAGE_EXTS = (".png", ".jpg", ".jpeg", ".gif", ".webp")

# Backward-compatible alias
_safe_http_url = safe_http_url


def get_dashboard_base_url(override: str | None = None) -> str:
    raw = (
        override
        if override is not None
        else os.getenv("DASHBOARD_BASE_URL", DEFAULT_DASHBOARD_BASE_URL)
    )
    cleaned = raw.strip().rstrip("/")
    return cleaned or DEFAULT_DASHBOARD_BASE_URL


def build_transcript_url(transcript_id: str, base_url: str | None = None) -> str:
    return f"{get_dashboard_base_url(base_url)}/transcript/{transcript_id}"


def _is_valid_transcript_id(transcript_id: str) -> bool:
    return bool(_VALID_ID_RE.fullmatch(transcript_id))


def _is_valid_asset_name(asset_name: str) -> bool:
    if not asset_name or ".." in asset_name or "/" in asset_name or "\\" in asset_name:
        return False
    return bool(_VALID_ASSET_RE.fullmatch(asset_name))


def _sanitize_asset_filename(filename: str, index: int) -> str:
    base = Path(filename).name
    cleaned = _SAFE_FILENAME_RE.sub("_", base).strip("._")
    if not cleaned:
        cleaned = f"attachment_{index}"
    return f"{index}_{cleaned}"[:120]


def _format_iso_display(iso_value: str | None) -> str:
    if not iso_value:
        return "Unknown time"
    try:
        dt = datetime.fromisoformat(iso_value.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).strftime("%b %d, %Y %I:%M %p UTC")
    except ValueError:
        return iso_value


@dataclass
class TicketTranscript:
    transcript_id: str
    guild_id: int
    guild_name: str
    channel_id: int
    channel_name: str
    category_key: str
    category_label: str
    category_emoji: str
    owner_id: int
    owner_name: str
    closed_by_id: int
    closed_by_name: str
    closed_at: str
    created_at: str | None = None
    guild_icon_url: str | None = None
    close_reason: str | None = None
    messages: list[dict[str, Any]] = field(default_factory=list)

    @property
    def message_count(self) -> int:
        return len(self.messages)

    def compute_sla_metrics(self) -> tuple[float | None, float | None]:
        """Return ``(first_response_seconds, duration_seconds)`` computed from timestamps."""
        def _parse_dt(iso_val: str | None) -> datetime | None:
            if not iso_val:
                return None
            try:
                parsed = datetime.fromisoformat(iso_val.replace("Z", "+00:00"))
                return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)
            except ValueError:
                return None

        start_dt = _parse_dt(self.created_at)
        end_dt = _parse_dt(self.closed_at)
        duration_secs: float | None = None
        if start_dt is not None and end_dt is not None:
            duration_secs = max(0.0, (end_dt - start_dt).total_seconds())

        first_resp_secs: float | None = None
        if start_dt is not None:
            for msg in self.messages:
                if bool(msg.get("author_bot")):
                    continue
                if int(msg.get("author_id") or 0) == self.owner_id:
                    continue
                msg_dt = _parse_dt(msg.get("created_at"))
                if msg_dt is not None:
                    first_resp_secs = max(0.0, (msg_dt - start_dt).total_seconds())
                    break
        return first_resp_secs, duration_secs

    def build_search_text(self) -> str:
        parts: list[str] = []
        for msg in self.messages:
            content = str(msg.get("content") or "").strip()
            if content:
                parts.append(content)
            author = str(msg.get("author_name") or "").strip()
            if author:
                parts.append(author)
            for emb in msg.get("embeds") or []:
                if isinstance(emb, dict):
                    if emb.get("title"):
                        parts.append(str(emb["title"]))
                    if emb.get("description"):
                        parts.append(str(emb["description"]))
        return " ".join(parts)[:20000]

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "transcript_id": self.transcript_id,
            "guild_id": self.guild_id,
            "guild_name": self.guild_name,
            "guild_icon_url": self.guild_icon_url,
            "channel_id": self.channel_id,
            "channel_name": self.channel_name,
            "category_key": self.category_key,
            "category_label": self.category_label,
            "category_emoji": self.category_emoji,
            "owner_id": self.owner_id,
            "owner_name": self.owner_name,
            "closed_by_id": self.closed_by_id,
            "closed_by_name": self.closed_by_name,
            "created_at": self.created_at,
            "closed_at": self.closed_at,
            "messages": self.messages,
        }
        if self.close_reason:
            payload["close_reason"] = self.close_reason
        return payload

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> TicketTranscript:
        messages = data.get("messages")
        raw_reason = data.get("close_reason")
        close_reason = str(raw_reason).strip() or None if isinstance(raw_reason, str) else None
        return cls(
            transcript_id=str(data.get("transcript_id") or ""),
            guild_id=int(data.get("guild_id") or 0),
            guild_name=str(data.get("guild_name") or "Discord Server"),
            guild_icon_url=safe_http_url(data.get("guild_icon_url")),
            channel_id=int(data.get("channel_id") or 0),
            channel_name=str(data.get("channel_name") or "ticket"),
            category_key=str(data.get("category_key") or "general"),
            category_label=str(data.get("category_label") or "General Support"),
            category_emoji=str(data.get("category_emoji") or "🎫"),
            owner_id=int(data.get("owner_id") or 0),
            owner_name=str(data.get("owner_name") or f"User {data.get('owner_id', 0)}"),
            closed_by_id=int(data.get("closed_by_id") or 0),
            closed_by_name=str(data.get("closed_by_name") or "Staff"),
            created_at=str(data["created_at"]) if data.get("created_at") else None,
            closed_at=str(data.get("closed_at") or datetime.now(timezone.utc).isoformat()),
            close_reason=close_reason,
            messages=[m for m in messages if isinstance(m, dict)] if isinstance(messages, list) else [],
        )


def _serialize_message(
    msg: Any,
    *,
    archived_attachments: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    author = getattr(msg, "author", None)
    avatar_asset = getattr(author, "display_avatar", None)
    avatar_url = safe_http_url(getattr(avatar_asset, "url", None))
    created_at = getattr(msg, "created_at", None)
    created_iso = (
        created_at.astimezone(timezone.utc).isoformat()
        if isinstance(created_at, datetime)
        else datetime.now(timezone.utc).isoformat()
    )

    if archived_attachments is not None:
        attachments = archived_attachments
    else:
        attachments = []
        for att in getattr(msg, "attachments", None) or []:
            url = safe_http_url(getattr(att, "url", None))
            if url:
                attachments.append(
                    {
                        "filename": str(getattr(att, "filename", "attachment")),
                        "url": url,
                        "content_type": str(getattr(att, "content_type", "") or ""),
                    }
                )

    embeds: list[dict[str, Any]] = []
    for emb in getattr(msg, "embeds", None) or []:
        fields_out: list[dict[str, str]] = []
        for f in getattr(emb, "fields", None) or []:
            fields_out.append(
                {
                    "name": str(getattr(f, "name", "") or ""),
                    "value": str(getattr(f, "value", "") or ""),
                }
            )
        title = str(getattr(emb, "title", "") or "")
        desc = str(getattr(emb, "description", "") or "")
        if title or desc or fields_out:
            embeds.append(
                {
                    "title": title,
                    "description": desc,
                    "fields": fields_out,
                }
            )

    reply_to: dict[str, Any] | None = None
    ref = getattr(msg, "reference", None)
    resolved_ref = getattr(ref, "resolved", None) if ref is not None else None
    if resolved_ref is not None and hasattr(resolved_ref, "author"):
        ref_author = getattr(resolved_ref, "author", None)
        ref_author_name = (
            getattr(ref_author, "display_name", None)
            or getattr(ref_author, "name", None)
            or "Unknown"
        )
        ref_snippet = str(getattr(resolved_ref, "content", "") or "").strip()[:120]
        reply_to = {
            "author_name": str(ref_author_name),
            "snippet": ref_snippet or "(attachment or embed)",
        }

    author_display = (
        getattr(author, "display_name", None)
        or getattr(author, "name", None)
        or (str(author) if author is not None else "Unknown")
    )
    out: dict[str, Any] = {
        "id": int(getattr(msg, "id", 0) or 0),
        "author_id": int(getattr(author, "id", 0) or 0),
        "author_name": str(author_display),
        "author_username": str(getattr(author, "name", author_display)),
        "author_avatar": avatar_url,
        "author_bot": bool(getattr(author, "bot", False)),
        "created_at": created_iso,
        "content": str(getattr(msg, "content", "") or ""),
        "attachments": attachments,
        "embeds": embeds,
    }
    if reply_to is not None:
        out["reply_to"] = reply_to
    return out


class TranscriptStore:
    """Atomic JSON + SQLite-indexed store for closed ticket transcripts and archived attachments."""

    def __init__(
        self,
        directory: Path = DEFAULT_TRANSCRIPTS_DIR,
        *,
        db: BotDatabase | None = None,
    ) -> None:
        self.directory = directory
        self.assets_dir = directory / "assets"
        self.db = db
        self._backfilled = False

    def _index_transcript(self, transcript: TicketTranscript) -> None:
        if self.db is None:
            return
        first_resp, dur_secs = transcript.compute_sla_metrics()
        self.db.upsert_transcript_index(
            transcript_id=transcript.transcript_id,
            guild_id=transcript.guild_id,
            guild_name=transcript.guild_name,
            channel_id=transcript.channel_id,
            channel_name=transcript.channel_name,
            category_key=transcript.category_key,
            category_label=transcript.category_label,
            category_emoji=transcript.category_emoji,
            owner_id=transcript.owner_id,
            owner_name=transcript.owner_name,
            closed_by_id=transcript.closed_by_id,
            closed_by_name=transcript.closed_by_name,
            close_reason=transcript.close_reason,
            message_count=transcript.message_count,
            created_at=transcript.created_at,
            closed_at=transcript.closed_at,
            search_text=transcript.build_search_text(),
            first_response_seconds=first_resp,
            duration_seconds=dur_secs,
        )

    def _ensure_index_backfilled(self) -> None:
        if self.db is None or self._backfilled:
            return
        self._backfilled = True
        if not self.directory.is_dir():
            return
        indexed = self.db.indexed_transcript_ids()
        for path in self.directory.glob("*.json"):
            tid = path.stem
            if tid in indexed or not _is_valid_transcript_id(tid):
                continue
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if isinstance(raw, dict):
                self._index_transcript(TicketTranscript.from_dict(raw))

    def _write_transcript(self, transcript: TicketTranscript) -> None:
        self.directory.mkdir(parents=True, exist_ok=True)
        target = self.directory / f"{transcript.transcript_id}.json"
        tmp = target.with_suffix(".tmp")
        tmp.write_text(json.dumps(transcript.to_dict(), indent=2), encoding="utf-8")
        tmp.replace(target)
        self._index_transcript(transcript)

    def _write_asset_bytes(self, transcript_id: str, asset_name: str, data: bytes) -> None:
        target_dir = self.assets_dir / transcript_id
        target_dir.mkdir(parents=True, exist_ok=True)
        target = target_dir / asset_name
        tmp = target.with_suffix(target.suffix + ".tmp")
        tmp.write_bytes(data)
        tmp.replace(target)

    def get_asset_path(self, transcript_id: str, asset_name: str) -> Path | None:
        if not _is_valid_transcript_id(transcript_id) or not _is_valid_asset_name(asset_name):
            return None
        path = (self.assets_dir / transcript_id / asset_name).resolve()
        base = self.assets_dir.resolve()
        try:
            path.relative_to(base)
        except ValueError:
            return None
        return path if path.is_file() else None

    async def save_async(self, transcript: TicketTranscript) -> None:
        await asyncio.to_thread(self._write_transcript, transcript)

    async def _archive_message_attachments(
        self,
        transcript_id: str,
        msg: Any,
        asset_counter: list[int],
        total_bytes: list[int],
    ) -> list[dict[str, Any]]:
        attachments: list[dict[str, Any]] = []
        for att in getattr(msg, "attachments", None) or []:
            url = safe_http_url(getattr(att, "url", None))
            if not url:
                continue
            filename = str(getattr(att, "filename", "attachment"))
            content_type = str(getattr(att, "content_type", "") or "")
            entry: dict[str, Any] = {
                "filename": filename,
                "url": url,
                "content_type": content_type,
            }

            size = getattr(att, "size", None)
            read_fn = getattr(att, "read", None)
            within_limits = (
                (not isinstance(size, int) or size <= MAX_ATTACHMENT_BYTES)
                and total_bytes[0] < MAX_TOTAL_ATTACHMENT_BYTES
            )
            if callable(read_fn) and within_limits:
                try:
                    data = await read_fn()
                    if (
                        isinstance(data, (bytes, bytearray))
                        and 0 < len(data) <= MAX_ATTACHMENT_BYTES
                        and total_bytes[0] + len(data) <= MAX_TOTAL_ATTACHMENT_BYTES
                    ):
                        asset_counter[0] += 1
                        asset_name = _sanitize_asset_filename(filename, asset_counter[0])
                        await asyncio.to_thread(
                            self._write_asset_bytes, transcript_id, asset_name, bytes(data)
                        )
                        total_bytes[0] += len(data)
                        entry["asset_name"] = asset_name
                except Exception as exc:
                    logger.debug(
                        "Could not archive attachment %s for transcript %s: %s",
                        filename,
                        transcript_id,
                        exc,
                    )

            attachments.append(entry)
        return attachments

    async def capture_and_save(
        self,
        *,
        guild: discord.Guild,
        channel: Any,
        owner_id: int,
        owner_name: str,
        category_key: str,
        category_label: str,
        category_emoji: str,
        closed_by: discord.abc.User,
        close_reason: str | None = None,
        limit: int = MAX_TRANSCRIPT_MESSAGES,
    ) -> TicketTranscript:
        transcript_id = secrets.token_urlsafe(16)
        messages: list[dict[str, Any]] = []
        asset_counter = [0]
        total_bytes = [0]

        history_fn = getattr(channel, "history", None)
        if callable(history_fn):
            try:
                async for msg in history_fn(limit=limit, oldest_first=True):
                    archived = await self._archive_message_attachments(
                        transcript_id, msg, asset_counter, total_bytes
                    )
                    messages.append(_serialize_message(msg, archived_attachments=archived))
            except (discord.HTTPException, TypeError, AttributeError) as exc:
                logger.warning(
                    "Could not read full history for ticket channel %s: %s",
                    getattr(channel, "id", None),
                    exc,
                )

        now_iso = datetime.now(timezone.utc).isoformat()
        ch_created = getattr(channel, "created_at", None)
        created_iso = (
            ch_created.astimezone(timezone.utc).isoformat()
            if isinstance(ch_created, datetime)
            else (messages[0]["created_at"] if messages else now_iso)
        )
        guild_icon = getattr(guild, "icon", None)
        guild_icon_url = safe_http_url(getattr(guild_icon, "url", None))
        cleaned_reason = (close_reason or "").strip() or None

        transcript = TicketTranscript(
            transcript_id=transcript_id,
            guild_id=int(guild.id),
            guild_name=str(getattr(guild, "name", None) or "Discord Server"),
            guild_icon_url=guild_icon_url,
            channel_id=int(getattr(channel, "id", 0) or 0),
            channel_name=str(getattr(channel, "name", None) or "ticket"),
            category_key=category_key,
            category_label=category_label,
            category_emoji=category_emoji,
            owner_id=owner_id,
            owner_name=owner_name,
            closed_by_id=int(closed_by.id),
            closed_by_name=str(getattr(closed_by, "display_name", None) or str(closed_by)),
            created_at=created_iso,
            closed_at=now_iso,
            close_reason=cleaned_reason,
            messages=messages,
        )
        await self.save_async(transcript)
        return transcript

    def get(self, transcript_id: str) -> TicketTranscript | None:
        if not _is_valid_transcript_id(transcript_id):
            return None
        path = self.directory / f"{transcript_id}.json"
        if not path.is_file():
            return None
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            logger.warning("Could not parse transcript file %s", path)
            return None
        if not isinstance(raw, dict):
            return None
        return TicketTranscript.from_dict(raw)

    async def get_async(self, transcript_id: str) -> TicketTranscript | None:
        return await asyncio.to_thread(self.get, transcript_id)

    def _query_index_sync(
        self,
        guild_id: int,
        *,
        owner_id: int | None = None,
        allowed_categories: set[str] | None = None,
        viewer_user_id: int | None = None,
        category_filter: str | None = None,
        search_query: str | None = None,
        page: int = 1,
        per_page: int = 20,
    ) -> tuple[list[TranscriptIndexRow], int]:
        if self.db is not None:
            self._ensure_index_backfilled()
            return self.db.query_transcript_index(
                guild_id,
                owner_id=owner_id,
                allowed_categories=allowed_categories,
                viewer_user_id=viewer_user_id,
                category_filter=category_filter,
                search_query=search_query,
                page=page,
                per_page=per_page,
            )

        # Fallback if no SQLite DB is attached
        from erlc_bot.database import TranscriptIndexRow

        all_items = self.list_for_guild(guild_id, owner_id=owner_id, limit=500)
        filtered: list[TranscriptIndexRow] = []
        q = (search_query or "").strip().lower()
        for t in all_items:
            if (
                allowed_categories is not None
                and t.owner_id != viewer_user_id
                and t.category_key not in allowed_categories
            ):
                continue
            if category_filter and category_filter != "all" and t.category_key != category_filter:
                continue
            if q:
                haystack = " ".join(
                    [
                        t.channel_name,
                        t.owner_name,
                        t.closed_by_name,
                        t.close_reason or "",
                        t.build_search_text(),
                    ]
                ).lower()
                if q not in haystack:
                    continue
            filtered.append(
                TranscriptIndexRow(
                    transcript_id=t.transcript_id,
                    guild_id=t.guild_id,
                    guild_name=t.guild_name,
                    channel_id=t.channel_id,
                    channel_name=t.channel_name,
                    category_key=t.category_key,
                    category_label=t.category_label,
                    category_emoji=t.category_emoji,
                    owner_id=t.owner_id,
                    owner_name=t.owner_name,
                    closed_by_id=t.closed_by_id,
                    closed_by_name=t.closed_by_name,
                    close_reason=t.close_reason,
                    message_count=t.message_count,
                    created_at=t.created_at,
                    closed_at=t.closed_at,
                )
            )
        total = len(filtered)
        safe_page = max(1, page)
        safe_per_page = max(1, min(per_page, 100))
        start = (safe_page - 1) * safe_per_page
        return filtered[start : start + safe_per_page], total

    async def list_for_guild_async(
        self,
        guild_id: int,
        *,
        owner_id: int | None = None,
        allowed_categories: set[str] | None = None,
        viewer_user_id: int | None = None,
        category_filter: str | None = None,
        search_query: str | None = None,
        page: int = 1,
        per_page: int = 20,
    ) -> tuple[list[TranscriptIndexRow], int]:
        """Non-blocking indexed query returning ``(page_rows, total_count)``."""
        return await asyncio.to_thread(
            self._query_index_sync,
            guild_id,
            owner_id=owner_id,
            allowed_categories=allowed_categories,
            viewer_user_id=viewer_user_id,
            category_filter=category_filter,
            search_query=search_query,
            page=page,
            per_page=per_page,
        )

    def list_for_guild(
        self,
        guild_id: int,
        *,
        owner_id: int | None = None,
        limit: int = 100,
    ) -> list[TicketTranscript]:
        if not self.directory.is_dir():
            return []
        results: list[TicketTranscript] = []
        for path in self.directory.glob("*.json"):
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if not isinstance(raw, dict):
                continue
            if int(raw.get("guild_id") or 0) != guild_id:
                continue
            if owner_id is not None and int(raw.get("owner_id") or 0) != owner_id:
                continue
            results.append(TicketTranscript.from_dict(raw))

        results.sort(key=lambda t: t.closed_at, reverse=True)
        return results[:limit]


_TS_TOKEN_RE = re.compile(r"&lt;t:(\d+)(?::([tTdDfFR]))?&gt;")
_URL_RE = re.compile(r"(https?://[^\s<>\"']+)")
_DISCORD_TS_STYLE_TO_FMT = {
    "t": "time",
    "T": "time-sec",
    "d": "date",
    "D": "date-long",
    "f": "datetime",
    "F": "full",
    "R": "relative",
}


def _replace_ts_token(match: re.Match[str]) -> str:
    try:
        epoch = int(match.group(1))
        style = match.group(2) or "f"
        fmt = _DISCORD_TS_STYLE_TO_FMT.get(style, "datetime")
        dt = datetime.fromtimestamp(epoch, tz=timezone.utc)
        fallback = dt.strftime("%b %d, %Y %I:%M %p UTC")
        return f'<time class="ts-pill" data-ts="{epoch}" data-fmt="{fmt}">{fallback}</time>'
    except (ValueError, OSError, OverflowError):
        return match.group(0)


def _format_message_text(text: str) -> str:
    escaped = html.escape(text)

    # Fenced code blocks first so inner markdown isn't mangled
    code_blocks: list[str] = []

    def _stash_codeblock(m: re.Match[str]) -> str:
        body = m.group(1).strip("\n")
        token = f"@@CODEBLOCK{len(code_blocks)}@@"
        code_blocks.append(f"<pre><code>{body}</code></pre>")
        return token

    escaped = re.sub(r"```(?:[a-zA-Z0-9_+-]+\n)?([\s\S]*?)```", _stash_codeblock, escaped)
    escaped = re.sub(r"`([^`\n]+)`", r"<code>\1</code>", escaped)
    escaped = re.sub(r"\*\*([^*]+)\*\*", r"<strong>\1</strong>", escaped)
    escaped = re.sub(r"~~([^~]+)~~", r"<del>\1</del>", escaped)
    escaped = re.sub(r"(?<!\*)\*([^*\n]+)\*(?!\*)", r"<em>\1</em>", escaped)
    escaped = _TS_TOKEN_RE.sub(_replace_ts_token, escaped)
    escaped = re.sub(r"&lt;@!?(\d+)&gt;", r'<span class="mention">@user:\1</span>', escaped)
    escaped = re.sub(r"&lt;@&amp;(\d+)&gt;", r'<span class="mention">@role:\1</span>', escaped)
    escaped = re.sub(r"&lt;#(\d+)&gt;", r'<span class="mention">#channel:\1</span>', escaped)
    escaped = _URL_RE.sub(
        r'<a class="msg-link" href="\1" target="_blank" rel="noopener noreferrer">\1</a>',
        escaped,
    )

    rendered_lines: list[str] = []
    for line in escaped.split("\n"):
        if line.startswith("&gt; "):
            rendered_lines.append(f'<span class="quote">{line[5:]}</span>')
        else:
            rendered_lines.append(line)
    out = "<br>".join(rendered_lines)
    for idx, block in enumerate(code_blocks):
        out = out.replace(f"@@CODEBLOCK{idx}@@", block)
    return out


def render_transcript_html(
    transcript: TicketTranscript,
    *,
    share_query: str = "",
) -> str:
    """Render a closed ticket transcript as a standalone Discord-dark HTML page."""
    guild_name = html.escape(transcript.guild_name)
    channel_name = html.escape(transcript.channel_name)
    category_label = html.escape(f"{transcript.category_emoji} {transcript.category_label}")
    owner_name = html.escape(transcript.owner_name)
    closed_by_name = html.escape(transcript.closed_by_name)
    closed_at_fallback = html.escape(_format_iso_display(transcript.closed_at))
    closed_at_fmt = (
        f'<time data-ts="{html.escape(transcript.closed_at)}" data-fmt="datetime">'
        f"{closed_at_fallback}</time>"
        if transcript.closed_at
        else closed_at_fallback
    )
    close_reason_html = (
        f'<div><div class="meta-label">Close Reason</div><div class="meta-val">{html.escape(transcript.close_reason)}</div></div>'
        if transcript.close_reason
        else ""
    )

    guild_icon_html = ""
    if transcript.guild_icon_url:
        guild_icon_html = (
            f'<img class="guild-icon" src="{html.escape(transcript.guild_icon_url)}" alt="">'
        )

    msg_blocks: list[str] = []
    for msg in transcript.messages:
        author_name = html.escape(str(msg.get("author_name") or "Unknown"))
        author_bot = bool(msg.get("author_bot"))
        bot_badge = '<span class="bot-badge">APP</span>' if author_bot else ""
        raw_created = msg.get("created_at")
        ts_fallback = html.escape(_format_iso_display(raw_created))
        ts_str = (
            f'<time data-ts="{html.escape(str(raw_created))}" data-fmt="datetime">{ts_fallback}</time>'
            if raw_created
            else ts_fallback
        )
        avatar_url = safe_http_url(msg.get("author_avatar"))
        if avatar_url:
            avatar_html = f'<img class="avatar" src="{html.escape(avatar_url)}" alt="">'
        else:
            initial = html.escape((str(msg.get("author_name") or "?"))[:1].upper())
            avatar_html = f'<div class="avatar avatar-fallback">{initial}</div>'

        reply_html = ""
        reply_to = msg.get("reply_to")
        if isinstance(reply_to, dict):
            r_author = html.escape(str(reply_to.get("author_name") or "Unknown"))
            r_snip = html.escape(str(reply_to.get("snippet") or ""))
            reply_html = f'<div class="reply-bar">↩ <strong>{r_author}</strong>: {r_snip}</div>'

        content = str(msg.get("content") or "")
        body_parts: list[str] = []
        if content:
            body_parts.append(f'<div class="msg-text">{_format_message_text(content)}</div>')

        for emb in msg.get("embeds") or []:
            if not isinstance(emb, dict):
                continue
            emb_parts: list[str] = []
            if emb.get("title"):
                emb_parts.append(f'<div class="embed-title">{html.escape(str(emb["title"]))}</div>')
            if emb.get("description"):
                emb_parts.append(
                    f'<div class="embed-desc">{_format_message_text(str(emb["description"]))}</div>'
                )
            fields = emb.get("fields") or []
            if fields:
                field_html = "".join(
                    f'<div class="embed-field"><div class="embed-field-name">{html.escape(str(f.get("name", "")))}</div>'
                    f'<div class="embed-field-val">{_format_message_text(str(f.get("value", "")))}</div></div>'
                    for f in fields
                    if isinstance(f, dict)
                )
                emb_parts.append(f'<div class="embed-fields">{field_html}</div>')
            if emb_parts:
                body_parts.append(f'<div class="embed-card">{"".join(emb_parts)}</div>')

        for att in msg.get("attachments") or []:
            if not isinstance(att, dict):
                continue
            asset_name = att.get("asset_name")
            if isinstance(asset_name, str) and _is_valid_asset_name(asset_name):
                href = f"/transcript/{transcript.transcript_id}/asset/{asset_name}{share_query}"
            else:
                url = safe_http_url(att.get("url"))
                if not url:
                    continue
                href = url
            fname = html.escape(str(att.get("filename") or "attachment"))
            ctype = str(att.get("content_type") or "").lower()
            raw_check = str(att.get("filename") or href).lower().split("?", 1)[0]
            is_img = ctype.startswith("image/") or raw_check.endswith(_IMAGE_EXTS)
            if is_img:
                body_parts.append(
                    f'<div class="attachment"><a href="{html.escape(href)}" target="_blank" rel="noopener noreferrer">'
                    f'<img class="attachment-img" src="{html.escape(href)}" alt="{fname}"></a></div>'
                )
            else:
                body_parts.append(
                    f'<div class="attachment"><a class="attachment-link" href="{html.escape(href)}" '
                    f'target="_blank" rel="noopener noreferrer">📎 {fname}</a></div>'
                )

        if not body_parts:
            body_parts.append('<div class="msg-text muted"><em>(no text content)</em></div>')

        msg_blocks.append(
            f"""
            <div class="msg">
              {avatar_html}
              <div class="msg-body">
                {reply_html}
                <div class="msg-header">
                  <span class="author">{author_name}</span>
                  {bot_badge}
                  <span class="ts">{ts_str}</span>
                </div>
                {"".join(body_parts)}
              </div>
            </div>
            """
        )

    messages_html = (
        "".join(msg_blocks)
        if msg_blocks
        else '<div class="empty-state">No messages were recorded in this ticket.</div>'
    )

    return f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <meta name="robots" content="noindex, nofollow">
  <link rel="icon" type="image/jpeg" href="/assets/bot-icon.jpg">
  <title>Transcript #{channel_name} — {guild_name}</title>
  <style>
    :root {{
      --bg: #1e1f22;
      --surface: #2b2d31;
      --surface-alt: #313338;
      --border: #3f4147;
      --text: #f2f3f5;
      --muted: #949ba4;
      --accent: #eb5816;
      --link: #00a8fc;
    }}
    * {{ box-sizing: border-box; }}
    body {{
      margin: 0;
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Helvetica, Arial, sans-serif;
      background: var(--bg);
      color: var(--text);
      line-height: 1.5;
    }}
    .wrap {{ max-width: 960px; margin: 0 auto; padding: 24px 16px 48px; }}
    .topbar {{
      display: flex; align-items: center; justify-content: space-between; gap: 12px;
      margin-bottom: 16px;
    }}
    .topbar a {{
      color: var(--muted); text-decoration: none; font-size: 14px;
      padding: 6px 12px; border-radius: 8px; background: var(--surface); border: 1px solid var(--border);
    }}
    .topbar a:hover {{ color: var(--text); border-color: var(--accent); }}
    .header-card {{
      background: var(--surface);
      border: 1px solid var(--border);
      border-left: 4px solid var(--accent);
      border-radius: 12px;
      padding: 20px;
      margin-bottom: 20px;
    }}
    .header-title {{
      display: flex; align-items: center; gap: 12px; margin-bottom: 14px; flex-wrap: wrap;
    }}
    .guild-icon {{ width: 42px; height: 42px; border-radius: 10px; object-fit: cover; }}
    .header-title h1 {{ margin: 0; font-size: 20px; }}
    .badge {{
      display: inline-block; padding: 3px 10px; border-radius: 999px;
      background: rgba(235, 88, 22, 0.16); color: #ff9466; font-size: 13px; font-weight: 600;
    }}
    .meta-grid {{
      display: grid; grid-template-columns: repeat(auto-fit, minmax(170px, 1fr)); gap: 12px;
      padding-top: 12px; border-top: 1px solid var(--border); font-size: 13px;
    }}
    .meta-label {{ color: var(--muted); font-size: 11px; text-transform: uppercase; letter-spacing: .04em; }}
    .meta-val {{ font-weight: 600; margin-top: 2px; }}
    .chat {{
      background: var(--surface-alt);
      border: 1px solid var(--border);
      border-radius: 12px;
      padding: 12px 0;
    }}
    .msg {{
      display: flex; gap: 14px; padding: 10px 20px;
    }}
    .msg:hover {{ background: rgba(255,255,255,0.02); }}
    .avatar {{
      width: 40px; height: 40px; border-radius: 50%; object-fit: cover; flex-shrink: 0;
    }}
    .avatar-fallback {{
      display: flex; align-items: center; justify-content: center;
      background: var(--accent); color: #fff; font-weight: 700;
    }}
    .msg-body {{ min-width: 0; flex: 1; }}
    .reply-bar {{
      font-size: 12px; color: var(--muted); margin-bottom: 3px;
      padding-left: 8px; border-left: 2px solid var(--border);
    }}
    .msg-header {{ display: flex; align-items: baseline; gap: 8px; flex-wrap: wrap; }}
    .author {{ font-weight: 600; color: #fff; }}
    .bot-badge {{
      background: #5865f2; color: #fff; font-size: 10px; font-weight: 700;
      padding: 1px 5px; border-radius: 4px;
    }}
    .ts {{ color: var(--muted); font-size: 12px; }}
    .msg-text {{ margin-top: 3px; word-wrap: break-word; color: #dbdee1; }}
    .msg-text code {{
      background: #1e1f22; padding: 1px 5px; border-radius: 4px; font-size: 13px;
    }}
    .msg-text pre {{
      background: #1e1f22; padding: 10px 12px; border-radius: 6px; overflow-x: auto; margin: 6px 0;
    }}
    .msg-text pre code {{ padding: 0; background: transparent; }}
    .msg-text .mention, .msg-text .ts-pill {{
      background: rgba(88, 101, 242, 0.25); color: #c9cdfb; padding: 0 4px; border-radius: 3px; font-size: 13px;
    }}
    .msg-text .quote {{
      display: inline-block; border-left: 3px solid var(--border); padding-left: 8px; color: var(--muted);
    }}
    .msg-link {{ color: var(--link); text-decoration: none; }}
    .msg-link:hover {{ text-decoration: underline; }}
    .muted {{ color: var(--muted); }}
    .embed-card {{
      margin-top: 8px; max-width: 560px; background: var(--surface);
      border-left: 4px solid var(--accent); border-radius: 6px; padding: 12px 14px;
    }}
    .embed-title {{ font-weight: 700; margin-bottom: 4px; }}
    .embed-desc {{ font-size: 14px; color: #dbdee1; }}
    .embed-fields {{
      display: grid; grid-template-columns: repeat(auto-fit, minmax(140px, 1fr));
      gap: 10px; margin-top: 10px;
    }}
    .embed-field-name {{ font-size: 12px; font-weight: 700; color: var(--muted); }}
    .embed-field-val {{ font-size: 13px; margin-top: 2px; }}
    .attachment {{ margin-top: 8px; }}
    .attachment-img {{ max-width: 420px; max-height: 320px; border-radius: 8px; display: block; }}
    .attachment-link {{ color: var(--link); text-decoration: none; font-size: 14px; }}
    .attachment-link:hover {{ text-decoration: underline; }}
    .empty-state {{ padding: 32px; text-align: center; color: var(--muted); }}
    @media (max-width: 640px) {{
      .wrap {{ padding: 14px 10px 36px; }}
      .topbar {{ flex-wrap: wrap; gap: 8px; }}
      .topbar a {{ font-size: 13px; padding: 6px 10px; }}
      .header-card {{ padding: 14px; }}
      .header-title h1 {{ font-size: 17px; word-break: break-word; }}
      .meta-grid {{ grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 10px; font-size: 12.5px; }}
      .msg {{ gap: 10px; padding: 10px 12px; }}
      .avatar {{ width: 34px; height: 34px; }}
      .attachment-img {{ max-width: 100%; height: auto; }}
      .embed-card {{ max-width: 100%; padding: 10px 12px; }}
    }}
  </style>
</head>
<body>
  <div class="wrap">
    <div class="topbar">
      <a href="/dashboard/{transcript.guild_id}">← Server Dashboard</a>
      <span class="muted" style="font-size:13px;">{transcript.message_count} message{"s" if transcript.message_count != 1 else ""}</span>
    </div>
    <div class="header-card">
      <div class="header-title">
        {guild_icon_html}
        <h1>#{channel_name}</h1>
        <span class="badge">{category_label}</span>
      </div>
      <div class="meta-grid">
        <div><div class="meta-label">Server</div><div class="meta-val">{guild_name}</div></div>
        <div><div class="meta-label">Opened By</div><div class="meta-val">{owner_name}</div></div>
        <div><div class="meta-label">Closed By</div><div class="meta-val">{closed_by_name}</div></div>
        <div><div class="meta-label">Closed At</div><div class="meta-val">{closed_at_fmt}</div></div>
        {close_reason_html}
      </div>
    </div>
    <div class="chat">
      {messages_html}
    </div>
  </div>
  <script>
  (() => {{
    function fmtLocal(raw, mode) {{
      if (!raw) return '';
      const d = /^-?\\d+(?:\\.\\d+)?$/.test(String(raw).trim())
        ? new Date(Number(raw) * 1000)
        : new Date(String(raw));
      if (Number.isNaN(d.getTime())) return '';
      try {{
        if (mode === 'relative') {{
          const diff = Math.round((d.getTime() - Date.now()) / 1000);
          const abs = Math.abs(diff);
          const rtf = new Intl.RelativeTimeFormat(undefined, {{ numeric: 'auto' }});
          if (abs < 60) return rtf.format(diff, 'second');
          if (abs < 3600) return rtf.format(Math.round(diff / 60), 'minute');
          if (abs < 86400) return rtf.format(Math.round(diff / 3600), 'hour');
          return rtf.format(Math.round(diff / 86400), 'day');
        }}
        if (mode === 'date') return new Intl.DateTimeFormat(undefined, {{ dateStyle: 'medium' }}).format(d);
        if (mode === 'date-long') return new Intl.DateTimeFormat(undefined, {{ dateStyle: 'long' }}).format(d);
        if (mode === 'time') return new Intl.DateTimeFormat(undefined, {{ timeStyle: 'short' }}).format(d);
        if (mode === 'time-sec') return new Intl.DateTimeFormat(undefined, {{ timeStyle: 'medium' }}).format(d);
        if (mode === 'full') return new Intl.DateTimeFormat(undefined, {{ weekday: 'long', year: 'numeric', month: 'long', day: 'numeric', hour: 'numeric', minute: '2-digit', timeZoneName: 'short' }}).format(d);
        return new Intl.DateTimeFormat(undefined, {{ year: 'numeric', month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit', timeZoneName: 'short' }}).format(d);
      }} catch (_) {{
        return d.toLocaleString();
      }}
    }}
    document.querySelectorAll('time[data-ts]').forEach((el) => {{
      const txt = fmtLocal(el.getAttribute('data-ts'), el.getAttribute('data-fmt') || 'datetime');
      if (txt) el.textContent = txt;
      const full = fmtLocal(el.getAttribute('data-ts'), 'full');
      if (full) el.setAttribute('title', full);
    }});
  }})();
  </script>
</body>
</html>"""
