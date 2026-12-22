from __future__ import annotations

import hashlib
import hmac
import html
import logging
import mimetypes
import os
import re
import secrets
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import quote, urlencode

import aiohttp
from aiohttp import web
import discord

from erlc_bot.config import GuildConfig, VALID_ERLC_LOG_FEEDS
from erlc_bot.erlc_api import build_join_url
from erlc_bot.tickets import (
    TICKET_CATEGORIES,
    _get_category_ticket_role_ids,
    parse_ticket_topic,
)
from erlc_bot.transcripts import (
    _format_iso_display,
    get_dashboard_base_url,
    render_transcript_html,
)
from erlc_bot.uploads import DEFAULT_UPLOADS_DIR
from erlc_bot.utils import is_bot_owner, is_valid_http_url
from erlc_bot.views import count_staff_players

if TYPE_CHECKING:
    from erlc_bot.admin_panel import OwnerAdminPanel
    from erlc_bot.main import ErlcBot

logger = logging.getLogger(__name__)

DISCORD_API_BASE = "https://discord.com/api/v10"
DISCORD_OAUTH_AUTHORIZE = "https://discord.com/oauth2/authorize"
DISCORD_OAUTH_TOKEN = f"{DISCORD_API_BASE}/oauth2/token"
SESSION_COOKIE_NAME = "erlc_dash_session"
STATE_COOKIE_NAME = "erlc_oauth_state"
NEXT_COOKIE_NAME = "erlc_oauth_next"
SESSION_TTL_SECONDS = 60 * 60 * 12  # 12 hours
DEFAULT_DASHBOARD_HOST = "0.0.0.0"
DEFAULT_DASHBOARD_PORT = 8787
MANAGE_GUILD_BIT = 0x20
ADMINISTRATOR_BIT = 0x8
DEFAULT_BOT_INVITE_PERMISSIONS = 281612805074001
DEFAULT_BOT_INVITE_URL = "https://invite.joeysamf.dev"
TRANSCRIPTS_PER_PAGE = 20
BOT_ICON_ASSET_PATH = Path(__file__).resolve().parent / "assets" / "bot_icon.jpg"
_SAFE_UPLOAD_FILENAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_UPLOAD_CONTENT_TYPES: dict[str, str] = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
}

SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Content-Security-Policy": (
        "default-src 'self'; "
        "img-src 'self' https: data:; "
        "style-src 'self' 'unsafe-inline'; "
        "script-src 'self' 'unsafe-inline'; "
        "frame-ancestors 'none'; "
        "base-uri 'self'; "
        "form-action 'self' https://discord.gg https://discord.com"
    ),
}


@dataclass
class DashboardSession:
    session_id: str
    user_id: int
    username: str
    global_name: str
    avatar_url: str | None
    guilds: list[dict[str, Any]]
    expires_at: float
    csrf_token: str = field(default_factory=lambda: secrets.token_urlsafe(24))


def _discord_avatar_url(user_id: int | str, avatar_hash: str | None) -> str | None:
    if not avatar_hash:
        return None
    ext = "gif" if avatar_hash.startswith("a_") else "png"
    return f"https://cdn.discordapp.com/avatars/{user_id}/{avatar_hash}.{ext}?size=128"


def _discord_guild_icon_url(guild_id: int | str, icon_hash: str | None) -> str | None:
    if not icon_hash:
        return None
    ext = "gif" if icon_hash.startswith("a_") else "png"
    return f"https://cdn.discordapp.com/icons/{guild_id}/{icon_hash}.{ext}?size=128"


def _has_manage_guild_perm(oauth_guild: dict[str, Any]) -> bool:
    if oauth_guild.get("owner"):
        return True
    try:
        perms = int(oauth_guild.get("permissions", 0))
    except (TypeError, ValueError):
        return False
    return bool((perms & ADMINISTRATOR_BIT) or (perms & MANAGE_GUILD_BIT))


def _safe_next_path(raw: str | None) -> str:
    if not raw:
        return "/dashboard"
    cleaned = raw.strip()
    if cleaned.startswith("/") and not cleaned.startswith("//") and "\n" not in cleaned and "\r" not in cleaned:
        return cleaned
    return "/dashboard"


@web.middleware
async def _security_headers_middleware(
    request: web.Request, handler: Any
) -> web.StreamResponse:
    try:
        response = await handler(request)
    except web.HTTPException as exc:
        for k, v in SECURITY_HEADERS.items():
            exc.headers.setdefault(k, v)
        raise
    for k, v in SECURITY_HEADERS.items():
        response.headers.setdefault(k, v)
    return response


