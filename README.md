# ER:LC Discord Integration Bot (`v0.2.0`)

A modern Discord bot for **Emergency Response: Liberty County (ER:LC)** private servers built on `discord.py >= 2.6.0` using **Discord Components V2** (`ui.LayoutView`, `ui.Container`, `ui.MediaGallery`, `ui.Section`, and persistent `ui.DynamicItem` buttons).

---

## Features

- **Components V2 Live Status Panel** — Auto-refreshes every 30 seconds in your configured status/session channel with a full-width header banner, formatted SSU start schedule, server name/owner/join code, interactive pill-style player & staff counters, queue counter, direct **Join In-Game** button, and custom footer notice.
- **Session Lifecycle Commands (`/ssv`, `/ss`, `/ssd`)** — All session cards post directly into the configured status/session channel regardless of where staff run the command:
  - `/ssv` — Opens a session startup vote card with a live progress bar and persistent **Vote** button (survives bot restarts). Automatically transitions to **Server Startup** when the configured vote threshold is reached.
  - `/ss` — Posts a **Server Startup** announcement with custom banner, server code, **Join Game** button, and role ping strip.
  - `/ssd` — Executes `:shutdown` in-game via the ER:LC API and posts a **Server Shutdown** card featuring a dedicated shutdown banner, staff mention, cached server code, and disabled **Join Game** button.
- **In-Server Setup & Customization (`/setup`, `/customize`)** — Configure allowed staff roles, status/session channel, ping roles, and ER:LC API keys through an ephemeral wizard and modal. Customize the `/ssv` vote threshold, SSU start times, footer notice, and all three banners (`Session Status`, `Server Startup`, `Server Shutdown`) anytime with `/customize`.
- **In-Game Command Relay (`;` and `/command`)** — Authorized staff can run ER:LC commands directly from Discord using either the `;` prefix (e.g., `;h Welcome to the server!`) or the `/command` slash command with or without a prefix (e.g., `/command ;h Welcome to the server!`, `/command :h Welcome to the server!`, or `/command h Welcome to the server!`).
- **Voice Channel Music Player (`/play`, `/playlist`, `/skip`, `/shuffle`, `/pause`, `/resume`, `/volume`, `/queue`, `/stop`)** — Queue individual tracks or full playlists/albums from **Apple Music**, **Spotify**, **YouTube**, or text search. Automatically posts a single live **Now Playing** embed directly in the voice channel's text chat (updating in-place when songs change or are skipped) with interactive **Pause**, **Play**, **Skip**, **Shuffle**, **Stop**, and **Volume** (`-10%`, `+10%`, and exact `%` modal) buttons, and leaves automatically when everyone leaves the voice channel.
- **Production Hardening** — Shared `aiohttp.ClientSession` with `HTTP 429` `Retry-After` backoff, short-TTL response deduplication, async atomic `guilds.json` writes, and optional Fernet encryption at rest (`CONFIG_ENCRYPTION_KEY`).

---

## Installation & Setup

1. **Install dependencies:**
   ```bash
   poetry install
   # or with pip:
   python -m pip install -e .
   ```

2. **Configure environment variables:**
   Copy `.env.example` to `.env` and fill in your Discord bot token (and an optional Fernet key to encrypt `guilds.json` credentials on disk):
   ```bash
   cp .env.example .env
   ```
   ```env
   DISCORD_TOKEN=your_discord_bot_token_here
   CONFIG_ENCRYPTION_KEY=
   ```

3. **Enable Discord Bot Intents:**
   In the [Discord Developer Portal](https://discord.com/developers/applications), enable **Message Content Intent** under **Bot -> Privileged Gateway Intents**.

4. **Start the bot:**
   ```bash
   poetry run erlc-bot
   # or:
   python bot.py
   ```

5. **Configure your Discord server:**
   - Run `/setup` in any channel (requires **Manage Server** permission).
   - Select your allowed staff roles, your status & session announcements channel, optional ping roles, and submit your **ER:LC Server API Key** and **Bot Authorization Key**.
   - Run `/customize` to configure the **Vote Threshold**, **SSU Start Times**, **Footer Notice**, and your three **1200×250 Banner URLs**.

---

## Security Best Practices

- **Never upload `.env` or `guilds.json` to cloud drives or Git repositories.** Both are excluded in `.gitignore`.
- Set `CONFIG_ENCRYPTION_KEY` in `.env` so API keys stored in `guilds.json` are encrypted at rest with Fernet (`enc:v1:...`).

---

## API Reference & License

- [Official ER:LC Private Server API Docs](https://apidocs.policeroleplay.community/)
- Licensed under the **MIT License** (`LICENSE.md`).
