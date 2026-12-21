# ER:LC Discord Integration Bot (`v0.3.0`)

A modern, production-hardened Discord bot for **Emergency Response: Liberty County (ER:LC)** private servers built on `discord.py >= 2.6.0` using **Discord Components V2** (`ui.LayoutView`, `ui.Container`, `ui.MediaGallery`, `ui.Section`, persistent `ui.DynamicItem` controls), **SQLite persistence**, and an embedded **Discord OAuth2 Web Dashboard**.

---

## Features

### ER:LC Server Management & Live Feeds
- **Components V2 Live Status Panel** — Auto-refreshes every 30 seconds in parallel across servers with header banner, SSU start schedule, server name/owner/join code, player/staff/queue counters, direct **Join In-Game** button, and custom footer notice.
- **Session Lifecycle Commands (`/ssv`, `/ss`, `/ssd`)** — Supports optional **`co_host`** mentions on `/ssv` and `/ss`, persistent vote buttons surviving restarts, automatic transition to **Server Startup** when the vote threshold is met, and immediate live status panel refresh on `/ss` and `/ssd`.
- **In-Game Command Relay & Helpers (`;`, `/command`, `/players`, `/serverinfo`, `/erlc`)** — Run in-game commands via `;` prefix or `/command` (restricted to configurable command channels), inspect paginated live player lists (`/players [team]`) and expanded server stats (`/serverinfo`), or use quick moderation commands (`/erlc kick`, `/erlc ban`, `/erlc hint`, `/erlc modcalls`) with automatic audit logging.
- **Live ER:LC Log Feeds** — Optional background polling of ER:LC v2 **Join/Leave Logs**, **Kill Logs**, **In-Game Command Logs**, and **Mod Calls** with SQLite cursor deduplication so events are posted once without historical spam.

### Support Tickets & Web Dashboard
- **Components V2 Ticket System (`/ticket panel`, `/ticket close`, `/ticket add`, `/ticket remove`, `/ticket rename`, `/ticket unclaim`, `/ticket transfer`)** — Per-category role visibility & pings (**General**, **Internal Affairs**, **Executive**), optional **pre-open intake modal** (Roblox username, subject, details), configurable **1-per-category vs. 1-total** open ticket limit, and a **close confirmation & reason modal** to prevent accidental closures.
- **Ticket Transcripts & Attachment Archiving** — Automatically captures closed ticket history, downloads attachments locally before Discord CDN links expire, logs closure details + transcript link to your log channel, and DMs the creator.
- **Discord OAuth2 Web Dashboard** — Built-in `aiohttp` web server (`:8787`) featuring:
  - Authenticated `/transcript/{id}` & archived attachment endpoints (redirects logged-out users through Discord OAuth2 and verifies live guild/category permissions; supports explicit HMAC `?share=` links).
  - SQLite-persisted sessions, CSRF protection, and security headers (`CSP`, `X-Frame-Options: DENY`, `Referrer-Policy: no-referrer`, `X-Content-Type-Options: nosniff`).
  - Full-text transcript search, category filtering, and pagination backed by SQLite indexing.
  - Live ER:LC server status overview and an in-browser **Server Configuration & Banner Editor** for admins.

