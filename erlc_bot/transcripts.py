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
from typing import Any
from urllib.parse import urlparse

import discord

logger = logging.getLogger(__name__)

DEFAULT_TRANSCRIPTS_DIR = Path(__file__).resolve().parent.parent / "data" / "transcripts"
DEFAULT_DASHBOARD_BASE_URL = "https://bot.joeysamf.dev"
MAX_TRANSCRIPT_MESSAGES = 500
_VALID_ID_RE = re.compile(r"^[A-Za-z0-9_-]{8,64}$")
_IMAGE_EXTS = (".png", ".jpg", ".jpeg", ".gif", ".webp")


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


def _safe_http_url(url: Any) -> str | None:
    if not isinstance(url, str):
        return None
    stripped = url.strip()
    if not stripped:
        return None
    parsed = urlparse(stripped)
    if parsed.scheme in {"http", "https"} and parsed.netloc:
        return stripped
    return None


def _is_valid_transcript_id(transcript_id: str) -> bool:
    return bool(_VALID_ID_RE.fullmatch(transcript_id))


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
    messages: list[dict[str, Any]] = field(default_factory=list)

    @property
    def message_count(self) -> int:
        return len(self.messages)

    def to_dict(self) -> dict[str, Any]:
        return {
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

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> TicketTranscript:
        messages = data.get("messages")
        return cls(
            transcript_id=str(data.get("transcript_id") or ""),
            guild_id=int(data.get("guild_id") or 0),
            guild_name=str(data.get("guild_name") or "Discord Server"),
            guild_icon_url=_safe_http_url(data.get("guild_icon_url")),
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
            messages=[m for m in messages if isinstance(m, dict)] if isinstance(messages, list) else [],
        )


def _serialize_message(msg: Any) -> dict[str, Any]:
    author = getattr(msg, "author", None)
    avatar_asset = getattr(author, "display_avatar", None)
    avatar_url = _safe_http_url(getattr(avatar_asset, "url", None))
    created_at = getattr(msg, "created_at", None)
    created_iso = (
        created_at.astimezone(timezone.utc).isoformat()
        if isinstance(created_at, datetime)
        else datetime.now(timezone.utc).isoformat()
    )

    attachments: list[dict[str, Any]] = []
    for att in getattr(msg, "attachments", None) or []:
        url = _safe_http_url(getattr(att, "url", None))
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

    author_display = (
        getattr(author, "display_name", None)
        or getattr(author, "name", None)
        or (str(author) if author is not None else "Unknown")
    )
    return {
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


class TranscriptStore:
    """Atomic JSON store for closed ticket transcripts."""

    def __init__(self, directory: Path = DEFAULT_TRANSCRIPTS_DIR) -> None:
        self.directory = directory

    def _write_transcript(self, transcript: TicketTranscript) -> None:
        self.directory.mkdir(parents=True, exist_ok=True)
        target = self.directory / f"{transcript.transcript_id}.json"
        tmp = target.with_suffix(".tmp")
        tmp.write_text(json.dumps(transcript.to_dict(), indent=2), encoding="utf-8")
        tmp.replace(target)

    async def save_async(self, transcript: TicketTranscript) -> None:
        await asyncio.to_thread(self._write_transcript, transcript)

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
        limit: int = MAX_TRANSCRIPT_MESSAGES,
    ) -> TicketTranscript:
        messages: list[dict[str, Any]] = []
        history_fn = getattr(channel, "history", None)
        if callable(history_fn):
            try:
                async for msg in history_fn(limit=limit, oldest_first=True):
                    messages.append(_serialize_message(msg))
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
        guild_icon_url = _safe_http_url(getattr(guild_icon, "url", None))

        transcript = TicketTranscript(
            transcript_id=secrets.token_urlsafe(16),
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


def _format_message_text(text: str) -> str:
    escaped = html.escape(text)
    escaped = re.sub(r"`([^`]+)`", r"<code>\1</code>", escaped)
    escaped = re.sub(r"\*\*([^*]+)\*\*", r"<strong>\1</strong>", escaped)
    return escaped.replace("\n", "<br>")


def render_transcript_html(transcript: TicketTranscript) -> str:
    """Render a closed ticket transcript as a standalone Discord-dark HTML page."""
    guild_name = html.escape(transcript.guild_name)
    channel_name = html.escape(transcript.channel_name)
    category_label = html.escape(f"{transcript.category_emoji} {transcript.category_label}")
    owner_name = html.escape(transcript.owner_name)
    closed_by_name = html.escape(transcript.closed_by_name)
    closed_at_fmt = html.escape(_format_iso_display(transcript.closed_at))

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
        ts_str = html.escape(_format_iso_display(msg.get("created_at")))
        avatar_url = _safe_http_url(msg.get("author_avatar"))
        if avatar_url:
            avatar_html = f'<img class="avatar" src="{html.escape(avatar_url)}" alt="">'
        else:
            initial = html.escape((str(msg.get("author_name") or "?"))[:1].upper())
            avatar_html = f'<div class="avatar avatar-fallback">{initial}</div>'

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
            url = _safe_http_url(att.get("url"))
            if not url:
                continue
            fname = html.escape(str(att.get("filename") or "attachment"))
            ctype = str(att.get("content_type") or "").lower()
            is_img = ctype.startswith("image/") or url.lower().split("?", 1)[0].endswith(_IMAGE_EXTS)
            if is_img:
                body_parts.append(
                    f'<div class="attachment"><a href="{html.escape(url)}" target="_blank" rel="noopener noreferrer">'
                    f'<img class="attachment-img" src="{html.escape(url)}" alt="{fname}"></a></div>'
                )
            else:
                body_parts.append(
                    f'<div class="attachment"><a class="attachment-link" href="{html.escape(url)}" '
                    f'target="_blank" rel="noopener noreferrer">📎 {fname}</a></div>'
                )

        if not body_parts:
            body_parts.append('<div class="msg-text muted"><em>(no text content)</em></div>')

        msg_blocks.append(
            f"""
            <div class="msg">
              {avatar_html}
              <div class="msg-body">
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
  </style>
</head>
<body>
  <div class="wrap">
    <div class="topbar">
      <a href="/">← Ticket Dashboard</a>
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
      </div>
    </div>
    <div class="chat">
      {messages_html}
    </div>
  </div>
</body>
</html>"""