def _layout_page(
    *,
    title: str,
    body_html: str,
    session: DashboardSession | None = None,
    is_owner: bool = False,
) -> str:
    invite_url = (
        os.getenv("BOT_INVITE_URL", DEFAULT_BOT_INVITE_URL).strip()
        or DEFAULT_BOT_INVITE_URL
    )
    invite_btn = (
        f'<a class="btn btn-accent" href="{html.escape(invite_url)}" '
        'target="_blank" rel="noopener noreferrer">Invite Bot ↗</a>'
    )
    if session is not None:
        avatar = (
            f'<img class="nav-avatar" src="{html.escape(session.avatar_url)}" alt="">'
            if session.avatar_url
            else f'<div class="nav-avatar nav-avatar-fallback">{html.escape(session.global_name[:1].upper())}</div>'
        )
        owner_btn = (
            '<a class="btn btn-accent" href="/admin">Owner Panel</a>'
            if is_owner
            else ""
        )
        nav_right = f"""
        <div class="nav-user">
          {avatar}
          <span>{html.escape(session.global_name)}</span>
          {invite_btn}
          {owner_btn}
          <a class="btn btn-ghost" href="/dashboard">Servers</a>
          <a class="btn btn-ghost" href="/auth/logout">Log out</a>
        </div>
        """
    else:
        nav_right = f"""
        <div class="nav-user">
          {invite_btn}
          <a class="btn btn-primary" href="/auth/login">Log in with Discord</a>
        </div>
        """

    return f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <link rel="icon" type="image/jpeg" href="/assets/bot-icon.jpg">
  <title>{html.escape(title)}</title>
  <style>
    :root {{
      --bg: #111318;
      --surface: #1c1f26;
      --surface-hover: #242832;
      --border: #2e3340;
      --text: #f3f4f6;
      --muted: #9ca3af;
      --accent: #eb5816;
      --accent-hover: #ff6a26;
      --discord: #5865f2;
      --discord-hover: #4752c4;
      --green: #22c55e;
    }}
    * {{ box-sizing: border-box; }}
    body {{
      margin: 0;
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Helvetica, Arial, sans-serif;
      background: radial-gradient(circle at top right, rgba(235, 88, 22, 0.12), transparent 40%), var(--bg);
      color: var(--text);
      min-height: 100vh;
    }}
    a {{ color: inherit; }}
    .nav {{
      display: flex; align-items: center; justify-content: space-between; gap: 16px;
      max-width: 1120px; margin: 0 auto; padding: 18px 20px;
      border-bottom: 1px solid var(--border);
      flex-wrap: wrap;
    }}
    .brand {{
      display: flex; align-items: center; gap: 10px;
      text-decoration: none; font-weight: 800; font-size: 18px; letter-spacing: -.01em;
    }}
    .brand-dot {{
      width: 12px; height: 12px; border-radius: 50%; background: var(--accent);
      box-shadow: 0 0 12px rgba(235, 88, 22, 0.7);
    }}
    .brand-logo {{
      width: 30px; height: 30px; border-radius: 50%; object-fit: cover;
      border: 1px solid var(--border); flex-shrink: 0;
    }}
    .nav-user {{ display: flex; align-items: center; gap: 10px; font-size: 14px; font-weight: 600; flex-wrap: wrap; }}
    .nav-avatar {{ width: 32px; height: 32px; border-radius: 50%; object-fit: cover; }}
    .nav-avatar-fallback {{
      display: flex; align-items: center; justify-content: center;
      background: var(--accent); color: #fff; font-weight: 700;
    }}
    .container {{ max-width: 1120px; margin: 0 auto; padding: 32px 20px 64px; }}
    .hero {{
      text-align: center; max-width: 680px; margin: 48px auto;
      background: var(--surface); border: 1px solid var(--border);
      border-top: 4px solid var(--accent); border-radius: 16px; padding: 40px 28px;
    }}
    .hero h1 {{ margin: 0 0 12px; font-size: 32px; }}
    .hero p {{ color: var(--muted); font-size: 16px; line-height: 1.6; margin: 0 0 28px; }}
    .btn {{
      display: inline-flex; align-items: center; justify-content: center; gap: 8px;
      padding: 10px 18px; border-radius: 10px; font-weight: 600; font-size: 14px;
      text-decoration: none; border: 1px solid transparent; cursor: pointer;
      transition: background .15s, border-color .15s, transform .1s;
    }}
    .btn-primary {{ background: var(--discord); color: #fff; }}
    .btn-primary:hover {{ background: var(--discord-hover); }}
    .btn-accent {{ background: var(--accent); color: #fff; }}
    .btn-accent:hover {{ background: var(--accent-hover); }}
    .btn-ghost {{ background: transparent; border-color: var(--border); color: var(--text); }}
    .btn-ghost:hover {{ border-color: var(--accent); background: var(--surface-hover); }}
    .section-head {{
      display: flex; align-items: center; justify-content: space-between; gap: 12px;
      margin: 28px 0 14px; flex-wrap: wrap;
    }}
    .section-head h2 {{ margin: 0; font-size: 20px; }}
    .muted {{ color: var(--muted); }}
    .grid {{
      display: grid; grid-template-columns: repeat(auto-fill, minmax(290px, 1fr)); gap: 16px;
    }}
    .stats-grid {{
      display: grid; grid-template-columns: repeat(auto-fit, minmax(180px, 1fr)); gap: 12px;
      margin-bottom: 24px;
    }}
    .stat-card {{
      background: var(--surface); border: 1px solid var(--border); border-radius: 12px; padding: 14px 16px;
    }}
    .stat-label {{ font-size: 11px; text-transform: uppercase; letter-spacing: .05em; color: var(--muted); }}
    .stat-value {{ font-size: 20px; font-weight: 700; margin-top: 4px; }}
    .card {{
      background: var(--surface); border: 1px solid var(--border);
      border-radius: 14px; padding: 18px; display: flex; flex-direction: column; gap: 14px;
      transition: border-color .15s, transform .1s;
    }}
    .card-clickable:hover {{ border-color: var(--accent); transform: translateY(-2px); }}
    .card-top {{ display: flex; align-items: center; gap: 12px; }}
    .guild-img {{
      width: 48px; height: 48px; border-radius: 12px; object-fit: cover; flex-shrink: 0;
    }}
    .guild-fallback {{
      width: 48px; height: 48px; border-radius: 12px; background: #2b3040;
      display: flex; align-items: center; justify-content: center;
      font-weight: 800; font-size: 18px; color: #fff; flex-shrink: 0;
    }}
    .card-title {{ font-weight: 700; font-size: 16px; margin: 0; word-break: break-word; }}
    .pills {{ display: flex; gap: 8px; flex-wrap: wrap; margin-top: 4px; }}
    .pill {{
      font-size: 12px; font-weight: 600; padding: 3px 9px; border-radius: 999px;
      background: #262a35; color: var(--muted);
    }}
    .pill-open {{ background: rgba(34, 197, 94, 0.16); color: #86efac; }}
    .pill-accent {{ background: rgba(235, 88, 22, 0.18); color: #ff9c70; }}
    .table-wrap {{
      background: var(--surface); border: 1px solid var(--border);
      border-radius: 14px; overflow-x: auto;
    }}
    table {{ width: 100%; border-collapse: collapse; font-size: 14px; }}
    th, td {{ padding: 12px 16px; text-align: left; border-bottom: 1px solid var(--border); }}
    th {{ color: var(--muted); font-size: 12px; text-transform: uppercase; letter-spacing: .04em; }}
    tr:last-child td {{ border-bottom: none; }}
    tr:hover td {{ background: rgba(255, 255, 255, 0.02); }}
    .empty {{
      background: var(--surface); border: 1px dashed var(--border); border-radius: 14px;
      padding: 28px; text-align: center; color: var(--muted);
    }}
    .filter-row {{ display: flex; gap: 8px; flex-wrap: wrap; align-items: center; }}
    .filter-btn {{
      background: var(--surface); border: 1px solid var(--border); color: var(--muted);
      padding: 6px 12px; border-radius: 999px; font-size: 13px; font-weight: 600; cursor: pointer;
      text-decoration: none; display: inline-flex; align-items: center;
    }}
    .filter-btn.active, .filter-btn:hover {{
      border-color: var(--accent); color: var(--text); background: rgba(235, 88, 22, 0.16);
    }}
    .alert {{
      background: rgba(235, 88, 22, 0.12); border: 1px solid rgba(235, 88, 22, 0.4);
      border-radius: 12px; padding: 16px 18px; margin-bottom: 20px; font-size: 14px;
    }}
    .alert-ok {{
      background: rgba(34, 197, 94, 0.12); border-color: rgba(34, 197, 94, 0.4); color: #bbf7d0;
    }}
    .search-bar {{
      display: flex; gap: 8px; flex-wrap: wrap; align-items: center;
    }}
    .input, textarea.input {{
      background: var(--bg); color: var(--text); border: 1px solid var(--border);
      border-radius: 8px; padding: 8px 12px; font-size: 14px; font-family: inherit;
    }}
    .input:focus {{ outline: none; border-color: var(--accent); }}
    .form-grid {{
      display: grid; grid-template-columns: repeat(auto-fit, minmax(260px, 1fr)); gap: 14px;
    }}
    .field label {{
      display: block; font-size: 12px; font-weight: 600; color: var(--muted);
      margin-bottom: 6px; text-transform: uppercase; letter-spacing: .04em;
    }}
    .field .input {{ width: 100%; }}
    .checks {{ display: flex; gap: 14px; flex-wrap: wrap; padding-top: 4px; }}
    .checks label {{ display: inline-flex; align-items: center; gap: 6px; font-size: 13px; color: var(--text); text-transform: none; letter-spacing: 0; margin: 0; }}
    .pagination {{ display: flex; justify-content: space-between; align-items: center; margin-top: 14px; gap: 12px; flex-wrap: wrap; }}
    details.config-panel > summary {{
      cursor: pointer; font-weight: 700; font-size: 16px; list-style: none;
      display: flex; align-items: center; justify-content: space-between;
    }}
  </style>
</head>
<body>
  <nav class="nav">
    <a class="brand" href="/"><img class="brand-logo" src="/assets/bot-icon.jpg" alt=""> Joeysamf.dev Bot Dashboard</a>
    {nav_right}
  </nav>
  <main class="container">
    {body_html}
  </main>
</body>
</html>"""


class TicketDashboardServer:
    """Embedded aiohttp web server for Discord OAuth2 dashboard, ER:LC config & transcripts."""

    def __init__(
        self,
        bot: ErlcBot,
        *,
        host: str | None = None,
        port: int | None = None,
        base_url: str | None = None,
        uploads_dir: Path | None = None,
    ) -> None:
        self.bot = bot
        self.host = host or os.getenv("DASHBOARD_HOST", DEFAULT_DASHBOARD_HOST).strip() or DEFAULT_DASHBOARD_HOST
        raw_port = port if port is not None else int(os.getenv("DASHBOARD_PORT", str(DEFAULT_DASHBOARD_PORT)))
        self.port = raw_port
        self.base_url = get_dashboard_base_url(base_url)
        self.uploads_dir = uploads_dir
        self._sessions: dict[str, DashboardSession] = {}
        self._oauth_states: dict[str, float] = {}
        self._fallback_secret = secrets.token_hex(32)
        self._runner: web.AppRunner | None = None
        self._site: web.TCPSite | None = None
        self.admin_panel: OwnerAdminPanel | None = None
        self.app = self._build_app()

    def _client_id(self) -> str:
        env_id = os.getenv("DISCORD_CLIENT_ID", "").strip()
        if env_id:
            return env_id
        if self.bot.user is not None:
            return str(self.bot.user.id)
        return ""

    def _client_secret(self) -> str:
        return os.getenv("DISCORD_CLIENT_SECRET", "").strip()

    def _signing_key(self) -> bytes:
        raw = (
            os.getenv("DASHBOARD_SESSION_SECRET", "").strip()
            or self._client_secret()
            or os.getenv("CONFIG_ENCRYPTION_KEY", "").strip()
            or self._fallback_secret
        )
        return raw.encode("utf-8")

    def _sign_token(self, value: str) -> str:
        sig = hmac.new(self._signing_key(), value.encode("utf-8"), hashlib.sha256).hexdigest()
        return f"{value}.{sig}"

    def _verify_token(self, signed: str | None) -> str | None:
        if not signed or "." not in signed:
            return None
        value, sig = signed.rsplit(".", 1)
        expected = hmac.new(self._signing_key(), value.encode("utf-8"), hashlib.sha256).hexdigest()
        if hmac.compare_digest(sig, expected):
            return value
        return None

    def sign_transcript_share(self, transcript_id: str) -> str:
        """Create an HMAC signature allowing explicit read-only sharing of one transcript."""
        return hmac.new(
            self._signing_key(),
            f"share:{transcript_id}".encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()[:32]

    def _verify_transcript_share(self, transcript_id: str, token: str | None) -> bool:
        if not token:
            return False
        expected = self.sign_transcript_share(transcript_id)
        return hmac.compare_digest(token.strip(), expected)

    async def _save_session(self, session: DashboardSession) -> None:
        self._sessions[session.session_id] = session
        db = getattr(self.bot, "db", None)
        if db is not None:
            await db.run(
                db.save_session,
                session_id=session.session_id,
                user_id=session.user_id,
                username=session.username,
                global_name=session.global_name,
                avatar_url=session.avatar_url,
                guilds=session.guilds,
                csrf_token=session.csrf_token,
                expires_at=session.expires_at,
            )

    async def _get_session_async(self, request: web.Request) -> DashboardSession | None:
        raw = request.cookies.get(SESSION_COOKIE_NAME)
        sid = self._verify_token(raw)
        if not sid:
            return None

        session = self._sessions.get(sid)
        if session is not None:
            if session.expires_at < time.time():
                self._sessions.pop(sid, None)
                db = getattr(self.bot, "db", None)
                if db is not None:
                    await db.run(db.delete_session, sid)
                return None
            return session

        db = getattr(self.bot, "db", None)
        if db is None:
            return None

        row = await db.run(db.get_session, sid)
        if row is None:
            return None
        loaded = DashboardSession(
            session_id=row["session_id"],
            user_id=row["user_id"],
            username=row["username"],
            global_name=row["global_name"],
            avatar_url=row["avatar_url"],
            guilds=row["guilds"],
            expires_at=row["expires_at"],
            csrf_token=row["csrf_token"],
        )
        self._sessions[sid] = loaded
        return loaded

    async def _delete_session(self, sid: str) -> None:
        self._sessions.pop(sid, None)
        db = getattr(self.bot, "db", None)
        if db is not None:
            await db.run(db.delete_session, sid)

    def _prune_expired(self) -> None:
        now = time.time()
        for sid in [k for k, s in self._sessions.items() if s.expires_at < now]:
            self._sessions.pop(sid, None)
        for st in [k for k, exp in self._oauth_states.items() if exp < now]:
            self._oauth_states.pop(st, None)

    def _is_owner_session(self, session: DashboardSession | None) -> bool:
        license_gate = getattr(self.bot, "license", None)
        if license_gate is None or not license_gate.is_server or session is None:
            return False
        return bool(license_gate.is_owner(session.user_id))

    def _build_app(self) -> web.Application:
        app = web.Application(middlewares=[_security_headers_middleware])
        app.router.add_get("/", self.handle_home)
        app.router.add_get("/health", self.handle_health)
        app.router.add_get("/favicon.ico", self.handle_bot_icon)
        app.router.add_get("/assets/bot-icon.jpg", self.handle_bot_icon)
        app.router.add_get("/uploads/{guild_id}/{filename}", self.handle_upload)
        app.router.add_get("/auth/login", self.handle_login)
        app.router.add_get("/auth/callback", self.handle_callback)
        app.router.add_get("/auth/logout", self.handle_logout)
        app.router.add_get("/dashboard", self.handle_server_list)
        app.router.add_get("/dashboard/{guild_id}", self.handle_guild_dashboard)
        app.router.add_post("/dashboard/{guild_id}/settings", self.handle_update_settings)
        app.router.add_get("/transcript/{transcript_id}", self.handle_transcript)
        app.router.add_get(
            "/transcript/{transcript_id}/asset/{asset_name}",
            self.handle_transcript_asset,
        )
        from erlc_bot.web_setup import WebSetup

        self.web_setup = WebSetup(self)
        self.web_setup.register(app)
        license_gate = getattr(self.bot, "license", None)
        if license_gate is not None and license_gate.is_server:
            from erlc_bot.admin_panel import register_admin_and_license_routes

            self.admin_panel = register_admin_and_license_routes(app, self)
        else:
            self.admin_panel = None
        return app

    async def start(self) -> None:
        if self._runner is not None:
            return
        self._runner = web.AppRunner(self.app, access_log=None)
        await self._runner.setup()
        self._site = web.TCPSite(self._runner, self.host, self.port)
        await self._site.start()
        logger.info(
            "Bot dashboard listening on http://%s:%s (public URL: %s)",
            self.host,
            self.port,
            self.base_url,
        )

    async def stop(self) -> None:
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None
            self._site = None

    async def handle_health(self, request: web.Request) -> web.Response:
        return web.json_response({"ok": True, "guilds": len(self.bot.guilds)})

    async def handle_bot_icon(self, request: web.Request) -> web.StreamResponse:
        if not BOT_ICON_ASSET_PATH.is_file():
            raise web.HTTPNotFound(text="Bot icon not found.")
        return web.Response(
            body=BOT_ICON_ASSET_PATH.read_bytes(),
            content_type="image/jpeg",
            headers={"Cache-Control": "public, max-age=86400"},
        )

    async def handle_upload(self, request: web.Request) -> web.StreamResponse:
        guild_id = request.match_info["guild_id"]
        filename = request.match_info["filename"]

        if not guild_id.isascii() or not guild_id.isdigit():
            raise web.HTTPBadRequest(text="Invalid guild ID.")
        if (
            "/" in filename
            or "\\" in filename
            or ".." in filename
            or "\x00" in filename
            or not _SAFE_UPLOAD_FILENAME_RE.fullmatch(filename)
        ):
            raise web.HTTPBadRequest(text="Invalid filename.")

        ext = Path(filename).suffix.lower()
        content_type = _UPLOAD_CONTENT_TYPES.get(ext)
        if content_type is None:
            raise web.HTTPBadRequest(text="Unsupported image file type.")

        base_dir = (self.uploads_dir or DEFAULT_UPLOADS_DIR).resolve()
        guild_dir = (base_dir / guild_id).resolve()
        file_path = (guild_dir / filename).resolve()
        try:
            guild_dir.relative_to(base_dir)
            file_path.relative_to(guild_dir)
        except ValueError:
            raise web.HTTPBadRequest(text="Invalid upload path.")

        if not file_path.is_file():
            raise web.HTTPNotFound(text="Uploaded image not found.")

        return web.Response(
            body=file_path.read_bytes(),
            content_type=content_type,
            headers={"Cache-Control": "public, max-age=86400"},
        )

    async def handle_home(self, request: web.Request) -> web.StreamResponse:
        session = await self._get_session_async(request)
        if session is not None:
            raise web.HTTPFound("/dashboard")

        body = """
        <section class="hero">
          <h1>ER:LC Bot &amp; Ticket Dashboard</h1>
          <p>
            Sign in with your Discord account to manage your ER:LC server configuration, monitor live status
            and open support tickets, and search archived ticket transcripts.
          </p>
          <a class="btn btn-primary" href="/auth/login" style="font-size:16px;padding:13px 24px;">
            Log in with Discord
          </a>
        </section>
        """
        return web.Response(
            text=_layout_page(title="Bot Dashboard — joeysamf.dev", body_html=body),
            content_type="text/html",
        )

    async def handle_login(self, request: web.Request) -> web.StreamResponse:
        client_id = self._client_id()
        client_secret = self._client_secret()
        if not client_id or not client_secret:
            body = f"""
            <section class="hero">
              <h1>Discord Login Not Configured Yet</h1>
              <p>
                Set <code>DISCORD_CLIENT_SECRET</code> in <code>.env</code> and add
                <code>{html.escape(self.base_url)}/auth/callback</code> under
                <strong>OAuth2 → Redirects</strong> in the Discord Developer Portal, then restart the bot.
              </p>
              <a class="btn btn-ghost" href="/">Back Home</a>
            </section>
            """
            return web.Response(
                status=503,
                text=_layout_page(title="OAuth Setup Required", body_html=body),
                content_type="text/html",
            )

        self._prune_expired()
        db = getattr(self.bot, "db", None)
        if db is not None:
            await db.run(db.prune_expired_sessions)

        state = secrets.token_urlsafe(24)
        self._oauth_states[state] = time.time() + 600
        redirect_uri = f"{self.base_url}/auth/callback"
        next_path = _safe_next_path(request.query.get("next"))

        params = urlencode(
            {
                "client_id": client_id,
                "redirect_uri": redirect_uri,
                "response_type": "code",
                "scope": "identify guilds",
                "state": state,
            }
        )
        resp = web.HTTPFound(f"{DISCORD_OAUTH_AUTHORIZE}?{params}")
        secure = self.base_url.startswith("https://")
        resp.set_cookie(
            STATE_COOKIE_NAME,
            self._sign_token(state),
            httponly=True,
            samesite="Lax",
            secure=secure,
            max_age=600,
        )
        resp.set_cookie(
            NEXT_COOKIE_NAME,
            self._sign_token(next_path),
            httponly=True,
            samesite="Lax",
            secure=secure,
            max_age=600,
        )
        raise resp

    async def handle_callback(self, request: web.Request) -> web.StreamResponse:
        error = request.query.get("error")
        if error:
            body = f'<div class="alert">Discord login was cancelled or denied ({html.escape(error)}).</div><a class="btn btn-primary" href="/auth/login">Try Again</a>'
            return web.Response(
                status=400,
                text=_layout_page(title="Login Cancelled", body_html=body),
                content_type="text/html",
            )

        code = request.query.get("code", "").strip()
        state = request.query.get("state", "").strip()
        cookie_state = self._verify_token(request.cookies.get(STATE_COOKIE_NAME))
        state_exp = self._oauth_states.pop(state, None)
        if not code or not state or state != cookie_state or state_exp is None or state_exp < time.time():
            body = '<div class="alert">Invalid or expired login state. Please try logging in again.</div><a class="btn btn-primary" href="/auth/login">Log in with Discord</a>'
            return web.Response(
                status=400,
                text=_layout_page(title="Invalid Login State", body_html=body),
                content_type="text/html",
            )

        client_id = self._client_id()
        client_secret = self._client_secret()
        redirect_uri = f"{self.base_url}/auth/callback"

        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15)) as http:
                async with http.post(
                    DISCORD_OAUTH_TOKEN,
                    data={
                        "client_id": client_id,
                        "client_secret": client_secret,
                        "grant_type": "authorization_code",
                        "code": code,
                        "redirect_uri": redirect_uri,
                    },
                    headers={"Content-Type": "application/x-www-form-urlencoded"},
                ) as token_resp:
                    if token_resp.status != 200:
                        logger.warning("Discord OAuth token exchange failed: HTTP %s", token_resp.status)
                        raise ValueError("Token exchange failed")
                    token_data = await token_resp.json()

                access_token = token_data.get("access_token")
                if not isinstance(access_token, str) or not access_token:
                    raise ValueError("Missing access token")

                auth_headers = {"Authorization": f"Bearer {access_token}"}
                async with http.get(f"{DISCORD_API_BASE}/users/@me", headers=auth_headers) as me_resp:
                    if me_resp.status != 200:
                        raise ValueError("Failed to fetch user profile")
                    user_data = await me_resp.json()

                async with http.get(
                    f"{DISCORD_API_BASE}/users/@me/guilds", headers=auth_headers
                ) as guilds_resp:
                    if guilds_resp.status != 200:
                        raise ValueError("Failed to fetch user servers")
                    guilds_data = await guilds_resp.json()
        except Exception as exc:
            logger.warning("Discord OAuth callback error: %s", exc)
            body = '<div class="alert">Could not complete Discord login. Please try again.</div><a class="btn btn-primary" href="/auth/login">Retry Login</a>'
            return web.Response(
                status=502,
                text=_layout_page(title="Login Error", body_html=body),
                content_type="text/html",
            )

        uid = int(user_data["id"])
        username = str(user_data.get("username") or uid)
        global_name = str(user_data.get("global_name") or username)
        avatar_url = _discord_avatar_url(uid, user_data.get("avatar"))
        guilds_list = [g for g in guilds_data if isinstance(g, dict)] if isinstance(guilds_data, list) else []

        sid = secrets.token_urlsafe(24)
        session = DashboardSession(
            session_id=sid,
            user_id=uid,
            username=username,
            global_name=global_name,
            avatar_url=avatar_url,
            guilds=guilds_list,
            expires_at=time.time() + SESSION_TTL_SECONDS,
        )
        await self._save_session(session)

        next_target = _safe_next_path(
            self._verify_token(request.cookies.get(NEXT_COOKIE_NAME))
        )
        resp = web.HTTPFound(next_target)
        resp.del_cookie(STATE_COOKIE_NAME)
        resp.del_cookie(NEXT_COOKIE_NAME)
        resp.set_cookie(
            SESSION_COOKIE_NAME,
            self._sign_token(sid),
            httponly=True,
            samesite="Lax",
            secure=self.base_url.startswith("https://"),
            max_age=SESSION_TTL_SECONDS,
        )
        raise resp

    async def handle_logout(self, request: web.Request) -> web.StreamResponse:
        raw = request.cookies.get(SESSION_COOKIE_NAME)
        sid = self._verify_token(raw)
        if sid:
            await self._delete_session(sid)
        resp = web.HTTPFound("/")
        resp.del_cookie(SESSION_COOKIE_NAME)
        raise resp

    async def _resolve_guild_member(
        self, guild: discord.Guild, user_id: int
    ) -> tuple[discord.Member | None, bool]:
        """Return ``(member, fetch_attempted_and_missing)`` using cache + REST fallback."""
        member = guild.get_member(user_id) if hasattr(guild, "get_member") else None
        if member is not None:
            return member, False

        fetch_fn = getattr(guild, "fetch_member", None)
        if callable(fetch_fn):
            try:
                fetched = await fetch_fn(user_id)
                return fetched, False
            except discord.NotFound:
                return None, True
            except discord.HTTPException:
                return None, False
        return None, False

    async def _allowed_categories_for_user_async(
        self,
        guild: discord.Guild,
        user_id: int,
        oauth_guild: dict[str, Any] | None,
    ) -> tuple[bool, bool, set[str] | None]:
        """Return ``(is_admin, is_staff, allowed_categories)`` verified against live guild state.

        ``allowed_categories is None`` means full staff/admin visibility across all categories.
        An empty set means regular member (only sees tickets they opened).
        """
        if is_bot_owner(user_id, self.bot):
            return True, True, None

        member, confirmed_not_in_guild = await self._resolve_guild_member(guild, user_id)

        if confirmed_not_in_guild:
            return False, False, set()

        # Live member object is authoritative so demoted staff lose access immediately
        if member is not None:
            if getattr(member.guild_permissions, "manage_guild", False) or getattr(
                member.guild_permissions, "administrator", False
            ):
                return True, True, None

            config = self.bot.config_store.get(guild.id)
            member_role_ids = {r.id for r in getattr(member, "roles", [])}
            allowed: set[str] = set()
            for cat_key in TICKET_CATEGORIES:
                cat_roles = _get_category_ticket_role_ids(config, cat_key)
                if cat_roles:
                    if member_role_ids.intersection(cat_roles):
                        allowed.add(cat_key)
                elif config is not None and config.is_authorized(member):
                    allowed.add(cat_key)

            if allowed:
                return False, True, allowed
            return False, False, set()

        # Fallback only if guild doesn't expose fetch_member (e.g., partial cache / test stub)
        if oauth_guild is not None and _has_manage_guild_perm(oauth_guild):
            return True, True, None
        return False, False, set()

    def _collect_open_tickets(
        self,
        guild: discord.Guild,
        *,
        user_id: int,
        allowed_categories: set[str] | None,
        category_filter: str = "all",
    ) -> list[dict[str, Any]]:
        tickets: list[dict[str, Any]] = []
        for ch in getattr(guild, "text_channels", None) or []:
            parsed = parse_ticket_topic(getattr(ch, "topic", None))
            if parsed is None:
                continue
            owner_id, cat_key = parsed
            if allowed_categories is not None and owner_id != user_id and cat_key not in allowed_categories:
                continue
            if category_filter != "all" and cat_key != category_filter:
                continue
            cat = TICKET_CATEGORIES.get(cat_key)
            owner_member = guild.get_member(owner_id) if hasattr(guild, "get_member") else None
            owner_name = (
                str(owner_member.display_name)
                if owner_member is not None
                else f"User {owner_id}"
            )
            created_at = getattr(ch, "created_at", None)
            created_iso = created_at.isoformat() if created_at is not None else None
            tickets.append(
                {
                    "channel_id": ch.id,
                    "channel_name": ch.name,
                    "category_key": cat_key,
                    "category_label": cat.label if cat else cat_key,
                    "category_emoji": cat.emoji if cat else "🎫",
                    "owner_id": owner_id,
                    "owner_name": owner_name,
                    "created_display": _format_iso_display(created_iso),
                    "jump_url": f"https://discord.com/channels/{guild.id}/{ch.id}",
                }
            )
        return tickets

    async def handle_server_list(self, request: web.Request) -> web.StreamResponse:
        session = await self._get_session_async(request)
        if session is None:
            raise web.HTTPFound("/")

        bot_guilds_by_id = {g.id: g for g in self.bot.guilds}
        with_bot: list[tuple[dict[str, Any], discord.Guild]] = []
        without_bot: list[dict[str, Any]] = []

        for g in session.guilds:
            try:
                gid = int(g["id"])
            except (KeyError, TypeError, ValueError):
                continue
            bot_guild = bot_guilds_by_id.get(gid)
            if bot_guild is not None:
                with_bot.append((g, bot_guild))
            else:
                without_bot.append(g)

        client_id = self._client_id()
        with_bot_cards: list[str] = []
        for og, bg in with_bot:
            name = html.escape(str(og.get("name") or bg.name))
            icon_url = _discord_guild_icon_url(bg.id, og.get("icon"))
            icon_html = (
                f'<img class="guild-img" src="{html.escape(icon_url)}" alt="">'
                if icon_url
                else f'<div class="guild-fallback">{html.escape((str(og.get("name") or "?"))[:2].upper())}</div>'
            )
            is_admin, is_staff, allowed_cats = await self._allowed_categories_for_user_async(
                bg, session.user_id, og
            )
            open_count = len(
                self._collect_open_tickets(bg, user_id=session.user_id, allowed_categories=allowed_cats)
            )
            _, closed_count = await self.bot.transcript_store.list_for_guild_async(
                bg.id,
                owner_id=None if is_staff else session.user_id,
                allowed_categories=allowed_cats,
                viewer_user_id=session.user_id,
                page=1,
                per_page=1,
            )
            if is_admin:
                role_pill = '<span class="pill pill-accent">Admin</span>'
            elif is_staff:
                role_pill = '<span class="pill pill-accent">Staff</span>'
            else:
                role_pill = '<span class="pill">Member</span>'

            setup_btn = (
                f'<a class="btn btn-ghost" href="/setup/{bg.id}">⚙️ Setup</a>'
                if is_admin
                else ""
            )

            with_bot_cards.append(
                f"""
                <div class="card card-clickable">
                  <div class="card-top">
                    {icon_html}
                    <div>
                      <div class="card-title">{name}</div>
                      <div class="pills">
                        <span class="pill pill-open">{open_count} Open</span>
                        <span class="pill">{closed_count} Transcript{"s" if closed_count != 1 else ""}</span>
                        {role_pill}
                      </div>
                    </div>
                  </div>
                  <div style="display:flex;gap:8px;flex-wrap:wrap;">
                    <a class="btn btn-accent" href="/dashboard/{bg.id}" style="flex:1;text-align:center;">Open Dashboard →</a>
                    {setup_btn}
                  </div>
                </div>
                """
            )

        other_cards: list[str] = []
        for og in without_bot:
            gid_str = str(og.get("id", ""))
            name = html.escape(str(og.get("name") or "Server"))
            icon_url = _discord_guild_icon_url(gid_str, og.get("icon"))
            icon_html = (
                f'<img class="guild-img" src="{html.escape(icon_url)}" alt="">'
                if icon_url
                else f'<div class="guild-fallback">{html.escape((str(og.get("name") or "?"))[:2].upper())}</div>'
            )
            if client_id and _has_manage_guild_perm(og):
                invite_url = (
                    f"https://discord.com/oauth2/authorize?client_id={client_id}"
                    f"&guild_id={gid_str}&permissions={DEFAULT_BOT_INVITE_PERMISSIONS}"
                    f"&integration_type=0&scope=bot+applications.commands"
                )
                action_html = f'<a class="btn btn-ghost" href="{html.escape(invite_url)}" target="_blank" rel="noopener noreferrer">Add Bot to Server ↗</a>'
            else:
                action_html = '<span class="muted" style="font-size:13px;">Bot not installed in this server</span>'
            other_cards.append(
                f"""
                <div class="card" style="opacity:0.78;">
                  <div class="card-top">
                    {icon_html}
                    <div>
                      <div class="card-title">{name}</div>
                    </div>
                  </div>
                  {action_html}
                </div>
                """
            )

        with_bot_html = (
            f'<div class="grid">{"".join(with_bot_cards)}</div>'
            if with_bot_cards
            else '<div class="empty">None of your Discord servers have this bot installed yet.</div>'
        )
        other_section = (
            f"""
            <div class="section-head" style="margin-top:42px;">
              <h2>Other Servers You're In ({len(other_cards)})</h2>
            </div>
            <div class="grid">{"".join(other_cards)}</div>
            """
            if other_cards
            else ""
        )

        body = f"""
        <div class="section-head">
          <h2>Your Servers with the Bot ({len(with_bot_cards)})</h2>
          <span class="muted" style="font-size:14px;">Select a server to manage settings, ER:LC status, and tickets</span>
        </div>
        {with_bot_html}
        {other_section}
        """
        return web.Response(
            text=_layout_page(
                title="Select a Server — Bot Dashboard",
                body_html=body,
                session=session,
                is_owner=self._is_owner_session(session),
            ),
            content_type="text/html",
        )

    async def _render_live_status_section(self, config: GuildConfig | None) -> str:
        if config is None or not config.has_credentials():
            return ""
        data = await self.bot.erlc.fetch_server_status(
            config.resolve_authorization(), config.server_key, use_cache=True
        )
        if not isinstance(data, dict):
            return '<div class="alert">ER:LC server status is currently unavailable (server offline or API unreachable).</div>'

        server_name = html.escape(config.resolve_server_name(data))
        cur_players = int(data.get("CurrentPlayers") or 0)
        max_players = max(60, int(data.get("MaxPlayers") or 60))
        queue = data.get("Queue")
        queue_count = len(queue) if isinstance(queue, list) else 0
        staff_count = count_staff_players(data)
        join_key = config.resolve_join_key(data)
        join_html = (
            f'<a class="btn btn-accent" style="padding:6px 12px;font-size:13px;" '
            f'href="{html.escape(build_join_url(join_key))}" target="_blank" rel="noopener noreferrer">'
            f'Join ({html.escape(join_key)}) ↗</a>'
            if join_key
            else '<span class="muted">Unavailable</span>'
        )
        return f"""
        <div class="section-head">
          <h2>Live ER:LC Status — {server_name}</h2>
          {join_html}
        </div>
        <div class="stats-grid">
          <div class="stat-card"><div class="stat-label">Players Online</div><div class="stat-value">{cur_players} / {max_players}</div></div>
          <div class="stat-card"><div class="stat-label">Staff In-Game</div><div class="stat-value">{staff_count}</div></div>
          <div class="stat-card"><div class="stat-label">Join Queue</div><div class="stat-value">{queue_count}</div></div>
          <div class="stat-card"><div class="stat-label">Session State</div><div class="stat-value">{html.escape((config.session_state or 'idle').upper())}</div></div>
        </div>
        """

    def _render_config_editor(
        self, guild_id: int, config: GuildConfig | None, csrf_token: str
    ) -> str:
        if config is None:
            return '<div class="alert">Run <code>/setup</code> in Discord first to link ER:LC credentials and unlock full dashboard settings.</div>'

        feed_checks = []
        feed_labels = {
            "joinlogs": "Join / Leave Logs",
            "killlogs": "Kill Logs",
            "commandlogs": "In-Game Command Logs",
            "modcalls": "Mod Calls",
        }
        for key in VALID_ERLC_LOG_FEEDS:
            checked = "checked" if key in config.erlc_log_feeds else ""
            feed_checks.append(
                f'<label><input type="checkbox" name="erlc_log_feeds" value="{key}" {checked}> {feed_labels[key]}</label>'
            )

        per_cat_checked = "checked" if config.ticket_per_category_limit else ""
        modal_checked = "checked" if config.ticket_require_modal else ""

        return f"""
        <div class="card" style="margin-bottom:24px;">
          <details class="config-panel">
            <summary>⚙️ Server Configuration &amp; Banners <span class="muted" style="font-size:13px;font-weight:500;">Click to expand</span></summary>
            <form method="post" action="/dashboard/{guild_id}/settings" style="margin-top:16px;display:flex;flex-direction:column;gap:14px;">
              <input type="hidden" name="csrf_token" value="{html.escape(csrf_token)}">
              <div class="form-grid">
                <div class="field">
                  <label>SSV Vote Threshold (1-100)</label>
                  <input class="input" type="number" min="1" max="100" name="vote_threshold" value="{config.vote_threshold}">
                </div>
                <div class="field">
                  <label>Status Banner URL</label>
                  <input class="input" type="url" name="status_banner_url" value="{html.escape(config.status_banner_url or '')}" placeholder="https://...">
                </div>
                <div class="field">
                  <label>Session Vote Banner URL (/ssv)</label>
                  <input class="input" type="url" name="vote_banner_url" value="{html.escape(config.vote_banner_url or '')}" placeholder="https://...">
                </div>
                <div class="field">
                  <label>Session Startup Banner URL (/ss)</label>
                  <input class="input" type="url" name="session_banner_url" value="{html.escape(config.session_banner_url or '')}" placeholder="https://...">
                </div>
                <div class="field">
                  <label>Session Shutdown Banner URL</label>
                  <input class="input" type="url" name="shutdown_banner_url" value="{html.escape(config.shutdown_banner_url or '')}" placeholder="https://...">
                </div>
                <div class="field">
                  <label>Session Reminder Banner URL (/su reminder)</label>
                  <input class="input" type="url" name="reminder_banner_url" value="{html.escape(config.reminder_banner_url or '')}" placeholder="https://...">
                </div>
                <div class="field">
                  <label>Ticket Support Banner URL</label>
                  <input class="input" type="url" name="ticket_banner_url" value="{html.escape(config.ticket_banner_url or '')}" placeholder="https://...">
                </div>
                <div class="field">
                  <label>Ticket Bottom Logo URL</label>
                  <input class="input" type="url" name="ticket_logo_url" value="{html.escape(config.ticket_logo_url or '')}" placeholder="https://...">
                </div>
              </div>
              <div class="form-grid">
                <div class="field">
                  <label>SSU Start Schedule</label>
                  <textarea class="input" rows="3" name="schedule_text" placeholder="Monday - Friday: 3:00 PM ~ 4:00 PM">{html.escape(config.schedule_text or '')}</textarea>
                </div>
                <div class="field">
                  <label>Status Card Footer Notice</label>
                  <textarea class="input" rows="3" name="status_footer_text">{html.escape(config.status_footer_text or '')}</textarea>
                </div>
              </div>
              <div class="field">
                <label>Ticket Options</label>
                <div class="checks">
                  <label><input type="checkbox" name="ticket_per_category_limit" value="1" {per_cat_checked}> Allow 1 open ticket per category</label>
                  <label><input type="checkbox" name="ticket_require_modal" value="1" {modal_checked}> Require pre-open intake modal</label>
                </div>
              </div>
              <div class="field">
                <label>ER:LC Live Server Log Feeds</label>
                <div class="checks">{"".join(feed_checks)}</div>
              </div>
              <div>
                <button class="btn btn-accent" type="submit">💾 Save Server Settings</button>
              </div>
            </form>
          </details>
        </div>
        """

    async def handle_guild_dashboard(self, request: web.Request) -> web.StreamResponse:
        session = await self._get_session_async(request)
        if session is None:
            raise web.HTTPFound("/")

        try:
            guild_id = int(request.match_info["guild_id"])
        except ValueError:
            raise web.HTTPNotFound(text="Server not found.")

        oauth_guild = next(
            (g for g in session.guilds if str(g.get("id")) == str(guild_id)),
            None,
        )
        guild = self.bot.get_guild(guild_id)
        if oauth_guild is None or guild is None:
            body = '<div class="alert">Server not found, or you do not have access to it.</div><a class="btn btn-ghost" href="/dashboard">← Back to Servers</a>'
            return web.Response(
                status=404,
                text=_layout_page(
                    title="Server Not Found",
                    body_html=body,
                    session=session,
                    is_owner=self._is_owner_session(session),
                ),
                content_type="text/html",
            )

        license_gate = getattr(self.bot, "license", None)
        if license_gate is not None:
            decision = license_gate.check_guild_access(guild_id, feature="dashboard")
            if not decision.allowed:
                body = (
                    f'<div class="alert">{html.escape(decision.reason)}</div>'
                    '<a class="btn btn-ghost" href="/dashboard">← Back to Servers</a>'
                )
                return web.Response(
                    status=403,
                    text=_layout_page(
                        title="Dashboard Disabled",
                        body_html=body,
                        session=session,
                        is_owner=self._is_owner_session(session),
                    ),
                    content_type="text/html",
                )

        is_admin, is_staff, allowed_cats = await self._allowed_categories_for_user_async(
            guild, session.user_id, oauth_guild
        )
        cat_filter = request.query.get("cat", "all").strip()
        if cat_filter not in {"all", *TICKET_CATEGORIES.keys()}:
            cat_filter = "all"
        search_q = request.query.get("q", "").strip()
        try:
            page = max(1, int(request.query.get("page", "1")))
        except ValueError:
            page = 1

        open_tickets = self._collect_open_tickets(
            guild,
            user_id=session.user_id,
            allowed_categories=allowed_cats,
            category_filter=cat_filter,
        )

        visible_transcripts, total_transcripts = await self.bot.transcript_store.list_for_guild_async(
            guild.id,
            owner_id=None if is_staff else session.user_id,
            allowed_categories=allowed_cats,
            viewer_user_id=session.user_id,
            category_filter=cat_filter,
            search_query=search_q or None,
            page=page,
            per_page=TRANSCRIPTS_PER_PAGE,
        )
        total_pages = max(1, (total_transcripts + TRANSCRIPTS_PER_PAGE - 1) // TRANSCRIPTS_PER_PAGE)

        open_cards: list[str] = []
        for t in open_tickets:
            open_cards.append(
                f"""
                <div class="card ticket-item" data-cat="{html.escape(t['category_key'])}">
                  <div class="card-top" style="justify-content:space-between;">
                    <div class="card-title">#{html.escape(t['channel_name'])}</div>
                    <span class="pill pill-open">Open</span>
                  </div>
                  <div class="pills">
                    <span class="pill pill-accent">{html.escape(t['category_emoji'])} {html.escape(t['category_label'])}</span>
                  </div>
                  <div class="muted" style="font-size:13px;">
                    Opened by <strong style="color:var(--text);">{html.escape(t['owner_name'])}</strong><br>
                    {html.escape(t['created_display'])}
                  </div>
                  <a class="btn btn-ghost" href="{html.escape(t['jump_url'])}" target="_blank" rel="noopener noreferrer">Open in Discord ↗</a>
                </div>
                """
            )

        open_html = (
            f'<div class="grid" id="open-tickets-grid">{"".join(open_cards)}</div>'
            if open_cards
            else '<div class="empty">No open tickets match this filter.</div>'
        )

        transcript_rows: list[str] = []
        for tr in visible_transcripts:
            reason_preview = (
                f'<div class="muted" style="font-size:12px;margin-top:2px;">{html.escape(tr.close_reason[:60])}</div>'
                if tr.close_reason
                else ""
            )
            transcript_rows.append(
                f"""
                <tr class="ticket-item" data-cat="{html.escape(tr.category_key)}">
                  <td><strong>#{html.escape(tr.channel_name)}</strong>{reason_preview}</td>
                  <td><span class="pill pill-accent">{html.escape(tr.category_emoji)} {html.escape(tr.category_label)}</span></td>
                  <td>{html.escape(tr.owner_name)}</td>
                  <td>{html.escape(tr.closed_by_name)}</td>
                  <td>{tr.message_count}</td>
                  <td class="muted">{html.escape(_format_iso_display(tr.closed_at))}</td>
                  <td><a class="btn btn-accent" style="padding:6px 12px;font-size:13px;" href="/transcript/{html.escape(tr.transcript_id)}">View Transcript →</a></td>
                </tr>
                """
            )

        def _page_url(target_page: int, target_cat: str | None = None) -> str:
            params: dict[str, str] = {}
            c = target_cat if target_cat is not None else cat_filter
            if c != "all":
                params["cat"] = c
            if search_q:
                params["q"] = search_q
            if target_page > 1:
                params["page"] = str(target_page)
            qs = urlencode(params)
            return f"/dashboard/{guild.id}" + (f"?{qs}" if qs else "")

        pagination_html = ""
        if total_pages > 1:
            prev_link = (
                f'<a class="btn btn-ghost" href="{html.escape(_page_url(page - 1))}">← Previous</a>'
                if page > 1
                else '<span class="muted">← Previous</span>'
            )
            next_link = (
                f'<a class="btn btn-ghost" href="{html.escape(_page_url(page + 1))}">Next →</a>'
                if page < total_pages
                else '<span class="muted">Next →</span>'
            )
            pagination_html = f"""
            <div class="pagination">
              {prev_link}
              <span class="muted" style="font-size:13px;">Page {page} of {total_pages} ({total_transcripts} total)</span>
              {next_link}
            </div>
            """

        transcripts_html = (
            f"""
            <div class="table-wrap">
              <table>
                <thead>
                  <tr>
                    <th>Channel</th>
                    <th>Category</th>
                    <th>Opened By</th>
                    <th>Closed By</th>
                    <th>Messages</th>
                    <th>Closed At</th>
                    <th></th>
                  </tr>
                </thead>
                <tbody>{"".join(transcript_rows)}</tbody>
              </table>
            </div>
            {pagination_html}
            """
            if transcript_rows
            else '<div class="empty">No closed ticket transcripts match your filter.</div>'
        )

        icon_url = _discord_guild_icon_url(guild.id, oauth_guild.get("icon"))
        icon_html = (
            f'<img class="guild-img" src="{html.escape(icon_url)}" alt="">'
            if icon_url
            else f'<div class="guild-fallback">{html.escape(guild.name[:2].upper())}</div>'
        )
        scope_note = (
            "Viewing tickets & settings with administrator access"
            if is_admin
            else ("Viewing tickets for your staff access" if is_staff else "Viewing tickets opened by your account")
        )

        flash_banner = ""
        if request.query.get("saved") == "1":
            flash_banner = '<div class="alert alert-ok">✅ Server configuration saved and live status panel refreshed.</div>'
        elif request.query.get("error"):
            flash_banner = f'<div class="alert">❌ {html.escape(request.query["error"])}</div>'

        config = self.bot.config_store.get(guild.id)
        status_section = await self._render_live_status_section(config) if is_staff else ""
        config_section = (
            self._render_config_editor(guild.id, config, session.csrf_token)
            if is_admin
            else ""
        )

        filter_links = [
            ("all", "All"),
            ("general", "🏠 General"),
            ("internal_affairs", "🔨 Internal Affairs"),
            ("executive", "🛒 Executive"),
        ]
        filter_buttons_html = "".join(
            f'<a class="filter-btn{" active" if cat_filter == k else ""}" href="{html.escape(_page_url(1, k))}">{lbl}</a>'
            for k, lbl in filter_links
        )

        setup_wizard_btn = (
            f'<a class="btn btn-accent" href="/setup/{guild.id}">⚙️ Open Setup Wizard</a>'
            if is_admin
            else ""
        )

        body = f"""
        <div style="margin-bottom:20px;display:flex;justify-content:space-between;align-items:center;gap:12px;flex-wrap:wrap;">
          <a class="btn btn-ghost" href="/dashboard">← All Servers</a>
          {setup_wizard_btn}
        </div>
        {flash_banner}
        <div class="card" style="margin-bottom:24px;">
          <div class="card-top" style="justify-content:space-between;flex-wrap:wrap;">
            <div class="card-top">
              {icon_html}
              <div>
                <h1 style="margin:0;font-size:22px;">{html.escape(guild.name)}</h1>
                <div class="muted" style="font-size:13px;margin-top:4px;">{scope_note}</div>
              </div>
            </div>
            <div class="filter-row">
              {filter_buttons_html}
            </div>
          </div>
        </div>

        {status_section}
        {config_section}

        <div class="section-head">
          <h2>Open Tickets ({len(open_tickets)})</h2>
        </div>
        {open_html}

        <div class="section-head" style="margin-top:36px;">
          <h2>Closed Ticket Transcripts ({total_transcripts})</h2>
          <form class="search-bar" method="get" action="/dashboard/{guild.id}">
            {'<input type="hidden" name="cat" value="' + html.escape(cat_filter) + '">' if cat_filter != 'all' else ''}
            <input class="input" type="search" name="q" value="{html.escape(search_q)}" placeholder="Search transcripts, users, messages...">
            <button class="btn btn-ghost" type="submit">🔍 Search</button>
          </form>
        </div>
        {transcripts_html}
        """
        return web.Response(
            text=_layout_page(
                title=f"{guild.name} — Dashboard",
                body_html=body,
                session=session,
                is_owner=self._is_owner_session(session),
            ),
            content_type="text/html",
        )

    async def handle_update_settings(self, request: web.Request) -> web.StreamResponse:
        session = await self._get_session_async(request)
        if session is None:
            raise web.HTTPFound("/")

        try:
            guild_id = int(request.match_info["guild_id"])
        except ValueError:
            raise web.HTTPNotFound(text="Server not found.")

        oauth_guild = next(
            (g for g in session.guilds if str(g.get("id")) == str(guild_id)),
            None,
        )
        guild = self.bot.get_guild(guild_id)
        if oauth_guild is None or guild is None:
            raise web.HTTPNotFound(text="Server not found.")

        license_gate = getattr(self.bot, "license", None)
        if license_gate is not None:
            decision = license_gate.check_guild_access(guild_id, feature="dashboard")
            if not decision.allowed:
                raise web.HTTPForbidden(text=decision.reason)

        is_admin, _, _ = await self._allowed_categories_for_user_async(
            guild, session.user_id, oauth_guild
        )
        if not is_admin:
            raise web.HTTPForbidden(text="Manage Server permission is required to edit settings.")

        form = await request.post()
        submitted_csrf = str(form.get("csrf_token", "")).strip()
        if not submitted_csrf or not hmac.compare_digest(submitted_csrf, session.csrf_token):
            raise web.HTTPForbidden(text="Invalid CSRF token.")

        config = self.bot.config_store.get(guild.id)
        if config is None:
            raise web.HTTPFound(f"/dashboard/{guild.id}?error={quote('Run /setup in Discord first.')}")

        raw_threshold = str(form.get("vote_threshold", config.vote_threshold)).strip()
        try:
            threshold = int(raw_threshold)
            if not 1 <= threshold <= 100:
                raise ValueError
        except ValueError:
            raise web.HTTPFound(
                f"/dashboard/{guild.id}?error={quote('Vote threshold must be between 1 and 100.')}"
            )

        url_fields = (
            ("status_banner_url", "Status Banner URL"),
            ("vote_banner_url", "Session Vote Banner URL"),
            ("session_banner_url", "Startup Banner URL"),
            ("shutdown_banner_url", "Shutdown Banner URL"),
            ("reminder_banner_url", "Session Reminder Banner URL"),
            ("ticket_banner_url", "Ticket Banner URL"),
            ("ticket_logo_url", "Ticket Bottom Logo URL"),
        )
        parsed_urls: dict[str, str | None] = {}
        for attr, label in url_fields:
            raw_url = str(form.get(attr, "")).strip() or None
            if raw_url is not None and not is_valid_http_url(raw_url):
                raise web.HTTPFound(
                    f"/dashboard/{guild.id}?error={quote(f'{label} must be a valid http(s) URL.')}"
                )
            parsed_urls[attr] = raw_url

        config.vote_threshold = threshold
        for attr, val in parsed_urls.items():
            setattr(config, attr, val)

        config.schedule_text = str(form.get("schedule_text", "")).strip()[:500] or None
        config.status_footer_text = str(form.get("status_footer_text", "")).strip()[:500] or None
        config.ticket_per_category_limit = str(form.get("ticket_per_category_limit", "")) == "1"
        config.ticket_require_modal = str(form.get("ticket_require_modal", "")) == "1"

        raw_feeds = form.getall("erlc_log_feeds", []) if hasattr(form, "getall") else []
        config.erlc_log_feeds = [
            str(f) for f in raw_feeds if str(f) in VALID_ERLC_LOG_FEEDS
        ]

        await self.bot.config_store.save_async(guild.id)
        try:
            await self.bot.refresh_guild_embeds(guild.id, config)
        except Exception:
            logger.debug("Could not refresh embeds after dashboard update", exc_info=True)

        raise web.HTTPFound(f"/dashboard/{guild.id}?saved=1")

    async def _authorize_transcript_access(
        self,
        request: web.Request,
        transcript_id: str,
        guild_id: int,
        owner_id: int,
        category_key: str,
    ) -> tuple[bool, bool, str]:
        """Return ``(allowed, needs_login, share_query)``."""
        share_token = request.query.get("share")
        if self._verify_transcript_share(transcript_id, share_token):
            return True, False, f"?share={quote(share_token or '')}"

        session = await self._get_session_async(request)
        if session is None:
            return False, True, ""

        if session.user_id == owner_id:
            return True, False, ""

        oauth_guild = next(
            (g for g in session.guilds if str(g.get("id")) == str(guild_id)),
            None,
        )
        guild = self.bot.get_guild(guild_id)
        if oauth_guild is None or guild is None:
            return False, False, ""

        _, is_staff, allowed_cats = await self._allowed_categories_for_user_async(
            guild, session.user_id, oauth_guild
        )
        if not is_staff:
            return False, False, ""
        if allowed_cats is None or category_key in allowed_cats:
            return True, False, ""
        return False, False, ""

    async def handle_transcript(self, request: web.Request) -> web.StreamResponse:
        transcript_id = request.match_info["transcript_id"]
        transcript = await self.bot.transcript_store.get_async(transcript_id)
        if transcript is None:
            body = '<div class="alert">Transcript not found or link is invalid.</div><a class="btn btn-ghost" href="/">Go to Dashboard</a>'
            return web.Response(
                status=404,
                text=_layout_page(title="Transcript Not Found", body_html=body),
                content_type="text/html",
                headers={"X-Robots-Tag": "noindex, nofollow"},
            )

        allowed, needs_login, share_query = await self._authorize_transcript_access(
            request,
            transcript_id,
            transcript.guild_id,
            transcript.owner_id,
            transcript.category_key,
        )
        if needs_login:
            next_url = quote(f"/transcript/{transcript_id}", safe="")
            raise web.HTTPFound(f"/auth/login?next={next_url}")
        if not allowed:
            session = await self._get_session_async(request)
            body = '<div class="alert">You do not have permission to view this ticket transcript.</div><a class="btn btn-ghost" href="/dashboard">← Back to Servers</a>'
            return web.Response(
                status=403,
                text=_layout_page(title="Access Denied", body_html=body, session=session),
                content_type="text/html",
                headers={"X-Robots-Tag": "noindex, nofollow"},
            )

        return web.Response(
            text=render_transcript_html(transcript, share_query=share_query),
            content_type="text/html",
            headers={"X-Robots-Tag": "noindex, nofollow"},
        )

    async def handle_transcript_asset(self, request: web.Request) -> web.StreamResponse:
        transcript_id = request.match_info["transcript_id"]
        asset_name = request.match_info["asset_name"]

        transcript = await self.bot.transcript_store.get_async(transcript_id)
        if transcript is None:
            raise web.HTTPNotFound(text="Transcript not found.")

        allowed, needs_login, _ = await self._authorize_transcript_access(
            request,
            transcript_id,
            transcript.guild_id,
            transcript.owner_id,
            transcript.category_key,
        )
        if needs_login:
            raise web.HTTPUnauthorized(text="Sign in to access transcript attachments.")
        if not allowed:
            raise web.HTTPForbidden(text="Access denied.")

        asset_path = self.bot.transcript_store.get_asset_path(transcript_id, asset_name)
        if asset_path is None:
            raise web.HTTPNotFound(text="Attachment not found.")

        content_type, _ = mimetypes.guess_type(asset_path.name)
        resp = web.FileResponse(
            asset_path,
            headers={
                "X-Robots-Tag": "noindex, nofollow",
                "Cache-Control": "private, max-age=86400",
                "Content-Disposition": f'inline; filename="{asset_path.name}"',
            },
        )
        if content_type:
            resp.content_type = content_type
        return resp
