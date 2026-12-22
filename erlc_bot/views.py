from __future__ import annotations

import asyncio
import ipaddress
import logging
import os
import re
import socket
import time
from collections.abc import Callable
from typing import TYPE_CHECKING, Any
from urllib.parse import urljoin, urlparse

import aiohttp
import discord
from discord import ui

from erlc_bot.config import (
    ALL_SETUP_FEATURES,
    DEFAULT_STATUS_FOOTER,
    GuildConfig,
    get_global_erlc_authorization,
)
from erlc_bot.emojis import btn_emoji, em
from erlc_bot.erlc_api import ERLC_GAME_ICON_URL, STAFF_PERMISSIONS, build_join_url
from erlc_bot.tickets import TICKET_CATEGORIES, get_guild_ticket_categories, sanitize_username
from erlc_bot.uploads import save_uploaded_attachment
from erlc_bot.utils import is_bot_owner, is_valid_http_url

if TYPE_CHECKING:
    from erlc_bot.main import ErlcBot

logger = logging.getLogger(__name__)

# Sleek dark-orange & slate palette matching modern ER:LC Components V2 status panels
STATUS_ACCENT_COLOUR = discord.Colour.from_rgb(235, 88, 22)
SESSION_OPEN_COLOUR = discord.Colour.from_rgb(43, 45, 49)
SESSION_VOTE_COLOUR = discord.Colour.from_rgb(241, 196, 15)
SESSION_REMINDER_COLOUR = discord.Colour.from_rgb(235, 88, 22)
SESSION_ENDED_COLOUR = discord.Colour.from_rgb(43, 45, 49)
MIN_SERVER_MAX_PLAYERS = 60
MAX_BOT_AVATAR_BYTES = 8 * 1024 * 1024

UPLOAD_SLOT_CONFIG_ATTR: dict[str, str] = {
    "status_banner": "status_banner_url",
    "vote_banner": "vote_banner_url",
    "session_banner": "session_banner_url",
    "shutdown_banner": "shutdown_banner_url",
    "reminder_banner": "reminder_banner_url",
    "ticket_banner": "ticket_banner_url",
    "ticket_logo": "ticket_logo_url",
    "bot_avatar": "bot_avatar_url",
}

UPLOAD_SLOT_LABELS: dict[str, str] = {
    "status_banner": "Status Banner",
    "vote_banner": "Vote Banner",
    "session_banner": "Session Startup Banner",
    "shutdown_banner": "Shutdown Banner",
    "reminder_banner": "SSU Reminder Banner",
    "ticket_banner": "Ticket Banner",
    "ticket_logo": "Ticket Logo",
    "bot_avatar": "Bot Profile Picture",
}

SETUP_FEATURE_META: dict[str, tuple[str, str, str]] = {
    "erlc": (
        "ER:LC Integration & Live Status",
        "🎮",
        "API server key, status/session channel, command logs, live ER:LC feeds",
    ),
    "sessions": (
        "Session Hosting & SSU Reminders",
        "📢",
        "Ping roles, vote threshold, SSU schedule, session/vote/shutdown/reminder banners",
    ),
    "tickets": (
        "Support Tickets",
        "🎫",
        "Ticket category, custom ticket types & roles, options, banner & logo",
    ),
    "music": (
        "VC Music Player",
        "🎵",
        "DJ roles allowed to control voice music playback",
    ),
    "staff_management": (
        "Staff Promotions, Demotions & Infractions",
        "⚖️",
        "Promotions/demotions log channel and infractions log channel",
    ),
    "feedback": (
        "Staff Feedback",
        "💬",
        "Staff feedback channel for community reviews",
    ),
    "mod_scenes": (
        "Mod Scenes",
        "🎙️",
        "Join-to-create Mod Scene lobby voice channel",
    ),
    "autoroles": (
        "Auto-Roles & Reaction Roles",
        "🏷️",
        "Join auto-roles, reaction-role channel, embed & emoji→role mappings",
    ),
    "welcome": (
        "Welcome Messages",
        "👋",
        "Welcome channel and optional custom welcome message",
    ),
    "stats_channels": (
        "Live Stats Channels",
        "📊",
        "Member count channel and in-game join code channel",
    ),
    "branding": (
        "Bot Profile & Server Branding",
        "🤖",
        "Bot server nickname, profile picture (URL or upload), footer text",
    ),
}


def get_upload_public_base_url() -> str | None:
    """Return ``DASHBOARD_PUBLIC_URL`` if configured for permanent ``/uploads/...`` links."""
    return os.getenv("DASHBOARD_PUBLIC_URL", "").strip() or None


async def apply_uploaded_image_to_config(
    bot: ErlcBot,
    guild: discord.Guild,
    config: GuildConfig,
    slot: str,
    url: str,
    raw_bytes: bytes,
    *,
    actor_label: str = "staff",
) -> tuple[bool, str]:
    """Apply a saved upload to ``GuildConfig`` (and Discord avatar for ``bot_avatar``)."""
    attr = UPLOAD_SLOT_CONFIG_ATTR.get(slot)
    if attr is None:
        return (False, f"Unsupported upload slot: `{slot}`.")

    slot_label = UPLOAD_SLOT_LABELS.get(slot, slot)
    if slot == "bot_avatar":
        bot_member = getattr(guild, "me", None)
        if bot_member is None:
            return (False, "Could not find the bot member in this server.")
        try:
            await bot_member.edit(
                avatar=raw_bytes,
                reason=f"Bot profile picture uploaded by {actor_label}",
            )
        except discord.Forbidden:
            return (
                False,
                "I don't have permission to update my server profile picture here.",
            )
        except discord.HTTPException as exc:
            return (
                False,
                f"Discord rejected the avatar upload ({exc.status}): "
                "make sure the image is a valid PNG/JPG/GIF/WebP and wait a moment if rate-limited.",
            )
        config.bot_avatar_url = url or None
        await bot.config_store.set_async(guild.id, config)
        return (
            True,
            f"{em('checkmark', '✅')} Updated **{slot_label}** for this server!",
        )

    setattr(config, attr, url or None)
    await bot.config_store.set_async(guild.id, config)
    if hasattr(bot, "refresh_guild_embeds"):
        await bot.refresh_guild_embeds(guild.id, config)
    return (
        True,
        f"{em('checkmark', '✅')} Uploaded **{slot_label}** and refreshed server embeds!",
    )


async def prompt_direct_photo_upload(
    bot: ErlcBot,
    interaction: discord.Interaction,
    guild: discord.Guild,
    config: GuildConfig,
    slot: str,
    *,
    on_saved: Callable[[str], None] | None = None,
    timeout: float = 60.0,
) -> str | None:
    """Prompt the user to drop an image attachment in chat within ``timeout`` seconds."""
    channel = interaction.channel
    if channel is None:
        msg = "Cannot listen for photo uploads outside a channel."
        if interaction.response.is_done():
            await interaction.followup.send(msg, ephemeral=True)
        else:
            await interaction.response.send_message(msg, ephemeral=True)
        return None

    slot_label = UPLOAD_SLOT_LABELS.get(slot, slot)
    prompt_text = (
        f"📤 **Direct Upload — {slot_label}**\n"
        f"Drop an image attachment in this channel within **{int(timeout)} seconds** "
        "(PNG, JPG, GIF, or WebP, max 8 MB). I will save it and clean up your message automatically."
    )
    if interaction.response.is_done():
        await interaction.followup.send(prompt_text, ephemeral=True)
    else:
        await interaction.response.send_message(prompt_text, ephemeral=True)

    user_id = interaction.user.id
    channel_id = getattr(channel, "id", None)

    def _check(message: discord.Message) -> bool:
        return (
            message.author.id == user_id
            and getattr(message.channel, "id", None) == channel_id
            and bool(message.attachments)
        )

    try:
        upload_msg = await bot.wait_for("message", check=_check, timeout=timeout)
    except asyncio.TimeoutError:
        await interaction.followup.send(
            f"⏳ Timed out waiting for your **{slot_label}** image upload. Click the button again whenever you're ready.",
            ephemeral=True,
        )
        return None

    attachment = upload_msg.attachments[0]
    try:
        url, raw_bytes = await save_uploaded_attachment(
            attachment,
            guild.id,
            slot,
            public_base_url=get_upload_public_base_url(),
        )
    except ValueError as exc:
        await interaction.followup.send(
            f"{em('failure', '❌')} {exc}",
            ephemeral=True,
        )
        return None
    except Exception as exc:
        logger.warning("Failed saving direct photo upload in guild %s: %s", guild.id, exc)
        await interaction.followup.send(
            f"{em('failure', '❌')} Could not read that uploaded image. Please try again.",
            ephemeral=True,
        )
        return None

    try:
        await upload_msg.delete()
    except (discord.Forbidden, discord.HTTPException, discord.NotFound):
        pass

    ok, feedback = await apply_uploaded_image_to_config(
        bot,
        guild,
        config,
        slot,
        url,
        raw_bytes,
        actor_label=str(interaction.user),
    )
    if not ok:
        await interaction.followup.send(
            f"{em('failure', '❌')} {feedback}",
            ephemeral=True,
        )
        return None

    if on_saved is not None:
        on_saved(url)

    await interaction.followup.send(feedback, ephemeral=True)
    return url

# Match common time patterns like "3:00 PM" or "15:00" and wrap in inline code pills
_TIME_TOKEN_RE = re.compile(r"(?<!`)(\b\d{1,2}:\d{2}(?:\s?[AP]M)?\b)(?!`)", re.IGNORECASE)


def _is_public_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    return not (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )


async def _is_safe_public_url(url: str) -> bool:
    """Validate that a URL uses http(s) and resolves only to public IP addresses."""
    if not is_valid_http_url(url):
        return False
    parsed = urlparse(url.strip())
    host = (parsed.hostname or "").strip().lower()
    if not host or host in {"localhost", "localhost.localdomain"} or host.endswith(".local"):
        return False

    try:
        ip = ipaddress.ip_address(host)
        return _is_public_ip(ip)
    except ValueError:
        pass

    try:
        infos = await asyncio.to_thread(socket.getaddrinfo, host, None, type=socket.SOCK_STREAM)
    except OSError:
        return False
    if not infos:
        return False
    for info in infos:
        raw_ip = info[4][0]
        try:
            if not _is_public_ip(ipaddress.ip_address(raw_ip)):
                return False
        except ValueError:
            return False
    return True


def _is_supported_image_bytes(data: bytes) -> bool:
    return (
        data.startswith(b"\x89PNG\r\n\x1a\n")
        or data.startswith(b"\xff\xd8\xff")
        or data.startswith((b"GIF87a", b"GIF89a"))
        or (len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP")
    )


async def fetch_avatar_image_bytes(url: str) -> bytes:
    """Download and validate a public PNG/JPEG/GIF/WebP image up to 8 MB."""
    current_url = url.strip()
    timeout = aiohttp.ClientTimeout(total=15)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        for _ in range(4):
            if not await _is_safe_public_url(current_url):
                raise ValueError("Avatar URL must be a public `http://` or `https://` image link.")
            try:
                async with session.get(current_url, allow_redirects=False) as resp:
                    if resp.status in {301, 302, 303, 307, 308}:
                        location = resp.headers.get("Location")
                        if not location:
                            raise ValueError("Avatar URL redirected without a target.")
                        current_url = urljoin(current_url, location)
                        continue
                    if resp.status != 200:
                        raise ValueError(f"Could not download avatar image (HTTP {resp.status}).")
                    content_length = resp.headers.get("Content-Length")
                    if content_length and content_length.isdigit() and int(content_length) > MAX_BOT_AVATAR_BYTES:
                        raise ValueError("Avatar image is too large (max 8 MB).")

                    chunks: list[bytes] = []
                    total = 0
                    async for chunk in resp.content.iter_chunked(65536):
                        total += len(chunk)
                        if total > MAX_BOT_AVATAR_BYTES:
                            raise ValueError("Avatar image is too large (max 8 MB).")
                        chunks.append(chunk)
                    data = b"".join(chunks)
            except ValueError:
                raise
            except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                raise ValueError("Could not reach that avatar image URL. Please try again.") from exc

            if not data or not _is_supported_image_bytes(data):
                raise ValueError(
                    "URL did not return a valid PNG, JPG, GIF, or WebP image. Use a direct image link."
                )
            return data

    raise ValueError("Avatar URL had too many redirects.")


def _format_schedule_line(line: str) -> str:
    cleaned = line.strip()
    if cleaned.startswith(">"):
        cleaned = cleaned[1:].strip()
    if ":" in cleaned:
        label, rest = cleaned.split(":", 1)
        if not label.startswith("**"):
            label = f"**{label.strip()}:**"
        else:
            label = f"{label.strip()}:"
        rest_formatted = _TIME_TOKEN_RE.sub(r"`\1`", rest.strip())
        return f"> {label} {rest_formatted}"
    formatted = _TIME_TOKEN_RE.sub(r'`\1`', cleaned)
    return f"> {formatted}"


def _progress_bar(current: int, total: int, width: int = 10) -> str:
    if total <= 0:
        return "░" * width
    ratio = min(max(current / total, 0.0), 1.0)
    filled = round(ratio * width)
    return "█" * filled + "░" * (width - filled)


def count_staff_players(data: dict[str, Any]) -> int:
    players = data.get("Players", [])
    if not isinstance(players, list):
        return 0
    return sum(
        1
        for player in players
        if isinstance(player, dict) and player.get("Permission") in STAFF_PERMISSIONS
    )


class ServerStatusView(ui.LayoutView):
    """Discord Components V2 live status card styled after modern ER:LC session panels."""

    def __init__(
        self,
        data: dict[str, Any],
        owner_name: str,
        config: GuildConfig,
        refresh_interval: int = 30,
    ) -> None:
        super().__init__(timeout=None)

        server_name = str(data.get("Name") or config.server_name or "ER:LC Server")
        current_players = data.get("CurrentPlayers", 0)
        raw_max_players = data.get("MaxPlayers")
        max_players = (
            raw_max_players
            if isinstance(raw_max_players, int)
            and not isinstance(raw_max_players, bool)
            and raw_max_players >= MIN_SERVER_MAX_PLAYERS
            else MIN_SERVER_MAX_PLAYERS
        )
        queue = data.get("Queue", [])
        queue_count = len(queue) if isinstance(queue, list) else 0
        join_key = data.get("JoinKey")
        valid_join = (
            isinstance(join_key, str)
            and bool(join_key.strip())
            and join_key != "Unavailable"
        )
        staff_count = count_staff_players(data)
        next_refresh_ts = int(time.time()) + refresh_interval
        icon_url = (
            str(config.game_icon_url)
            if is_valid_http_url(config.game_icon_url)
            else ERLC_GAME_ICON_URL
        )

        children: list[ui.Item[Any]] = []

        # 1. Top Banner (MediaGallery) or compact header fallback
        if is_valid_http_url(config.status_banner_url):
            children.append(
                ui.MediaGallery(
                    discord.MediaGalleryItem(str(config.status_banner_url))
                )
            )
        else:
            children.append(
                ui.Section(
                    ui.TextDisplay(
                        f"## {server_name}\n"
                        "-# Live ER:LC Private Server Status"
                    ),
                    accessory=ui.Thumbnail(icon_url),
                )
            )

        # 2. Optional SSU Start Times block with quoted schedule lines & inline time badges
        if config.schedule_text:
            schedule_lines = "\n".join(
                _format_schedule_line(line)
                for line in config.schedule_text.splitlines()
                if line.strip()
            )
            if schedule_lines:
                children.append(
                    ui.TextDisplay(f"🔔 **SSU Start Times:**\n{schedule_lines}")
                )
                children.append(
                    ui.Separator(visible=False, spacing=discord.SeparatorSpacing.small)
                )

        # 3. Server Information block with quoted metadata rows
        code_display = f"{join_key}" if valid_join else "Unavailable"
        children.append(
            ui.TextDisplay(
                "🌐 **Server Information:**\n"
                f"> **Server Name:** {server_name}\n"
                f"> **Server Owner:** {owner_name}\n"
                f"> **Server Code:** {code_display}"
            )
        )

        children.append(
            ui.Separator(visible=True, spacing=discord.SeparatorSpacing.large)
        )

        # 4. Interactive / Pill-Badge Metric Sections
        children.append(
            ui.Section(
                ui.TextDisplay(
                    f"{em('holdinghands', '👥')} **Player Count:**\n"
                    f"-# Refreshes in: <t:{next_refresh_ts}:R>"
                ),
                accessory=ui.Button(
                    label=f"{current_players} / {max_players} Players"[:80],
                    emoji=btn_emoji("holdinghands", "👥"),
                    style=discord.ButtonStyle.secondary,
                    disabled=True,
                    custom_id="erlc:status:players",
                ),
            )
        )

        children.append(
            ui.Section(
                ui.TextDisplay(
                    "🛡️ **Staff In-Game:**\n"
                    "-# Mods, Admins, and other Staff."
                ),
                accessory=ui.Button(
                    label=f"{staff_count} Staff Online"[:80],
                    emoji="🛡️",
                    style=discord.ButtonStyle.secondary,
                    disabled=True,
                    custom_id="erlc:status:staff",
                ),
            )
        )

        join_button: ui.Button[Any]
        if valid_join:
            join_button = ui.Button(
                label="Join In-Game",
                emoji="➡️",
                style=discord.ButtonStyle.link,
                url=build_join_url(str(join_key)),
            )
        else:
            join_button = ui.Button(
                label="Join Unavailable",
                emoji=btn_emoji("nowifi", None),
                style=discord.ButtonStyle.secondary,
                disabled=True,
                custom_id="erlc:status:join_unavailable",
            )

        join_prefix = "🟢" if valid_join else em("nowifi", "🟢")
        children.append(
            ui.Section(
                ui.TextDisplay(
                    f"{join_prefix} **Join In-Game:**\n"
                    f"-# Current Queue: {queue_count} Players"
                ),
                accessory=join_button,
            )
        )

        # 5. Footer Disclaimer Notice
        children.append(
            ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small)
        )
        footer_text = config.status_footer_text or DEFAULT_STATUS_FOOTER
        children.append(ui.TextDisplay(f"-# 🛡️ {footer_text}"))

        self.add_item(
            ui.Container(*children, accent_colour=STATUS_ACCENT_COLOUR)
        )


class VoteButton(
    ui.DynamicItem[ui.Button],
    template=r"erlc:vote:(?P<guild_id>\d+)",
):
    """Persistent button for session startup votes inside Components V2 cards."""

    def __init__(self, guild_id: int, votes: int = 0, threshold: int = 15) -> None:
        super().__init__(
            ui.Button(
                label=f"Vote ({votes} / {threshold})"[:80],
                emoji=btn_emoji("thumbsup", "✅"),
                style=discord.ButtonStyle.success,
                custom_id=f"erlc:vote:{guild_id}",
            )
        )
        self.guild_id = guild_id

    @classmethod
    async def from_custom_id(  # type: ignore[override]
        cls,
        interaction: discord.Interaction,
        item: ui.Button[Any],
        match: re.Match[str],
    ) -> VoteButton:
        return cls(guild_id=int(match["guild_id"]))

    async def callback(self, interaction: discord.Interaction) -> None:
        bot: ErlcBot = interaction.client  # type: ignore[assignment]
        license_gate = getattr(bot, "license", None)
        if license_gate is not None and not is_bot_owner(interaction.user, bot):
            decision = license_gate.check_guild_access(self.guild_id, feature="sessions")
            if not decision.allowed:
                await interaction.response.send_message(decision.reason, ephemeral=True)
                return
        await bot.handle_vote_interaction(interaction, self.guild_id)


