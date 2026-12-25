"""Visual Announcement & Components V2 Embed Builder for the web dashboard."""

from __future__ import annotations

import hmac
import html
import ipaddress
import json
import logging
import re
import sqlite3
import time
from typing import TYPE_CHECKING, Any
from urllib.parse import quote, urlparse

from aiohttp import web
import discord
from discord import ui

from erlc_bot.config import DEFAULT_EMBED_ACCENT_HEX, normalize_hex_color
from erlc_bot.status_views import _is_public_ip
from erlc_bot.utils import is_bot_owner

if TYPE_CHECKING:
    from erlc_bot.dashboard import DashboardSession, TicketDashboardServer
    from erlc_bot.database import BotDatabase

logger = logging.getLogger(__name__)

MAX_PRESET_NAME_LEN = 80
MAX_TITLE_LEN = 256
MAX_BODY_LEN = 4000
MAX_FOOTER_LEN = 2048
MAX_LINK_BUTTONS = 3
MAX_BUTTON_LABEL_LEN = 80

_LOCAL_UPLOAD_RE = re.compile(
    r"^/uploads/(?P<gid>[0-9]+)/(?P<fname>[A-Za-z0-9][A-Za-z0-9._-]{0,127})(?:\?[A-Za-z0-9_=&.-]{0,64})?$"
)
_BLOCKED_HOSTNAMES = frozenset({"localhost", "localhost.localdomain"})


