"""Live ER:LC Components V2 status cards, session cards, and upload/avatar helpers."""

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
    DEFAULT_EMBED_ACCENT_COLOUR,
    DEFAULT_STATUS_FOOTER,
    GuildConfig,
    resolve_embed_colour,
)
from erlc_bot.emojis import btn_emoji, em
from erlc_bot.erlc_api import ERLC_GAME_ICON_URL, STAFF_PERMISSIONS, build_join_url
from erlc_bot.uploads import save_uploaded_attachment
from erlc_bot.utils import is_bot_owner, is_valid_http_url

if TYPE_CHECKING:
    from erlc_bot.main import ErlcBot

logger = logging.getLogger(__name__)

# Sleek dark-orange & slate palette matching modern ER:LC Components V2 status panels
STATUS_ACCENT_COLOUR = DEFAULT_EMBED_ACCENT_COLOUR
SESSION_OPEN_COLOUR = discord.Colour.from_rgb(43, 45, 49)
SESSION_VOTE_COLOUR = discord.Colour.from_rgb(241, 196, 15)
SESSION_REMINDER_COLOUR = DEFAULT_EMBED_ACCENT_COLOUR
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

# Match common time patterns like "3:00 PM" or "15:00" and wrap in inline code pills
_TIME_TOKEN_RE = re.compile(r"(?<!`)(\b\d{1,2}:\d{2}(?:\s?[AP]M)?\b)(?!`)", re.IGNORECASE)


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
                    if (
                        content_length
                        and content_length.isdigit()
                        and int(content_length) > MAX_BOT_AVATAR_BYTES
                    ):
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
                raise ValueError(
                    "Could not reach that avatar image URL. Please try again."
                ) from exc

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
    formatted = _TIME_TOKEN_RE.sub(r"`\1`", cleaned)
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
            ui.Container(
                *children,
                accent_colour=resolve_embed_colour(config, STATUS_ACCENT_COLOUR),
            )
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

        resolved_accent = resolve_embed_colour(config, accent)
        self.add_item(ui.Container(*children, accent_colour=resolved_accent))

        custom_footer_accent = (
            resolved_accent if getattr(config, "embed_accent_color", None) else None
        )
        # Separate compact Pings container underneath on /ssv, /ss, and /su reminder
        if state in {"vote", "up", "reminder"} and config.ping_role_ids:
            ping_mentions = " ".join(f"<@&{role_id}>" for role_id in config.ping_role_ids)
            self.add_item(
                ui.Container(
                    ui.TextDisplay(f"-# Pings: {ping_mentions}"),
                    accent_colour=custom_footer_accent,
                )
            )
        elif state in {"vote", "up", "reminder"} and actor_id:
            host_line = f"-# Hosted by: <@{actor_id}>"
            if cohost_id:
                host_line += f" • Co-Host: <@{cohost_id}>"
            self.add_item(
                ui.Container(
                    ui.TextDisplay(host_line),
                    accent_colour=custom_footer_accent,
                )
            )