class UpdateDmOptOutButton(
    ui.DynamicItem[ui.Button],
    template=r"erlc:updates:optout:(?P<action>off|on)",
):
    """Persistent button allowing server owners to opt out of (or re-enable) update DMs."""

    def __init__(self, *, opted_out: bool = False) -> None:
        self.opted_out = opted_out
        self.action = "on" if opted_out else "off"
        super().__init__(
            ui.Button(
                label="Re-enable Update DMs" if opted_out else "Opt Out of Update DMs",
                emoji="🔔" if opted_out else "🔕",
                style=(
                    discord.ButtonStyle.success
                    if opted_out
                    else discord.ButtonStyle.secondary
                ),
                custom_id=f"erlc:updates:optout:{self.action}",
            )
        )

    @classmethod
    async def from_custom_id(  # type: ignore[override]
        cls,
        interaction: discord.Interaction,
        item: ui.Button[Any],
        match: re.Match[str],
    ) -> UpdateDmOptOutButton:
        return cls(opted_out=(match["action"] == "on"))

    async def callback(self, interaction: discord.Interaction) -> None:
        bot: ErlcBot = interaction.client  # type: ignore[assignment]
        want_opt_out = self.action == "off"
        await bot.db.run(
            bot.db.set_update_dm_opt_out, interaction.user.id, want_opt_out
        )

        # Rebuild the message's button row, preserving any link buttons while toggling this button
        new_view = ui.View(timeout=None)
        msg = interaction.message
        if msg is not None:
            for row in getattr(msg, "components", None) or []:
                for comp in getattr(row, "children", None) or []:
                    url = getattr(comp, "url", None)
                    if isinstance(url, str) and url:
                        new_view.add_item(
                            ui.Button(
                                label=getattr(comp, "label", None) or "Link",
                                style=discord.ButtonStyle.link,
                                url=url,
                                emoji=getattr(comp, "emoji", None),
                            )
                        )
        new_view.add_item(UpdateDmOptOutButton(opted_out=want_opt_out))

        confirmation = (
            "🔕 You've opted out of future bot update DMs. "
            "You won't receive future update announcements (click **Re-enable Update DMs** anytime if you change your mind)."
            if want_opt_out
            else "🔔 Update DMs re-enabled! You'll receive future major update notices again."
        )
        try:
            await interaction.response.edit_message(view=new_view)
            await interaction.followup.send(confirmation, ephemeral=True)
        except discord.HTTPException:
            if not interaction.response.is_done():
                await interaction.response.send_message(confirmation, ephemeral=True)


class SessionView(ui.LayoutView):
    """Discord Components V2 session announcement card (vote / open / reminder / ended)."""

    def __init__(
        self,
        *,
        guild_id: int,
        state: str,
        server_name: str,
        config: GuildConfig,
        data: dict[str, Any] | None = None,
        votes: int = 0,
        threshold: int | None = None,
        actor_id: int | None = None,
        cohost_id: int | None = None,
    ) -> None:
        super().__init__(timeout=None)

        effective_threshold = threshold or config.vote_threshold
        join_key = config.resolve_join_key(data)
        valid_join = bool(join_key)
        icon_url = (
            str(config.game_icon_url)
            if is_valid_http_url(config.game_icon_url)
            else ERLC_GAME_ICON_URL
        )

        if state == "up":
            accent = SESSION_OPEN_COLOUR
            header_title = "🟢 Server Startup"
            banner_url = config.session_banner_url
            body = (
                "> A server startup has been initiated!\n"
                "> Be sure to read the rules and server rules before joining the in-game server to prevent being moderated!"
            )
        elif state == "reminder":
            accent = SESSION_REMINDER_COLOUR
            header_title = "🔔 Session Still Active — Reminder"
            banner_url = config.reminder_banner_url or config.session_banner_url
            body = (
                "> **Session Still Active — Reminder**\n"
                "> Our ER:LC session is still running! Hop in-game and join the roleplay now."
            )
        elif state == "vote":
            accent = SESSION_VOTE_COLOUR
            header_title = "🟡 Session Startup Vote"
            banner_url = config.vote_banner_url or config.session_banner_url
            bar = _progress_bar(votes, effective_threshold)
            body = (
                "> A session startup vote has been opened!\n"
                "> Click **Vote** below if you are ready to join the server.\n"
                f"> **Progress:** `{bar}` **{votes} / {effective_threshold}**"
            )
        else:
            accent = SESSION_ENDED_COLOUR
            header_title = "🔴 Server Shutdown"
            banner_url = config.shutdown_banner_url or config.session_banner_url
            actor_mention = f"<@{actor_id}>" if actor_id else "staff"
            body = (
                f"> Our server has currently been shutdown by {actor_mention}. Be sure to join us later for another\n"
                "> Session. You are not allowed to join our in-game server while the server is down, doing so\n"
                "> will get you punished accordingly."
            )

        children: list[ui.Item[Any]] = []
        if is_valid_http_url(banner_url):
            children.append(
                ui.MediaGallery(
                    discord.MediaGalleryItem(str(banner_url))
                )
            )
        else:
            children.append(
                ui.Section(
                    ui.TextDisplay(f"## {header_title}"),
                    accessory=ui.Thumbnail(icon_url),
                )
            )

        children.append(ui.TextDisplay(body))
        children.append(
            ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small)
        )

        # Bottom Server + Code subline paired with Join Game / Vote button
        if state in {"up", "reminder", "ended"}:
            code_label = f"Code: {join_key}" if valid_join else "Code: Unavailable"
            parts = [f"🎮 {code_label}"]
            if state == "reminder" and isinstance((data or {}).get("CurrentPlayers"), int):
                raw_max = (data or {}).get("MaxPlayers")
                max_p = (
                    raw_max
                    if isinstance(raw_max, int) and raw_max >= MIN_SERVER_MAX_PLAYERS
                    else MIN_SERVER_MAX_PLAYERS
                )
                parts.append(f"👥 {(data or {})['CurrentPlayers']} / {max_p} Players")
            if state in {"up", "reminder"} and actor_id:
                parts.append(f"Host: <@{actor_id}>")
            if state in {"up", "reminder"} and cohost_id:
                parts.append(f"Co-Host: <@{cohost_id}>")
            subline = " • ".join(parts)
        else:
            parts = [f"Target: {effective_threshold} votes"]
            if actor_id:
                parts.append(f"Host: <@{actor_id}>")
            if cohost_id:
                parts.append(f"Co-Host: <@{cohost_id}>")
            subline = " • ".join(parts)

        info_text = f"**{server_name}**\n-# {subline}"

        if state == "up":
            if valid_join:
                accessory: ui.Item[Any] = ui.Button(
                    label="Join Game",
                    style=discord.ButtonStyle.link,
                    url=build_join_url(str(join_key)),
                )
            else:
                accessory = ui.Button(
                    label="Join Unavailable",
                    style=discord.ButtonStyle.secondary,
                    disabled=True,
                    custom_id=f"erlc:session:unavailable:{guild_id}",
                )
        elif state == "reminder":
            if valid_join:
                accessory = ui.Button(
                    label="Join In-Game",
                    emoji="➡️",
                    style=discord.ButtonStyle.link,
                    url=build_join_url(str(join_key)),
                )
            else:
                accessory = ui.Button(
                    label="Join Unavailable",
                    style=discord.ButtonStyle.secondary,
                    disabled=True,
                    custom_id=f"erlc:session:reminder_unavailable:{guild_id}",
                )
        elif state == "vote":
            accessory = VoteButton(
                guild_id=guild_id,
                votes=votes,
                threshold=effective_threshold,
            )
        else:
            accessory = ui.Button(
                label="Join Game",
                emoji="↗️",
                style=discord.ButtonStyle.secondary,
                disabled=True,
                custom_id=f"erlc:session:ended:{guild_id}",
            )

        children.append(
            ui.Section(
                ui.TextDisplay(info_text),
                accessory=accessory,
            )
        )

        self.add_item(ui.Container(*children, accent_colour=accent))

        # Separate compact Pings container underneath on /ssv, /ss, and /su reminder
        if state in {"vote", "up", "reminder"} and config.ping_role_ids:
            ping_mentions = " ".join(f"<@&{role_id}>" for role_id in config.ping_role_ids)
            self.add_item(
                ui.Container(
                    ui.TextDisplay(f"-# Pings: {ping_mentions}"),
                )
            )
        elif state in {"vote", "up", "reminder"} and actor_id:
            host_line = f"-# Hosted by: <@{actor_id}>"
            if cohost_id:
                host_line += f" • Co-Host: <@{cohost_id}>"
            self.add_item(
                ui.Container(
                    ui.TextDisplay(host_line),
                )
            )


class CredentialsModal(ui.Modal, title="ER:LC Server Credentials"):
    """Modal for entering private ER:LC keys safely inside Discord."""

    def __init__(self, wizard: SetupWizardView, existing: GuildConfig | None) -> None:
        super().__init__(timeout=300)
        self.wizard = wizard
        has_existing_server_key = bool(existing and existing.server_key)
        has_existing = bool(existing and existing.has_credentials())
        self._uses_global_auth = bool(get_global_erlc_authorization())

        self.server_key: ui.TextInput[CredentialsModal] = ui.TextInput(
            label="ER:LC Server API Key",
            placeholder=(
                "Leave blank to keep existing key"
                if has_existing_server_key
                else "Paste your ER:LC Private Server Key"
            ),
            required=not has_existing_server_key,
            max_length=256,
        )
        self.add_item(self.server_key)

        self.authorization: ui.TextInput[CredentialsModal] | None = None
        if not self._uses_global_auth:
            self.authorization = ui.TextInput(
                label="ER:LC Bot Authorization Key",
                placeholder=(
                    "Leave blank to keep existing key"
                    if has_existing
                    else "Paste your ER:LC Bot Authorization key"
                ),
                required=not has_existing,
                max_length=256,
            )
            self.add_item(self.authorization)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        auth_val = self.authorization.value.strip() if self.authorization is not None else ""
        await self.wizard.finish_setup(
            interaction,
            self.server_key.value.strip(),
            auth_val,
        )


class SetupWizardView(ui.View):
    """Ephemeral in-server setup wizard replacing DM-only setup."""

    def __init__(
        self,
        bot: ErlcBot,
        guild: discord.Guild,
        author_id: int,
        existing: GuildConfig | None,
    ) -> None:
        super().__init__(timeout=600)
        self.bot = bot
        self.guild = guild
        self.author_id = author_id
        self.existing = existing

        self.selected_role_ids: list[int] = (
            list(existing.allowed_role_ids) if existing else []
        )
        self.selected_channel_id: int | None = (
            existing.status_channel_id if existing else None
        )
        self.selected_log_channel_id: int | None = (
            existing.log_channel_id if existing else None
        )
        self.selected_ping_role_ids: list[int] = (
            list(existing.ping_role_ids) if existing else []
        )
        self.selected_feedback_channel_id: int | None = (
            existing.feedback_channel_id if existing else None
        )
        self.selected_mod_scene_lobby_vc_id: int | None = (
            existing.mod_scene_lobby_vc_id if existing else None
        )
        self.selected_ticket_category_id: int | None = (
            existing.ticket_category_id if existing else None
        )
        self.selected_ticket_general_role_ids: list[int] = (
            list(existing.ticket_general_role_ids) if existing else []
        )
        self.selected_ticket_ia_role_ids: list[int] = (
            list(existing.ticket_ia_role_ids) if existing else []
        )
        self.selected_ticket_executive_role_ids: list[int] = (
            list(existing.ticket_executive_role_ids) if existing else []
        )
        self.selected_command_channel_ids: list[int] = (
            list(existing.command_channel_ids) if existing else []
        )
        self.selected_dj_role_ids: list[int] = (
            list(existing.dj_role_ids) if existing else []
        )
        self.selected_erlc_log_channel_id: int | None = (
            existing.erlc_log_channel_id if existing else None
        )
        self.selected_erlc_log_feeds: list[str] = (
            list(existing.erlc_log_feeds) if existing else []
        )
        if get_global_erlc_authorization():
            self.open_credentials_modal.label = "Enter Server Key & Validate"

    def main_prompt(self, note: str | None = None) -> str:
        action_btn = (
            "Enter Server Key & Validate"
            if get_global_erlc_authorization()
            else "Enter API Keys & Validate"
        )
        base = (
            "Select your staff roles, live status & session channel, optional command log channel, "
            f"optional ping roles, and click **{action_btn}** "
            "(or click **Extra Channels** / **Ticket Roles** / **Music & Logs** for additional options):"
        )
        if note:
            return f"{note}\n\n{base}"
        return base

    def format_ticket_roles_summary(self) -> list[str]:
        parts: list[str] = []
        if self.selected_ticket_general_role_ids:
            mentions = " ".join(f"<@&{rid}>" for rid in self.selected_ticket_general_role_ids)
            parts.append(f"General: {mentions}")
        if self.selected_ticket_ia_role_ids:
            mentions = " ".join(f"<@&{rid}>" for rid in self.selected_ticket_ia_role_ids)
            parts.append(f"Internal Affairs: {mentions}")
        if self.selected_ticket_executive_role_ids:
            mentions = " ".join(f"<@&{rid}>" for rid in self.selected_ticket_executive_role_ids)
            parts.append(f"Executive: {mentions}")
        return parts

    def format_extra_channels_summary(self) -> list[str]:
        parts: list[str] = []
        if self.selected_feedback_channel_id is not None:
            parts.append(f"Staff Feedback: <#{self.selected_feedback_channel_id}>")
        if self.selected_mod_scene_lobby_vc_id is not None:
            parts.append(f"Mod Scene Lobby VC: <#{self.selected_mod_scene_lobby_vc_id}>")
        if self.selected_ticket_category_id is not None:
            cat = self.guild.get_channel(self.selected_ticket_category_id)
            cat_label = (
                f"**{cat.name}** (<#{self.selected_ticket_category_id}>)"
                if cat is not None and hasattr(cat, "name")
                else f"<#{self.selected_ticket_category_id}>"
            )
            parts.append(f"Ticket Category: {cat_label}")
        if self.selected_command_channel_ids:
            cmd_chans = " ".join(f"<#{cid}>" for cid in self.selected_command_channel_ids)
            parts.append(f"Command Channels: {cmd_chans}")
        return parts

    def format_advanced_summary(self) -> list[str]:
        parts: list[str] = []
        if self.selected_dj_role_ids:
            mentions = " ".join(f"<@&{rid}>" for rid in self.selected_dj_role_ids)
            parts.append(f"DJ Roles: {mentions}")
        if self.selected_erlc_log_channel_id is not None:
            parts.append(f"ER:LC Log Feed Channel: <#{self.selected_erlc_log_channel_id}>")
        if self.selected_erlc_log_feeds:
            parts.append(f"ER:LC Feeds: `{', '.join(self.selected_erlc_log_feeds)}`")
        return parts

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message(
                "Only the administrator who started `/setup` can use these controls.",
                ephemeral=True,
            )
            return False
        return True

    @ui.select(
        cls=ui.RoleSelect,
        placeholder="1. Select staff roles allowed to manage ER:LC",
        min_values=1,
        max_values=10,
        row=0,
    )
    async def select_staff_roles(
        self, interaction: discord.Interaction, select: ui.RoleSelect
    ) -> None:
        self.selected_role_ids = [role.id for role in select.values]
        await interaction.response.defer()

    @ui.select(
        cls=ui.ChannelSelect,
        channel_types=[discord.ChannelType.text, discord.ChannelType.news],
        placeholder="2. Select the status & session announcements channel",
        min_values=1,
        max_values=1,
        row=1,
    )
    async def select_status_channel(
        self, interaction: discord.Interaction, select: ui.ChannelSelect
    ) -> None:
        self.selected_channel_id = select.values[0].id
        await interaction.response.defer()

    @ui.select(
        cls=ui.ChannelSelect,
        channel_types=[discord.ChannelType.text, discord.ChannelType.news],
        placeholder="3. (Optional) Select the in-game command log channel",
        min_values=0,
        max_values=1,
        row=2,
    )
    async def select_log_channel(
        self, interaction: discord.Interaction, select: ui.ChannelSelect
    ) -> None:
        self.selected_log_channel_id = select.values[0].id if select.values else None
        await interaction.response.defer()

    @ui.select(
        cls=ui.RoleSelect,
        placeholder="4. (Optional) Select roles to ping on /ssv & /ss",
        min_values=0,
        max_values=10,
        row=3,
    )
    async def select_ping_roles(
        self, interaction: discord.Interaction, select: ui.RoleSelect
    ) -> None:
        self.selected_ping_role_ids = [role.id for role in select.values]
        await interaction.response.defer()

    @ui.button(
        label="Enter API Keys & Validate",
        style=discord.ButtonStyle.primary,
        emoji="🔑",
        row=4,
    )
    async def open_credentials_modal(
        self, interaction: discord.Interaction, button: ui.Button
    ) -> None:
        if not self.selected_role_ids:
            await interaction.response.send_message(
                "Please select at least one allowed staff role first.",
                ephemeral=True,
            )
            return
        if self.selected_channel_id is None:
            await interaction.response.send_message(
                "Please select a status/session channel first.",
                ephemeral=True,
            )
            return

        await interaction.response.send_modal(
            CredentialsModal(self, self.existing)
        )

    @ui.button(
        label="Extra Channels",
        style=discord.ButtonStyle.secondary,
        emoji="🛠️",
        row=4,
    )
    async def open_extra_channels(
        self, interaction: discord.Interaction, button: ui.Button
    ) -> None:
        extra_view = SetupExtraChannelsView(self)
        await interaction.response.edit_message(
            content=extra_view.build_prompt(),
            view=extra_view,
        )

    @ui.button(
        label="Ticket Roles",
        style=discord.ButtonStyle.secondary,
        emoji="🎫",
        row=4,
    )
    async def open_ticket_roles(
        self, interaction: discord.Interaction, button: ui.Button
    ) -> None:
        roles_view = SetupTicketRolesView(self)
        await interaction.response.edit_message(
            content=roles_view.build_prompt(),
            view=roles_view,
        )

    @ui.button(
        label="Music & Logs",
        style=discord.ButtonStyle.secondary,
        emoji="📡",
        row=4,
    )
    async def open_advanced_options(
        self, interaction: discord.Interaction, button: ui.Button
    ) -> None:
        adv_view = SetupAdvancedView(self)
        await interaction.response.edit_message(
            content=adv_view.build_prompt(),
            view=adv_view,
        )

    async def finish_setup(
        self,
        interaction: discord.Interaction,
        server_key_input: str,
        authorization_input: str = "",
    ) -> None:
        global_auth = get_global_erlc_authorization()
        server_key = server_key_input or (self.existing.server_key if self.existing else "")
        authorization = (
            authorization_input
            or global_auth
            or (self.existing.authorization if self.existing else "")
        )

        if not server_key or not authorization:
            msg = (
                "The ER:LC Server API Key is required."
                if global_auth
                else "Both the ER:LC Server API Key and Bot Authorization Key are required."
            )
            await interaction.response.send_message(msg, ephemeral=True)
            return

        channel = (
            self.guild.get_channel(self.selected_channel_id)
            if self.selected_channel_id is not None
            else None
        )
        if not isinstance(channel, discord.TextChannel):
            await interaction.response.send_message(
                "Selected status channel is not a valid text channel in this server.",
                ephemeral=True,
            )
            return

        bot_member = self.guild.me
        perms = channel.permissions_for(bot_member) if bot_member else None
        if not perms or not (perms.view_channel and perms.send_messages and perms.embed_links):
            await interaction.response.send_message(
                f"I need **View Channel**, **Send Messages**, and **Embed Links** in {channel.mention}.",
                ephemeral=True,
            )
            return

        log_channel: discord.TextChannel | None = None
        if self.selected_log_channel_id is not None:
            resolved_log = self.guild.get_channel(self.selected_log_channel_id)
            if not isinstance(resolved_log, discord.TextChannel):
                await interaction.response.send_message(
                    "Selected command log channel is not a valid text channel in this server.",
                    ephemeral=True,
                )
                return
            log_perms = resolved_log.permissions_for(bot_member) if bot_member else None
            if not log_perms or not (
                log_perms.view_channel and log_perms.send_messages and log_perms.embed_links
            ):
                await interaction.response.send_message(
                    f"I need **View Channel**, **Send Messages**, and **Embed Links** in {resolved_log.mention}.",
                    ephemeral=True,
                )
                return
            log_channel = resolved_log

        await interaction.response.defer(ephemeral=True, thinking=True)

        ok, result = await self.bot.erlc.validate_credentials(authorization, server_key)
        if not ok:
            await interaction.followup.send(
                f"{em('failure', '❌')} Credential check failed: {result}",
                ephemeral=True,
            )
            return

        data = result if isinstance(result, dict) else {}
        config = self.existing or GuildConfig()
        config.allowed_role_ids = list(dict.fromkeys(self.selected_role_ids))
        config.ping_role_ids = list(dict.fromkeys(self.selected_ping_role_ids))
        if config.status_channel_id != channel.id:
            config.status_message_id = None
        config.status_channel_id = channel.id
        config.session_channel_id = channel.id
        config.log_channel_id = log_channel.id if log_channel is not None else None
        config.feedback_channel_id = self.selected_feedback_channel_id
        config.mod_scene_lobby_vc_id = self.selected_mod_scene_lobby_vc_id
        config.ticket_category_id = self.selected_ticket_category_id
        config.command_channel_ids = list(dict.fromkeys(self.selected_command_channel_ids))
        config.dj_role_ids = list(dict.fromkeys(self.selected_dj_role_ids))
        config.erlc_log_channel_id = self.selected_erlc_log_channel_id
        config.erlc_log_feeds = list(dict.fromkeys(self.selected_erlc_log_feeds))
        config.ticket_general_role_ids = list(
            dict.fromkeys(self.selected_ticket_general_role_ids)
        )
        config.ticket_ia_role_ids = list(
            dict.fromkeys(self.selected_ticket_ia_role_ids)
        )
        config.ticket_executive_role_ids = list(
            dict.fromkeys(self.selected_ticket_executive_role_ids)
        )
        config.server_key = server_key
        if authorization_input:
            config.authorization = authorization_input
        elif global_auth:
            # Rely on ERLC_GLOBAL_AUTHORIZATION from .env instead of storing it per-guild
            config.authorization = ""
        else:
            config.authorization = authorization
        if isinstance(data.get("Name"), str):
            config.server_name = data["Name"]
        join_key = config.resolve_join_key(data)
        if join_key:
            config.session_join_key = join_key

        await self.bot.config_store.set_async(self.guild.id, config)

        await self.bot.update_guild_status(
            str(self.guild.id), config, prefetched_data=data
        )

        server_name = config.resolve_server_name(data)
        log_note = (
            f" and {log_channel.mention} for in-game command logs"
            if log_channel is not None
            else ""
        )
        extra_parts = self.format_extra_channels_summary()
        extra_note = (
            "\n**Extra Channels:** " + " • ".join(extra_parts)
            if extra_parts
            else ""
        )
        ticket_role_parts = self.format_ticket_roles_summary()
        ticket_roles_note = (
            "\n**Ticket Roles:** " + " • ".join(ticket_role_parts)
            if ticket_role_parts
            else ""
        )
        adv_parts = self.format_advanced_summary()
        adv_note = (
            "\n**Music & Logs:** " + " • ".join(adv_parts)
            if adv_parts
            else ""
        )
        await interaction.followup.send(
            f"{em('checkmark', '✅')} Verified connection to **{server_name}** and configured {channel.mention} "
            f"for live status and session announcements{log_note}!{extra_note}{ticket_roles_note}{adv_note}",
            ephemeral=True,
        )


