# Vector — ER:LC Discord Bot

**Vector** ([vector.joeysamf.dev](https://vector.joeysamf.dev)) is an all-in-one, production-hardened Discord bot and web platform for **Emergency Response: Liberty County (ER:LC)** private servers. Built on `discord.py >= 2.6.0` with **Discord Components V2**, **SQLite persistence**, a **guided browser `/setup` wizard**, **automatic license provisioning**, and an embedded **Discord OAuth2 Web Dashboard**.

---

## Features

### ER:LC Server Management & Live Feeds
- **Components V2 Live Status Panel** — Auto-refreshes every 30 seconds in parallel across servers with header banner, SSU start schedule, server name/owner/join code, player/staff/queue counters, direct **Join In-Game** button, and custom footer notice.
- **Session Lifecycle Commands (`/ssv`, `/ss`, `/su reminder`, `/ssd`)** — Supports optional **`co_host`** mentions, persistent vote buttons surviving restarts, automatic transition to **Server Startup** when the vote threshold is met, custom banners per session state, and instant live status panel refresh.
- **In-Game Command Relay & Helpers (`;`, `/command`, `/players`, `/serverinfo`, `/erlc`)** — Run in-game commands via `;` prefix or `/command` (restricted to configurable command channels), inspect paginated live player lists (`/players [team]`) and expanded server stats (`/serverinfo`), or use quick moderation commands (`/erlc kick`, `/erlc ban`, `/erlc hint`, `/erlc modcalls`) with automatic audit logging.
- **Live ER:LC Log Feeds** — Optional background polling of ER:LC v2 **Join/Leave Logs**, **Kill Logs**, **In-Game Command Logs**, and **Mod Calls** with SQLite cursor deduplication so events are posted once without historical spam.
- **Live Stats Voice Channels** — Auto-updating Member Count and live ER:LC Join Code channels.

### Support Tickets, Transcripts & Web Dashboard
- **Components V2 Ticket System (`/ticket panel`, `/ticket close`, `/ticket add`, `/ticket remove`, `/ticket rename`, `/ticket unclaim`, `/ticket transfer`, `/escalate`)** — Custom multi-category ticket types (**General**, **Internal Affairs**, **Executive**, or your own custom categories), per-category role visibility & pings, optional **pre-open intake modal**, configurable **1-per-category vs. 1-total** open ticket limit, and a **close confirmation & reason modal**.
- **Ticket Transcripts & Attachment Archiving** — Automatically captures closed ticket history, downloads attachments locally before Discord CDN links expire, logs closure details + transcript link to your log channel, and DMs the creator. Mobile-responsive web transcript viewer at `/transcript/{id}`.
- **Scene-by-Scene Landing Page & Discord OAuth2 Web Dashboard (`vector.joeysamf.dev`)** — Built-in `aiohttp` web server (`:8787`) featuring:
  - **6-Scene Scroll-Driven Landing Page** with parallax depth, morphing ambient backdrops, interactive Setup Wizard preview, floating scene rail, and **hourly-cached live server & member counts** (`/api/stats`).
  - **Mobile-First Responsive Design** across all pages with a frosted-glass **dropdown top menu** on phones.
  - **Server Overview & Live ER:LC Telemetry** with clickable Join Code, player capacity bar, open ticket counts, and archived transcript browser.
  - **Guided Browser Setup Wizard (`/setup/{guild_id}`)** — Visual step-by-step setup with live Discord embed previews, encrypted ER:LC API key testing, direct banner & bot avatar uploads (`/upload`), and role hierarchy checks.
  - **SQLite-persisted sessions**, CSRF protection, full-text transcript search/filtering/pagination, and strict security headers (`CSP`, `X-Frame-Options: DENY`, `Referrer-Policy: no-referrer`, `X-Content-Type-Options: nosniff`).

### Staff Operations & Community Utilities
- **Staff Management (`/promote`, `/demote`, `/infraction`)** — Automated role sync, structured promotion/demotion/infraction cards, and audit logging.
- **Sticky Staff Feedback (`/staff feedback`)** — 1–5 star staff reviews with a persistent **Report as Spam** moderation button, plus a **sticky Staff Feedback embed** that automatically stays as the most recent message in its channel.
- **Auto-Roles, Reaction Roles & Welcome Messages (`/autorole`)** — Automatic join roles, interactive reaction-role panels, and customizable welcome messages.
- **Join-to-Create Mod Scenes** — Automatically creates temporary `Mod Scene N` voice channels when staff join the configured lobby VC and deletes them when empty (including startup cleanup).
- **Voice Channel Music Player (`/play`, `/playlist`, `/skip`, `/shuffle`, `/pause`, `/resume`, `/volume`, `/queue`, `/remove`, `/clear`, `/nowplaying`, `/loop`, `/stop`)** — Supports **Apple Music**, **Spotify**, **YouTube**, and text search with background track prefetching, **Loop modes** (`off` / `track` / `queue`), **paginated `/queue`**, optional **DJ roles**, and live voice controls.
- **Admin Utilities (`/setup`, `/upload`, `/purge`, `/activate`, `/license`)** — 3-tier permission model (Mods, Admins, Mod Managers), direct device image uploads with SSRF protection, and bulk message purging.

### Automatic Licensing & Owner Control Plane (`/admin`)
- **Automatic License Key Generation on `/setup`** — New servers can run `/setup` (or click the direct setup link sent in the server-join welcome DM). Finishing web setup automatically generates a dedicated hosted license key and activates the bot immediately—no manual key requests required.
- **Clean Auto-Key Cleanup on Bot Removal** — If a server removes Vector, its active auto-generated key is automatically cleaned up without blacklisting the server, so re-inviting later works seamlessly.
- **Owner Control Plane (`/admin`)** — Owner-only web panel for issuing/suspending/revoking/deleting keys, tracking command usage & online instances, inspecting/editing encrypted `GuildConfig` snapshots, toggling per-key/per-server feature access, and queuing/sending server-owner update notices (`/admin/updates`).

### Production Hardening
- **SQLite (`data/bot.db`)** persistence for guild configs (auto-migrating legacy `guilds.json`), dashboard sessions, transcript search index, licensing, and ER:LC log cursors.
- **Soft-Delete Recovery** — Accidentally kicking the bot preserves server configuration for 7 days and automatically restores it if re-invited.
- **Smart Command Sync** — Hashes the command tree and only calls Discord's global sync when commands actually change (or when `SYNC_COMMANDS_ON_STARTUP=1`).
- **Global Error Handler, Rate-Limit Backoff & Fernet Encryption** — Clean ephemeral error responses, shared `aiohttp` sessions with `429 Retry-After` handling, and Fernet encryption at rest (`CONFIG_ENCRYPTION_KEY`).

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
   Fill in `DISCORD_TOKEN`, `CONFIG_ENCRYPTION_KEY`, and (for the web dashboard) `DISCORD_CLIENT_SECRET`, `DASHBOARD_BASE_URL` (e.g. `https://vector.joeysamf.dev`), and `DASHBOARD_SESSION_SECRET`.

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

## Links & License

- **Website & Dashboard:** [vector.joeysamf.dev](https://vector.joeysamf.dev)
- **GitHub Repository:** [github.com/Joeysamf/Vector](https://github.com/Joeysamf/Vector)
- **ER:LC API Docs:** [apidocs.policeroleplay.community](https://apidocs.policeroleplay.community/)
- Licensed under the **MIT License** (`LICENSE.md`).