### Staff Operations & Community Utilities
- **Staff Shift & Activity Tracking (`/shift start`, `/shift end`, `/shift status`, `/shift active`, `/shift leaderboard`)** — Persistent SQLite shift tracking with 7-day, 30-day, and all-time leaderboards plus shift log embeds.
- **Staff Feedback (`/staff feedback`, `/staff panel`)** — 1–5 star staff reviews with persistent **Report as Spam** moderation button.
- **Join-to-Create Mod Scenes** — Automatically creates temporary `Mod Scene N` voice channels when staff join the configured lobby VC and deletes them when empty (including startup cleanup).
- **Voice Channel Music Player (`/play`, `/playlist`, `/skip`, `/shuffle`, `/pause`, `/resume`, `/volume`, `/queue`, `/remove`, `/clear`, `/nowplaying`, `/loop`, `/stop`)** — Supports **Apple Music**, **Spotify**, **YouTube**, and text search with background track prefetching, **Loop modes** (`off` / `track` / `queue`), **paginated `/queue`**, optional **DJ roles**, and live voice channel controls.
- **In-Server Setup & Customization (`/setup`, `/customize`, `/purge`, `/activate`, `/license`)** — Ephemeral multi-page setup wizard (staff roles, channels, command channel restrictions, ticket roles, DJ roles, ER:LC live log feeds, shift logs), per-server bot nickname/avatar customization with SSRF protection, and license key activation.
- **License Key & Owner Control Plane (`/admin`)** — Keeps the codebase 100% open source while gating hosted Discord servers (`/activate <key>`) and self-hosted instances (`BOT_LICENSE_KEY` + HTTPS heartbeat). Includes an owner-only `/admin` web panel for issuing/suspending/revoking/deleting keys, tracking command usage & online instances, inspecting/editing full encrypted `GuildConfig` snapshots, and toggling per-key/per-server feature access.

### Production Hardening
- **SQLite (`data/bot.db`)** persistence for guild configs (auto-migrating legacy `guilds.json`), dashboard sessions, transcript search index, staff shifts, and ER:LC log cursors.
- **Soft-Delete Recovery** — Accidentally kicking the bot preserves server configuration for 7 days and automatically restores it if re-invited.
- **Smart Command Sync** — Hashes the command tree and only calls Discord's global sync when commands actually change (or when `SYNC_COMMANDS_ON_STARTUP=1`).
- **Global Error Handler, Rate-Limit Backoff & Fernet Encryption** — Clean ephemeral error responses, shared `aiohttp` sessions with `429 Retry-After` handling, and optional Fernet encryption at rest (`CONFIG_ENCRYPTION_KEY`).

---

## Installation & Setup

### Option 1: Local Python / Poetry
1. **Install dependencies:**
   ```bash
   poetry install
   # or with pip:
   python -m pip install -e .
   ```

2. **Configure environment variables:**
   ```bash
   cp .env.example .env
   ```
   Fill in `DISCORD_TOKEN`, `CONFIG_ENCRYPTION_KEY`, and (for the web dashboard) `DISCORD_CLIENT_SECRET`, `DASHBOARD_BASE_URL`, and `DASHBOARD_SESSION_SECRET`.

3. **Enable Discord Bot Intents:**
   In the [Discord Developer Portal](https://discord.com/developers/applications), enable **Message Content Intent** and **Server Members Intent** under **Bot → Privileged Gateway Intents**. For the web dashboard, add `<DASHBOARD_BASE_URL>/auth/callback` under **OAuth2 → Redirects**.

4. **Start the bot:**
   ```bash
   poetry run erlc-bot
   # or:
   python bot.py
   ```

### Option 2: Docker Compose
```bash
cp .env.example .env
touch guilds.json
mkdir -p data
docker compose up -d --build
```
The dashboard exposes a healthcheck endpoint at `http://localhost:8787/health`.

---

## Development & Testing

```bash
poetry run ruff check erlc_bot tests
poetry run mypy erlc_bot
poetry run pytest -v
```

---

## Security Best Practices

- **Never commit `.env`, `guilds.json`, or `data/` to Git.** All are excluded in `.gitignore`.
- Set `CONFIG_ENCRYPTION_KEY` in `.env` so ER:LC API keys are encrypted at rest with Fernet (`enc:v1:...`).
- Set a strong random `DASHBOARD_SESSION_SECRET` and serve the dashboard behind HTTPS (e.g., Caddy / Nginx / Cloudflare Tunnel) so session cookies use the `Secure` flag.

---

## API Reference & License

- [Official ER:LC Private Server API Docs](https://apidocs.policeroleplay.community/)
- Licensed under the **MIT License** (`LICENSE.md`).