class SetupExtraChannelsView(ui.View):
    """Second page of /setup for Feedback, Mod Scene Lobby VC, Ticket Category, and Command Channels."""

    def __init__(self, wizard: SetupWizardView) -> None:
        super().__init__(timeout=600)
        self.wizard = wizard

    def build_prompt(self) -> str:
        summary = self.wizard.format_extra_channels_summary()
        current_line = (
            "\n**Current selections:** " + " • ".join(summary)
            if summary
            else "\n**Current selections:** None configured yet"
        )
        return (
            "🛠️ **Extra Channels Setup (Optional)**\n"
            "Select optional channels for **Staff Feedback**, **Create Mod Scene** lobby VC, "
            "**Ticket Support** category, and **Allowed Command Channels**, then click **Save Extra Channels**:"
            f"{current_line}"
        )

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.wizard.author_id:
            await interaction.response.send_message(
                "Only the administrator who started `/setup` can use these controls.",
                ephemeral=True,
            )
            return False
        return True

    @ui.select(
        cls=ui.ChannelSelect,
        channel_types=[discord.ChannelType.text, discord.ChannelType.news],
        placeholder="(Optional) Select Staff Feedback channel",
        min_values=0,
        max_values=1,
        row=0,
    )
    async def select_feedback_channel(
        self, interaction: discord.Interaction, select: ui.ChannelSelect
    ) -> None:
        self.wizard.selected_feedback_channel_id = (
            select.values[0].id if select.values else None
        )
        await interaction.response.defer()

    @ui.select(
        cls=ui.ChannelSelect,
        channel_types=[discord.ChannelType.voice],
        placeholder='(Optional) Select "Create Mod Scene" lobby VC',
        min_values=0,
        max_values=1,
        row=1,
    )
    async def select_mod_scene_lobby(
        self, interaction: discord.Interaction, select: ui.ChannelSelect
    ) -> None:
        self.wizard.selected_mod_scene_lobby_vc_id = (
            select.values[0].id if select.values else None
        )
        await interaction.response.defer()

    @ui.select(
        cls=ui.ChannelSelect,
        channel_types=[discord.ChannelType.category],
        placeholder="(Optional) Select Ticket Support category",
        min_values=0,
        max_values=1,
        row=2,
    )
    async def select_ticket_category(
        self, interaction: discord.Interaction, select: ui.ChannelSelect
    ) -> None:
        self.wizard.selected_ticket_category_id = (
            select.values[0].id if select.values else None
        )
        await interaction.response.defer()

    @ui.select(
        cls=ui.ChannelSelect,
        channel_types=[discord.ChannelType.text, discord.ChannelType.news],
        placeholder="(Optional) Restrict ER:LC ; /command to specific channels",
        min_values=0,
        max_values=10,
        row=3,
    )
    async def select_command_channels(
        self, interaction: discord.Interaction, select: ui.ChannelSelect
    ) -> None:
        self.wizard.selected_command_channel_ids = [ch.id for ch in select.values]
        await interaction.response.defer()

    @ui.button(
        label="Back to Main Setup",
        style=discord.ButtonStyle.secondary,
        emoji="⬅️",
        row=4,
    )
    async def back_to_main(
        self, interaction: discord.Interaction, button: ui.Button
    ) -> None:
        await interaction.response.edit_message(
            content=self.wizard.main_prompt(),
            view=self.wizard,
        )

    @ui.button(
        label="Save Extra Channels",
        style=discord.ButtonStyle.success,
        emoji="💾",
        row=4,
    )
    async def save_extra_channels(
        self, interaction: discord.Interaction, button: ui.Button
    ) -> None:
        summary = self.wizard.format_extra_channels_summary()
        detail = " • ".join(summary) if summary else "Cleared all optional extra channels"

        if self.wizard.existing is not None:
            self.wizard.existing.feedback_channel_id = (
                self.wizard.selected_feedback_channel_id
            )
            self.wizard.existing.mod_scene_lobby_vc_id = (
                self.wizard.selected_mod_scene_lobby_vc_id
            )
            self.wizard.existing.ticket_category_id = (
                self.wizard.selected_ticket_category_id
            )
            self.wizard.existing.command_channel_ids = list(
                dict.fromkeys(self.wizard.selected_command_channel_ids)
            )
            await self.wizard.bot.config_store.set_async(
                self.wizard.guild.id, self.wizard.existing
            )
            note = f"{em('checkmark', '✅')} Saved extra channels: {detail}."
        else:
            note = (
                f"{em('checkmark', '✅')} Stored extra channel selections ({detail}). "
                "Finish by clicking **Enter API Keys & Validate** below."
            )

        await interaction.response.edit_message(
            content=self.wizard.main_prompt(note=note),
            view=self.wizard,
        )


class SetupAdvancedView(ui.View):
    """Setup page for DJ roles and live ER:LC server log feeds."""

    def __init__(self, wizard: SetupWizardView) -> None:
        super().__init__(timeout=600)
        self.wizard = wizard

    def build_prompt(self) -> str:
        summary = self.wizard.format_advanced_summary()
        current_line = (
            "\n**Current selections:** " + " • ".join(summary)
            if summary
            else "\n**Current selections:** None configured yet"
        )
        return (
            "📡 **Music DJ Roles & Live ER:LC Log Feeds (Optional)**\n"
            "Configure optional **DJ Roles** (restrict music controls) and **ER:LC Live Log Channel & Feeds**, "
            "then click **Save Music & Logs**:"
            f"{current_line}"
        )

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.wizard.author_id:
            await interaction.response.send_message(
                "Only the administrator who started `/setup` can use these controls.",
                ephemeral=True,
            )
            return False
        return True

    @ui.select(
        cls=ui.RoleSelect,
        placeholder="(Optional) Select DJ roles allowed to control music",
        min_values=0,
        max_values=10,
        row=0,
    )
    async def select_dj_roles(
        self, interaction: discord.Interaction, select: ui.RoleSelect
    ) -> None:
        self.wizard.selected_dj_role_ids = [r.id for r in select.values]
        await interaction.response.defer()

    @ui.select(
        cls=ui.ChannelSelect,
        channel_types=[discord.ChannelType.text, discord.ChannelType.news],
        placeholder="(Optional) Select ER:LC Live Server Log Feed channel",
        min_values=0,
        max_values=1,
        row=1,
    )
    async def select_erlc_log_channel(
        self, interaction: discord.Interaction, select: ui.ChannelSelect
    ) -> None:
        self.wizard.selected_erlc_log_channel_id = (
            select.values[0].id if select.values else None
        )
        await interaction.response.defer()

    @ui.select(
        placeholder="(Optional) Choose ER:LC live log feeds to stream",
        min_values=0,
        max_values=4,
        options=[
            discord.SelectOption(
                label="Join / Leave Logs",
                value="joinlogs",
                emoji="🚪",
                description="Stream player joins and leaves from ER:LC",
            ),
            discord.SelectOption(
                label="Kill Logs",
                value="killlogs",
                emoji="💀",
                description="Stream in-game kill logs from ER:LC",
            ),
            discord.SelectOption(
                label="In-Game Command Logs",
                value="commandlogs",
                emoji="⚙️",
                description="Stream all in-game moderator commands",
            ),
            discord.SelectOption(
                label="Mod Calls",
                value="modcalls",
                emoji="🚨",
                description="Stream in-game player mod call requests",
            ),
        ],
        row=2,
    )
    async def select_erlc_feeds(
        self, interaction: discord.Interaction, select: ui.Select
    ) -> None:
        self.wizard.selected_erlc_log_feeds = list(select.values)
        await interaction.response.defer()

    @ui.button(
        label="Back to Main Setup",
        style=discord.ButtonStyle.secondary,
        emoji="⬅️",
        row=3,
    )
    async def back_to_main(
        self, interaction: discord.Interaction, button: ui.Button
    ) -> None:
        await interaction.response.edit_message(
            content=self.wizard.main_prompt(),
            view=self.wizard,
        )

    @ui.button(
        label="Save Music & Logs",
        style=discord.ButtonStyle.success,
        emoji="💾",
        row=3,
    )
    async def save_advanced(
        self, interaction: discord.Interaction, button: ui.Button
    ) -> None:
        summary = self.wizard.format_advanced_summary()
        detail = " • ".join(summary) if summary else "Cleared DJ roles & live log feed settings"

        if self.wizard.existing is not None:
            self.wizard.existing.dj_role_ids = list(
                dict.fromkeys(self.wizard.selected_dj_role_ids)
            )
            self.wizard.existing.erlc_log_channel_id = self.wizard.selected_erlc_log_channel_id
            self.wizard.existing.erlc_log_feeds = list(
                dict.fromkeys(self.wizard.selected_erlc_log_feeds)
            )
            await self.wizard.bot.config_store.set_async(
                self.wizard.guild.id, self.wizard.existing
            )
            note = f"{em('checkmark', '✅')} Saved music & log settings: {detail}."
        else:
            note = (
                f"{em('checkmark', '✅')} Stored music & log selections ({detail}). "
                "Finish by clicking **Enter API Keys & Validate** below."
            )

        await interaction.response.edit_message(
            content=self.wizard.main_prompt(note=note),
            view=self.wizard,
        )


class SetupTicketRolesView(ui.View):
    """Page of /setup for configuring per-category Ticket Support roles (view + ping)."""

    def __init__(self, wizard: SetupWizardView) -> None:
        super().__init__(timeout=600)
        self.wizard = wizard

    def build_prompt(self) -> str:
        summary = self.wizard.format_ticket_roles_summary()
        current_line = (
            "\n**Current roles:** " + " • ".join(summary)
            if summary
            else "\n**Current roles:** None configured (falls back to Staff Roles without pinging)"
        )
        return (
            "🎫 **Ticket Support Roles (View + Ping)**\n"
            "Choose which roles can **view** and get **pinged** when each ticket type is opened, "
            "then click **Save Ticket Roles**:"
            f"{current_line}"
        )

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.wizard.author_id:
            await interaction.response.send_message(
                "Only the administrator who started `/setup` can use these controls.",
                ephemeral=True,
            )
            return False
        return True

    @ui.select(
        cls=ui.RoleSelect,
        placeholder="🏠 General Support roles (view + ping)",
        min_values=0,
        max_values=10,
        row=0,
    )
    async def select_general_roles(
        self, interaction: discord.Interaction, select: ui.RoleSelect
    ) -> None:
        self.wizard.selected_ticket_general_role_ids = [r.id for r in select.values]
        await interaction.response.defer()

    @ui.select(
        cls=ui.RoleSelect,
        placeholder="🔨 Internal Affairs roles (view + ping)",
        min_values=0,
        max_values=10,
        row=1,
    )
    async def select_ia_roles(
        self, interaction: discord.Interaction, select: ui.RoleSelect
    ) -> None:
        self.wizard.selected_ticket_ia_role_ids = [r.id for r in select.values]
        await interaction.response.defer()

    @ui.select(
        cls=ui.RoleSelect,
        placeholder="🛒 Executive Support roles (view + ping)",
        min_values=0,
        max_values=10,
        row=2,
    )
    async def select_executive_roles(
        self, interaction: discord.Interaction, select: ui.RoleSelect
    ) -> None:
        self.wizard.selected_ticket_executive_role_ids = [r.id for r in select.values]
        await interaction.response.defer()

    @ui.button(
        label="Back to Main Setup",
        style=discord.ButtonStyle.secondary,
        emoji="⬅️",
        row=3,
    )
    async def back_to_main(
        self, interaction: discord.Interaction, button: ui.Button
    ) -> None:
        await interaction.response.edit_message(
            content=self.wizard.main_prompt(),
            view=self.wizard,
        )

    @ui.button(
        label="Save Ticket Roles",
        style=discord.ButtonStyle.success,
        emoji="💾",
        row=3,
    )
    async def save_ticket_roles(
        self, interaction: discord.Interaction, button: ui.Button
    ) -> None:
        summary = self.wizard.format_ticket_roles_summary()
        detail = " • ".join(summary) if summary else "Cleared all category ticket roles"

        if self.wizard.existing is not None:
            self.wizard.existing.ticket_general_role_ids = list(
                dict.fromkeys(self.wizard.selected_ticket_general_role_ids)
            )
            self.wizard.existing.ticket_ia_role_ids = list(
                dict.fromkeys(self.wizard.selected_ticket_ia_role_ids)
            )
            self.wizard.existing.ticket_executive_role_ids = list(
                dict.fromkeys(self.wizard.selected_ticket_executive_role_ids)
            )
            await self.wizard.bot.config_store.set_async(
                self.wizard.guild.id, self.wizard.existing
            )
            note = f"{em('checkmark', '✅')} Saved ticket roles: {detail}."
        else:
            note = (
                f"{em('checkmark', '✅')} Stored ticket role selections ({detail}). "
                "Finish by clicking **Enter API Keys & Validate** below."
            )

        await interaction.response.edit_message(
            content=self.wizard.main_prompt(note=note),
            view=self.wizard,
        )


class CustomizeBannersModal(ui.Modal, title="Customize ER:LC Banners"):
    """Modal for customizing all five banner image URLs (status, vote, startup, shutdown, reminder)."""

    def __init__(self, bot: ErlcBot, guild_id: int, config: GuildConfig) -> None:
        super().__init__(timeout=300)
        self.bot = bot
        self.guild_id = guild_id
        self.config = config

        self.status_banner_url: ui.TextInput[CustomizeBannersModal] = ui.TextInput(
            label="Session Status Banner URL (1200x250)",
            default=config.status_banner_url or "",
            placeholder="https://example.com/session-status-banner.png",
            required=False,
            max_length=500,
        )
        self.vote_banner_url: ui.TextInput[CustomizeBannersModal] = ui.TextInput(
            label="Session Vote Banner URL (/ssv, 1200x250)",
            default=config.vote_banner_url or "",
            placeholder="https://example.com/session-vote-banner.png",
            required=False,
            max_length=500,
        )
        self.session_banner_url: ui.TextInput[CustomizeBannersModal] = ui.TextInput(
            label="Server Startup Banner URL (/ss, 1200x250)",
            default=config.session_banner_url or "",
            placeholder="https://example.com/server-startup-banner.png",
            required=False,
            max_length=500,
        )
        self.shutdown_banner_url: ui.TextInput[CustomizeBannersModal] = ui.TextInput(
            label="Server Shutdown Banner URL (/ssd, 1200x250)",
            default=config.shutdown_banner_url or "",
            placeholder="https://example.com/server-shutdown-banner.png",
            required=False,
            max_length=500,
        )
        self.reminder_banner_url: ui.TextInput[CustomizeBannersModal] = ui.TextInput(
            label="SSU Reminder Banner URL (/su reminder)",
            default=config.reminder_banner_url or "",
            placeholder="https://example.com/ssu-reminder-banner.png",
            required=False,
            max_length=500,
        )

        self.add_item(self.status_banner_url)
        self.add_item(self.vote_banner_url)
        self.add_item(self.session_banner_url)
        self.add_item(self.shutdown_banner_url)
        self.add_item(self.reminder_banner_url)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        status_banner = self.status_banner_url.value.strip() or None
        vote_banner = self.vote_banner_url.value.strip() or None
        session_banner = self.session_banner_url.value.strip() or None
        shutdown_banner = self.shutdown_banner_url.value.strip() or None
        reminder_banner = self.reminder_banner_url.value.strip() or None

        for label, url in (
            ("Session Status Banner URL", status_banner),
            ("Session Vote Banner URL", vote_banner),
            ("Server Startup Banner URL", session_banner),
            ("Server Shutdown Banner URL", shutdown_banner),
            ("SSU Reminder Banner URL", reminder_banner),
        ):
            if url is not None and not is_valid_http_url(url):
                await interaction.response.send_message(
                    f"{label} must be a valid `http://` or `https://` URL.",
                    ephemeral=True,
                )
                return

        self.config.status_banner_url = status_banner
        self.config.vote_banner_url = vote_banner
        self.config.session_banner_url = session_banner
        self.config.shutdown_banner_url = shutdown_banner
        self.config.reminder_banner_url = reminder_banner
        await self.bot.config_store.save_async(self.guild_id)

        await interaction.response.send_message(
            f"{em('checkmark', '✅')} Banners updated! Refreshing the live status & session cards now.",
            ephemeral=True,
        )

        await self.bot.refresh_guild_embeds(self.guild_id, self.config)


class CustomizeSettingsModal(ui.Modal, title="Customize Vote, Schedule & Footer"):
    """Modal for customizing /ssv vote threshold, SSU start times, and footer text."""

    def __init__(self, bot: ErlcBot, guild_id: int, config: GuildConfig) -> None:
        super().__init__(timeout=300)
        self.bot = bot
        self.guild_id = guild_id
        self.config = config

        self.vote_threshold: ui.TextInput[CustomizeSettingsModal] = ui.TextInput(
            label="Session Vote Threshold for /ssv (1-100)",
            default=str(config.vote_threshold),
            placeholder="15",
            required=True,
            max_length=3,
        )
        self.schedule_text: ui.TextInput[CustomizeSettingsModal] = ui.TextInput(
            label="SSU Start Times (optional)",
            style=discord.TextStyle.paragraph,
            default=config.schedule_text or "",
            placeholder="Monday - Friday: 3:00 PM ~ 4:00 PM\nSaturday - Sunday: 1:00 PM ~ 2:00 PM",
            required=False,
            max_length=500,
        )
        self.status_footer_text: ui.TextInput[CustomizeSettingsModal] = ui.TextInput(
            label="Status Card Footer Notice (optional)",
            style=discord.TextStyle.paragraph,
            default=config.status_footer_text or "",
            placeholder=DEFAULT_STATUS_FOOTER[:100],
            required=False,
            max_length=500,
        )

        self.add_item(self.vote_threshold)
        self.add_item(self.schedule_text)
        self.add_item(self.status_footer_text)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        try:
            threshold = int(self.vote_threshold.value.strip())
            if not 1 <= threshold <= 100:
                raise ValueError
        except ValueError:
            await interaction.response.send_message(
                "Vote threshold must be a whole number between 1 and 100.",
                ephemeral=True,
            )
            return

        self.config.vote_threshold = threshold
        self.config.schedule_text = self.schedule_text.value.strip() or None
        self.config.status_footer_text = self.status_footer_text.value.strip() or None
        await self.bot.config_store.save_async(self.guild_id)

        await interaction.response.send_message(
            f"{em('checkmark', '✅')} Settings saved (vote threshold: **{threshold}**)! Refreshing the live status & session cards now.",
            ephemeral=True,
        )

        await self.bot.refresh_guild_embeds(self.guild_id, self.config)