def init_embed_builder_tables(conn: sqlite3.Connection) -> None:
    """Create the `embed_presets` table for reusable dashboard announcement presets."""
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS embed_presets (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            guild_id TEXT NOT NULL,
            name TEXT NOT NULL,
            payload_json TEXT NOT NULL,
            created_by TEXT NOT NULL,
            updated_at REAL NOT NULL,
            UNIQUE(guild_id, name)
        );
        CREATE INDEX IF NOT EXISTS idx_embed_presets_guild
            ON embed_presets(guild_id, updated_at DESC);
        """
    )
    conn.commit()


class EmbedPresetStore:
    """SQLite persistence for per-guild saved embed/announcement presets."""

    def __init__(self, db: BotDatabase) -> None:
        self.db = db
        with self.db._lock:
            init_embed_builder_tables(self.db._conn)

    def save_preset(
        self,
        guild_id: int | str,
        name: str,
        payload: dict[str, Any],
        created_by: int | str,
    ) -> dict[str, Any]:
        cleaned_name = name.strip()[:MAX_PRESET_NAME_LEN]
        if not cleaned_name:
            raise ValueError("Preset name cannot be empty.")
        encoded = json.dumps(payload, separators=(",", ":"))
        now = time.time()
        gid = str(guild_id)
        creator = str(created_by)

        with self.db._lock:
            self.db._conn.execute(
                """
                INSERT INTO embed_presets (
                    guild_id, name, payload_json, created_by, updated_at
                ) VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(guild_id, name) DO UPDATE SET
                    payload_json = excluded.payload_json,
                    created_by = excluded.created_by,
                    updated_at = excluded.updated_at
                """,
                (gid, cleaned_name, encoded, creator, now),
            )
            self.db._conn.commit()
            row = self.db._conn.execute(
                "SELECT * FROM embed_presets WHERE guild_id = ? AND name = ?",
                (gid, cleaned_name),
            ).fetchone()
        assert row is not None
        return self._row_to_dict(row)

    def get_preset(self, guild_id: int | str, name: str) -> dict[str, Any] | None:
        cleaned = name.strip()
        if not cleaned:
            return None
        with self.db._lock:
            row = self.db._conn.execute(
                "SELECT * FROM embed_presets WHERE guild_id = ? AND name = ?",
                (str(guild_id), cleaned),
            ).fetchone()
        return self._row_to_dict(row) if row is not None else None

    def list_presets(self, guild_id: int | str, *, limit: int = 50) -> list[dict[str, Any]]:
        lim = max(1, min(int(limit), 200))
        with self.db._lock:
            rows = self.db._conn.execute(
                "SELECT * FROM embed_presets WHERE guild_id = ? ORDER BY updated_at DESC LIMIT ?",
                (str(guild_id), lim),
            ).fetchall()
        return [self._row_to_dict(r) for r in rows]

    def delete_preset(self, guild_id: int | str, name: str) -> bool:
        cleaned = name.strip()
        if not cleaned:
            return False
        with self.db._lock:
            cur = self.db._conn.execute(
                "DELETE FROM embed_presets WHERE guild_id = ? AND name = ?",
                (str(guild_id), cleaned),
            )
            self.db._conn.commit()
            return int(cur.rowcount) > 0

    @staticmethod
    def _row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
        try:
            payload = json.loads(row["payload_json"])
            if not isinstance(payload, dict):
                payload = {}
        except (TypeError, json.JSONDecodeError):
            payload = {}
        return {
            "id": int(row["id"]),
            "guild_id": str(row["guild_id"]),
            "name": str(row["name"]),
            "payload": payload,
            "created_by": str(row["created_by"]),
            "updated_at": float(row["updated_at"]),
        }


def validate_builder_url(
    raw_url: object,
    *,
    allow_local_upload: bool = False,
    guild_id: int | None = None,
    base_url: str = "",
) -> str:
    """Validate an external http(s) URL (or local `/uploads/...` banner path).

    Rejects non-http(s) schemes (`javascript:`, `data:`, `file:`, etc.),
    control characters, localhost, and private/loopback/link-local IP literals.
    """
    if not isinstance(raw_url, str):
        raise ValueError("URL must be a string.")
    cleaned = raw_url.strip()
    if not cleaned:
        return ""
    if len(cleaned) > 2048 or any(ch.isspace() or ord(ch) < 32 for ch in cleaned):
        raise ValueError("URL contains invalid whitespace or control characters.")

    if allow_local_upload and cleaned.startswith("/uploads/"):
        match = _LOCAL_UPLOAD_RE.fullmatch(cleaned)
        if match is None or ".." in cleaned or "\\" in cleaned:
            raise ValueError("Invalid local upload image path.")
        if guild_id is not None and match.group("gid") != str(guild_id):
            raise ValueError("Upload path must belong to the selected server.")
        cleaned_base = base_url.strip().rstrip("/")
        if cleaned_base and cleaned_base.startswith(("http://", "https://")):
            return f"{cleaned_base}{cleaned}"
        return cleaned

    parsed = urlparse(cleaned)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError("Only valid http:// or https:// URLs are allowed.")
    host = (parsed.hostname or "").strip().lower()
    if (
        not host
        or host in _BLOCKED_HOSTNAMES
        or host.endswith(".local")
        or host.endswith(".internal")
    ):
        raise ValueError("Local or internal URLs are not allowed.")
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        ip = None
    if ip is not None and not _is_public_ip(ip):
        raise ValueError("Private or loopback IP URLs are not allowed.")
    return cleaned


def validate_builder_payload(
    raw: dict[str, Any],
    *,
    guild_id: int | None = None,
    base_url: str = "",
    default_accent: str = DEFAULT_EMBED_ACCENT_HEX,
) -> dict[str, Any]:
    """Validate and normalize an announcement/embed builder payload."""
    if not isinstance(raw, dict):
        raise ValueError("Request body must be a JSON object.")

    raw_style = str(raw.get("style", "v2")).strip().lower()
    if raw_style not in {"v2", "embed"}:
        raise ValueError("Style must be either 'v2' (Components V2) or 'embed' (Classic Embed).")

    raw_color = raw.get("accent_color")
    if raw_color is None or (isinstance(raw_color, str) and not raw_color.strip()):
        accent_color = normalize_hex_color(default_accent) or DEFAULT_EMBED_ACCENT_HEX
    else:
        normalized = normalize_hex_color(raw_color)
        if normalized is None:
            raise ValueError("Accent color must be a 6-digit hex code like #5865F2.")
        accent_color = normalized

    title = str(raw.get("title") or "").strip()[:MAX_TITLE_LEN]
    body = str(raw.get("body") or "").strip()[:MAX_BODY_LEN]
    footer = str(raw.get("footer") or "").strip()[:MAX_FOOTER_LEN]

    raw_banner = raw.get("banner_url")
    banner_url = ""
    if raw_banner is not None and str(raw_banner).strip():
        banner_url = validate_builder_url(
            str(raw_banner),
            allow_local_upload=True,
            guild_id=guild_id,
            base_url=base_url,
        )

    if not title and not body and not banner_url:
        raise ValueError("Provide at least a title, markdown body, or banner image URL.")

    raw_buttons = raw.get("buttons", [])
    if raw_buttons is None:
        raw_buttons = []
    if not isinstance(raw_buttons, list):
        raise ValueError("Buttons must be a list.")
    if len(raw_buttons) > MAX_LINK_BUTTONS:
        raise ValueError(f"You can attach at most {MAX_LINK_BUTTONS} link buttons.")

    buttons: list[dict[str, str]] = []
    for idx, item in enumerate(raw_buttons, start=1):
        if not isinstance(item, dict):
            raise ValueError(f"Button #{idx} must be an object with 'label' and 'url'.")
        label = str(item.get("label") or "").strip()[:MAX_BUTTON_LABEL_LEN]
        raw_url = str(item.get("url") or "").strip()
        if not label and not raw_url:
            continue
        if not label:
            raise ValueError(f"Button #{idx} is missing a label.")
        if not raw_url:
            raise ValueError(f"Button #{idx} is missing a URL.")
        valid_url = validate_builder_url(raw_url, allow_local_upload=False)
        buttons.append({"label": label, "url": valid_url})

    return {
        "style": raw_style,
        "accent_color": accent_color,
        "banner_url": banner_url,
        "title": title,
        "body": body,
        "footer": footer,
        "buttons": buttons,
    }


def _colour_from_hex(hex_str: str) -> discord.Colour:
    normalized = normalize_hex_color(hex_str) or DEFAULT_EMBED_ACCENT_HEX
    return discord.Colour(int(normalized[1:], 16))


class AnnouncementV2View(ui.LayoutView):
    """Discord Components V2 panel constructed from an embed builder payload."""

    def __init__(self, payload: dict[str, Any]) -> None:
        super().__init__(timeout=None)
        colour = _colour_from_hex(str(payload.get("accent_color") or DEFAULT_EMBED_ACCENT_HEX))
        children: list[ui.Item[Any]] = []

        banner_url = str(payload.get("banner_url") or "").strip()
        if banner_url and banner_url.startswith(("http://", "https://")):
            children.append(
                ui.MediaGallery(discord.MediaGalleryItem(banner_url))
            )

        title = str(payload.get("title") or "").strip()
        body = str(payload.get("body") or "").strip()
        text_parts: list[str] = []
        if title:
            text_parts.append(f"## {title}")
        if body:
            text_parts.append(body)
        if text_parts:
            children.append(ui.TextDisplay("\n".join(text_parts)[:4000]))

        footer = str(payload.get("footer") or "").strip()
        if footer:
            if children:
                children.append(
                    ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small)
                )
            children.append(ui.TextDisplay(f"-# {footer}"[:2048]))

        if not children:
            children.append(ui.TextDisplay("\u200b"))

        self.add_item(ui.Container(*children, accent_colour=colour))

        buttons = payload.get("buttons") or []
        if buttons:
            link_items: list[ui.Item[Any]] = [
                ui.Button(
                    label=str(b["label"])[:MAX_BUTTON_LABEL_LEN],
                    url=str(b["url"]),
                    style=discord.ButtonStyle.link,
                )
                for b in buttons[:MAX_LINK_BUTTONS]
            ]
            self.add_item(ui.ActionRow(*link_items))


def build_announcement_kwargs(
    payload: dict[str, Any],
    *,
    for_edit: bool = False,
) -> dict[str, Any]:
    """Build keyword arguments for ``channel.send(...)`` or ``message.edit(...)``."""
    style = payload["style"]
    if style == "v2":
        v2_view = AnnouncementV2View(payload)
        if for_edit:
            return {"content": None, "embeds": [], "view": v2_view}
        return {"view": v2_view}

    colour = _colour_from_hex(payload["accent_color"])
    embed = discord.Embed(
        title=payload["title"] or None,
        description=payload["body"] or None,
        colour=colour,
    )
    banner_url = payload.get("banner_url") or ""
    if banner_url and banner_url.startswith(("http://", "https://")):
        embed.set_image(url=banner_url)
    if payload.get("footer"):
        embed.set_footer(text=payload["footer"])

    buttons = payload.get("buttons") or []
    link_view: ui.View | None = None
    if buttons:
        link_view = ui.View(timeout=None)
        for b in buttons[:MAX_LINK_BUTTONS]:
            link_view.add_item(
                ui.Button(
                    label=str(b["label"])[:MAX_BUTTON_LABEL_LEN],
                    url=str(b["url"]),
                    style=discord.ButtonStyle.link,
                )
            )

    if for_edit:
        return {"content": None, "embed": embed, "view": link_view}
    kwargs: dict[str, Any] = {"embed": embed}
    if link_view is not None:
        kwargs["view"] = link_view
    return kwargs


def _list_sendable_channels(guild: discord.Guild) -> list[dict[str, Any]]:
    channels = getattr(guild, "text_channels", None) or getattr(guild, "channels", None) or []
    result: list[dict[str, Any]] = []
    for ch in channels:
        ch_type = getattr(ch, "type", None)
        is_text_or_news = (
            isinstance(ch, discord.TextChannel)
            or ch_type in {discord.ChannelType.text, discord.ChannelType.news}
            or (
                ch_type is None
                and hasattr(ch, "send")
                and not isinstance(ch, (discord.CategoryChannel, discord.ForumChannel, discord.VoiceChannel))
            )
        )
        if not is_text_or_news:
            continue
        category = getattr(ch, "category", None)
        cat_name = getattr(category, "name", None) if category is not None else None
        cat_pos = int(getattr(category, "position", -1) or -1) if category is not None else -1
        pos = int(getattr(ch, "position", 0) or 0)
        result.append(
            {
                "id": str(ch.id),
                "name": str(getattr(ch, "name", ch.id)),
                "type": "news" if ch_type == discord.ChannelType.news else "text",
                "category": str(cat_name) if cat_name else "",
                "_sort": (cat_pos, pos, str(getattr(ch, "name", ""))),
            }
        )
    result.sort(key=lambda c: c["_sort"])
    for item in result:
        item.pop("_sort", None)
    return result


def _resolve_guild_text_channel(guild: discord.Guild, raw_channel_id: object) -> Any | None:
    try:
        cid = int(str(raw_channel_id).strip())
    except (TypeError, ValueError):
        return None
    if cid <= 0:
        return None
    ch = guild.get_channel(cid) if hasattr(guild, "get_channel") else None
    if ch is None:
        for candidate in getattr(guild, "text_channels", None) or []:
            if getattr(candidate, "id", None) == cid:
                ch = candidate
                break
    if (
        ch is not None
        and hasattr(ch, "send")
        and not isinstance(ch, (discord.CategoryChannel, discord.ForumChannel, discord.VoiceChannel))
    ):
        return ch
    return None


def _json_error(status: int, message: str) -> web.Response:
    return web.json_response({"ok": False, "error": message}, status=status)


def _get_preset_store(server: TicketDashboardServer) -> EmbedPresetStore:
    db = getattr(server.bot, "db", None)
    if db is None:
        raise RuntimeError("Database is not initialized on bot.")
    existing = getattr(server, "_embed_preset_store", None)
    if isinstance(existing, EmbedPresetStore) and existing.db is db:
        return existing
    store = EmbedPresetStore(db)
    setattr(server, "_embed_preset_store", store)
    return store


async def _authorize_staff(
    server: TicketDashboardServer,
    request: web.Request,
    *,
    is_page: bool = False,
) -> tuple[DashboardSession, discord.Guild]:
    session = await server._get_session_async(request)
    if session is None:
        if is_page:
            next_url = quote(request.path, safe="")
            raise web.HTTPFound(f"/auth/login?next={next_url}")
        raise web.HTTPUnauthorized(
            text=json.dumps({"ok": False, "error": "Please sign in with Discord."}),
            content_type="application/json",
        )

    try:
        guild_id = int(request.match_info["guild_id"])
    except (KeyError, ValueError):
        raise web.HTTPNotFound(
            text=json.dumps({"ok": False, "error": "Server not found."}),
            content_type="application/json",
        )

    guild = server.bot.get_guild(guild_id)
    oauth_guild = next(
        (g for g in session.guilds if str(g.get("id")) == str(guild_id)),
        None,
    )
    owner_override = is_bot_owner(session.user_id, server.bot)
    if guild is None or (oauth_guild is None and not owner_override):
        raise web.HTTPNotFound(
            text=json.dumps({"ok": False, "error": "Server not found or inaccessible."}),
            content_type="application/json",
        )

    license_gate = getattr(server.bot, "license", None)
    if license_gate is not None and not owner_override:
        decision = license_gate.check_guild_access(guild_id, feature="dashboard")
        if not decision.allowed:
            raise web.HTTPForbidden(
                text=json.dumps({"ok": False, "error": decision.reason}),
                content_type="application/json",
            )

    _, is_staff, _ = await server._allowed_categories_for_user_async(
        guild, session.user_id, oauth_guild
    )
    if not is_staff:
        raise web.HTTPForbidden(
            text=json.dumps(
                {"ok": False, "error": "Staff permission in this server is required."}
            ),
            content_type="application/json",
        )

    return session, guild


def _verify_csrf(
    request: web.Request,
    session: DashboardSession,
    body_data: dict[str, Any] | None = None,
) -> bool:
    submitted = request.headers.get("X-CSRF-Token", "").strip()
    if not submitted and isinstance(body_data, dict):
        submitted = str(body_data.get("csrf_token") or "").strip()
    return bool(submitted) and hmac.compare_digest(submitted, session.csrf_token)


def _render_builder_body(
    *,
    guild: discord.Guild,
    channels: list[dict[str, Any]],
    presets: list[dict[str, Any]],
    default_accent: str,
    csrf_token: str,
) -> str:
    channel_options = "".join(
        f'<option value="{html.escape(ch["id"])}">'
        f'{"📢" if ch["type"] == "news" else "#"} {html.escape(ch["name"])}'
        f'{(" (" + html.escape(ch["category"]) + ")") if ch["category"] else ""}'
        "</option>"
        for ch in channels
    )
    if not channel_options:
        channel_options = '<option value="">No text channels available</option>'

    presets_json = json.dumps(presets).replace("</", "<\\/")
    guild_name_esc = html.escape(guild.name)
    accent_esc = html.escape(default_accent)
    csrf_esc = html.escape(csrf_token)

    return f"""
    <style>
      .eb-head {{ display:flex; align-items:center; justify-content:space-between; gap:12px; flex-wrap:wrap; margin-bottom:20px; }}
      .eb-grid {{ display:grid; grid-template-columns:minmax(0,1.15fr) minmax(0,0.95fr); gap:20px; align-items:start; }}
      @media (max-width: 960px) {{ .eb-grid {{ grid-template-columns:1fr; }} }}
      .eb-card {{ background:var(--surface); border:1px solid var(--border); border-radius:var(--radius-card); padding:20px; display:flex; flex-direction:column; gap:14px; }}
      .eb-seg {{ display:inline-flex; gap:6px; padding:4px; background:rgba(255,255,255,0.04); border:1px solid var(--border); border-radius:12px; }}
      .eb-seg button {{ border:0; background:transparent; color:var(--text-secondary); padding:7px 13px; border-radius:8px; font-size:13px; font-weight:600; cursor:pointer; }}
      .eb-seg button.active {{ background:var(--accent); color:var(--accent-ink); }}
      .eb-row {{ display:grid; grid-template-columns:1fr 1fr; gap:12px; }}
      @media (max-width: 600px) {{ .eb-row {{ grid-template-columns:1fr; }} }}
      .eb-btn-row {{ display:grid; grid-template-columns:1fr 1.5fr auto; gap:8px; align-items:center; margin-top:6px; }}
      .eb-color-wrap {{ display:flex; gap:8px; align-items:center; }}
      .eb-color-wrap input[type="color"] {{ width:44px; height:38px; padding:2px; border:1px solid var(--border); border-radius:8px; background:transparent; cursor:pointer; }}
      .eb-preview-shell {{ background:#313338; border:1px solid rgba(255,255,255,0.08); border-radius:14px; padding:16px; color:#dbdee1; font-size:14px; line-height:1.45; }}
      .eb-discord-head {{ display:flex; align-items:center; gap:10px; margin-bottom:10px; }}
      .eb-discord-avatar {{ width:36px; height:36px; border-radius:50%; object-fit:cover; }}
      .eb-discord-bot {{ display:inline-flex; align-items:center; gap:6px; font-weight:600; color:#f2f3f5; }}
      .eb-app-tag {{ background:#5865f2; color:#fff; font-size:10px; font-weight:700; padding:2px 5px; border-radius:4px; letter-spacing:0.02em; }}
      .eb-embed-card {{ background:#2b2d31; border-left:4px solid {accent_esc}; border-radius:6px; padding:14px 16px; display:flex; flex-direction:column; gap:10px; }}
      .eb-embed-card.v2-mode {{ border-radius:10px; border:1px solid rgba(255,255,255,0.07); border-left:4px solid {accent_esc}; background:#232428; }}
      .eb-prev-banner {{ width:100%; max-height:240px; object-fit:cover; border-radius:6px; display:none; }}
      .eb-prev-title {{ font-size:16px; font-weight:700; color:#f2f3f5; margin:0; word-break:break-word; }}
      .eb-prev-body {{ white-space:pre-wrap; word-break:break-word; color:#dbdee1; }}
      .eb-prev-body code {{ background:#1e1f22; padding:2px 5px; border-radius:4px; font-size:12.5px; }}
      .eb-prev-footer {{ font-size:12px; color:#949ba4; border-top:1px solid rgba(255,255,255,0.06); padding-top:8px; }}
      .eb-prev-buttons {{ display:flex; flex-wrap:wrap; gap:8px; margin-top:10px; }}
      .eb-prev-btn {{ display:inline-flex; align-items:center; gap:6px; background:#4e5058; color:#fff; padding:7px 14px; border-radius:4px; font-size:13px; font-weight:600; text-decoration:none; }}
      .eb-status {{ padding:10px 14px; border-radius:10px; font-size:13.5px; display:none; }}
      .eb-status.ok {{ display:block; background:rgba(35,165,90,0.14); border:1px solid rgba(35,165,90,0.45); color:#a7f3d0; }}
      .eb-status.err {{ display:block; background:rgba(242,63,67,0.14); border:1px solid rgba(242,63,67,0.45); color:#fecaca; }}
      .eb-preset-bar {{ display:flex; gap:8px; flex-wrap:wrap; align-items:center; }}
    </style>

    <div class="eb-head">
      <div>
        <a class="meta-pill" href="/dashboard/{guild.id}">← Back to {guild_name_esc}</a>
        <h1 style="margin:10px 0 4px;font-size:24px;">Visual Announcement &amp; Embed Builder</h1>
        <div class="muted" style="font-size:13.5px;">Design, preview, save presets, and send or edit Components V2 panels and classic Discord embeds.</div>
      </div>
    </div>

    <div id="eb-status" class="eb-status" role="status" aria-live="polite"></div>

    <div class="eb-grid">
      <section class="eb-card" aria-label="Builder editor">
        <div style="display:flex;justify-content:space-between;gap:10px;flex-wrap:wrap;align-items:center;">
          <div class="eb-seg" role="group" aria-label="Action mode">
            <button type="button" id="mode-send" class="active" data-mode="send">Send New Announcement</button>
            <button type="button" id="mode-edit" data-mode="edit">Edit Existing Bot Message</button>
          </div>
          <div class="eb-seg" role="group" aria-label="Render style">
            <button type="button" id="style-v2" class="active" data-style="v2">Components V2 Panel</button>
            <button type="button" id="style-embed" data-style="embed">Classic Embed</button>
          </div>
        </div>

        <div class="eb-row">
          <div class="field">
            <label for="builder-channel">Target Channel</label>
            <select class="input" id="builder-channel">{channel_options}</select>
          </div>
          <div class="field" id="message-id-field" style="display:none;">
            <label for="builder-message-id">Bot Message ID to Edit</label>
            <input class="input mono" id="builder-message-id" type="text" placeholder="e.g. 1312345678901234567">
          </div>
        </div>

        <div class="eb-row">
          <div class="field">
            <label for="builder-color-hex">Accent Color</label>
            <div class="eb-color-wrap">
              <input type="color" id="builder-color" value="{accent_esc}">
              <input class="input mono" id="builder-color-hex" type="text" value="{accent_esc}" maxlength="7" placeholder="#5865F2">
            </div>
          </div>
          <div class="field">
            <label for="builder-banner">Banner / Image URL (https:// or /uploads/...)</label>
            <input class="input" id="builder-banner" type="text" placeholder="https://example.com/banner.png">
          </div>
        </div>

        <div class="field">
          <label for="builder-title">Title</label>
          <input class="input" id="builder-title" type="text" maxlength="256" placeholder="Server Update — Season 4 Live">
        </div>

        <div class="field">
          <label for="builder-body">Markdown Body</label>
          <textarea class="input" id="builder-body" rows="6" maxlength="4000" placeholder="Write your announcement using **bold**, *italics*, `code`, and > quotes..."></textarea>
        </div>

        <div class="field">
          <label for="builder-footer">Footer Text</label>
          <input class="input" id="builder-footer" type="text" maxlength="2048" placeholder="{guild_name_esc} Announcements">
        </div>

        <div class="field">
          <div style="display:flex;justify-content:space-between;align-items:center;">
            <label>Link Buttons (up to 3)</label>
            <button type="button" class="btn btn-sm btn-ghost" id="add-link-btn">+ Add Link Button</button>
          </div>
          <div id="link-buttons-list"></div>
        </div>

        <div style="display:flex;gap:10px;flex-wrap:wrap;align-items:center;padding-top:6px;">
          <button type="button" class="btn btn-primary" id="submit-builder-btn">Send Announcement</button>
        </div>

        <hr style="border:0;border-top:1px solid var(--border);margin:4px 0;">

        <div class="field">
          <label>Presets</label>
          <div class="eb-preset-bar">
            <select class="input" id="preset-select" style="flex:1;min-width:160px;">
              <option value="">Load saved preset...</option>
            </select>
            <button type="button" class="btn btn-sm btn-ghost" id="load-preset-btn">Load</button>
            <button type="button" class="btn btn-sm btn-ghost" id="delete-preset-btn">Delete</button>
          </div>
          <div class="eb-preset-bar" style="margin-top:8px;">
            <input class="input" id="preset-name" type="text" maxlength="80" placeholder="New preset name..." style="flex:1;min-width:160px;">
            <button type="button" class="btn btn-sm btn-accent" id="save-preset-btn">Save Preset</button>
          </div>
        </div>
      </section>

      <aside class="eb-card" aria-label="Live Discord preview">
        <div style="display:flex;justify-content:space-between;align-items:center;">
          <h2 style="margin:0;font-size:16px;">Live Discord Preview</h2>
          <span class="pill pill-accent" id="preview-style-pill">Components V2</span>
        </div>
        <div class="eb-preview-shell">
          <div class="eb-discord-head">
            <img class="eb-discord-avatar" src="/assets/bot-icon.jpg" alt="Vector">
            <div>
              <div class="eb-discord-bot">Vector <span class="eb-app-tag">APP</span></div>
              <div style="font-size:11px;color:#949ba4;">Today at 12:00 PM</div>
            </div>
          </div>
          <div class="eb-embed-card v2-mode" id="preview-card">
            <img class="eb-prev-banner" id="preview-banner" alt="Banner preview">
            <div class="eb-prev-title" id="preview-title">Your announcement title</div>
            <div class="eb-prev-body" id="preview-body">Start typing to see a live preview here.</div>
            <div class="eb-prev-footer" id="preview-footer" style="display:none;"></div>
          </div>
          <div class="eb-prev-buttons" id="preview-buttons"></div>
        </div>
      </aside>
    </div>

    <script>
    (function() {{
      const GUILD_ID = "{guild.id}";
      const CSRF_TOKEN = "{csrf_esc}";
      let mode = "send";
      let style = "v2";
      let presets = {presets_json};

      const el = (id) => document.getElementById(id);
      const statusBox = el("eb-status");
      const channelSelect = el("builder-channel");
      const msgIdField = el("message-id-field");
      const msgIdInput = el("builder-message-id");
      const colorPicker = el("builder-color");
      const colorHex = el("builder-color-hex");
      const bannerInput = el("builder-banner");
      const titleInput = el("builder-title");
      const bodyInput = el("builder-body");
      const footerInput = el("builder-footer");
      const buttonsList = el("link-buttons-list");
      const submitBtn = el("submit-builder-btn");
      const presetSelect = el("preset-select");
      const presetNameInput = el("preset-name");

      function showStatus(msg, isError) {{
        statusBox.className = "eb-status " + (isError ? "err" : "ok");
        statusBox.textContent = msg;
      }}

      function escapeHtml(str) {{
        return String(str)
          .replace(/&/g, "&amp;")
          .replace(/</g, "&lt;")
          .replace(/>/g, "&gt;")
          .replace(/"/g, "&quot;");
      }}

      function renderMarkdown(raw) {{
        let s = escapeHtml(raw);
        s = s.replace(/`([^`]+)`/g, "<code>$1</code>");
        s = s.replace(/\\*\\*([^*]+)\\*\\*/g, "<strong>$1</strong>");
        s = s.replace(/\\*([^*]+)\\*/g, "<em>$1</em>");
        return s;
      }}

      function collectButtons() {{
        const rows = buttonsList.querySelectorAll(".eb-btn-row");
        const out = [];
        rows.forEach((row) => {{
          const label = row.querySelector(".eb-b-label").value.trim();
          const url = row.querySelector(".eb-b-url").value.trim();
          if (label || url) out.push({{ label, url }});
        }});
        return out;
      }}

      function addButtonRow(label, url) {{
        if (buttonsList.querySelectorAll(".eb-btn-row").length >= 3) return;
        const row = document.createElement("div");
        row.className = "eb-btn-row";
        row.innerHTML =
          '<input class="input eb-b-label" type="text" maxlength="80" placeholder="Button label">' +
          '<input class="input eb-b-url" type="url" placeholder="https://...">' +
          '<button type="button" class="btn btn-sm btn-ghost eb-b-del">✕</button>';
        row.querySelector(".eb-b-label").value = label || "";
        row.querySelector(".eb-b-url").value = url || "";
        row.querySelector(".eb-b-label").addEventListener("input", updatePreview);
        row.querySelector(".eb-b-url").addEventListener("input", updatePreview);
        row.querySelector(".eb-b-del").addEventListener("click", () => {{
          row.remove();
          updatePreview();
        }});
        buttonsList.appendChild(row);
        updatePreview();
      }}

      function currentPayload() {{
        return {{
          style,
          accent_color: colorHex.value.trim(),
          banner_url: bannerInput.value.trim(),
          title: titleInput.value.trim(),
          body: bodyInput.value.trim(),
          footer: footerInput.value.trim(),
          buttons: collectButtons(),
        }};
      }}

      function updatePreview() {{
        const p = currentPayload();
        const card = el("preview-card");
        card.className = "eb-embed-card" + (p.style === "v2" ? " v2-mode" : "");
        const colorValid = /^#[0-9a-fA-F]{{6}}$/.test(p.accent_color) ? p.accent_color : "{accent_esc}";
        card.style.borderLeftColor = colorValid;
        el("preview-style-pill").textContent = p.style === "v2" ? "Components V2" : "Classic Embed";

        const img = el("preview-banner");
        if (p.banner_url && (p.banner_url.startsWith("https://") || p.banner_url.startsWith("http://") || p.banner_url.startsWith("/uploads/"))) {{
          img.src = p.banner_url;
          img.style.display = "block";
        }} else {{
          img.style.display = "none";
          img.removeAttribute("src");
        }}

        const tEl = el("preview-title");
        if (p.title) {{
          tEl.textContent = p.title;
          tEl.style.display = "block";
        }} else {{
          tEl.style.display = "none";
        }}

        const bEl = el("preview-body");
        bEl.innerHTML = p.body ? renderMarkdown(p.body) : '<span style="color:#949ba4;">Start typing to see a live preview here.</span>';

        const fEl = el("preview-footer");
        if (p.footer) {{
          fEl.textContent = p.footer;
          fEl.style.display = "block";
        }} else {{
          fEl.style.display = "none";
        }}

        const btnWrap = el("preview-buttons");
        btnWrap.innerHTML = "";
        p.buttons.forEach((b) => {{
          if (!b.label) return;
          const a = document.createElement("a");
          a.className = "eb-prev-btn";
          a.textContent = b.label + " ↗";
          a.href = (b.url && (b.url.startsWith("https://") || b.url.startsWith("http://"))) ? b.url : "#";
          a.target = "_blank";
          a.rel = "noopener noreferrer";
          btnWrap.appendChild(a);
        }});
      }}

      function populatePresets() {{
        presetSelect.innerHTML = '<option value="">Load saved preset...</option>';
        presets.forEach((p) => {{
          const opt = document.createElement("option");
          opt.value = p.name;
          opt.textContent = p.name;
          presetSelect.appendChild(opt);
        }});
      }}

      function applyPayload(p) {{
        style = p.style === "embed" ? "embed" : "v2";
        el("style-v2").classList.toggle("active", style === "v2");
        el("style-embed").classList.toggle("active", style === "embed");
        if (p.accent_color && /^#[0-9a-fA-F]{{6}}$/.test(p.accent_color)) {{
          colorPicker.value = p.accent_color;
          colorHex.value = p.accent_color;
        }}
        bannerInput.value = p.banner_url || "";
        titleInput.value = p.title || "";
        bodyInput.value = p.body || "";
        footerInput.value = p.footer || "";
        buttonsList.innerHTML = "";
        (p.buttons || []).slice(0, 3).forEach((b) => addButtonRow(b.label, b.url));
        updatePreview();
      }}

      el("mode-send").addEventListener("click", () => {{
        mode = "send";
        el("mode-send").classList.add("active");
        el("mode-edit").classList.remove("active");
        msgIdField.style.display = "none";
        submitBtn.textContent = "Send Announcement";
      }});
      el("mode-edit").addEventListener("click", () => {{
        mode = "edit";
        el("mode-edit").classList.add("active");
        el("mode-send").classList.remove("active");
        msgIdField.style.display = "block";
        submitBtn.textContent = "Update Bot Message";
      }});
      el("style-v2").addEventListener("click", () => {{
        style = "v2";
        el("style-v2").classList.add("active");
        el("style-embed").classList.remove("active");
        updatePreview();
      }});
      el("style-embed").addEventListener("click", () => {{
        style = "embed";
        el("style-embed").classList.add("active");
        el("style-v2").classList.remove("active");
        updatePreview();
      }});

      colorPicker.addEventListener("input", () => {{
        colorHex.value = colorPicker.value.toUpperCase();
        updatePreview();
      }});
      colorHex.addEventListener("input", () => {{
        const v = colorHex.value.trim();
        if (/^#[0-9a-fA-F]{{6}}$/.test(v)) colorPicker.value = v;
        updatePreview();
      }});
      [bannerInput, titleInput, bodyInput, footerInput].forEach((inp) => {{
        inp.addEventListener("input", updatePreview);
      }});
      el("add-link-btn").addEventListener("click", () => addButtonRow("", ""));

      submitBtn.addEventListener("click", async () => {{
        const payload = currentPayload();
        payload.channel_id = channelSelect.value;
        let endpoint = "/api/dashboard/" + GUILD_ID + "/builder/send";
        if (mode === "edit") {{
          payload.message_id = msgIdInput.value.trim();
          endpoint = "/api/dashboard/" + GUILD_ID + "/builder/edit";
        }}
        try {{
          const resp = await fetch(endpoint, {{
            method: "POST",
            headers: {{ "Content-Type": "application/json", "X-CSRF-Token": CSRF_TOKEN }},
            body: JSON.stringify(payload),
          }});
          const data = await resp.json();
          if (!resp.ok) {{
            showStatus(data.error || "Request failed.", true);
            return;
          }}
          showStatus((mode === "edit" ? "Updated" : "Sent") + " message #" + data.message_id + " (" + data.jump_url + ")", false);
        }} catch (err) {{
          showStatus("Network error while sending announcement.", true);
        }}
      }});

      el("save-preset-btn").addEventListener("click", async () => {{
        const name = presetNameInput.value.trim();
        if (!name) {{ showStatus("Enter a preset name first.", true); return; }}
        const resp = await fetch("/api/dashboard/" + GUILD_ID + "/builder/presets", {{
          method: "POST",
          headers: {{ "Content-Type": "application/json", "X-CSRF-Token": CSRF_TOKEN }},
          body: JSON.stringify({{ name, payload: currentPayload() }}),
        }});
        const data = await resp.json();
        if (!resp.ok) {{ showStatus(data.error || "Could not save preset.", true); return; }}
        presets = presets.filter((p) => p.name !== data.preset.name);
        presets.unshift(data.preset);
        populatePresets();
        presetSelect.value = data.preset.name;
        showStatus("Saved preset '" + data.preset.name + "'.", false);
      }});

      el("load-preset-btn").addEventListener("click", () => {{
        const selected = presetSelect.value;
        const found = presets.find((p) => p.name === selected);
        if (!found) {{ showStatus("Choose a preset to load.", true); return; }}
        applyPayload(found.payload || {{}});
        presetNameInput.value = found.name;
        showStatus("Loaded preset '" + found.name + "'.", false);
      }});

      el("delete-preset-btn").addEventListener("click", async () => {{
        const selected = presetSelect.value;
        if (!selected) {{ showStatus("Choose a preset to delete.", true); return; }}
        const resp = await fetch("/api/dashboard/" + GUILD_ID + "/builder/presets?name=" + encodeURIComponent(selected), {{
          method: "DELETE",
          headers: {{ "X-CSRF-Token": CSRF_TOKEN }},
        }});
        const data = await resp.json();
        if (!resp.ok) {{ showStatus(data.error || "Could not delete preset.", true); return; }}
        presets = presets.filter((p) => p.name !== selected);
        populatePresets();
        showStatus("Deleted preset '" + selected + "'.", false);
      }});

      populatePresets();
      updatePreview();
    }})();
    </script>
    """


def register_embed_builder_routes(
    server: TicketDashboardServer,
    app: web.Application,
) -> None:
    """Mount the Visual Announcement / Embed Builder page and JSON APIs on ``app``."""

    async def handle_builder_page(request: web.Request) -> web.StreamResponse:
        from erlc_bot.dashboard import _layout_page

        try:
            session, guild = await _authorize_staff(server, request, is_page=True)
        except web.HTTPFound:
            raise
        except web.HTTPException as exc:
            sess = await server._get_session_async(request)
            try:
                err_msg = json.loads(exc.text or "{}").get("error", "Access denied.")
            except json.JSONDecodeError:
                err_msg = exc.text or "Access denied."
            body = (
                f'<div class="alert">{html.escape(err_msg)}</div>'
                '<a class="btn btn-ghost" href="/dashboard">← Back to Servers</a>'
            )
            return web.Response(
                status=exc.status,
                text=_layout_page(
                    title="Embed Builder",
                    body_html=body,
                    session=sess,
                    is_owner=server._is_owner_session(sess),
                ),
                content_type="text/html",
            )

        config = server.bot.config_store.get(guild.id)
        default_accent = (
            normalize_hex_color(getattr(config, "embed_accent_color", None))
            or DEFAULT_EMBED_ACCENT_HEX
        )
        channels = _list_sendable_channels(guild)
        presets: list[dict[str, Any]] = []
        if getattr(server.bot, "db", None) is not None:
            store = _get_preset_store(server)
            presets = await server.bot.db.run(store.list_presets, guild.id)

        body = _render_builder_body(
            guild=guild,
            channels=channels,
            presets=presets,
            default_accent=default_accent,
            csrf_token=session.csrf_token,
        )
        return web.Response(
            text=_layout_page(
                title=f"{guild.name} — Announcement Builder",
                body_html=body,
                session=session,
                is_owner=server._is_owner_session(session),
            ),
            content_type="text/html",
            headers={"Cache-Control": "no-store"},
        )

    async def handle_channels(request: web.Request) -> web.StreamResponse:
        _, guild = await _authorize_staff(server, request)
        return web.json_response({"ok": True, "channels": _list_sendable_channels(guild)})

    async def handle_send(request: web.Request) -> web.StreamResponse:
        session, guild = await _authorize_staff(server, request)
        try:
            body_data = await request.json()
        except Exception:
            return _json_error(400, "Invalid JSON request body.")
        if not isinstance(body_data, dict):
            return _json_error(400, "JSON body must be an object.")
        if not _verify_csrf(request, session, body_data):
            return _json_error(403, "Invalid or missing CSRF token.")

        channel = _resolve_guild_text_channel(guild, body_data.get("channel_id"))
        if channel is None:
            return _json_error(400, "Selected channel was not found in this server.")

        config = server.bot.config_store.get(guild.id)
        default_accent = (
            normalize_hex_color(getattr(config, "embed_accent_color", None))
            or DEFAULT_EMBED_ACCENT_HEX
        )
        try:
            payload = validate_builder_payload(
                body_data,
                guild_id=guild.id,
                base_url=server.base_url,
                default_accent=default_accent,
            )
        except ValueError as exc:
            return _json_error(400, str(exc))

        send_kwargs = build_announcement_kwargs(payload, for_edit=False)
        try:
            sent = await channel.send(**send_kwargs)
        except discord.Forbidden:
            return _json_error(403, "I do not have permission to send messages in that channel.")
        except discord.HTTPException as exc:
            logger.warning("Embed builder send failed in guild %s: %s", guild.id, exc)
            return _json_error(502, "Discord rejected the message payload.")

        jump_url = getattr(
            sent,
            "jump_url",
            f"https://discord.com/channels/{guild.id}/{channel.id}/{sent.id}",
        )
        return web.json_response(
            {
                "ok": True,
                "message_id": str(sent.id),
                "channel_id": str(channel.id),
                "jump_url": jump_url,
            }
        )

    async def handle_edit(request: web.Request) -> web.StreamResponse:
        session, guild = await _authorize_staff(server, request)
        try:
            body_data = await request.json()
        except Exception:
            return _json_error(400, "Invalid JSON request body.")
        if not isinstance(body_data, dict):
            return _json_error(400, "JSON body must be an object.")
        if not _verify_csrf(request, session, body_data):
            return _json_error(403, "Invalid or missing CSRF token.")

        channel = _resolve_guild_text_channel(guild, body_data.get("channel_id"))
        if channel is None:
            return _json_error(400, "Selected channel was not found in this server.")

        raw_msg_id = str(body_data.get("message_id") or "").strip()
        if not raw_msg_id.isdigit() or int(raw_msg_id) <= 0:
            return _json_error(400, "A valid numeric message_id is required.")
        message_id = int(raw_msg_id)

        config = server.bot.config_store.get(guild.id)
        default_accent = (
            normalize_hex_color(getattr(config, "embed_accent_color", None))
            or DEFAULT_EMBED_ACCENT_HEX
        )
        try:
            payload = validate_builder_payload(
                body_data,
                guild_id=guild.id,
                base_url=server.base_url,
                default_accent=default_accent,
            )
        except ValueError as exc:
            return _json_error(400, str(exc))

        fetch_fn = getattr(channel, "fetch_message", None)
        if not callable(fetch_fn):
            return _json_error(400, "Cannot fetch messages from the selected channel.")

        try:
            target_msg = await fetch_fn(message_id)
        except discord.NotFound:
            return _json_error(404, "Message not found in that channel.")
        except discord.Forbidden:
            return _json_error(403, "I do not have permission to read messages in that channel.")
        except discord.HTTPException as exc:
            logger.warning("Embed builder fetch_message failed in guild %s: %s", guild.id, exc)
            return _json_error(502, "Could not fetch the target message from Discord.")

        bot_user = getattr(server.bot, "user", None)
        bot_uid = getattr(bot_user, "id", None)
        author_uid = getattr(getattr(target_msg, "author", None), "id", None)
        if bot_uid is None or author_uid != bot_uid:
            return _json_error(
                403,
                "Refused: only messages authored by this bot can be edited.",
            )

        edit_kwargs = build_announcement_kwargs(payload, for_edit=True)
        try:
            edited = await target_msg.edit(**edit_kwargs)
        except discord.Forbidden:
            return _json_error(403, "I do not have permission to edit that message.")
        except discord.HTTPException as exc:
            logger.warning("Embed builder edit failed in guild %s: %s", guild.id, exc)
            return _json_error(502, "Discord rejected the message edit.")

        edited_id = getattr(edited, "id", message_id)
        jump_url = getattr(
            edited,
            "jump_url",
            f"https://discord.com/channels/{guild.id}/{channel.id}/{edited_id}",
        )
        return web.json_response(
            {
                "ok": True,
                "message_id": str(edited_id),
                "channel_id": str(channel.id),
                "jump_url": jump_url,
            }
        )

    async def handle_list_presets(request: web.Request) -> web.StreamResponse:
        _, guild = await _authorize_staff(server, request)
        store = _get_preset_store(server)
        presets = await server.bot.db.run(store.list_presets, guild.id)
        return web.json_response({"ok": True, "presets": presets})

    async def handle_save_preset(request: web.Request) -> web.StreamResponse:
        session, guild = await _authorize_staff(server, request)
        try:
            body_data = await request.json()
        except Exception:
            return _json_error(400, "Invalid JSON request body.")
        if not isinstance(body_data, dict):
            return _json_error(400, "JSON body must be an object.")
        if not _verify_csrf(request, session, body_data):
            return _json_error(403, "Invalid or missing CSRF token.")

        name = str(body_data.get("name") or "").strip()
        raw_payload = body_data.get("payload")
        if not isinstance(raw_payload, dict):
            return _json_error(400, "Preset payload must be a JSON object.")

        config = server.bot.config_store.get(guild.id)
        default_accent = (
            normalize_hex_color(getattr(config, "embed_accent_color", None))
            or DEFAULT_EMBED_ACCENT_HEX
        )
        try:
            validated_payload = validate_builder_payload(
                raw_payload,
                guild_id=guild.id,
                base_url=server.base_url,
                default_accent=default_accent,
            )
            store = _get_preset_store(server)
            saved = await server.bot.db.run(
                store.save_preset,
                guild.id,
                name,
                validated_payload,
                session.user_id,
            )
        except ValueError as exc:
            return _json_error(400, str(exc))

        return web.json_response({"ok": True, "preset": saved})

    async def handle_delete_preset(request: web.Request) -> web.StreamResponse:
        session, guild = await _authorize_staff(server, request)
        body_data: dict[str, Any] | None = None
        if request.can_read_body:
            try:
                parsed = await request.json()
                if isinstance(parsed, dict):
                    body_data = parsed
            except Exception:
                body_data = None
        if not _verify_csrf(request, session, body_data):
            return _json_error(403, "Invalid or missing CSRF token.")

        name = request.query.get("name", "").strip()
        if not name and isinstance(body_data, dict):
            name = str(body_data.get("name") or "").strip()
        if not name:
            return _json_error(400, "Preset name is required.")

        store = _get_preset_store(server)
        deleted = await server.bot.db.run(store.delete_preset, guild.id, name)
        if not deleted:
            return _json_error(404, "Preset not found.")
        return web.json_response({"ok": True, "deleted": True})

    app.router.add_get("/dashboard/{guild_id}/builder", handle_builder_page)
    app.router.add_get("/api/dashboard/{guild_id}/builder/channels", handle_channels)
    app.router.add_post("/api/dashboard/{guild_id}/builder/send", handle_send)
    app.router.add_post("/api/dashboard/{guild_id}/builder/edit", handle_edit)
    app.router.add_get("/api/dashboard/{guild_id}/builder/presets", handle_list_presets)
    app.router.add_post("/api/dashboard/{guild_id}/builder/presets", handle_save_preset)
    app.router.add_delete("/api/dashboard/{guild_id}/builder/presets", handle_delete_preset)


__all__ = [
    "AnnouncementV2View",
    "EmbedPresetStore",
    "build_announcement_kwargs",
    "init_embed_builder_tables",
    "register_embed_builder_routes",
    "validate_builder_payload",
    "validate_builder_url",
]
