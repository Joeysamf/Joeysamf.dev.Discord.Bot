from __future__ import annotations

import hashlib
import hmac
import html
import logging
import os
import secrets
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from urllib.parse import urlencode

import aiohttp
from aiohttp import web
import discord

from erlc_bot.tickets import (
    TICKET_CATEGORIES,
    _get_category_ticket_role_ids,
    parse_ticket_topic,
)
from erlc_bot.transcripts import (
    TicketTranscript,
    _format_iso_display,
    get_dashboard_base_url,
    render_transcript_html,
)

if TYPE_CHECKING:
    from erlc_bot.main import ErlcBot

logger = logging.getLogger(__name__)

DISCORD_API_BASE = "https://discord.com/api/v10"
DISCORD_OAUTH_AUTHORIZE = "https://discord.com/oauth2/authorize"
DISCORD_OAUTH_TOKEN = f"{DISCORD_API_BASE}/oauth2/token"
SESSION_COOKIE_NAME = "erlc_dash_session"
STATE_COOKIE_NAME = "erlc_oauth_state"
SESSION_TTL_SECONDS = 60 * 60 * 12  # 12 hours
DEFAULT_DASHBOARD_HOST = "0.0.0.0"
DEFAULT_DASHBOARD_PORT = 8787
MANAGE_GUILD_BIT = 0x20
ADMINISTRATOR_BIT = 0x8


@dataclass
class DashboardSession:
    session_id: str
    user_id: int
    username: str
    global_name: str
    avatar_url: str | None
    guilds: list[dict[str, Any]]
    expires_at: float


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