class CustomizeTicketsModal(ui.Modal, title="Customize Ticket Support Panel"):
    """Modal for customizing the Ticket Support top banner and bottom logo URLs."""

    def __init__(self, bot: ErlcBot, guild_id: int, config: GuildConfig) -> None:
        super().__init__(timeout=300)
        self.bot = bot
        self.guild_id = guild_id
        self.config = config

        self.ticket_banner_url: ui.TextInput[CustomizeTicketsModal] = ui.TextInput(
            label="Ticket Support Banner URL",
            default=config.ticket_banner_url or "",
            placeholder="https://example.com/ticket-support-banner.png",
            required=False,
            max_length=500,
        )
        self.ticket_logo_url: ui.TextInput[CustomizeTicketsModal] = ui.TextInput(
            label="Ticket Bottom Logo URL",
            default=config.ticket_logo_url or "",
            placeholder="https://example.com/server-logo.png",
            required=False,
            max_length=500,
        )

        self.add_item(self.ticket_banner_url)
        self.add_item(self.ticket_logo_url)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        ticket_banner = self.ticket_banner_url.value.strip() or None
        ticket_logo = self.ticket_logo_url.value.strip() or None

        for label, url in (
            ("Ticket Support Banner URL", ticket_banner),
            ("Ticket Bottom Logo URL", ticket_logo),
        ):
            if url is not None and not is_valid_http_url(url):
                await interaction.response.send_message(
                    f"{label} must be a valid `http://` or `https://` URL.",
                    ephemeral=True,
                )
                return

        self.config.ticket_banner_url = ticket_banner
        self.config.ticket_logo_url = ticket_logo
        await self.bot.config_store.save_async()
        if hasattr(self.bot, "refresh_guild_embeds"):
            await self.bot.refresh_guild_embeds(self.guild_id, self.config)

        await interaction.response.send_message(
            f"{em('checkmark', '✅')} Ticket Support banner & bottom logo updated! "
            "Your ticket panel embed will update automatically.",
            ephemeral=True,
        )


class CustomizeBotProfileModal(ui.Modal, title="Customize Server Bot Profile"):
    """Modal for customizing the bot's per-server nickname and profile picture."""

    def __init__(self, bot: ErlcBot, guild_id: int, config: GuildConfig) -> None:
        super().__init__(timeout=300)
        self.bot = bot
        self.guild_id = guild_id
        self.config = config

        self.bot_nickname: ui.TextInput[CustomizeBotProfileModal] = ui.TextInput(
            label="Bot Name in This Server (blank = default)",
            default=config.bot_nickname or "",
            placeholder="e.g. Pinal County Roleplay",
            required=False,
            max_length=32,
        )
        self.bot_avatar_url: ui.TextInput[CustomizeBotProfileModal] = ui.TextInput(
            label="Bot Profile Picture URL (blank = default)",
            default=config.bot_avatar_url or "",
            placeholder="https://example.com/bot-avatar.png (PNG/JPG/GIF/WEBP)",
            required=False,
            max_length=500,
        )

        self.add_item(self.bot_nickname)
        self.add_item(self.bot_avatar_url)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        guild = interaction.guild
        bot_member = guild.me if guild is not None else None
        if guild is None or bot_member is None:
            await interaction.response.send_message(
                "Could not find the bot member in this server.",
                ephemeral=True,
            )
            return

        new_nick = self.bot_nickname.value.strip() or None
        new_avatar_url = self.bot_avatar_url.value.strip() or None

        if new_avatar_url is not None and not is_valid_http_url(new_avatar_url):
            await interaction.response.send_message(
                "Bot Profile Picture URL must be a valid `http://` or `https://` image link.",
                ephemeral=True,
            )
            return

        await interaction.response.defer(ephemeral=True, thinking=True)

        avatar_arg: Any = discord.utils.MISSING
        if new_avatar_url is None:
            if (
                self.config.bot_avatar_url is not None
                or getattr(bot_member, "guild_avatar", None) is not None
            ):
                avatar_arg = None
        else:
            already_applied = (
                new_avatar_url == self.config.bot_avatar_url
                and getattr(bot_member, "guild_avatar", None) is not None
            )
            if not already_applied:
                try:
                    avatar_arg = await fetch_avatar_image_bytes(new_avatar_url)
                except ValueError as exc:
                    await interaction.edit_original_response(content=f"{em('failure', '❌')} {exc}")
                    return

        edit_kwargs: dict[str, Any] = {
            "nick": new_nick,
            "reason": f"Per-server bot profile customized by {interaction.user}",
        }
        if avatar_arg is not discord.utils.MISSING:
            edit_kwargs["avatar"] = avatar_arg

        try:
            await bot_member.edit(**edit_kwargs)
        except discord.Forbidden:
            await interaction.edit_original_response(
                content=(
                    f"{em('failure', '❌')} I don't have permission to update my server profile here. "
                    "Make sure my role has **Change Nickname** permission."
                )
            )
            return
        except discord.HTTPException as exc:
            await interaction.edit_original_response(
                content=(
                    f"{em('failure', '❌')} Discord rejected the profile update ({exc.status}): "
                    "make sure the image is a valid PNG/JPG/GIF/WebP and wait a moment if rate-limited."
                )
            )
            return

        self.config.bot_nickname = new_nick
        self.config.bot_avatar_url = new_avatar_url
        await self.bot.config_store.save_async()

        name_summary = f"**{new_nick}**" if new_nick else "**default bot name**"
        avatar_summary = (
            "custom server profile picture"
            if new_avatar_url
            else "default profile picture"
        )
        await interaction.edit_original_response(
            content=f"{em('checkmark', '✅')} Updated this server's bot profile to {name_summary} with {avatar_summary}!"
        )


class CustomizeHubView(ui.View):
    """Ephemeral launcher for /customize so all settings fit cleanly without Discord's 5-input modal limit."""

    def __init__(
        self,
        bot: ErlcBot,
        guild_id: int,
        author_id: int,
        config: GuildConfig,
    ) -> None:
        super().__init__(timeout=300)
        self.bot = bot
        self.guild_id = guild_id
        self.author_id = author_id
        self.config = config

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message(
                "Only the staff member who ran `/customize` can use these buttons.",
                ephemeral=True,
            )
            return False
        return True

    @ui.button(
        label="Vote Threshold, Schedule & Footer",
        style=discord.ButtonStyle.primary,
        emoji="⚙️",
    )
    async def edit_settings(
        self, interaction: discord.Interaction, button: ui.Button
    ) -> None:
        await interaction.response.send_modal(
            CustomizeSettingsModal(self.bot, self.guild_id, self.config)
        )

    @ui.button(
        label="Banner URLs (Status / Startup / Shutdown)",
        style=discord.ButtonStyle.secondary,
        emoji="🖼️",
    )
    async def edit_banners(
        self, interaction: discord.Interaction, button: ui.Button
    ) -> None:
        await interaction.response.send_modal(
            CustomizeBannersModal(self.bot, self.guild_id, self.config)
        )

    @ui.button(
        label="Ticket Banner & Bottom Logo",
        style=discord.ButtonStyle.secondary,
        emoji="🎫",
    )
    async def edit_tickets(
        self, interaction: discord.Interaction, button: ui.Button
    ) -> None:
        await interaction.response.send_modal(
            CustomizeTicketsModal(self.bot, self.guild_id, self.config)
        )

    @ui.button(
        label="Bot Name & Profile Picture",
        style=discord.ButtonStyle.secondary,
        emoji="🤖",
    )
    async def edit_bot_profile(
        self, interaction: discord.Interaction, button: ui.Button
    ) -> None:
        await interaction.response.send_modal(
            CustomizeBotProfileModal(self.bot, self.guild_id, self.config)
        )

    @ui.button(
        label="Ticket Behavior Options",
        style=discord.ButtonStyle.secondary,
        emoji="📋",
    )
    async def edit_ticket_options(
        self, interaction: discord.Interaction, button: ui.Button
    ) -> None:
        view = TicketOptionsView(self.bot, self.guild_id, self.author_id, self.config)
        await interaction.response.edit_message(content=view.build_prompt(), view=view)

    @ui.button(
        label="Upload Photo Directly",
        style=discord.ButtonStyle.success,
        emoji="📤",
    )
    async def upload_photo_directly(
        self, interaction: discord.Interaction, button: ui.Button
    ) -> None:
        view = DirectPhotoUploadView(
            self.bot, self.guild_id, self.author_id, self.config, parent_hub=self
        )
        await interaction.response.edit_message(content=view.build_prompt(), view=view)


class DirectPhotoUploadView(ui.View):
    """Slot picker allowing staff to drop an image in chat for any banner, logo, or bot avatar."""

    def __init__(
        self,
        bot: ErlcBot,
        guild_id: int,
        author_id: int,
        config: GuildConfig,
        *,
        parent_hub: CustomizeHubView | None = None,
    ) -> None:
        super().__init__(timeout=300)
        self.bot = bot
        self.guild_id = guild_id
        self.author_id = author_id
        self.config = config
        self.parent_hub = parent_hub
        self.selected_slot: str = "status_banner"

    def build_prompt(self) -> str:
        slot_label = UPLOAD_SLOT_LABELS.get(self.selected_slot, self.selected_slot)
        return (
            "📤 **Upload Photo Directly**\n"
            f"Selected slot: **{slot_label}**\n"
            "Pick an image slot below, then click **Upload Photo Directly** to drop an image in chat (PNG, JPG, GIF, or WebP, max 8 MB)."
        )

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message(
                "Only the staff member who started this menu can use these controls.",
                ephemeral=True,
            )
            return False
        return True

    @ui.select(
        placeholder="Choose image slot to upload",
        min_values=1,
        max_values=1,
        options=[
            discord.SelectOption(label=label, value=slot)
            for slot, label in UPLOAD_SLOT_LABELS.items()
        ],
        row=0,
    )
    async def select_slot(
        self, interaction: discord.Interaction, select: ui.Select[DirectPhotoUploadView]
    ) -> None:
        if select.values:
            self.selected_slot = select.values[0]
        await interaction.response.edit_message(content=self.build_prompt(), view=self)

    @ui.button(
        label="Upload Photo Directly",
        style=discord.ButtonStyle.success,
        emoji="📤",
        row=1,
    )
    async def trigger_upload(
        self, interaction: discord.Interaction, button: ui.Button[DirectPhotoUploadView]
    ) -> None:
        if interaction.guild is None:
            await interaction.response.send_message(
                "Use this inside a server channel.", ephemeral=True
            )
            return
        await prompt_direct_photo_upload(
            self.bot,
            interaction,
            interaction.guild,
            self.config,
            self.selected_slot,
        )

    @ui.button(
        label="Back",
        style=discord.ButtonStyle.secondary,
        emoji="⬅️",
        row=1,
    )
    async def back_to_hub(
        self, interaction: discord.Interaction, button: ui.Button[DirectPhotoUploadView]
    ) -> None:
        if self.parent_hub is not None:
            await interaction.response.edit_message(
                content=(
                    f"Current `/ssv` vote threshold: **{self.config.vote_threshold} votes**.\n"
                    "Choose what you'd like to customize:"
                ),
                view=self.parent_hub,
            )
        else:
            await interaction.response.defer()


class TicketOptionsView(ui.View):
    """Toggle ticket limits (1 total vs 1 per category) and pre-open intake modal."""

    def __init__(
        self,
        bot: ErlcBot,
        guild_id: int,
        author_id: int,
        config: GuildConfig,
    ) -> None:
        super().__init__(timeout=300)
        self.bot = bot
        self.guild_id = guild_id
        self.author_id = author_id
        self.config = config
        self._sync_labels()

    def _sync_labels(self) -> None:
        self.toggle_per_category.label = (
            "Limit: 1 per Category"
            if self.config.ticket_per_category_limit
            else "Limit: 1 Total Ticket"
        )
        self.toggle_per_category.style = (
            discord.ButtonStyle.success
            if self.config.ticket_per_category_limit
            else discord.ButtonStyle.secondary
        )
        self.toggle_modal.label = (
            "Pre-Open Modal: ON"
            if self.config.ticket_require_modal
            else "Pre-Open Modal: OFF"
        )
        self.toggle_modal.style = (
            discord.ButtonStyle.success
            if self.config.ticket_require_modal
            else discord.ButtonStyle.secondary
        )

    def build_prompt(self) -> str:
        limit_desc = (
            "1 open ticket **per category**"
            if self.config.ticket_per_category_limit
            else "1 open ticket **total** per user"
        )
        modal_desc = "**Enabled**" if self.config.ticket_require_modal else "**Disabled**"
        return (
            "📋 **Ticket Behavior Options**\n"
            f"• **Open Ticket Limit:** {limit_desc}\n"
            f"• **Pre-Open Intake Modal (Roblox username & subject):** {modal_desc}"
        )

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message(
                "Only the staff member who ran `/customize` can use these buttons.",
                ephemeral=True,
            )
            return False
        return True

    @ui.button(label="Limit: 1 Total Ticket", emoji="🔀", style=discord.ButtonStyle.secondary)
    async def toggle_per_category(
        self, interaction: discord.Interaction, button: ui.Button[TicketOptionsView]
    ) -> None:
        self.config.ticket_per_category_limit = not self.config.ticket_per_category_limit
        await self.bot.config_store.save_async(self.guild_id)
        self._sync_labels()
        await interaction.response.edit_message(content=self.build_prompt(), view=self)

    @ui.button(label="Pre-Open Modal: ON", emoji="📝", style=discord.ButtonStyle.success)
    async def toggle_modal(
        self, interaction: discord.Interaction, button: ui.Button[TicketOptionsView]
    ) -> None:
        self.config.ticket_require_modal = not self.config.ticket_require_modal
        await self.bot.config_store.save_async(self.guild_id)
        self._sync_labels()
        await interaction.response.edit_message(content=self.build_prompt(), view=self)



def _role_defaults(ids: list[int], limit: int = 10) -> list[discord.SelectDefaultValue]:
    return [
        discord.SelectDefaultValue(id=rid, type=discord.SelectDefaultValueType.role)
        for rid in ids[:limit]
        if isinstance(rid, int) and not isinstance(rid, bool) and rid > 0
    ]


def _user_defaults(ids: list[int], limit: int = 10) -> list[discord.SelectDefaultValue]:
    return [
        discord.SelectDefaultValue(id=uid, type=discord.SelectDefaultValueType.user)
        for uid in ids[:limit]
        if isinstance(uid, int) and not isinstance(uid, bool) and uid > 0
    ]


def _channel_defaults(channel_id: int | None) -> list[discord.SelectDefaultValue]:
    if isinstance(channel_id, int) and not isinstance(channel_id, bool) and channel_id > 0:
        return [
            discord.SelectDefaultValue(
                id=channel_id, type=discord.SelectDefaultValueType.channel
            )
        ]
    return []


def _format_role_mentions(role_ids: list[int]) -> str:
    return " ".join(f"<@&{rid}>" for rid in role_ids) if role_ids else "None"


def _format_user_mentions(user_ids: list[int]) -> str:
    return " ".join(f"<@{uid}>" for uid in user_ids) if user_ids else "None"


def _format_channel_mention(channel_id: int | None) -> str:
    return f"<#{channel_id}>" if channel_id is not None else "Not set"


