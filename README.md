# Vector — ER:LC Discord Bot

**Vector** ([vector.joeysamf.dev](https://vector.joeysamf.dev)) is an all-in-one, production-hardened Discord bot and web platform for **Emergency Response: Liberty County (ER:LC)** private servers. Built on `discord.py >= 2.6.0` with **Discord Components V2**, **SQLite persistence**, a **guided browser `/setup` wizard**, **automatic license provisioning**, and an embedded **Discord OAuth2 Web Dashboard**.

---

## Features

### ER:LC Server Management & Live Feeds
- **Components V2 Live Status Panel** — Auto-refreshes every 30 seconds in parallel across servers with header banner, SSU start schedule, server name/owner/join code, player/staff/queue counters, direct **Join In-Game** button, and custom footer notice. Batches status + log feeds in a single ER:LC v2 request when both are enabled.
- **Session Lifecycle Commands (`/ssv`, `/ss`, `/su reminder`, `/su stats`, `/ssd`)** — Supports optional **`co_host`** mentions, persistent vote buttons surviving restarts, automatic transition to **Server Startup** when the vote threshold is met, host leaderboard stats (`/su stats`), custom banners per session state, and instant live status panel refresh.
- **In-Game Command Relay & Helpers (`;`, `/command`, `/players`, `/serverinfo`, `/erlc`, `/roblox`, `/bolo`)** — Run in-game commands via `;` prefix or `/command` (restricted to configurable command channels), inspect live players (`/players [team]`), vehicles (`/erlc vehicles`), and bans (`/erlc bans`), or use quick moderation commands with live online-player autocomplete (`/erlc kick`, `/erlc ban`, `/erlc unban`, `/erlc pm`, `/erlc hint`, `/erlc announce`, `/erlc modcalls`). Includes **Roblox account linking** (`/roblox link`, `/roblox unlink`, `/roblox whois`) and a **BOLO watchlist** (`/bolo add`, `/bolo remove`, `/bolo list`) that alerts when watched players join.
- **Live ER:LC Log Feeds & Risk Alerts** — Background polling of ER:LC v2 **Join/Leave Logs**, **Kill Logs**, **In-Game Command Logs**, and **Mod Calls** with SQLite cursor deduplication, BOLO join alerts, and high-risk in-game command alerts (`:ban`, `:kick`, `:shutdown`, `:kill`, `:m`, `:h`).
- **Live Stats Voice Channels** — Auto-updating Member Count and live ER:LC Join Code channels.

### Support Tickets, Transcripts & Web Dashboard
- **Components V2 Ticket System (`/ticket panel`, `/ticket close`, `/ticket add`, `/ticket remove`, `/ticket rename`, `/ticket unclaim`, `/ticket transfer`, `/ticket blacklist`, `/ticket unblacklist`, `/escalate`)** — Custom multi-category ticket types (**General**, **Internal Affairs**, **Executive**, or your own custom categories), per-category role visibility & pings, ticket blacklist enforcement, optional **pre-open intake modal** (auto-prefilling linked Roblox usernames), configurable **1-per-category vs. 1-total** open ticket limit, **stale ticket auto-close**, and a **close confirmation & reason modal**.
- **Rich Ticket Transcripts, SLA Metrics & FTS5 Search** — Automatically captures closed ticket history with reply references, full Discord markdown rendering (code blocks, inline code, quotes, mentions, timestamps), local attachment archiving, first-response & resolution SLA metrics, and fast SQLite FTS5 full-text search in the web dashboard (`/transcript/{id}`).
- **Scene-by-Scene Landing Page & Discord OAuth2 Web Dashboard (`vector.joeysamf.dev`)** — Built-in `aiohttp` web server (`:8787`) featuring:
  - **6-Scene Scroll-Driven Landing Page** with parallax depth, morphing ambient backdrops, interactive Setup Wizard preview, floating scene rail, and **hourly-cached live server & member counts** (`/api/stats`).
  - **Mobile-First Responsive Design** across all pages with a frosted-glass **dropdown top menu** on phones.
  - **Server Overview, Staff Ops & Live ER:LC Telemetry** with clickable Join Code, player capacity bar, open ticket counts across custom categories, archived transcript browser, active shifts, 7-day shift leaderboard, infraction counts, and ticket SLA metrics.
  - **Guided Browser Setup Wizard (`/setup/{guild_id}`)** — Visual step-by-step setup with live Discord embed previews, encrypted ER:LC API key testing, direct banner & bot avatar uploads (`/upload`), and role hierarchy checks.
  - **SQLite-persisted sessions** with periodic expiry pruning, CSRF protection, `/health` & owner-only `/health/details` diagnostics, and strict security headers (`CSP`, `X-Frame-Options: DENY`, `Referrer-Policy: no-referrer`, `X-Content-Type-Options: nosniff`).

### Staff Operations & Community Utilities
- **Interactive Staff Shifts (`/shift manage`, `/shift active`, `/shift leaderboard`, `/shift quota`)** — Single Melonly-style `/shift manage` control panel with live On-Duty / On-Break / Offline status, persistent **Start Shift**, **Take Break**, **Resume Shift**, **End Shift**, and **Refresh** buttons, total shift & break times, weekly Activity Quota `% ✅`, recent shifts history, and optional shift log channel announcements.
- **Staff LOA Requests (`/loa request`, `/loa list`, `/loa cancel`)** — Leave-of-absence workflow with persistent **Approve / Deny** buttons for admins, automatic `[LOA]` nickname prefixing, and DM notifications.
- **Staff Management (`/promote`, `/demote`, `/infraction`)** — Automated role sync, structured promotion/demotion/infraction cards, and audit logging.
- **Sticky Staff Feedback (`/staff feedback`)** — 1–5 star staff reviews with a persistent **Report as Spam** moderation button, plus a burst-debounced **sticky Staff Feedback embed** that automatically stays as the most recent message in its channel.
- **Auto-Roles, Reaction Roles & Welcome Messages (`/autorole`)** — Automatic join roles, interactive reaction-role panels, and customizable welcome messages.
- **Join-to-Create Mod Scenes** — Automatically creates temporary `Mod Scene N` voice channels when staff join the configured lobby VC and deletes them when empty (including startup cleanup).
- **Voice Channel Music Player (`/play`, `/playlist`, `/savedplaylist`, `/replay`, `/247`, `/skip`, `/shuffle`, `/pause`, `/resume`, `/volume`, `/queue`, `/remove`, `/clear`, `/nowplaying`, `/loop`, `/stop`)** — Supports **Apple Music**, **Spotify**, **YouTube** (with optional `YTDLP_COOKIES_FILE`), and text search with background track prefetching, saved server playlists, **24/7 mode**, track replay, **Loop modes** (`off` / `track` / `queue`), **paginated `/queue`**, optional **DJ roles**, and live voice controls.
- **Admin Utilities (`/setup`, `/upload`, `/purge`, `/activate`, `/license`)** — 3-tier permission model (Mods, Admins, Mod Managers), direct device image uploads with SSRF protection, and bulk message purging.

### Automatic Licensing & Owner Control Plane (`/admin`)
- **Automatic License Key Generation on `/setup`** — New servers can run `/setup` (or click the direct setup link sent in the server-join welcome DM). Finishing web setup automatically generates a dedicated hosted license key and activates the bot immediately—no manual key requests required.
- **Clean Auto-Key Cleanup on Bot Removal** — If a server removes Vector, its active auto-generated key is automatically cleaned up without blacklisting the server, so re-inviting later works seamlessly.
- **Owner Control Plane (`/admin`)** — Owner-only web panel for issuing/suspending/revoking/deleting keys, tracking command usage & online instances, inspecting/editing encrypted `GuildConfig` snapshots, toggling per-key/per-server feature access, and queuing/sending server-owner update notices (`/admin/updates`).

### Production Hardening
- **SQLite (`data/bot.db`)** persistence for guild configs (auto-migrating legacy `guilds.json`), dashboard sessions, FTS5 transcript search index, shifts, LOAs, BOLOs, Roblox links, saved playlists, licensing, and ER:LC log cursors.
- **Soft-Delete Recovery** — Accidentally kicking the bot preserves server configuration for 7 days and automatically restores it if re-invited.
- **Smart Command Sync & Panel Fingerprinting** — Hashes the command tree to skip redundant global syncs, and skips unchanged periodic panel edits.
- **Global Error Handler, Webhook Alerts, Rate-Limit Backoff & Fernet Encryption** — Clean ephemeral error responses with optional `ERROR_WEBHOOK_URL` alerts, shared `aiohttp` sessions with `429 Retry-After` handling, and Fernet encryption at rest (`CONFIG_ENCRYPTION_KEY`).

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