def _layout_page(
    *,
    title: str,
    body_html: str,
    session: DashboardSession | None = None,
) -> str:
    if session is not None:
        avatar = (
            f'<img class="nav-avatar" src="{html.escape(session.avatar_url)}" alt="">'
            if session.avatar_url
            else f'<div class="nav-avatar nav-avatar-fallback">{html.escape(session.global_name[:1].upper())}</div>'
        )
        nav_right = f"""
        <div class="nav-user">
          {avatar}
          <span>{html.escape(session.global_name)}</span>
          <a class="btn btn-ghost" href="/dashboard">Servers</a>
          <a class="btn btn-ghost" href="/auth/logout">Log out</a>
        </div>
        """
    else:
        nav_right = '<a class="btn btn-primary" href="/auth/login">Log in with Discord</a>'

    return f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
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
    .card {{
      background: var(--surface); border: 1px solid var(--border);
      border-radius: 14px; padding: 18px; display: flex; flex-direction: column; gap: 14px;
      transition: border-color .15s, transform .15s;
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
    .filter-row {{ display: flex; gap: 8px; flex-wrap: wrap; }}
    .filter-btn {{
      background: var(--surface); border: 1px solid var(--border); color: var(--muted);
      padding: 6px 12px; border-radius: 999px; font-size: 13px; font-weight: 600; cursor: pointer;
    }}
    .filter-btn.active, .filter-btn:hover {{
      border-color: var(--accent); color: var(--text); background: rgba(235, 88, 22, 0.16);
    }}
    .alert {{
      background: rgba(235, 88, 22, 0.12); border: 1px solid rgba(235, 88, 22, 0.4);
      border-radius: 12px; padding: 16px 18px; margin-bottom: 20px; font-size: 14px;
    }}
  </style>
</head>
<body>
  <nav class="nav">
    <a class="brand" href="/"><span class="brand-dot"></span> Joeysamf.dev Ticket Dashboard</a>
    {nav_right}
  </nav>
  <main class="container">
    {body_html}
  </main>
</body>
</html>"""


class TicketDashboardServer:
    """Embedded aiohttp web server for Discord OAuth2 ticket dashboard & transcripts."""

    def __init__(
        self,
        bot: ErlcBot,
        *,
        host: str | None = None,
        port: int | None = None,
        base_url: str | None = None,
    ) -> None:
        self.bot = bot
        self.host = host or os.getenv("DASHBOARD_HOST", DEFAULT_DASHBOARD_HOST).strip() or DEFAULT_DASHBOARD_HOST
        raw_port = port if port is not None else int(os.getenv("DASHBOARD_PORT", str(DEFAULT_DASHBOARD_PORT)))
        self.port = raw_port
        self.base_url = get_dashboard_base_url(base_url)
        self._sessions: dict[str, DashboardSession] = {}
        self._oauth_states: dict[str, float] = {}
        self._fallback_secret = secrets.token_hex(32)
        self._runner: web.AppRunner | None = None
        self._site: web.TCPSite | None = None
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

    def _get_session(self, request: web.Request) -> DashboardSession | None:
        raw = request.cookies.get(SESSION_COOKIE_NAME)
        sid = self._verify_token(raw)
        if not sid:
            return None
        session = self._sessions.get(sid)
        if session is None:
            return None
        if session.expires_at < time.time():
            self._sessions.pop(sid, None)
            return None
        return session

    def _prune_expired(self) -> None:
        now = time.time()
        for sid in [k for k, s in self._sessions.items() if s.expires_at < now]:
            self._sessions.pop(sid, None)
        for st in [k for k, exp in self._oauth_states.items() if exp < now]:
            self._oauth_states.pop(st, None)

    def _build_app(self) -> web.Application:
        app = web.Application()
        app.router.add_get("/", self.handle_home)
        app.router.add_get("/health", self.handle_health)
        app.router.add_get("/auth/login", self.handle_login)
        app.router.add_get("/auth/callback", self.handle_callback)
        app.router.add_get("/auth/logout", self.handle_logout)
        app.router.add_get("/dashboard", self.handle_server_list)
        app.router.add_get("/dashboard/{guild_id}", self.handle_guild_dashboard)
        app.router.add_get("/transcript/{transcript_id}", self.handle_transcript)
        return app

    async def start(self) -> None:
        if self._runner is not None:
            return
        self._runner = web.AppRunner(self.app, access_log=None)
        await self._runner.setup()
        self._site = web.TCPSite(self._runner, self.host, self.port)
        await self._site.start()
        logger.info(
            "Ticket dashboard listening on http://%s:%s (public URL: %s)",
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

    async def handle_home(self, request: web.Request) -> web.StreamResponse:
        session = self._get_session(request)
        if session is not None:
            raise web.HTTPFound("/dashboard")

        body = """
        <section class="hero">
          <h1>Support Tickets &amp; Transcripts</h1>
          <p>
            Sign in with your Discord account to view your servers, monitor open support tickets in real time,
            and browse closed ticket transcripts.
          </p>
          <a class="btn btn-primary" href="/auth/login" style="font-size:16px;padding:13px 24px;">
            Log in with Discord
          </a>
        </section>
        """
        return web.Response(
            text=_layout_page(title="Ticket Dashboard — joeysamf.dev", body_html=body),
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
        state = secrets.token_urlsafe(24)
        self._oauth_states[state] = time.time() + 600
        redirect_uri = f"{self.base_url}/auth/callback"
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
        resp.set_cookie(
            STATE_COOKIE_NAME,
            self._sign_token(state),
            httponly=True,
            samesite="Lax",
            secure=self.base_url.startswith("https://"),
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
        self._sessions[sid] = DashboardSession(
            session_id=sid,
            user_id=uid,
            username=username,
            global_name=global_name,
            avatar_url=avatar_url,
            guilds=guilds_list,
            expires_at=time.time() + SESSION_TTL_SECONDS,
        )

        resp = web.HTTPFound("/dashboard")
        resp.del_cookie(STATE_COOKIE_NAME)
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
            self._sessions.pop(sid, None)
        resp = web.HTTPFound("/")
        resp.del_cookie(SESSION_COOKIE_NAME)
        raise resp

    def _allowed_categories_for_user(
        self,
        guild: discord.Guild,
        user_id: int,
        oauth_guild: dict[str, Any],
    ) -> tuple[bool, set[str] | None]:
        """Return ``(is_staff, allowed_categories)``.

        ``allowed_categories is None`` means full staff/admin visibility across all categories.
        An empty set means regular member (only sees tickets they opened).
        """
        if _has_manage_guild_perm(oauth_guild):
            return True, None

        config = self.bot.config_store.get(guild.id)
        member = guild.get_member(user_id) if hasattr(guild, "get_member") else None
        if member is None:
            return False, set()

        if getattr(member.guild_permissions, "manage_guild", False) or getattr(
            member.guild_permissions, "administrator", False
        ):
            return True, None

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
            return True, allowed
        return False, set()

    def _collect_open_tickets(
        self,
        guild: discord.Guild,
        *,
        user_id: int,
        allowed_categories: set[str] | None,
    ) -> list[dict[str, Any]]:
        tickets: list[dict[str, Any]] = []
        for ch in getattr(guild, "text_channels", None) or []:
            parsed = parse_ticket_topic(getattr(ch, "topic", None))
            if parsed is None:
                continue
            owner_id, cat_key = parsed
            if allowed_categories is not None and owner_id != user_id and cat_key not in allowed_categories:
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
        session = self._get_session(request)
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
            is_staff, allowed_cats = self._allowed_categories_for_user(bg, session.user_id, og)
            open_count = len(
                self._collect_open_tickets(bg, user_id=session.user_id, allowed_categories=allowed_cats)
            )
            closed_count = len(
                self.bot.transcript_store.list_for_guild(
                    bg.id,
                    owner_id=None if is_staff else session.user_id,
                )
            )
            role_pill = '<span class="pill pill-accent">Staff / Admin</span>' if is_staff else '<span class="pill">Member</span>'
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
                  <a class="btn btn-accent" href="/dashboard/{bg.id}">Open Ticket Dashboard →</a>
                </div>
                """
            )

        other_cards: list[str] = []
        for og in without_bot:
            gid = str(og.get("id", ""))
            name = html.escape(str(og.get("name") or "Server"))
            icon_url = _discord_guild_icon_url(gid, og.get("icon"))
            icon_html = (
                f'<img class="guild-img" src="{html.escape(icon_url)}" alt="">'
                if icon_url
                else f'<div class="guild-fallback">{html.escape((str(og.get("name") or "?"))[:2].upper())}</div>'
            )
            if client_id and _has_manage_guild_perm(og):
                invite_url = f"https://discord.com/oauth2/authorize?client_id={client_id}&guild_id={gid}&scope=bot+applications.commands"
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
          <span class="muted" style="font-size:14px;">Select a server to view open tickets and transcripts</span>
        </div>
        {with_bot_html}
        {other_section}
        """
        return web.Response(
            text=_layout_page(title="Select a Server — Ticket Dashboard", body_html=body, session=session),
            content_type="text/html",
        )

    async def handle_guild_dashboard(self, request: web.Request) -> web.StreamResponse:
        session = self._get_session(request)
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
                text=_layout_page(title="Server Not Found", body_html=body, session=session),
                content_type="text/html",
            )

        is_staff, allowed_cats = self._allowed_categories_for_user(guild, session.user_id, oauth_guild)
        open_tickets = self._collect_open_tickets(
            guild, user_id=session.user_id, allowed_categories=allowed_cats
        )

        all_transcripts = self.bot.transcript_store.list_for_guild(
            guild.id,
            owner_id=None if is_staff else session.user_id,
        )
        visible_transcripts: list[TicketTranscript] = [
            t
            for t in all_transcripts
            if allowed_cats is None or t.owner_id == session.user_id or t.category_key in allowed_cats
        ]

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
            else '<div class="empty">No open tickets right now.</div>'
        )

        transcript_rows: list[str] = []
        for tr in visible_transcripts:
            transcript_rows.append(
                f"""
                <tr class="ticket-item" data-cat="{html.escape(tr.category_key)}">
                  <td><strong>#{html.escape(tr.channel_name)}</strong></td>
                  <td><span class="pill pill-accent">{html.escape(tr.category_emoji)} {html.escape(tr.category_label)}</span></td>
                  <td>{html.escape(tr.owner_name)}</td>
                  <td>{html.escape(tr.closed_by_name)}</td>
                  <td>{tr.message_count}</td>
                  <td class="muted">{html.escape(_format_iso_display(tr.closed_at))}</td>
                  <td><a class="btn btn-accent" style="padding:6px 12px;font-size:13px;" href="/transcript/{html.escape(tr.transcript_id)}">View Transcript →</a></td>
                </tr>
                """
            )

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
            """
            if transcript_rows
            else '<div class="empty">No closed ticket transcripts recorded yet.</div>'
        )

        icon_url = _discord_guild_icon_url(guild.id, oauth_guild.get("icon"))
        icon_html = (
            f'<img class="guild-img" src="{html.escape(icon_url)}" alt="">'
            if icon_url
            else f'<div class="guild-fallback">{html.escape(guild.name[:2].upper())}</div>'
        )
        scope_note = (
            "Viewing tickets for your staff access"
            if is_staff
            else "Viewing tickets opened by your account"
        )

        body = f"""
        <div style="margin-bottom:20px;">
          <a class="btn btn-ghost" href="/dashboard">← All Servers</a>
        </div>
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
              <button class="filter-btn active" onclick="filterCat('all', this)">All</button>
              <button class="filter-btn" onclick="filterCat('general', this)">🏠 General</button>
              <button class="filter-btn" onclick="filterCat('internal_affairs', this)">🔨 Internal Affairs</button>
              <button class="filter-btn" onclick="filterCat('executive', this)">🛒 Executive</button>
            </div>
          </div>
        </div>

        <div class="section-head">
          <h2>Open Tickets ({len(open_tickets)})</h2>
        </div>
        {open_html}

        <div class="section-head" style="margin-top:36px;">
          <h2>Closed Ticket Transcripts ({len(visible_transcripts)})</h2>
        </div>
        {transcripts_html}

        <script>
          function filterCat(cat, btn) {{
            document.querySelectorAll('.filter-btn').forEach(b => b.classList.remove('active'));
            btn.classList.add('active');
            document.querySelectorAll('.ticket-item').forEach(el => {{
              el.style.display = (cat === 'all' || el.dataset.cat === cat) ? '' : 'none';
            }});
          }}
        </script>
        """
        return web.Response(
            text=_layout_page(title=f"{guild.name} — Tickets", body_html=body, session=session),
            content_type="text/html",
        )

    async def handle_transcript(self, request: web.Request) -> web.StreamResponse:
        transcript_id = request.match_info["transcript_id"]
        transcript = self.bot.transcript_store.get(transcript_id)
        if transcript is None:
            body = '<div class="alert">Transcript not found or link is invalid.</div><a class="btn btn-ghost" href="/">Go to Dashboard</a>'
            return web.Response(
                status=404,
                text=_layout_page(title="Transcript Not Found", body_html=body),
                content_type="text/html",
                headers={"X-Robots-Tag": "noindex, nofollow"},
            )
        return web.Response(
            text=render_transcript_html(transcript),
            content_type="text/html",
            headers={"X-Robots-Tag": "noindex, nofollow"},
        )
