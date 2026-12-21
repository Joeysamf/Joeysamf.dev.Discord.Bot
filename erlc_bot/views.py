from __future__ import annotations

import asyncio
import ipaddress
import logging
import re
import socket
import time
from typing import TYPE_CHECKING, Any
from urllib.parse import urljoin, urlparse

import aiohttp
import discord
from discord import ui

from erlc_bot.config import (
    DEFAULT_STATUS_FOOTER,
    GuildConfig,
    get_global_erlc_authorization,
)
from erlc_bot.emojis import btn_emoji, em
from erlc_bot.erlc_api import ERLC_GAME_ICON_URL, STAFF_PERMISSIONS, build_join_url
from erlc_bot.utils import is_bot_owner, is_valid_http_url

if TYPE_CHECKING:
    from erlc_bot.main import ErlcBot

logger = logging.getLogger(__name__)

# Sleek dark-orange & slate palette matching modern ER:LC Components V2 status panels
STATUS_ACCENT_COLOUR = discord.Colour.from_rgb(235, 88, 22)
SESSION_OPEN_COLOUR = discord.Colour.from_rgb(43, 45, 49)
SESSION_VOTE_COLOUR = discord.Colour.from_rgb(241, 196, 15)
SESSION_ENDED_COLOUR = discord.Colour.from_rgb(43, 45, 49)
MIN_SERVER_MAX_PLAYERS = 60
MAX_BOT_AVATAR_BYTES = 8 * 1024 * 1024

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


class SessionView(ui.LayoutView):
    """Discord Components V2 session announcement card (vote / open / ended)."""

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
        if state in {"up", "ended"}:
            code_label = f"Code: {join_key}" if valid_join else "Code: Unavailable"
            parts = [f"🎮 {code_label}"]
            if state == "up" and actor_id:
                parts.append(f"Host: <@{actor_id}>")
            if state == "up" and cohost_id:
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

        # Separate compact Pings container underneath on /ssv and /ss
        if state in {"vote", "up"} and config.ping_role_ids:
            ping_mentions = " ".join(f"<@&{role_id}>" for role_id in config.ping_role_ids)
            self.add_item(
                ui.Container(
                    ui.TextDisplay(f"-# Pings: {ping_mentions}"),
                )
            )
        elif state in {"vote", "up"} and actor_id:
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
        self.selected_shift_log_channel_id: int | None = (
            existing.shift_log_channel_id if existing else None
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
        if self.selected_shift_log_channel_id is not None:
            parts.append(f"Shift Logs: <#{self.selected_shift_log_channel_id}>")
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
        config.shift_log_channel_id = self.selected_shift_log_channel_id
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
    """Setup page for DJ roles, live ER:LC server log feeds, and shift log channel."""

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
            "Configure optional **DJ Roles** (restrict music controls), **ER:LC Live Log Channel & Feeds**, "
            "and **Staff Shift Log Channel**, then click **Save Music & Logs**:"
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

    @ui.select(
        cls=ui.ChannelSelect,
        channel_types=[discord.ChannelType.text, discord.ChannelType.news],
        placeholder="(Optional) Select Staff Shift log channel",
        min_values=0,
        max_values=1,
        row=3,
    )
    async def select_shift_log_channel(
        self, interaction: discord.Interaction, select: ui.ChannelSelect
    ) -> None:
        self.wizard.selected_shift_log_channel_id = (
            select.values[0].id if select.values else None
        )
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
        label="Save Music & Logs",
        style=discord.ButtonStyle.success,
        emoji="💾",
        row=4,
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
            self.wizard.existing.shift_log_channel_id = self.wizard.selected_shift_log_channel_id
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
    """Modal for customizing all four 1200x250 banner image URLs."""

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

        self.add_item(self.status_banner_url)
        self.add_item(self.vote_banner_url)
        self.add_item(self.session_banner_url)
        self.add_item(self.shutdown_banner_url)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        status_banner = self.status_banner_url.value.strip() or None
        vote_banner = self.vote_banner_url.value.strip() or None
        session_banner = self.session_banner_url.value.strip() or None
        shutdown_banner = self.shutdown_banner_url.value.strip() or None

        for label, url in (
            ("Session Status Banner URL", status_banner),
            ("Session Vote Banner URL", vote_banner),
            ("Server Startup Banner URL", session_banner),
            ("Server Shutdown Banner URL", shutdown_banner),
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

        await interaction.response.send_message(
            f"{em('checkmark', '✅')} Ticket Support banner & bottom logo updated! Run `/ticket panel` to post or refresh the panel.",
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