class V4ServerKeyModal(ui.Modal, title="ER:LC Server Credentials"):
    """V4 setup modal for entering and validating ER:LC API credentials."""

    def __init__(self, wizard: V4SetupFlowView) -> None:
        super().__init__(timeout=300)
        self.wizard = wizard
        self._uses_global_auth = bool(get_global_erlc_authorization())
        has_key = bool(wizard.server_key)
        has_auth = bool(wizard.authorization or get_global_erlc_authorization())

        self.server_key_input: ui.TextInput[V4ServerKeyModal] = ui.TextInput(
            label="ER:LC Server API Key",
            placeholder=(
                "Leave blank to keep existing key"
                if has_key
                else "Paste your ER:LC Private Server Key"
            ),
            required=not has_key,
            max_length=256,
        )
        self.add_item(self.server_key_input)

        self.authorization_input: ui.TextInput[V4ServerKeyModal] | None = None
        if not self._uses_global_auth:
            self.authorization_input = ui.TextInput(
                label="ER:LC Bot Authorization Key",
                placeholder=(
                    "Leave blank to keep existing key"
                    if has_auth
                    else "Paste your ER:LC Bot Authorization key"
                ),
                required=not has_auth,
                max_length=256,
            )
            self.add_item(self.authorization_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        global_auth = get_global_erlc_authorization()
        entered_key = self.server_key_input.value.strip()
        entered_auth = (
            self.authorization_input.value.strip()
            if self.authorization_input is not None
            else ""
        )
        server_key = entered_key or self.wizard.server_key
        authorization = entered_auth or global_auth or self.wizard.authorization

        if not server_key or not authorization:
            msg = (
                "The ER:LC Server API Key is required."
                if global_auth
                else "Both the ER:LC Server API Key and Bot Authorization Key are required."
            )
            await interaction.response.send_message(msg, ephemeral=True)
            return

        await interaction.response.defer(ephemeral=True, thinking=True)
        ok, result = await self.wizard.bot.erlc.validate_credentials(
            authorization, server_key
        )
        if not ok:
            await interaction.edit_original_response(
                content=f"{em('failure', '❌')} Credential check failed: {result}"
            )
            return

        data = result if isinstance(result, dict) else {}
        self.wizard.server_key = server_key
        if entered_auth:
            self.wizard.authorization = entered_auth
        elif global_auth:
            self.wizard.authorization = ""
        else:
            self.wizard.authorization = authorization
        if isinstance(data.get("Name"), str) and data["Name"].strip():
            self.wizard.server_name = data["Name"].strip()
        join_key = data.get("JoinKey")
        if isinstance(join_key, str) and join_key.strip() and join_key != "Unavailable":
            self.wizard.session_join_key = join_key.strip()

        srv_label = self.wizard.server_name or "ER:LC Server"
        await interaction.edit_original_response(
            content=(
                f"{em('checkmark', '✅')} Verified connection to **{srv_label}**! "
                "Continue with **Next →** or click **Save & Finish**."
            )
        )


class V4SessionSettingsModal(ui.Modal, title="Session Vote, Schedule & Footer"):
    """V4 setup modal for vote threshold, SSU schedule, and status card footer."""

    def __init__(self, wizard: V4SetupFlowView) -> None:
        super().__init__(timeout=300)
        self.wizard = wizard

        self.vote_threshold: ui.TextInput[V4SessionSettingsModal] = ui.TextInput(
            label="Session Vote Threshold for /ssv (1-100)",
            default=str(wizard.vote_threshold),
            placeholder="15",
            required=True,
            max_length=3,
        )
        self.schedule_text: ui.TextInput[V4SessionSettingsModal] = ui.TextInput(
            label="SSU Start Times (optional)",
            style=discord.TextStyle.paragraph,
            default=wizard.schedule_text or "",
            placeholder="Monday - Friday: 3:00 PM ~ 4:00 PM",
            required=False,
            max_length=500,
        )
        self.status_footer_text: ui.TextInput[V4SessionSettingsModal] = ui.TextInput(
            label="Status Card Footer Notice (optional)",
            style=discord.TextStyle.paragraph,
            default=wizard.status_footer_text or "",
            placeholder=DEFAULT_STATUS_FOOTER[:100],
            required=False,
            max_length=500,
        )
        self.add_item(self.vote_threshold)
        self.add_item(self.schedule_text)
        self.add_item(self.status_footer_text)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        try:
            threshold = int(self.vote_threshold.value.strip())
            if not 1 <= threshold <= 100:
                raise ValueError
        except ValueError:
            await interaction.response.send_message(
                "Vote threshold must be a whole number between 1 and 100.",
                ephemeral=True,
            )
            return

        self.wizard.vote_threshold = threshold
        self.wizard.schedule_text = self.schedule_text.value.strip() or None
        self.wizard.status_footer_text = self.status_footer_text.value.strip() or None
        await interaction.response.edit_message(
            content=self.wizard.build_prompt(
                note=f"{em('checkmark', '✅')} Updated session settings (vote threshold: **{threshold}**)."
            ),
            view=self.wizard,
        )


class V4BannersModal(ui.Modal, title="Session & Status Banner URLs"):
    """V4 setup modal for all five banner URLs including SSU reminder banner."""

    def __init__(self, wizard: V4SetupFlowView) -> None:
        super().__init__(timeout=300)
        self.wizard = wizard

        self.status_banner_url: ui.TextInput[V4BannersModal] = ui.TextInput(
            label="Status Banner URL",
            default=wizard.status_banner_url or "",
            placeholder="https://example.com/status-banner.png",
            required=False,
            max_length=500,
        )
        self.vote_banner_url: ui.TextInput[V4BannersModal] = ui.TextInput(
            label="Session Vote Banner URL (/ssv)",
            default=wizard.vote_banner_url or "",
            placeholder="https://example.com/vote-banner.png",
            required=False,
            max_length=500,
        )
        self.session_banner_url: ui.TextInput[V4BannersModal] = ui.TextInput(
            label="Server Startup Banner URL (/ss)",
            default=wizard.session_banner_url or "",
            placeholder="https://example.com/startup-banner.png",
            required=False,
            max_length=500,
        )
        self.shutdown_banner_url: ui.TextInput[V4BannersModal] = ui.TextInput(
            label="Server Shutdown Banner URL (/ssd)",
            default=wizard.shutdown_banner_url or "",
            placeholder="https://example.com/shutdown-banner.png",
            required=False,
            max_length=500,
        )
        self.reminder_banner_url: ui.TextInput[V4BannersModal] = ui.TextInput(
            label="SSU Reminder Banner URL (/su reminder)",
            default=wizard.reminder_banner_url or "",
            placeholder="https://example.com/reminder-banner.png",
            required=False,
            max_length=500,
        )
        self.add_item(self.status_banner_url)
        self.add_item(self.vote_banner_url)
        self.add_item(self.session_banner_url)
        self.add_item(self.shutdown_banner_url)
        self.add_item(self.reminder_banner_url)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        values = {
            "Status Banner URL": self.status_banner_url.value.strip() or None,
            "Session Vote Banner URL": self.vote_banner_url.value.strip() or None,
            "Server Startup Banner URL": self.session_banner_url.value.strip() or None,
            "Server Shutdown Banner URL": self.shutdown_banner_url.value.strip() or None,
            "SSU Reminder Banner URL": self.reminder_banner_url.value.strip() or None,
        }
        for label, url in values.items():
            if url is not None and not is_valid_http_url(url):
                await interaction.response.send_message(
                    f"{label} must be a valid `http://` or `https://` URL.",
                    ephemeral=True,
                )
                return

        self.wizard.status_banner_url = values["Status Banner URL"]
        self.wizard.vote_banner_url = values["Session Vote Banner URL"]
        self.wizard.session_banner_url = values["Server Startup Banner URL"]
        self.wizard.shutdown_banner_url = values["Server Shutdown Banner URL"]
        self.wizard.reminder_banner_url = values["SSU Reminder Banner URL"]
        await interaction.response.edit_message(
            content=self.wizard.build_prompt(
                note=f"{em('checkmark', '✅')} Updated banner URLs."
            ),
            view=self.wizard,
        )


class V4TicketBannersModal(ui.Modal, title="Ticket Banner & Logo URLs"):
    """V4 setup modal for ticket panel banner and bottom logo URLs."""

    def __init__(self, wizard: V4SetupFlowView) -> None:
        super().__init__(timeout=300)
        self.wizard = wizard
        self.ticket_banner_url: ui.TextInput[V4TicketBannersModal] = ui.TextInput(
            label="Ticket Support Banner URL",
            default=wizard.ticket_banner_url or "",
            placeholder="https://example.com/ticket-banner.png",
            required=False,
            max_length=500,
        )
        self.ticket_logo_url: ui.TextInput[V4TicketBannersModal] = ui.TextInput(
            label="Ticket Bottom Logo URL",
            default=wizard.ticket_logo_url or "",
            placeholder="https://example.com/server-logo.png",
            required=False,
            max_length=500,
        )
        self.add_item(self.ticket_banner_url)
        self.add_item(self.ticket_logo_url)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        banner = self.ticket_banner_url.value.strip() or None
        logo = self.ticket_logo_url.value.strip() or None
        for label, url in (
            ("Ticket Support Banner URL", banner),
            ("Ticket Bottom Logo URL", logo),
        ):
            if url is not None and not is_valid_http_url(url):
                await interaction.response.send_message(
                    f"{label} must be a valid `http://` or `https://` URL.",
                    ephemeral=True,
                )
                return
        self.wizard.ticket_banner_url = banner
        self.wizard.ticket_logo_url = logo
        await interaction.response.edit_message(
            content=self.wizard.build_prompt(
                note=f"{em('checkmark', '✅')} Updated ticket banner & logo URLs."
            ),
            view=self.wizard,
        )


class V4TicketTypeModal(ui.Modal, title="Add / Edit Custom Ticket Type"):
    """Modal to add or update a custom ticket category."""

    def __init__(
        self,
        editor: V4TicketTypesEditorView,
        existing_entry: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(timeout=300)
        self.editor = editor
        self.existing_entry = existing_entry

        self.key_input: ui.TextInput[V4TicketTypeModal] = ui.TextInput(
            label="Category Key / Slug (e.g. appeals, billing)",
            default=str(existing_entry.get("key", "")) if existing_entry else "",
            placeholder="appeals",
            required=True,
            max_length=32,
        )
        self.label_input: ui.TextInput[V4TicketTypeModal] = ui.TextInput(
            label="Display Label",
            default=str(existing_entry.get("label", "")) if existing_entry else "",
            placeholder="Ban Appeals",
            required=True,
            max_length=80,
        )
        self.emoji_input: ui.TextInput[V4TicketTypeModal] = ui.TextInput(
            label="Emoji",
            default=str(existing_entry.get("emoji", "🎫")) if existing_entry else "🎫",
            placeholder="⚖️",
            required=False,
            max_length=64,
        )
        self.description_input: ui.TextInput[V4TicketTypeModal] = ui.TextInput(
            label="Panel Description",
            style=discord.TextStyle.paragraph,
            default=str(existing_entry.get("description", "")) if existing_entry else "",
            placeholder="Appeal an in-game or Discord punishment.",
            required=False,
            max_length=300,
        )
        self.select_desc_input: ui.TextInput[V4TicketTypeModal] = ui.TextInput(
            label="Dropdown Short Description (optional)",
            default=str(existing_entry.get("select_description", "")) if existing_entry else "",
            placeholder="Appeal a ban or strike",
            required=False,
            max_length=100,
        )
        self.add_item(self.key_input)
        self.add_item(self.label_input)
        self.add_item(self.emoji_input)
        self.add_item(self.description_input)
        self.add_item(self.select_desc_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        raw_key = sanitize_username(self.key_input.value.strip(), fallback="").replace("-", "_")
        label = self.label_input.value.strip()
        if not raw_key or not label:
            await interaction.response.send_message(
                "Please enter both a valid alphanumeric **Key** and a **Display Label**.",
                ephemeral=True,
            )
            return

        emoji = self.emoji_input.value.strip() or "🎫"
        desc = self.description_input.value.strip() or f"Open a **{label}** ticket."
        sel_desc = (self.select_desc_input.value.strip() or desc)[:100]
        short_slug = sanitize_username(raw_key, fallback="support")[:16]

        self.editor.ensure_custom_list()
        updated = False
        for entry in self.editor.wizard.ticket_categories:
            if entry.get("key") == raw_key:
                entry["label"] = label
                entry["emoji"] = emoji
                entry["description"] = desc
                entry["select_description"] = sel_desc
                entry["short_slug"] = short_slug
                updated = True
                break
        if not updated:
            if len(self.editor.wizard.ticket_categories) >= 25:
                await interaction.response.send_message(
                    "Discord allows a maximum of 25 ticket types.",
                    ephemeral=True,
                )
                return
            self.editor.wizard.ticket_categories.append(
                {
                    "key": raw_key,
                    "short_slug": short_slug,
                    "label": label,
                    "emoji": emoji,
                    "description": desc,
                    "select_description": sel_desc,
                    "role_ids": [],
                }
            )
        self.editor.selected_key = raw_key
        self.editor._rebuild_items()
        verb = "Updated" if updated else "Added"
        await interaction.response.edit_message(
            content=self.editor.build_prompt(
                note=f"{em('checkmark', '✅')} {verb} ticket type **{emoji} {label}** (`{raw_key}`)."
            ),
            view=self.editor,
        )


class V4TicketTypesEditorView(ui.View):
    """Interactive editor for custom ticket types and per-category support roles."""

    def __init__(self, wizard: V4SetupFlowView) -> None:
        super().__init__(timeout=600)
        self.wizard = wizard
        active = self._active_entries()
        self.selected_key: str = active[0]["key"] if active else "general"
        self._rebuild_items()

    def _active_entries(self) -> list[dict[str, Any]]:
        if self.wizard.ticket_categories:
            return self.wizard.ticket_categories
        defaults: list[dict[str, Any]] = []
        role_map = {
            "general": self.wizard.ticket_general_role_ids,
            "internal_affairs": self.wizard.ticket_ia_role_ids,
            "executive": self.wizard.ticket_executive_role_ids,
        }
        for key, cat in TICKET_CATEGORIES.items():
            defaults.append(
                {
                    "key": cat.key,
                    "short_slug": cat.short_slug,
                    "label": cat.label,
                    "emoji": cat.emoji,
                    "description": cat.description,
                    "select_description": cat.select_description,
                    "role_ids": list(role_map.get(key, [])),
                }
            )
        return defaults

    def ensure_custom_list(self) -> None:
        """Materialize the 3 defaults into ``wizard.ticket_categories`` when customizing."""
        if not self.wizard.ticket_categories:
            self.wizard.ticket_categories = [dict(e) for e in self._active_entries()]

    def _selected_entry(self) -> dict[str, Any] | None:
        for entry in self._active_entries():
            if entry["key"] == self.selected_key:
                return entry
        entries = self._active_entries()
        return entries[0] if entries else None

    def build_prompt(self, note: str | None = None) -> str:
        mode_label = (
            "Custom Ticket Types"
            if self.wizard.ticket_categories
            else "Default 3 Ticket Types (edit or add to customize)"
        )
        lines: list[str] = []
        for entry in self._active_entries():
            marker = "👉 " if entry["key"] == self.selected_key else "• "
            roles = _format_role_mentions(list(entry.get("role_ids") or []))
            lines.append(
                f"{marker}{entry['emoji']} **{entry['label']}** (`{entry['key']}`) — Roles: {roles}"
            )
        body = (
            f"🏷️ **Ticket Types & Per-Category Roles** — *{mode_label}*\n"
            + "\n".join(lines)
            + "\n\nSelect a ticket type below to assign its roles or edit/remove it, or add a new custom type."
        )
        return f"{note}\n\n{body}" if note else body

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.wizard.author_id:
            await interaction.response.send_message(
                "Only the user who started `/setup` can use these controls.",
                ephemeral=True,
            )
            return False
        return True

    def _rebuild_items(self) -> None:
        self.clear_items()
        entries = self._active_entries()
        if entries and not any(e["key"] == self.selected_key for e in entries):
            self.selected_key = entries[0]["key"]

        # Row 0: Select active ticket type
        options = [
            discord.SelectOption(
                label=str(e["label"])[:100],
                value=str(e["key"])[:100],
                description=(str(e.get("select_description") or e.get("description") or ""))[:100]
                or None,
                default=(e["key"] == self.selected_key),
            )
            for e in entries[:25]
        ]
        type_select: ui.Select[V4TicketTypesEditorView] = ui.Select(
            placeholder="Select a ticket type to edit roles or remove",
            min_values=1,
            max_values=1,
            options=options,
            row=0,
        )

        async def _on_select_type(interaction: discord.Interaction) -> None:
            if type_select.values:
                self.selected_key = type_select.values[0]
            self._rebuild_items()
            await interaction.response.edit_message(content=self.build_prompt(), view=self)

        type_select.callback = _on_select_type  # type: ignore[method-assign]
        self.add_item(type_select)

        # Row 1: Assign roles for the selected ticket type
        current_entry = self._selected_entry()
        current_roles = list(current_entry.get("role_ids") or []) if current_entry else []
        role_select: ui.RoleSelect[V4TicketTypesEditorView] = ui.RoleSelect(
            placeholder=f"Assign support roles for {current_entry['label'] if current_entry else 'category'}"[:150],
            min_values=0,
            max_values=10,
            default_values=_role_defaults(current_roles),
            row=1,
        )

        async def _on_select_roles(interaction: discord.Interaction) -> None:
            new_roles = [r.id for r in role_select.values]
            if self.wizard.ticket_categories:
                for entry in self.wizard.ticket_categories:
                    if entry["key"] == self.selected_key:
                        entry["role_ids"] = new_roles
                        break
            else:
                if self.selected_key == "general":
                    self.wizard.ticket_general_role_ids = new_roles
                elif self.selected_key == "internal_affairs":
                    self.wizard.ticket_ia_role_ids = new_roles
                elif self.selected_key == "executive":
                    self.wizard.ticket_executive_role_ids = new_roles
            self._rebuild_items()
            await interaction.response.edit_message(
                content=self.build_prompt(
                    note=f"{em('checkmark', '✅')} Updated roles for `{self.selected_key}`."
                ),
                view=self,
            )

        role_select.callback = _on_select_roles  # type: ignore[method-assign]
        self.add_item(role_select)

        # Row 2: Add / Edit / Remove / Reset / Back
        add_btn: ui.Button[V4TicketTypesEditorView] = ui.Button(
            label="Add Ticket Type",
            emoji="➕",
            style=discord.ButtonStyle.primary,
            row=2,
        )

        async def _on_add(interaction: discord.Interaction) -> None:
            await interaction.response.send_modal(V4TicketTypeModal(self, None))

        add_btn.callback = _on_add  # type: ignore[method-assign]
        self.add_item(add_btn)

        edit_btn: ui.Button[V4TicketTypesEditorView] = ui.Button(
            label="Edit Selected",
            emoji="✏️",
            style=discord.ButtonStyle.secondary,
            row=2,
        )

        async def _on_edit(interaction: discord.Interaction) -> None:
            await interaction.response.send_modal(
                V4TicketTypeModal(self, self._selected_entry())
            )

        edit_btn.callback = _on_edit  # type: ignore[method-assign]
        self.add_item(edit_btn)

        remove_btn: ui.Button[V4TicketTypesEditorView] = ui.Button(
            label="Remove Selected",
            emoji="🗑️",
            style=discord.ButtonStyle.danger,
            row=2,
        )

        async def _on_remove(interaction: discord.Interaction) -> None:
            self.ensure_custom_list()
            if len(self.wizard.ticket_categories) <= 1:
                await interaction.response.send_message(
                    "You must keep at least one ticket type (or click **Reset Defaults**).",
                    ephemeral=True,
                )
                return
            self.wizard.ticket_categories = [
                e for e in self.wizard.ticket_categories if e["key"] != self.selected_key
            ]
            self.selected_key = self.wizard.ticket_categories[0]["key"]
            self._rebuild_items()
            await interaction.response.edit_message(
                content=self.build_prompt(
                    note=f"{em('checkmark', '✅')} Removed ticket type."
                ),
                view=self,
            )

        remove_btn.callback = _on_remove  # type: ignore[method-assign]
        self.add_item(remove_btn)

        reset_btn: ui.Button[V4TicketTypesEditorView] = ui.Button(
            label="Reset Defaults",
            emoji="🔄",
            style=discord.ButtonStyle.secondary,
            row=2,
        )

        async def _on_reset(interaction: discord.Interaction) -> None:
            self.wizard.ticket_categories = []
            self.selected_key = "general"
            self._rebuild_items()
            await interaction.response.edit_message(
                content=self.build_prompt(
                    note=f"{em('checkmark', '✅')} Reset to the 3 default ticket types."
                ),
                view=self,
            )

        reset_btn.callback = _on_reset  # type: ignore[method-assign]
        self.add_item(reset_btn)

        back_btn: ui.Button[V4TicketTypesEditorView] = ui.Button(
            label="Back to Tickets Step",
            emoji="⬅️",
            style=discord.ButtonStyle.success,
            row=2,
        )

        async def _on_back(interaction: discord.Interaction) -> None:
            self.wizard._rebuild_items()
            await interaction.response.edit_message(
                content=self.wizard.build_prompt(),
                view=self.wizard,
            )

        back_btn.callback = _on_back  # type: ignore[method-assign]
        self.add_item(back_btn)


class V4ReactionRoleEmbedModal(ui.Modal, title="Reaction-Role Panel Embed"):
    """Modal for reaction-role panel embed title and description."""

    def __init__(self, wizard: V4SetupFlowView) -> None:
        super().__init__(timeout=300)
        self.wizard = wizard
        self.title_input: ui.TextInput[V4ReactionRoleEmbedModal] = ui.TextInput(
            label="Embed Title",
            default=wizard.reaction_role_title or "Reaction Roles",
            placeholder="Pick Your Notification Roles",
            required=True,
            max_length=200,
        )
        self.desc_input: ui.TextInput[V4ReactionRoleEmbedModal] = ui.TextInput(
            label="Embed Description",
            style=discord.TextStyle.paragraph,
            default=wizard.reaction_role_description or "",
            placeholder="React below to receive or remove roles automatically.",
            required=False,
            max_length=1000,
        )
        self.add_item(self.title_input)
        self.add_item(self.desc_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        self.wizard.reaction_role_title = self.title_input.value.strip() or None
        self.wizard.reaction_role_description = self.desc_input.value.strip() or None
        await interaction.response.edit_message(
            content=self.wizard.build_prompt(
                note=f"{em('checkmark', '✅')} Updated reaction-role embed title & description."
            ),
            view=self.wizard,
        )


class V4ReactionRoleMappingModal(ui.Modal, title="Add Emoji → Role Mapping"):
    """Modal to add or update a reaction-role emoji-to-role mapping."""

    def __init__(self, wizard: V4SetupFlowView) -> None:
        super().__init__(timeout=300)
        self.wizard = wizard
        default_role = (
            str(wizard._pending_rr_role_id)
            if wizard._pending_rr_role_id is not None
            else ""
        )
        self.emoji_input: ui.TextInput[V4ReactionRoleMappingModal] = ui.TextInput(
            label="Emoji (Unicode or custom <:name:id>)",
            placeholder="🚓",
            required=True,
            max_length=64,
        )
        self.role_input: ui.TextInput[V4ReactionRoleMappingModal] = ui.TextInput(
            label="Role ID or Exact Role Name",
            default=default_role,
            placeholder="123456789012345678 or LEO Ping",
            required=True,
            max_length=100,
        )
        self.label_input: ui.TextInput[V4ReactionRoleMappingModal] = ui.TextInput(
            label="Display Label (optional)",
            placeholder="SSU Pings",
            required=False,
            max_length=100,
        )
        self.add_item(self.emoji_input)
        self.add_item(self.role_input)
        self.add_item(self.label_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        emoji = self.emoji_input.value.strip()
        raw_role = self.role_input.value.strip()
        label = self.label_input.value.strip()

        role_id: int | None = None
        cleaned_id = raw_role.strip("<@&>")
        if cleaned_id.isdigit():
            role_id = int(cleaned_id)
        else:
            roles = getattr(self.wizard.guild, "roles", None) or []
            for role in roles:
                if getattr(role, "name", "").lower() == raw_role.lower():
                    role_id = role.id
                    break

        if not emoji or role_id is None or role_id <= 0:
            await interaction.response.send_message(
                "Please provide a valid emoji and either a numeric Role ID, role selection above, or exact role name.",
                ephemeral=True,
            )
            return

        replaced = False
        for entry in self.wizard.reaction_role_mappings:
            if entry.get("emoji") == emoji:
                entry["role_id"] = role_id
                entry["label"] = label
                replaced = True
                break
        if not replaced:
            self.wizard.reaction_role_mappings.append(
                {"emoji": emoji, "role_id": role_id, "label": label}
            )

        await interaction.response.edit_message(
            content=self.wizard.build_prompt(
                note=f"{em('checkmark', '✅')} Mapped {emoji} → <@&{role_id}>."
            ),
            view=self.wizard,
        )


class V4WelcomeMessageModal(ui.Modal, title="Custom Welcome Message"):
    """Modal for editing the optional welcome message template."""

    def __init__(self, wizard: V4SetupFlowView) -> None:
        super().__init__(timeout=300)
        self.wizard = wizard
        self.message_input: ui.TextInput[V4WelcomeMessageModal] = ui.TextInput(
            label="Welcome Message (blank = default)",
            style=discord.TextStyle.paragraph,
            default=wizard.welcome_message or "",
            placeholder="Welcome {user} to {server}! You are member #{member_count}.",
            required=False,
            max_length=1000,
        )
        self.add_item(self.message_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        self.wizard.welcome_message = self.message_input.value.strip() or None
        await interaction.response.edit_message(
            content=self.wizard.build_prompt(
                note=f"{em('checkmark', '✅')} Updated welcome message."
            ),
            view=self.wizard,
        )


class V4StatsFormatsModal(ui.Modal, title="Live Stats Channel Formats"):
    """Modal for customizing member count and join code channel name formats."""

    def __init__(self, wizard: V4SetupFlowView) -> None:
        super().__init__(timeout=300)
        self.wizard = wizard
        self.member_fmt: ui.TextInput[V4StatsFormatsModal] = ui.TextInput(
            label="Member Count Format (use {count})",
            default=wizard.member_count_format or "",
            placeholder="👥 Members: {count}",
            required=False,
            max_length=80,
        )
        self.code_fmt: ui.TextInput[V4StatsFormatsModal] = ui.TextInput(
            label="Join Code Format (use {code})",
            default=wizard.join_code_format or "",
            placeholder="🔑 Code: {code}",
            required=False,
            max_length=80,
        )
        self.add_item(self.member_fmt)
        self.add_item(self.code_fmt)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        self.wizard.member_count_format = self.member_fmt.value.strip() or None
        self.wizard.join_code_format = self.code_fmt.value.strip() or None
        await interaction.response.edit_message(
            content=self.wizard.build_prompt(
                note=f"{em('checkmark', '✅')} Updated live stats channel formats."
            ),
            view=self.wizard,
        )


class V4BrandingModal(ui.Modal, title="Bot Profile & Server Branding"):
    """Modal for bot server nickname, avatar URL, and status footer text."""

    def __init__(self, wizard: V4SetupFlowView) -> None:
        super().__init__(timeout=300)
        self.wizard = wizard
        self.bot_nickname: ui.TextInput[V4BrandingModal] = ui.TextInput(
            label="Bot Nickname in This Server (blank = default)",
            default=wizard.bot_nickname or "",
            placeholder="e.g. Liberty County RP",
            required=False,
            max_length=32,
        )
        self.bot_avatar_url: ui.TextInput[V4BrandingModal] = ui.TextInput(
            label="Bot Profile Picture URL (blank = keep/default)",
            default=wizard.bot_avatar_url or "",
            placeholder="https://example.com/bot-avatar.png",
            required=False,
            max_length=500,
        )
        self.footer_text: ui.TextInput[V4BrandingModal] = ui.TextInput(
            label="Status Card Footer Text (optional)",
            style=discord.TextStyle.paragraph,
            default=wizard.status_footer_text or "",
            placeholder=DEFAULT_STATUS_FOOTER[:100],
            required=False,
            max_length=500,
        )
        self.add_item(self.bot_nickname)
        self.add_item(self.bot_avatar_url)
        self.add_item(self.footer_text)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        nick = self.bot_nickname.value.strip() or None
        avatar_url = self.bot_avatar_url.value.strip() or None
        footer = self.footer_text.value.strip() or None

        if avatar_url is not None and not is_valid_http_url(avatar_url):
            await interaction.response.send_message(
                "Bot Profile Picture URL must be a valid `http://` or `https://` URL.",
                ephemeral=True,
            )
            return

        bot_member = getattr(self.wizard.guild, "me", None)
        if avatar_url is not None and avatar_url != self.wizard.bot_avatar_url and bot_member is not None:
            await interaction.response.defer(ephemeral=True, thinking=True)
            try:
                raw_bytes = await fetch_avatar_image_bytes(avatar_url)
                await bot_member.edit(
                    nick=nick,
                    avatar=raw_bytes,
                    reason=f"Branding updated in /setup by {interaction.user}",
                )
            except ValueError as exc:
                await interaction.edit_original_response(content=f"{em('failure', '❌')} {exc}")
                return
            except discord.HTTPException as exc:
                await interaction.edit_original_response(
                    content=f"{em('failure', '❌')} Discord rejected the profile update ({exc.status})."
                )
                return

            self.wizard.bot_nickname = nick
            self.wizard.bot_avatar_url = avatar_url
            self.wizard.status_footer_text = footer
            await interaction.edit_original_response(
                content=f"{em('checkmark', '✅')} Updated bot nickname, avatar, and footer!"
            )
            return

        self.wizard.bot_nickname = nick
        self.wizard.bot_avatar_url = avatar_url
        self.wizard.status_footer_text = footer
        await interaction.response.edit_message(
            content=self.wizard.build_prompt(
                note=f"{em('checkmark', '✅')} Updated branding settings."
            ),
            view=self.wizard,
        )


class V4SetupFlowView(ui.View):
    """V4 linear feature-first `/setup` wizard with 3-tier RBAC and direct photo uploads."""

    def __init__(
        self,
        bot: ErlcBot,
        guild: discord.Guild,
        author_id: int,
        existing: GuildConfig | None,
    ) -> None:
        super().__init__(timeout=900)
        self.bot = bot
        self.guild = guild
        self.author_id = author_id
        self.existing = existing

        # Step 0: feature checklist (ordered by ALL_SETUP_FEATURES)
        initial_features = (
            [f for f in ALL_SETUP_FEATURES if f in existing.enabled_features]
            if existing is not None and existing.enabled_features
            else []
        )
        self.selected_features: list[str] = list(initial_features)
        self.step_index: int = 0

        # Step 1: 3-tier RBAC
        self.mod_role_ids: list[int] = list(existing.mod_role_ids) if existing else []
        self.admin_role_ids: list[int] = (
            list(existing.admin_role_ids)
            if existing and existing.admin_role_ids
            else (list(existing.allowed_role_ids) if existing else [])
        )
        self.mod_manager_role_ids: list[int] = (
            list(existing.mod_manager_role_ids) if existing else []
        )
        self.mod_manager_user_ids: list[int] = (
            list(existing.mod_manager_user_ids) if existing else []
        )

        # ER:LC
        self.server_key: str = existing.server_key if existing else ""
        self.authorization: str = existing.authorization if existing else ""
        self.server_name: str | None = existing.server_name if existing else None
        self.session_join_key: str | None = existing.session_join_key if existing else None
        self.status_channel_id: int | None = existing.status_channel_id if existing else None
        self.log_channel_id: int | None = existing.log_channel_id if existing else None
        self.erlc_log_channel_id: int | None = (
            existing.erlc_log_channel_id if existing else None
        )
        self.erlc_log_feeds: list[str] = list(existing.erlc_log_feeds) if existing else []

        # Sessions
        self.ping_role_ids: list[int] = list(existing.ping_role_ids) if existing else []
        self.vote_threshold: int = existing.vote_threshold if existing else 15
        self.schedule_text: str | None = existing.schedule_text if existing else None
        self.status_footer_text: str | None = (
            existing.status_footer_text if existing else None
        )
        self.status_banner_url: str | None = existing.status_banner_url if existing else None
        self.vote_banner_url: str | None = existing.vote_banner_url if existing else None
        self.session_banner_url: str | None = existing.session_banner_url if existing else None
        self.shutdown_banner_url: str | None = (
            existing.shutdown_banner_url if existing else None
        )
        self.reminder_banner_url: str | None = (
            existing.reminder_banner_url if existing else None
        )
        self._upload_banner_slot: str = "session_banner"

        # Tickets
        self.ticket_panel_channel_id: int | None = (
            existing.ticket_panel_channel_id if existing else None
        )
        self.ticket_category_id: int | None = (
            existing.ticket_category_id if existing else None
        )
        self.ticket_per_category_limit: bool = (
            existing.ticket_per_category_limit if existing else False
        )
        self.ticket_require_modal: bool = (
            existing.ticket_require_modal if existing else True
        )
        self.ticket_banner_url: str | None = existing.ticket_banner_url if existing else None
        self.ticket_logo_url: str | None = existing.ticket_logo_url if existing else None
        self.ticket_categories: list[dict[str, Any]] = (
            [dict(cat) for cat in existing.ticket_categories] if existing else []
        )
        self.ticket_general_role_ids: list[int] = (
            list(existing.ticket_general_role_ids) if existing else []
        )
        self.ticket_ia_role_ids: list[int] = (
            list(existing.ticket_ia_role_ids) if existing else []
        )
        self.ticket_executive_role_ids: list[int] = (
            list(existing.ticket_executive_role_ids) if existing else []
        )
        self._upload_ticket_slot: str = "ticket_banner"

        # Music
        self.dj_role_ids: list[int] = list(existing.dj_role_ids) if existing else []

        # Staff Management
        self.staff_promotions_channel_id: int | None = (
            existing.staff_promotions_channel_id if existing else None
        )
        self.staff_infractions_channel_id: int | None = (
            existing.staff_infractions_channel_id if existing else None
        )

        # Feedback
        self.feedback_channel_id: int | None = (
            existing.feedback_channel_id if existing else None
        )
        self.feedback_panel_channel_id: int | None = (
            existing.feedback_panel_channel_id if existing else None
        )

        # Mod Scenes
        self.mod_scene_lobby_vc_id: int | None = (
            existing.mod_scene_lobby_vc_id if existing else None
        )

        # Auto-Roles & Reaction Roles
        self.join_role_ids: list[int] = list(existing.join_role_ids) if existing else []
        self.reaction_role_channel_id: int | None = (
            existing.reaction_role_channel_id if existing else None
        )
        self.reaction_role_message_id: int | None = (
            existing.reaction_role_message_id if existing else None
        )
        self.reaction_role_title: str | None = (
            existing.reaction_role_title if existing else None
        )
        self.reaction_role_description: str | None = (
            existing.reaction_role_description if existing else None
        )
        self.reaction_role_mappings: list[dict[str, Any]] = (
            [dict(m) for m in existing.reaction_role_mappings] if existing else []
        )
        self._pending_rr_role_id: int | None = None

        # Welcome
        self.welcome_channel_id: int | None = (
            existing.welcome_channel_id if existing else None
        )
        self.welcome_message: str | None = existing.welcome_message if existing else None

        # Live Stats Channels
        self.member_count_channel_id: int | None = (
            existing.member_count_channel_id if existing else None
        )
        self.member_count_format: str | None = (
            existing.member_count_format if existing else None
        )
        self.join_code_channel_id: int | None = (
            existing.join_code_channel_id if existing else None
        )
        self.join_code_format: str | None = (
            existing.join_code_format if existing else None
        )

        # Branding
        self.bot_nickname: str | None = existing.bot_nickname if existing else None
        self.bot_avatar_url: str | None = existing.bot_avatar_url if existing else None

        self._rebuild_items()

    @property
    def steps(self) -> list[str]:
        ordered_features = [
            f for f in ALL_SETUP_FEATURES if f in self.selected_features
        ]
        return ["features", "permissions", *ordered_features]

    @property
    def current_step(self) -> str:
        steps = self.steps
        idx = max(0, min(self.step_index, len(steps) - 1))
        self.step_index = idx
        return steps[idx]

    @property
    def total_config_steps(self) -> int:
        # Exclude Step 0 (feature checklist) so Permissions is Step 1 of Y
        return len(self.steps) - 1

    def set_selected_features(self, features: list[str]) -> None:
        self.selected_features = [f for f in ALL_SETUP_FEATURES if f in features]
        if self.step_index >= len(self.steps):
            self.step_index = max(0, len(self.steps) - 1)
        self._rebuild_items()

    def go_next(self) -> str:
        if self.step_index < len(self.steps) - 1:
            self.step_index += 1
        self._rebuild_items()
        return self.current_step

    def go_back(self) -> str:
        if self.step_index > 0:
            self.step_index -= 1
        self._rebuild_items()
        return self.current_step

    def _step_header(self, title: str) -> str:
        if self.step_index == 0:
            return f"🧭 **Step 0 — {title}**"
        return f"🧭 **Step {self.step_index} of {self.total_config_steps} — {title}**"

    def build_prompt(self, note: str | None = None) -> str:
        step = self.current_step
        body = self._build_step_body(step)
        return f"{note}\n\n{body}" if note else body

    def _build_step_body(self, step: str) -> str:
        if step == "features":
            lines = []
            for feat in ALL_SETUP_FEATURES:
                title, icon, desc = SETUP_FEATURE_META[feat]
                mark = "✅" if feat in self.selected_features else "⬜"
                lines.append(f"{mark} {icon} **{title}** — {desc}")
            selected_count = len(self.selected_features)
            return (
                f"{self._step_header('Feature Checklist')}\n"
                "Choose which features you want to configure in this server. "
                "You'll step through **Permissions** followed by **only** the features you check below.\n\n"
                + "\n".join(lines)
                + f"\n\n**Selected:** {selected_count} / {len(ALL_SETUP_FEATURES)} features"
            )

        if step == "permissions":
            return (
                f"{self._step_header('Permissions (3-Tier RBAC)')}\n"
                "Configure who can moderate ER:LC and manage this bot:\n"
                f"• **Tier 1 — Mods** (mod-level in-game commands only; no ban/shutdown): {_format_role_mentions(self.mod_role_ids)}\n"
                f"• **Tier 2 — Admins** (all ER:LC in-game commands): {_format_role_mentions(self.admin_role_ids)}\n"
                f"• **Tier 3 — Mod Managers (Roles)** (`/setup`, `/customize`, `/upload`, sessions, staff mgmt, autoroles): {_format_role_mentions(self.mod_manager_role_ids)}\n"
                f"• **Tier 3 — Mod Managers (Specific Users):** {_format_user_mentions(self.mod_manager_user_ids)}"
            )

        if step == "erlc":
            key_status = (
                f"Configured (`{self.server_name or 'Connected'}`)"
                if self.server_key
                else "Not set"
            )
            feeds = ", ".join(f"`{f}`" for f in self.erlc_log_feeds) or "None"
            return (
                f"{self._step_header('ER:LC Integration & Live Status')}\n"
                f"• **Server API Key:** {key_status}\n"
                f"• **Status & Session Channel:** {_format_channel_mention(self.status_channel_id)}\n"
                f"• **Command Log Channel:** {_format_channel_mention(self.log_channel_id)}\n"
                f"• **ER:LC Live Feed Channel:** {_format_channel_mention(self.erlc_log_channel_id)}\n"
                f"• **Enabled Feeds:** {feeds}"
            )

        if step == "sessions":
            banners_set = sum(
                1
                for u in (
                    self.status_banner_url,
                    self.vote_banner_url,
                    self.session_banner_url,
                    self.shutdown_banner_url,
                    self.reminder_banner_url,
                )
                if u
            )
            slot_label = UPLOAD_SLOT_LABELS.get(
                self._upload_banner_slot, self._upload_banner_slot
            )
            return (
                f"{self._step_header('Session Hosting & SSU Reminders')}\n"
                f"• **Ping Roles:** {_format_role_mentions(self.ping_role_ids)}\n"
                f"• **Vote Threshold (`/ssv`):** {self.vote_threshold} votes\n"
                f"• **SSU Schedule:** {'Configured' if self.schedule_text else 'Not set'}\n"
                f"• **Banners Set:** {banners_set} / 5 (Status, Vote, Startup, Shutdown, Reminder)\n"
                f"• **Direct Upload Target:** {slot_label}"
            )

        if step == "tickets":
            limit_mode = (
                "1 per category" if self.ticket_per_category_limit else "1 total per user"
            )
            modal_mode = "ON" if self.ticket_require_modal else "OFF"
            active_cats = get_guild_ticket_categories(self.build_config())
            cat_summary = ", ".join(
                f"{c.emoji} {c.label}" for c in active_cats.values()
            )
            slot_label = UPLOAD_SLOT_LABELS.get(
                self._upload_ticket_slot, self._upload_ticket_slot
            )
            return (
                f"{self._step_header('Support Tickets')}\n"
                f"• **Ticket Embed Channel:** {_format_channel_mention(self.ticket_panel_channel_id)}\n"
                f"• **Ticket Category:** {_format_channel_mention(self.ticket_category_id)}\n"
                f"• **Ticket Limit:** {limit_mode} • **Pre-Open Modal:** {modal_mode}\n"
                f"• **Ticket Types ({len(active_cats)}):** {cat_summary}\n"
                f"• **Ticket Banner:** {'Set' if self.ticket_banner_url else 'Not set'} • "
                f"**Ticket Logo:** {'Set' if self.ticket_logo_url else 'Not set'}\n"
                f"• **Direct Upload Target:** {slot_label}"
            )

        if step == "music":
            return (
                f"{self._step_header('VC Music Player')}\n"
                f"• **DJ Roles:** {_format_role_mentions(self.dj_role_ids)} "
                "(leave blank to allow everyone in VC)"
            )

        if step == "staff_management":
            return (
                f"{self._step_header('Staff Promotions, Demotions & Infractions')}\n"
                f"• **Promotions Log Channel:** {_format_channel_mention(self.staff_promotions_channel_id)}\n"
                f"• **Infractions & Demotions Log Channel:** {_format_channel_mention(self.staff_infractions_channel_id)}"
            )

        if step == "feedback":
            return (
                f"{self._step_header('Staff Feedback')}\n"
                f"• **Feedback Reviews Channel:** {_format_channel_mention(self.feedback_channel_id)}\n"
                f"• **Feedback Embed Channel:** {_format_channel_mention(self.feedback_panel_channel_id)}"
            )

        if step == "mod_scenes":
            return (
                f"{self._step_header('Mod Scenes')}\n"
                f"• **Join-to-Create Lobby VC:** {_format_channel_mention(self.mod_scene_lobby_vc_id)}"
            )

        if step == "autoroles":
            mapping_lines = (
                "\n".join(
                    f"  - {m['emoji']} → <@&{m['role_id']}>"
                    + (f" ({m['label']})" if m.get("label") else "")
                    for m in self.reaction_role_mappings
                )
                if self.reaction_role_mappings
                else "  - None configured yet"
            )
            return (
                f"{self._step_header('Auto-Roles & Reaction Roles')}\n"
                f"• **Join Auto-Roles:** {_format_role_mentions(self.join_role_ids)}\n"
                f"• **Reaction-Role Channel:** {_format_channel_mention(self.reaction_role_channel_id)}\n"
                f"• **Embed Title:** {self.reaction_role_title or 'Reaction Roles'}\n"
                f"• **Emoji → Role Mappings ({len(self.reaction_role_mappings)}):**\n{mapping_lines}"
            )

        if step == "welcome":
            preview = (
                f"`{self.welcome_message[:120]}`"
                if self.welcome_message
                else "Default welcome embed"
            )
            return (
                f"{self._step_header('Welcome Messages')}\n"
                f"• **Welcome Channel:** {_format_channel_mention(self.welcome_channel_id)}\n"
                f"• **Custom Message:** {preview}"
            )

        if step == "stats_channels":
            return (
                f"{self._step_header('Live Stats Channels')}\n"
                f"• **Member Count Channel:** {_format_channel_mention(self.member_count_channel_id)} "
                f"(Format: `{self.member_count_format or 'Members: {count}'}`)\n"
                f"• **In-Game Join Code Channel:** {_format_channel_mention(self.join_code_channel_id)} "
                f"(Format: `{self.join_code_format or 'Join Code: {code}'}`)"
            )

        # branding
        return (
            f"{self._step_header('Bot Profile & Server Branding')}\n"
            f"• **Bot Server Nickname:** {self.bot_nickname or 'Default bot name'}\n"
            f"• **Bot Profile Picture:** {'Custom image set' if self.bot_avatar_url else 'Default avatar'}\n"
            f"• **Status Footer:** {'Custom footer set' if self.status_footer_text else 'Default footer'}"
        )

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message(
                "Only the staff member who started `/setup` can use these controls.",
                ephemeral=True,
            )
            return False
        return True

    def _add_navigation_buttons(
        self,
        row: int,
        *,
        include_back: bool = True,
        include_skip: bool = True,
    ) -> None:
        is_last = self.step_index >= len(self.steps) - 1

        if include_back and self.step_index > 0:
            back_btn: ui.Button[V4SetupFlowView] = ui.Button(
                label="← Back",
                style=discord.ButtonStyle.secondary,
                row=row,
            )

            async def _on_back(interaction: discord.Interaction) -> None:
                self.go_back()
                await interaction.response.edit_message(
                    content=self.build_prompt(), view=self
                )

            back_btn.callback = _on_back  # type: ignore[method-assign]
            self.add_item(back_btn)

        if include_skip and self.step_index > 0 and not is_last:
            skip_btn: ui.Button[V4SetupFlowView] = ui.Button(
                label="Skip",
                style=discord.ButtonStyle.secondary,
                row=row,
            )

            async def _on_skip(interaction: discord.Interaction) -> None:
                self.go_next()
                await interaction.response.edit_message(
                    content=self.build_prompt(), view=self
                )

            skip_btn.callback = _on_skip  # type: ignore[method-assign]
            self.add_item(skip_btn)

        if not is_last:
            next_btn: ui.Button[V4SetupFlowView] = ui.Button(
                label="Next →",
                style=discord.ButtonStyle.primary,
                row=row,
            )

            async def _on_next(interaction: discord.Interaction) -> None:
                self.go_next()
                await interaction.response.edit_message(
                    content=self.build_prompt(), view=self
                )

            next_btn.callback = _on_next  # type: ignore[method-assign]
            self.add_item(next_btn)

        save_btn: ui.Button[V4SetupFlowView] = ui.Button(
            label="Save & Finish",
            emoji="💾",
            style=discord.ButtonStyle.success,
            row=row,
        )

        async def _on_save(interaction: discord.Interaction) -> None:
            await self.save_and_finish(interaction)

        save_btn.callback = _on_save  # type: ignore[method-assign]
        self.add_item(save_btn)

    def _rebuild_items(self) -> None:
        self.clear_items()
        step = self.current_step

        if step == "features":
            self._build_features_items()
        elif step == "permissions":
            self._build_permissions_items()
        elif step == "erlc":
            self._build_erlc_items()
        elif step == "sessions":
            self._build_sessions_items()
        elif step == "tickets":
            self._build_tickets_items()
        elif step == "music":
            self._build_music_items()
        elif step == "staff_management":
            self._build_staff_management_items()
        elif step == "feedback":
            self._build_feedback_items()
        elif step == "mod_scenes":
            self._build_mod_scenes_items()
        elif step == "autoroles":
            self._build_autoroles_items()
        elif step == "welcome":
            self._build_welcome_items()
        elif step == "stats_channels":
            self._build_stats_channels_items()
        elif step == "branding":
            self._build_branding_items()

    def _build_features_items(self) -> None:
        options = [
            discord.SelectOption(
                label=SETUP_FEATURE_META[feat][0][:100],
                value=feat,
                emoji=SETUP_FEATURE_META[feat][1],
                description=SETUP_FEATURE_META[feat][2][:100],
                default=(feat in self.selected_features),
            )
            for feat in ALL_SETUP_FEATURES
        ]
        feat_select: ui.Select[V4SetupFlowView] = ui.Select(
            placeholder="Select features to configure in this server",
            min_values=0,
            max_values=len(ALL_SETUP_FEATURES),
            options=options,
            row=0,
        )

        async def _on_select_features(interaction: discord.Interaction) -> None:
            self.set_selected_features(list(feat_select.values))
            await interaction.response.edit_message(
                content=self.build_prompt(), view=self
            )

        feat_select.callback = _on_select_features  # type: ignore[method-assign]
        self.add_item(feat_select)

        select_all_btn: ui.Button[V4SetupFlowView] = ui.Button(
            label="Select All",
            emoji="✅",
            style=discord.ButtonStyle.secondary,
            row=1,
        )

        async def _on_select_all(interaction: discord.Interaction) -> None:
            self.set_selected_features(list(ALL_SETUP_FEATURES))
            await interaction.response.edit_message(
                content=self.build_prompt(), view=self
            )

        select_all_btn.callback = _on_select_all  # type: ignore[method-assign]
        self.add_item(select_all_btn)

        clear_btn: ui.Button[V4SetupFlowView] = ui.Button(
            label="Clear All",
            emoji="🧹",
            style=discord.ButtonStyle.secondary,
            row=1,
        )

        async def _on_clear_all(interaction: discord.Interaction) -> None:
            self.set_selected_features([])
            await interaction.response.edit_message(
                content=self.build_prompt(), view=self
            )

        clear_btn.callback = _on_clear_all  # type: ignore[method-assign]
        self.add_item(clear_btn)

        self._add_navigation_buttons(row=1, include_back=False, include_skip=False)

    def _build_permissions_items(self) -> None:
        mod_select: ui.RoleSelect[V4SetupFlowView] = ui.RoleSelect(
            placeholder="Tier 1 — Mods (mod-level ER:LC commands only)",
            min_values=0,
            max_values=10,
            default_values=_role_defaults(self.mod_role_ids),
            row=0,
        )

        async def _on_mods(interaction: discord.Interaction) -> None:
            self.mod_role_ids = [r.id for r in mod_select.values]
            await interaction.response.edit_message(
                content=self.build_prompt(), view=self
            )

        mod_select.callback = _on_mods  # type: ignore[method-assign]
        self.add_item(mod_select)

        admin_select: ui.RoleSelect[V4SetupFlowView] = ui.RoleSelect(
            placeholder="Tier 2 — Admins (all ER:LC in-game commands)",
            min_values=0,
            max_values=10,
            default_values=_role_defaults(self.admin_role_ids),
            row=1,
        )

        async def _on_admins(interaction: discord.Interaction) -> None:
            self.admin_role_ids = [r.id for r in admin_select.values]
            await interaction.response.edit_message(
                content=self.build_prompt(), view=self
            )

        admin_select.callback = _on_admins  # type: ignore[method-assign]
        self.add_item(admin_select)

        mgr_role_select: ui.RoleSelect[V4SetupFlowView] = ui.RoleSelect(
            placeholder="Tier 3 — Mod Manager Roles (/setup, /customize, sessions, etc.)",
            min_values=0,
            max_values=10,
            default_values=_role_defaults(self.mod_manager_role_ids),
            row=2,
        )

        async def _on_mgr_roles(interaction: discord.Interaction) -> None:
            self.mod_manager_role_ids = [r.id for r in mgr_role_select.values]
            await interaction.response.edit_message(
                content=self.build_prompt(), view=self
            )

        mgr_role_select.callback = _on_mgr_roles  # type: ignore[method-assign]
        self.add_item(mgr_role_select)

        mgr_user_select: ui.UserSelect[V4SetupFlowView] = ui.UserSelect(
            placeholder="Tier 3 — Mod Manager Users (select specific people)",
            min_values=0,
            max_values=10,
            default_values=_user_defaults(self.mod_manager_user_ids),
            row=3,
        )

        async def _on_mgr_users(interaction: discord.Interaction) -> None:
            self.mod_manager_user_ids = [u.id for u in mgr_user_select.values]
            await interaction.response.edit_message(
                content=self.build_prompt(), view=self
            )

        mgr_user_select.callback = _on_mgr_users  # type: ignore[method-assign]
        self.add_item(mgr_user_select)

        self._add_navigation_buttons(row=4)

    def _build_erlc_items(self) -> None:
        status_ch: ui.ChannelSelect[V4SetupFlowView] = ui.ChannelSelect(
            channel_types=[discord.ChannelType.text, discord.ChannelType.news],
            placeholder="Select live status & session announcements channel",
            min_values=0,
            max_values=1,
            default_values=_channel_defaults(self.status_channel_id),
            row=0,
        )

        async def _on_status_ch(interaction: discord.Interaction) -> None:
            self.status_channel_id = status_ch.values[0].id if status_ch.values else None
            await interaction.response.edit_message(
                content=self.build_prompt(), view=self
            )

        status_ch.callback = _on_status_ch  # type: ignore[method-assign]
        self.add_item(status_ch)

        log_ch: ui.ChannelSelect[V4SetupFlowView] = ui.ChannelSelect(
            channel_types=[discord.ChannelType.text, discord.ChannelType.news],
            placeholder="(Optional) Select in-game command log channel",
            min_values=0,
            max_values=1,
            default_values=_channel_defaults(self.log_channel_id),
            row=1,
        )

        async def _on_log_ch(interaction: discord.Interaction) -> None:
            self.log_channel_id = log_ch.values[0].id if log_ch.values else None
            await interaction.response.edit_message(
                content=self.build_prompt(), view=self
            )

        log_ch.callback = _on_log_ch  # type: ignore[method-assign]
        self.add_item(log_ch)

        erlc_log_ch: ui.ChannelSelect[V4SetupFlowView] = ui.ChannelSelect(
            channel_types=[discord.ChannelType.text, discord.ChannelType.news],
            placeholder="(Optional) Select ER:LC live feed channel",
            min_values=0,
            max_values=1,
            default_values=_channel_defaults(self.erlc_log_channel_id),
            row=2,
        )

        async def _on_erlc_log_ch(interaction: discord.Interaction) -> None:
            self.erlc_log_channel_id = (
                erlc_log_ch.values[0].id if erlc_log_ch.values else None
            )
            await interaction.response.edit_message(
                content=self.build_prompt(), view=self
            )

        erlc_log_ch.callback = _on_erlc_log_ch  # type: ignore[method-assign]
        self.add_item(erlc_log_ch)

        feed_options = [
            discord.SelectOption(
                label="Join / Leave Logs",
                value="joinlogs",
                emoji="🚪",
                default=("joinlogs" in self.erlc_log_feeds),
            ),
            discord.SelectOption(
                label="Kill Logs",
                value="killlogs",
                emoji="💀",
                default=("killlogs" in self.erlc_log_feeds),
            ),
            discord.SelectOption(
                label="In-Game Command Logs",
                value="commandlogs",
                emoji="⚙️",
                default=("commandlogs" in self.erlc_log_feeds),
            ),
            discord.SelectOption(
                label="Mod Calls",
                value="modcalls",
                emoji="🚨",
                default=("modcalls" in self.erlc_log_feeds),
            ),
        ]
        feeds_select: ui.Select[V4SetupFlowView] = ui.Select(
            placeholder="(Optional) Choose ER:LC live feeds to stream",
            min_values=0,
            max_values=4,
            options=feed_options,
            row=3,
        )

        async def _on_feeds(interaction: discord.Interaction) -> None:
            self.erlc_log_feeds = list(feeds_select.values)
            await interaction.response.edit_message(
                content=self.build_prompt(), view=self
            )

        feeds_select.callback = _on_feeds  # type: ignore[method-assign]
        self.add_item(feeds_select)

        key_label = "Server Key" if get_global_erlc_authorization() else "API Keys"
        key_btn: ui.Button[V4SetupFlowView] = ui.Button(
            label=key_label,
            emoji="🔑",
            style=discord.ButtonStyle.primary,
            row=4,
        )

        async def _on_key(interaction: discord.Interaction) -> None:
            await interaction.response.send_modal(V4ServerKeyModal(self))

        key_btn.callback = _on_key  # type: ignore[method-assign]
        self.add_item(key_btn)

        self._add_navigation_buttons(row=4)

    def _build_sessions_items(self) -> None:
        ping_select: ui.RoleSelect[V4SetupFlowView] = ui.RoleSelect(
            placeholder="Select ping roles for /ssv, /ss, and /su reminder",
            min_values=0,
            max_values=10,
            default_values=_role_defaults(self.ping_role_ids),
            row=0,
        )

        async def _on_pings(interaction: discord.Interaction) -> None:
            self.ping_role_ids = [r.id for r in ping_select.values]
            await interaction.response.edit_message(
                content=self.build_prompt(), view=self
            )

        ping_select.callback = _on_pings  # type: ignore[method-assign]
        self.add_item(ping_select)

        banner_slots = (
            "status_banner",
            "vote_banner",
            "session_banner",
            "shutdown_banner",
            "reminder_banner",
        )
        slot_select: ui.Select[V4SetupFlowView] = ui.Select(
            placeholder="Choose banner slot for direct photo upload",
            min_values=1,
            max_values=1,
            options=[
                discord.SelectOption(
                    label=UPLOAD_SLOT_LABELS[s],
                    value=s,
                    default=(s == self._upload_banner_slot),
                )
                for s in banner_slots
            ],
            row=1,
        )

        async def _on_slot(interaction: discord.Interaction) -> None:
            if slot_select.values:
                self._upload_banner_slot = slot_select.values[0]
            await interaction.response.edit_message(
                content=self.build_prompt(), view=self
            )

        slot_select.callback = _on_slot  # type: ignore[method-assign]
        self.add_item(slot_select)

        settings_btn: ui.Button[V4SetupFlowView] = ui.Button(
            label="Vote, Schedule & Footer",
            emoji="⚙️",
            style=discord.ButtonStyle.secondary,
            row=2,
        )

        async def _on_settings(interaction: discord.Interaction) -> None:
            await interaction.response.send_modal(V4SessionSettingsModal(self))

        settings_btn.callback = _on_settings  # type: ignore[method-assign]
        self.add_item(settings_btn)

        banners_btn: ui.Button[V4SetupFlowView] = ui.Button(
            label="Banner URLs",
            emoji="🖼️",
            style=discord.ButtonStyle.secondary,
            row=2,
        )

        async def _on_banners(interaction: discord.Interaction) -> None:
            await interaction.response.send_modal(V4BannersModal(self))

        banners_btn.callback = _on_banners  # type: ignore[method-assign]
        self.add_item(banners_btn)

        upload_btn: ui.Button[V4SetupFlowView] = ui.Button(
            label="Upload Photo Directly",
            emoji="📤",
            style=discord.ButtonStyle.success,
            row=2,
        )

        async def _on_upload(interaction: discord.Interaction) -> None:
            slot = self._upload_banner_slot
            cfg = self.build_config()

            def _sync_url(saved_url: str) -> None:
                attr = UPLOAD_SLOT_CONFIG_ATTR.get(slot)
                if attr:
                    setattr(self, attr, saved_url or None)

            await prompt_direct_photo_upload(
                self.bot,
                interaction,
                self.guild,
                cfg,
                slot,
                on_saved=_sync_url,
            )

        upload_btn.callback = _on_upload  # type: ignore[method-assign]
        self.add_item(upload_btn)

        self._add_navigation_buttons(row=3)

    def _build_tickets_items(self) -> None:
        panel_select: ui.ChannelSelect[V4SetupFlowView] = ui.ChannelSelect(
            channel_types=[discord.ChannelType.text, discord.ChannelType.news],
            placeholder="Select Ticket Support embed channel",
            min_values=0,
            max_values=1,
            default_values=_channel_defaults(self.ticket_panel_channel_id),
            row=0,
        )

        async def _on_panel_ch(interaction: discord.Interaction) -> None:
            self.ticket_panel_channel_id = (
                panel_select.values[0].id if panel_select.values else None
            )
            await interaction.response.edit_message(
                content=self.build_prompt(), view=self
            )

        panel_select.callback = _on_panel_ch  # type: ignore[method-assign]
        self.add_item(panel_select)

        cat_select: ui.ChannelSelect[V4SetupFlowView] = ui.ChannelSelect(
            channel_types=[discord.ChannelType.category],
            placeholder="Select Ticket Support category channel",
            min_values=0,
            max_values=1,
            default_values=_channel_defaults(self.ticket_category_id),
            row=1,
        )

        async def _on_cat(interaction: discord.Interaction) -> None:
            self.ticket_category_id = cat_select.values[0].id if cat_select.values else None
            await interaction.response.edit_message(
                content=self.build_prompt(), view=self
            )

        cat_select.callback = _on_cat  # type: ignore[method-assign]
        self.add_item(cat_select)

        slot_select: ui.Select[V4SetupFlowView] = ui.Select(
            placeholder="Choose ticket photo slot for direct upload",
            min_values=1,
            max_values=1,
            options=[
                discord.SelectOption(
                    label=UPLOAD_SLOT_LABELS[s],
                    value=s,
                    default=(s == self._upload_ticket_slot),
                )
                for s in ("ticket_banner", "ticket_logo")
            ],
            row=2,
        )

        async def _on_ticket_slot(interaction: discord.Interaction) -> None:
            if slot_select.values:
                self._upload_ticket_slot = slot_select.values[0]
            await interaction.response.edit_message(
                content=self.build_prompt(), view=self
            )

        slot_select.callback = _on_ticket_slot  # type: ignore[method-assign]
        self.add_item(slot_select)

        limit_btn: ui.Button[V4SetupFlowView] = ui.Button(
            label=(
                "Limit: 1/Category"
                if self.ticket_per_category_limit
                else "Limit: 1 Total"
            ),
            emoji="🔀",
            style=(
                discord.ButtonStyle.success
                if self.ticket_per_category_limit
                else discord.ButtonStyle.secondary
            ),
            row=3,
        )

        async def _on_limit(interaction: discord.Interaction) -> None:
            self.ticket_per_category_limit = not self.ticket_per_category_limit
            self._rebuild_items()
            await interaction.response.edit_message(
                content=self.build_prompt(), view=self
            )

        limit_btn.callback = _on_limit  # type: ignore[method-assign]
        self.add_item(limit_btn)

        modal_btn: ui.Button[V4SetupFlowView] = ui.Button(
            label=(
                "Pre-Open Modal: ON"
                if self.ticket_require_modal
                else "Pre-Open Modal: OFF"
            ),
            emoji="📝",
            style=(
                discord.ButtonStyle.success
                if self.ticket_require_modal
                else discord.ButtonStyle.secondary
            ),
            row=3,
        )

        async def _on_modal_toggle(interaction: discord.Interaction) -> None:
            self.ticket_require_modal = not self.ticket_require_modal
            self._rebuild_items()
            await interaction.response.edit_message(
                content=self.build_prompt(), view=self
            )

        modal_btn.callback = _on_modal_toggle  # type: ignore[method-assign]
        self.add_item(modal_btn)

        types_btn: ui.Button[V4SetupFlowView] = ui.Button(
            label="Custom Ticket Types",
            emoji="🏷️",
            style=discord.ButtonStyle.primary,
            row=3,
        )

        async def _on_types(interaction: discord.Interaction) -> None:
            editor = V4TicketTypesEditorView(self)
            await interaction.response.edit_message(
                content=editor.build_prompt(), view=editor
            )

        types_btn.callback = _on_types  # type: ignore[method-assign]
        self.add_item(types_btn)

        banner_url_btn: ui.Button[V4SetupFlowView] = ui.Button(
            label="Banner & Logo URLs",
            emoji="🖼️",
            style=discord.ButtonStyle.secondary,
            row=3,
        )

        async def _on_banner_urls(interaction: discord.Interaction) -> None:
            await interaction.response.send_modal(V4TicketBannersModal(self))

        banner_url_btn.callback = _on_banner_urls  # type: ignore[method-assign]
        self.add_item(banner_url_btn)

        upload_btn: ui.Button[V4SetupFlowView] = ui.Button(
            label="Upload Photo Directly",
            emoji="📤",
            style=discord.ButtonStyle.success,
            row=3,
        )

        async def _on_upload_ticket_img(interaction: discord.Interaction) -> None:
            slot = self._upload_ticket_slot
            cfg = self.build_config()

            def _sync_url(saved_url: str) -> None:
                attr = UPLOAD_SLOT_CONFIG_ATTR.get(slot)
                if attr:
                    setattr(self, attr, saved_url or None)

            await prompt_direct_photo_upload(
                self.bot,
                interaction,
                self.guild,
                cfg,
                slot,
                on_saved=_sync_url,
            )

        upload_btn.callback = _on_upload_ticket_img  # type: ignore[method-assign]
        self.add_item(upload_btn)

        self._add_navigation_buttons(row=4)

    def _build_music_items(self) -> None:
        dj_select: ui.RoleSelect[V4SetupFlowView] = ui.RoleSelect(
            placeholder="(Optional) Select DJ roles allowed to control music",
            min_values=0,
            max_values=10,
            default_values=_role_defaults(self.dj_role_ids),
            row=0,
        )

        async def _on_dj(interaction: discord.Interaction) -> None:
            self.dj_role_ids = [r.id for r in dj_select.values]
            await interaction.response.edit_message(
                content=self.build_prompt(), view=self
            )

        dj_select.callback = _on_dj  # type: ignore[method-assign]
        self.add_item(dj_select)

        self._add_navigation_buttons(row=1)

    def _build_staff_management_items(self) -> None:
        promo_ch: ui.ChannelSelect[V4SetupFlowView] = ui.ChannelSelect(
            channel_types=[discord.ChannelType.text, discord.ChannelType.news],
            placeholder="Select Staff Promotions log channel",
            min_values=0,
            max_values=1,
            default_values=_channel_defaults(self.staff_promotions_channel_id),
            row=0,
        )

        async def _on_promo(interaction: discord.Interaction) -> None:
            self.staff_promotions_channel_id = (
                promo_ch.values[0].id if promo_ch.values else None
            )
            await interaction.response.edit_message(
                content=self.build_prompt(), view=self
            )

        promo_ch.callback = _on_promo  # type: ignore[method-assign]
        self.add_item(promo_ch)

        inf_ch: ui.ChannelSelect[V4SetupFlowView] = ui.ChannelSelect(
            channel_types=[discord.ChannelType.text, discord.ChannelType.news],
            placeholder="Select Staff Infractions & Demotions log channel",
            min_values=0,
            max_values=1,
            default_values=_channel_defaults(self.staff_infractions_channel_id),
            row=1,
        )

        async def _on_inf(interaction: discord.Interaction) -> None:
            self.staff_infractions_channel_id = (
                inf_ch.values[0].id if inf_ch.values else None
            )
            await interaction.response.edit_message(
                content=self.build_prompt(), view=self
            )

        inf_ch.callback = _on_inf  # type: ignore[method-assign]
        self.add_item(inf_ch)

        self._add_navigation_buttons(row=2)

    def _build_feedback_items(self) -> None:
        fb_ch: ui.ChannelSelect[V4SetupFlowView] = ui.ChannelSelect(
            channel_types=[discord.ChannelType.text, discord.ChannelType.news],
            placeholder="Select Staff Feedback reviews channel",
            min_values=0,
            max_values=1,
            default_values=_channel_defaults(self.feedback_channel_id),
            row=0,
        )

        async def _on_fb(interaction: discord.Interaction) -> None:
            self.feedback_channel_id = fb_ch.values[0].id if fb_ch.values else None
            await interaction.response.edit_message(
                content=self.build_prompt(), view=self
            )

        fb_ch.callback = _on_fb  # type: ignore[method-assign]
        self.add_item(fb_ch)

        fb_panel_ch: ui.ChannelSelect[V4SetupFlowView] = ui.ChannelSelect(
            channel_types=[discord.ChannelType.text, discord.ChannelType.news],
            placeholder="Select Staff Feedback embed channel",
            min_values=0,
            max_values=1,
            default_values=_channel_defaults(self.feedback_panel_channel_id),
            row=1,
        )

        async def _on_fb_panel(interaction: discord.Interaction) -> None:
            self.feedback_panel_channel_id = (
                fb_panel_ch.values[0].id if fb_panel_ch.values else None
            )
            await interaction.response.edit_message(
                content=self.build_prompt(), view=self
            )

        fb_panel_ch.callback = _on_fb_panel  # type: ignore[method-assign]
        self.add_item(fb_panel_ch)

        self._add_navigation_buttons(row=2)

    def _build_mod_scenes_items(self) -> None:
        vc_ch: ui.ChannelSelect[V4SetupFlowView] = ui.ChannelSelect(
            channel_types=[discord.ChannelType.voice],
            placeholder='Select "Create Mod Scene" lobby voice channel',
            min_values=0,
            max_values=1,
            default_values=_channel_defaults(self.mod_scene_lobby_vc_id),
            row=0,
        )

        async def _on_vc(interaction: discord.Interaction) -> None:
            self.mod_scene_lobby_vc_id = vc_ch.values[0].id if vc_ch.values else None
            await interaction.response.edit_message(
                content=self.build_prompt(), view=self
            )

        vc_ch.callback = _on_vc  # type: ignore[method-assign]
        self.add_item(vc_ch)

        self._add_navigation_buttons(row=1)

    def _build_autoroles_items(self) -> None:
        join_select: ui.RoleSelect[V4SetupFlowView] = ui.RoleSelect(
            placeholder="Select Join Auto-Roles (assigned automatically on join)",
            min_values=0,
            max_values=10,
            default_values=_role_defaults(self.join_role_ids),
            row=0,
        )

        async def _on_join(interaction: discord.Interaction) -> None:
            self.join_role_ids = [r.id for r in join_select.values]
            await interaction.response.edit_message(
                content=self.build_prompt(), view=self
            )

        join_select.callback = _on_join  # type: ignore[method-assign]
        self.add_item(join_select)

        rr_ch: ui.ChannelSelect[V4SetupFlowView] = ui.ChannelSelect(
            channel_types=[discord.ChannelType.text, discord.ChannelType.news],
            placeholder="Select Reaction-Role panel channel",
            min_values=0,
            max_values=1,
            default_values=_channel_defaults(self.reaction_role_channel_id),
            row=1,
        )

        async def _on_rr_ch(interaction: discord.Interaction) -> None:
            self.reaction_role_channel_id = (
                rr_ch.values[0].id if rr_ch.values else None
            )
            await interaction.response.edit_message(
                content=self.build_prompt(), view=self
            )

        rr_ch.callback = _on_rr_ch  # type: ignore[method-assign]
        self.add_item(rr_ch)

        rr_role_pick: ui.RoleSelect[V4SetupFlowView] = ui.RoleSelect(
            placeholder="(Optional) Pick a role to prefill the next Emoji → Role mapping",
            min_values=0,
            max_values=1,
            default_values=(
                _role_defaults([self._pending_rr_role_id], limit=1)
                if self._pending_rr_role_id is not None
                else []
            ),
            row=2,
        )

        async def _on_rr_role(interaction: discord.Interaction) -> None:
            self._pending_rr_role_id = (
                rr_role_pick.values[0].id if rr_role_pick.values else None
            )
            await interaction.response.defer()

        rr_role_pick.callback = _on_rr_role  # type: ignore[method-assign]
        self.add_item(rr_role_pick)

        embed_btn: ui.Button[V4SetupFlowView] = ui.Button(
            label="Embed Title & Desc",
            emoji="📝",
            style=discord.ButtonStyle.secondary,
            row=3,
        )

        async def _on_embed_modal(interaction: discord.Interaction) -> None:
            await interaction.response.send_modal(V4ReactionRoleEmbedModal(self))

        embed_btn.callback = _on_embed_modal  # type: ignore[method-assign]
        self.add_item(embed_btn)

        add_map_btn: ui.Button[V4SetupFlowView] = ui.Button(
            label="Add Emoji→Role",
            emoji="➕",
            style=discord.ButtonStyle.primary,
            row=3,
        )

        async def _on_add_mapping(interaction: discord.Interaction) -> None:
            await interaction.response.send_modal(V4ReactionRoleMappingModal(self))

        add_map_btn.callback = _on_add_mapping  # type: ignore[method-assign]
        self.add_item(add_map_btn)

        clear_map_btn: ui.Button[V4SetupFlowView] = ui.Button(
            label="Clear Mappings",
            emoji="🧹",
            style=discord.ButtonStyle.secondary,
            row=3,
        )

        async def _on_clear_map(interaction: discord.Interaction) -> None:
            self.reaction_role_mappings = []
            await interaction.response.edit_message(
                content=self.build_prompt(
                    note=f"{em('checkmark', '✅')} Cleared all emoji→role mappings."
                ),
                view=self,
            )

        clear_map_btn.callback = _on_clear_map  # type: ignore[method-assign]
        self.add_item(clear_map_btn)

        post_btn: ui.Button[V4SetupFlowView] = ui.Button(
            label="Post / Refresh Panel",
            emoji="📨",
            style=discord.ButtonStyle.success,
            row=3,
        )

        async def _on_post_panel(interaction: discord.Interaction) -> None:
            await self.post_or_refresh_reaction_role_panel(interaction)

        post_btn.callback = _on_post_panel  # type: ignore[method-assign]
        self.add_item(post_btn)

        self._add_navigation_buttons(row=4)

    def _build_welcome_items(self) -> None:
        w_ch: ui.ChannelSelect[V4SetupFlowView] = ui.ChannelSelect(
            channel_types=[discord.ChannelType.text, discord.ChannelType.news],
            placeholder="Select Welcome Messages channel",
            min_values=0,
            max_values=1,
            default_values=_channel_defaults(self.welcome_channel_id),
            row=0,
        )

        async def _on_welcome_ch(interaction: discord.Interaction) -> None:
            self.welcome_channel_id = w_ch.values[0].id if w_ch.values else None
            await interaction.response.edit_message(
                content=self.build_prompt(), view=self
            )

        w_ch.callback = _on_welcome_ch  # type: ignore[method-assign]
        self.add_item(w_ch)

        msg_btn: ui.Button[V4SetupFlowView] = ui.Button(
            label="Edit Welcome Message",
            emoji="✏️",
            style=discord.ButtonStyle.secondary,
            row=1,
        )

        async def _on_welcome_msg(interaction: discord.Interaction) -> None:
            await interaction.response.send_modal(V4WelcomeMessageModal(self))

        msg_btn.callback = _on_welcome_msg  # type: ignore[method-assign]
        self.add_item(msg_btn)

        self._add_navigation_buttons(row=2)

    def _build_stats_channels_items(self) -> None:
        mem_ch: ui.ChannelSelect[V4SetupFlowView] = ui.ChannelSelect(
            channel_types=[
                discord.ChannelType.voice,
                discord.ChannelType.text,
                discord.ChannelType.news,
            ],
            placeholder="Select Live Member Count channel (VC or text)",
            min_values=0,
            max_values=1,
            default_values=_channel_defaults(self.member_count_channel_id),
            row=0,
        )

        async def _on_mem_ch(interaction: discord.Interaction) -> None:
            self.member_count_channel_id = (
                mem_ch.values[0].id if mem_ch.values else None
            )
            await interaction.response.edit_message(
                content=self.build_prompt(), view=self
            )

        mem_ch.callback = _on_mem_ch  # type: ignore[method-assign]
        self.add_item(mem_ch)

        code_ch: ui.ChannelSelect[V4SetupFlowView] = ui.ChannelSelect(
            channel_types=[
                discord.ChannelType.voice,
                discord.ChannelType.text,
                discord.ChannelType.news,
            ],
            placeholder="Select Live In-Game Join Code channel (VC or text)",
            min_values=0,
            max_values=1,
            default_values=_channel_defaults(self.join_code_channel_id),
            row=1,
        )

        async def _on_code_ch(interaction: discord.Interaction) -> None:
            self.join_code_channel_id = (
                code_ch.values[0].id if code_ch.values else None
            )
            await interaction.response.edit_message(
                content=self.build_prompt(), view=self
            )

        code_ch.callback = _on_code_ch  # type: ignore[method-assign]
        self.add_item(code_ch)

        fmt_btn: ui.Button[V4SetupFlowView] = ui.Button(
            label="Edit Channel Formats",
            emoji="✏️",
            style=discord.ButtonStyle.secondary,
            row=2,
        )

        async def _on_fmt(interaction: discord.Interaction) -> None:
            await interaction.response.send_modal(V4StatsFormatsModal(self))

        fmt_btn.callback = _on_fmt  # type: ignore[method-assign]
        self.add_item(fmt_btn)

        self._add_navigation_buttons(row=3)

    def _build_branding_items(self) -> None:
        brand_btn: ui.Button[V4SetupFlowView] = ui.Button(
            label="Bot Name, Avatar URL & Footer",
            emoji="🤖",
            style=discord.ButtonStyle.primary,
            row=0,
        )

        async def _on_brand(interaction: discord.Interaction) -> None:
            await interaction.response.send_modal(V4BrandingModal(self))

        brand_btn.callback = _on_brand  # type: ignore[method-assign]
        self.add_item(brand_btn)

        upload_btn: ui.Button[V4SetupFlowView] = ui.Button(
            label="Upload Photo Directly",
            emoji="📤",
            style=discord.ButtonStyle.success,
            row=0,
        )

        async def _on_upload_avatar(interaction: discord.Interaction) -> None:
            cfg = self.build_config()

            def _sync_url(saved_url: str) -> None:
                self.bot_avatar_url = saved_url or None

            await prompt_direct_photo_upload(
                self.bot,
                interaction,
                self.guild,
                cfg,
                "bot_avatar",
                on_saved=_sync_url,
            )

        upload_btn.callback = _on_upload_avatar  # type: ignore[method-assign]
        self.add_item(upload_btn)

        self._add_navigation_buttons(row=1)

    async def post_or_refresh_reaction_role_panel(
        self, interaction: discord.Interaction
    ) -> None:
        if self.reaction_role_channel_id is None:
            await interaction.response.send_message(
                "Please select a **Reaction-Role Channel** first.",
                ephemeral=True,
            )
            return
        if not self.reaction_role_mappings:
            await interaction.response.send_message(
                "Add at least one **Emoji → Role** mapping before posting the panel.",
                ephemeral=True,
            )
            return

        channel = self.guild.get_channel(self.reaction_role_channel_id)
        if channel is None or not hasattr(channel, "send"):
            await interaction.response.send_message(
                "Could not find the selected Reaction-Role channel.",
                ephemeral=True,
            )
            return

        lines = [
            f"{m['emoji']} — <@&{m['role_id']}>"
            + (f" • {m['label']}" if m.get("label") else "")
            for m in self.reaction_role_mappings
        ]
        desc_header = (
            self.reaction_role_description
            or "React below to grab or remove your roles!"
        )
        embed = discord.Embed(
            title=self.reaction_role_title or "Reaction Roles",
            description=f"{desc_header}\n\n" + "\n".join(lines),
            colour=STATUS_ACCENT_COLOUR,
        )

        await interaction.response.defer(ephemeral=True, thinking=True)
        sent_msg: Any = None
        if self.reaction_role_message_id is not None and hasattr(channel, "fetch_message"):
            try:
                existing_msg = await channel.fetch_message(self.reaction_role_message_id)  # type: ignore[union-attr]
                await existing_msg.edit(embed=embed)
                sent_msg = existing_msg
            except discord.HTTPException:
                sent_msg = None

        if sent_msg is None:
            try:
                sent_msg = await channel.send(embed=embed)  # type: ignore[union-attr]
                self.reaction_role_message_id = sent_msg.id
            except discord.HTTPException:
                await interaction.edit_original_response(
                    content=f"{em('failure', '❌')} Could not post the reaction-role embed in <#{self.reaction_role_channel_id}>."
                )
                return

        for m in self.reaction_role_mappings:
            try:
                await sent_msg.add_reaction(m["emoji"])
            except (discord.HTTPException, TypeError, ValueError):
                pass

        cfg = self.build_config()
        await self.bot.config_store.set_async(self.guild.id, cfg)
        await interaction.edit_original_response(
            content=(
                f"{em('checkmark', '✅')} Posted/refreshed reaction-role panel in "
                f"<#{self.reaction_role_channel_id}>!"
            )
        )

    def build_config(self) -> GuildConfig:
        """Apply all wizard state onto ``existing`` (or a fresh ``GuildConfig``)."""
        config = self.existing if self.existing is not None else GuildConfig()
        config.enabled_features = [
            f for f in ALL_SETUP_FEATURES if f in self.selected_features
        ]

        # 3-tier permissions
        config.mod_role_ids = list(dict.fromkeys(self.mod_role_ids))
        config.admin_role_ids = list(dict.fromkeys(self.admin_role_ids))
        config.mod_manager_role_ids = list(dict.fromkeys(self.mod_manager_role_ids))
        config.mod_manager_user_ids = list(dict.fromkeys(self.mod_manager_user_ids))

        # ER:LC
        config.server_key = self.server_key
        config.authorization = self.authorization
        if self.server_name:
            config.server_name = self.server_name
        if self.session_join_key:
            config.session_join_key = self.session_join_key
        if config.status_channel_id != self.status_channel_id:
            config.status_message_id = None
        config.status_channel_id = self.status_channel_id
        if self.status_channel_id is not None:
            config.session_channel_id = self.status_channel_id
        config.log_channel_id = self.log_channel_id
        config.erlc_log_channel_id = self.erlc_log_channel_id
        config.erlc_log_feeds = list(dict.fromkeys(self.erlc_log_feeds))

        # Sessions
        config.ping_role_ids = list(dict.fromkeys(self.ping_role_ids))
        config.vote_threshold = self.vote_threshold
        config.schedule_text = self.schedule_text
        config.status_footer_text = self.status_footer_text
        config.status_banner_url = self.status_banner_url
        config.vote_banner_url = self.vote_banner_url
        config.session_banner_url = self.session_banner_url
        config.shutdown_banner_url = self.shutdown_banner_url
        config.reminder_banner_url = self.reminder_banner_url

        # Tickets
        if config.ticket_panel_channel_id != self.ticket_panel_channel_id:
            config.ticket_panel_message_id = None
        config.ticket_panel_channel_id = self.ticket_panel_channel_id
        config.ticket_category_id = self.ticket_category_id
        config.ticket_per_category_limit = self.ticket_per_category_limit
        config.ticket_require_modal = self.ticket_require_modal
        config.ticket_banner_url = self.ticket_banner_url
        config.ticket_logo_url = self.ticket_logo_url
        config.ticket_categories = [dict(c) for c in self.ticket_categories]
        config.ticket_general_role_ids = list(
            dict.fromkeys(self.ticket_general_role_ids)
        )
        config.ticket_ia_role_ids = list(dict.fromkeys(self.ticket_ia_role_ids))
        config.ticket_executive_role_ids = list(
            dict.fromkeys(self.ticket_executive_role_ids)
        )

        # Music, Staff Management, Feedback, Mod Scenes
        config.dj_role_ids = list(dict.fromkeys(self.dj_role_ids))
        config.staff_promotions_channel_id = self.staff_promotions_channel_id
        config.staff_infractions_channel_id = self.staff_infractions_channel_id
        config.feedback_channel_id = self.feedback_channel_id
        if config.feedback_panel_channel_id != self.feedback_panel_channel_id:
            config.feedback_panel_message_id = None
        config.feedback_panel_channel_id = self.feedback_panel_channel_id
        config.mod_scene_lobby_vc_id = self.mod_scene_lobby_vc_id

        # Auto-Roles & Reaction Roles
        config.join_role_ids = list(dict.fromkeys(self.join_role_ids))
        config.reaction_role_channel_id = self.reaction_role_channel_id
        config.reaction_role_message_id = self.reaction_role_message_id
        config.reaction_role_title = self.reaction_role_title
        config.reaction_role_description = self.reaction_role_description
        config.reaction_role_mappings = [dict(m) for m in self.reaction_role_mappings]

        # Welcome & Live Stats Channels
        config.welcome_channel_id = self.welcome_channel_id
        config.welcome_message = self.welcome_message
        config.member_count_channel_id = self.member_count_channel_id
        config.member_count_format = self.member_count_format
        config.join_code_channel_id = self.join_code_channel_id
        config.join_code_format = self.join_code_format

        # Branding
        config.bot_nickname = self.bot_nickname
        config.bot_avatar_url = self.bot_avatar_url
        return config

    async def save_and_finish(self, interaction: discord.Interaction) -> GuildConfig:
        """Persist configuration, apply server nickname, refresh guild embeds, and confirm."""
        config = self.build_config()
        self.existing = config
        await self.bot.config_store.set_async(self.guild.id, config)

        bot_member = getattr(self.guild, "me", None)
        if bot_member is not None and self.bot_nickname is not None:
            try:
                await bot_member.edit(
                    nick=self.bot_nickname,
                    reason=f"Bot nickname configured in /setup by {interaction.user}",
                )
            except discord.HTTPException:
                pass

        if hasattr(self.bot, "refresh_guild_embeds") and (
            config.status_channel_id is not None
            or config.session_message_id is not None
            or config.ticket_panel_channel_id is not None
            or config.feedback_panel_channel_id is not None
        ):
            await self.bot.refresh_guild_embeds(self.guild.id, config)

        enabled_labels = [
            f"{SETUP_FEATURE_META[f][1]} {SETUP_FEATURE_META[f][0]}"
            for f in config.enabled_features
        ]
        summary_lines = [
            f"{em('checkmark', '✅')} **V4 Server Setup Saved!**",
            f"• **Enabled Features ({len(enabled_labels)}):** "
            + (", ".join(enabled_labels) if enabled_labels else "None selected"),
            f"• **Mods:** {_format_role_mentions(config.mod_role_ids)} • "
            f"**Admins:** {_format_role_mentions(config.admin_role_ids)}",
            f"• **Mod Managers:** {_format_role_mentions(config.mod_manager_role_ids)} "
            f"(Users: {_format_user_mentions(config.mod_manager_user_ids)})",
        ]
        if config.status_channel_id is not None:
            summary_lines.append(
                f"• **Status & Session Channel:** <#{config.status_channel_id}>"
            )

        summary = "\n".join(summary_lines)
        self.stop()
        if interaction.response.is_done():
            await interaction.followup.send(summary, ephemeral=True)
        else:
            await interaction.response.edit_message(content=summary, view=None)
        return config
