from __future__ import annotations

import asyncio
import logging
import os
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import discord
from discord import app_commands
from discord.ext import commands, tasks
from dotenv import load_dotenv

from erlc_bot.config import ConfigStore, GuildConfig
from erlc_bot.dashboard import TicketDashboardServer
from erlc_bot.erlc_api import ErlcClient
from erlc_bot.feedback import SpamReportButton, build_staff_group
from erlc_bot.mod_scenes import ModSceneManager
from erlc_bot.music import MAX_VOLUME_PERCENT, MIN_VOLUME_PERCENT, MusicManager
from erlc_bot.music_sources import MusicSourceError, detect_source
from erlc_bot.tickets import TICKET_DYNAMIC_ITEMS, build_ticket_group
from erlc_bot.transcripts import TranscriptStore
from erlc_bot.views import (
    CustomizeHubView,
    ServerStatusView,
    SessionView,
    SetupWizardView,
    VoteButton,
)

load_dotenv()
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
)
logging.getLogger("discord").setLevel(logging.WARNING)
logger = logging.getLogger(__name__)

DEFAULT_CONFIG_PATH = Path(__file__).resolve().parent.parent / "guilds.json"
STATUS_REFRESH_SECONDS = 30
COMMAND_DELETE_DELAY_SECONDS = 5.0


def normalize_erlc_command(raw_command: str) -> str | None:
    """Normalize an ER:LC command string to the API's ':' prefix format.

    Accepts commands with the bot prefix (';h Hello'), the in-game ER:LC prefix
    (':h Hello'), both (';:h Hello'), or no prefix ('h Hello').
    Returns None if no command body remains after stripping prefixes.
    """
    cleaned = raw_command.strip()
    while cleaned and cleaned[0] in {";", ":"}:
        cleaned = cleaned[1:].strip()
    if not cleaned:
        return None
    return f":{cleaned}"


class ErlcBot(commands.Bot):
    """Discord bot for ER:LC server management with Components V2 live cards."""

    def __init__(
        self,
        config_path: Path = DEFAULT_CONFIG_PATH,
        *,
        transcripts_dir: Path | None = None,
        enable_dashboard: bool = True,
    ) -> None:
        intents = discord.Intents.default()
        intents.message_content = True
        super().__init__(command_prefix=";", intents=intents, help_command=None)

        self.config_store = ConfigStore(config_path)
        self.transcript_store = TranscriptStore(
            transcripts_dir or (config_path.parent / "data" / "transcripts")
        )
        self.erlc = ErlcClient()
        self.music = MusicManager(self)
        self.mod_scenes = ModSceneManager(self)
        self.dashboard = TicketDashboardServer(self) if enable_dashboard else None
        self.session_locks: dict[int, asyncio.Lock] = defaultdict(asyncio.Lock)
        self.command_delete_delay: float = COMMAND_DELETE_DELAY_SECONDS
        self._background_tasks: set[asyncio.Task[Any]] = set()

    async def setup_hook(self) -> None:
        self.add_dynamic_items(VoteButton, SpamReportButton, *TICKET_DYNAMIC_ITEMS)
        self._register_app_commands()
        if not self.status_loop.is_running():
            self.status_loop.start()
        if self.dashboard is not None and os.getenv("DASHBOARD_ENABLED", "1").strip() != "0":
            try:
                await self.dashboard.start()
            except OSError as exc:
                logger.warning("Could not start ticket dashboard web server: %s", exc)
        await self.tree.sync()

    async def close(self) -> None:
        if self.status_loop.is_running():
            self.status_loop.cancel()
        for task in list(self._background_tasks):
            task.cancel()
        self._background_tasks.clear()
        if self.dashboard is not None:
            await self.dashboard.stop()
        await self.music.close()
        await self.erlc.close()
        await super().close()

    async def on_ready(self) -> None:
        assert self.user is not None
        logger.info("Logged in as %s (%s)", self.user, self.user.id)
        await self.mod_scenes.cleanup_empty_scenes()

    async def on_guild_remove(self, guild: discord.Guild) -> None:
        await self.config_store.remove_async(guild.id)
        logger.info("Removed configuration for guild %s", guild.id)

    async def on_voice_state_update(
        self,
        member: discord.Member,
        before: discord.VoiceState,
        after: discord.VoiceState,
    ) -> None:
        await self.music.handle_voice_state_update(member, before, after)
        await self.mod_scenes.handle_voice_state_update(member, before, after)

    async def _safe_reply(
        self,
        message: discord.Message,
        content: str,
        *,
        delete_after: float | None = None,
    ) -> None:
        try:
            await message.reply(content, delete_after=delete_after)
            return
        except discord.Forbidden:
            pass
        except discord.HTTPException as exc:
            logger.warning(
                "Failed to reply in channel %s (guild %s): %s (message=%r)",
                getattr(message.channel, "id", None),
                getattr(message.guild, "id", None),
                exc,
                content,
            )
            return

        # Replying requires Read Message History; fall back to a normal channel send.
        try:
            await message.channel.send(content, delete_after=delete_after)
        except discord.HTTPException as exc:
            logger.warning(
                "Could not send message in channel %s (guild %s): %s (message=%r)",
                getattr(message.channel, "id", None),
                getattr(message.guild, "id", None),
                exc,
                content,
            )

    async def on_message(self, message: discord.Message) -> None:
        if message.author.bot or message.guild is None:
            return
        if not message.content.startswith(";"):
            return

        raw_command = message.content[1:].strip()
        if raw_command == "setup":
            await self._safe_reply(
                message,
                "DM setup has been replaced! Run `/setup` right in this server.",
                delete_after=15,
            )
            return

        command = normalize_erlc_command(raw_command)
        if command is None:
            await self._safe_reply(
                message, "Usage: `;h Your announcement here`", delete_after=10
            )
            return

        config = self.config_store.get(message.guild.id)
        if not config or not config.has_credentials():
            await self._safe_reply(
                message,
                "This server is not configured yet. An admin can run `/setup`.",
                delete_after=10,
            )
            return

        if config.command_channel_ids and message.channel.id not in config.command_channel_ids:
            return

        if not isinstance(message.author, discord.Member) or not config.is_authorized(
            message.author
        ):
            await self._safe_reply(
                message,
                "You are not authorized to run ER:LC commands.",
                delete_after=10,
            )
            return

        ok, error_message = await self.erlc.run_command(
            config.authorization, config.server_key, command
        )
        if ok:
            try:
                await message.add_reaction("👍")
            except discord.HTTPException:
                pass
            await self._log_ingame_command(
                message.guild, config, message.author, command
            )
            self._schedule_command_cleanup(message)
        else:
            await self._safe_reply(message, error_message, delete_after=10)

    def _schedule_command_cleanup(self, message: discord.Message) -> None:
        task = asyncio.create_task(
            self._delete_command_message_after(message, self.command_delete_delay)
        )
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)

    async def _delete_command_message_after(
        self, message: discord.Message, delay: float
    ) -> None:
        if delay > 0:
            await asyncio.sleep(delay)
        try:
            await message.delete()
            return
        except discord.NotFound:
            return
        except discord.HTTPException:
            pass

        if self.user is not None:
            try:
                await message.remove_reaction("👍", self.user)
            except discord.HTTPException:
                pass

    def _resolve_log_channel(
        self, guild: discord.Guild, config: GuildConfig
    ) -> discord.TextChannel | None:
        channel_id = config.log_channel_id
        if not isinstance(channel_id, int):
            return None
        channel = guild.get_channel(channel_id) if hasattr(guild, "get_channel") else None
        if channel is None:
            channel = self.get_channel(channel_id)
        return channel if hasattr(channel, "send") else None  # type: ignore[return-value]

    async def _log_ingame_command(
        self,
        guild: discord.Guild,
        config: GuildConfig,
        actor: discord.abc.User,
        command: str,
    ) -> None:
        log_channel = self._resolve_log_channel(guild, config)
        if log_channel is None:
            return

        now = datetime.now(timezone.utc)
        ts = int(now.timestamp())
        safe_command = command.replace("`", "'")
        actor_mention = getattr(actor, "mention", f"<@{actor.id}>")
        actor_label = str(actor)

        embed = discord.Embed(
            title="🛡️ In-Game Command",
            colour=discord.Colour.from_rgb(235, 88, 22),
            timestamp=now,
        )
        embed.add_field(
            name="User",
            value=f"{actor_mention} (`{actor_label}`)",
            inline=True,
        )
        embed.add_field(name="Command", value=f"`{safe_command}`", inline=True)
        embed.add_field(name="Timestamp", value=f"<t:{ts}:F> (<t:{ts}:R>)", inline=False)

        try:
            await log_channel.send(
                embed=embed,
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except discord.HTTPException as exc:
            logger.warning(
                "Could not send command log to channel %s (guild %s): %s",
                config.log_channel_id,
                guild.id,
                exc,
            )

    def _resolve_status_channel(
        self, guild: discord.Guild, config: GuildConfig
    ) -> discord.TextChannel | None:
        channel_id = config.status_channel_id
        if not isinstance(channel_id, int):
            return None
        channel = guild.get_channel(channel_id)
        return channel if isinstance(channel, discord.TextChannel) else None

    @tasks.loop(seconds=STATUS_REFRESH_SECONDS)
    async def status_loop(self) -> None:
        for guild_id, config in self.config_store.items():
            if not config.status_channel_id or not config.has_credentials():
                continue
            try:
                await self.update_guild_status(guild_id, config)
            except Exception:
                logger.exception("Failed updating status panel for guild %s", guild_id)

    @status_loop.before_loop
    async def _before_status_loop(self) -> None:
        await self.wait_until_ready()

    async def update_guild_status(
        self,
        guild_id: str,
        config: GuildConfig,
        *,
        prefetched_data: dict[str, Any] | None = None,
    ) -> None:
        channel_id = config.status_channel_id
        if not isinstance(channel_id, int):
            return

        channel = self.get_channel(channel_id)
        if not isinstance(channel, discord.TextChannel):
            return

        data = (
            prefetched_data
            if prefetched_data is not None
            else await self.erlc.fetch_server_status(
                config.authorization, config.server_key
            )
        )
        if data is None:
            return

        join_key = config.resolve_join_key(data)
        if join_key and join_key != config.session_join_key:
            config.session_join_key = join_key
            await self.config_store.save_async()

        owner_name = await self.erlc.get_owner_name(data)
        view = ServerStatusView(
            data,
            owner_name,
            config,
            refresh_interval=STATUS_REFRESH_SECONDS,
        )

        if isinstance(config.status_message_id, int):
            try:
                partial_msg = channel.get_partial_message(config.status_message_id)
                await partial_msg.edit(view=view)
                return
            except discord.NotFound:
                config.status_message_id = None
            except discord.HTTPException:
                logger.warning(
                    "Could not edit status message %s in guild %s",
                    config.status_message_id,
                    guild_id,
                    exc_info=True,
                )
                return

        try:
            sent = await channel.send(view=view)
        except discord.HTTPException:
            logger.exception("Could not send status panel for guild %s", guild_id)
            return

        config.status_message_id = sent.id
        await self.config_store.save_async()

    async def handle_vote_interaction(
        self, interaction: discord.Interaction, guild_id: int
    ) -> None:
        if interaction.guild is None or interaction.guild.id != guild_id:
            await interaction.response.send_message(
                "This vote button belongs to another server.", ephemeral=True
            )
            return

        config = self.config_store.get(guild_id)
        if not config or config.session_state != "vote":
            await interaction.response.send_message(
                "This session vote is no longer active.", ephemeral=True
            )
            return

        async with self.session_locks[guild_id]:
            user_id = interaction.user.id
            if user_id in config.vote_voters:
                config.vote_voters.remove(user_id)
                voted = False
            else:
                config.vote_voters.append(user_id)
                voted = True

            vote_count = len(config.vote_voters)
            threshold = config.vote_threshold
            server_name = config.resolve_server_name()

            if vote_count >= threshold:
                data = await self.erlc.fetch_server_status(
                    config.authorization, config.server_key, use_cache=False
                )
                if data is not None:
                    server_name = config.resolve_server_name(data)
                    config.session_state = "up"
                    config.session_server_name = server_name
                    join_key = config.resolve_join_key(data)
                    if join_key:
                        config.session_join_key = join_key
                    voters_snapshot = list(config.vote_voters)
                    config.vote_voters.clear()
                    await self.config_store.save_async()

                    open_view = SessionView(
                        guild_id=guild_id,
                        state="up",
                        server_name=server_name,
                        config=config,
                        data=data,
                        actor_id=config.session_opened_by_id,
                    )
                    await interaction.response.edit_message(view=open_view)

                    target_channel = (
                        self._resolve_status_channel(interaction.guild, config)
                        or interaction.channel
                    )
                    if target_channel is not None and voters_snapshot:
                        mentions = " ".join(f"<@{uid}>" for uid in voters_snapshot[:threshold])
                        try:
                            await target_channel.send(  # type: ignore[union-attr]
                                f"🟢 **Session is now open!** {mentions}",
                                delete_after=8,
                            )
                        except discord.HTTPException:
                            pass
                    return

            await self.config_store.save_async()
            vote_view = SessionView(
                guild_id=guild_id,
                state="vote",
                server_name=server_name,
                config=config,
                votes=vote_count,
                threshold=threshold,
                actor_id=config.session_opened_by_id,
            )
            await interaction.response.edit_message(view=vote_view)
            await interaction.followup.send(
                "✅ Vote recorded!" if voted else "Vote removed.",
                ephemeral=True,
            )

    def _register_app_commands(self) -> None:
        @self.tree.command(
            name="setup",
            description="Configure ER:LC keys, staff roles, channels (status, logs, feedback, mod scenes, tickets)",
        )
        @app_commands.guild_only()
        @app_commands.default_permissions(manage_guild=True)
        async def setup_cmd(interaction: discord.Interaction) -> None:
            assert interaction.guild is not None
            if not isinstance(interaction.user, discord.Member) or not interaction.user.guild_permissions.manage_guild:
                await interaction.response.send_message(
                    "You need **Manage Server** permission to run `/setup`.",
                    ephemeral=True,
                )
                return

            existing = self.config_store.get(interaction.guild.id)
            wizard = SetupWizardView(self, interaction.guild, interaction.user.id, existing)
            await interaction.response.send_message(
                wizard.main_prompt(),
                view=wizard,
                ephemeral=True,
            )

        @self.tree.command(
            name="customize",
            description="Customize bot name/avatar, vote threshold, banners, tickets, schedule, and footer",
        )
        @app_commands.guild_only()
        @app_commands.default_permissions(manage_guild=True)
        async def customize_cmd(interaction: discord.Interaction) -> None:
            assert interaction.guild is not None
            config = self.config_store.get(interaction.guild.id)
            if not config:
                await interaction.response.send_message(
                    "Run `/setup` first before customizing cards.",
                    ephemeral=True,
                )
                return
            if not isinstance(interaction.user, discord.Member) or not config.is_authorized(interaction.user):
                await interaction.response.send_message(
                    "You are not authorized to customize ER:LC cards.",
                    ephemeral=True,
                )
                return

            hub = CustomizeHubView(self, interaction.guild.id, interaction.user.id, config)
            await interaction.response.send_message(
                f"Current `/ssv` vote threshold: **{config.vote_threshold} votes**.\n"
                "Choose what you'd like to customize:",
                view=hub,
                ephemeral=True,
            )

        @self.tree.command(name="ssv", description="Start an ER:LC session start-up vote")
        @app_commands.guild_only()
        async def ssv_cmd(interaction: discord.Interaction) -> None:
            assert interaction.guild is not None
            config = self.config_store.get(interaction.guild.id)
            if not config or not config.has_credentials():
                await interaction.response.send_message(
                    "This server is not configured. Run `/setup` first.",
                    ephemeral=True,
                )
                return
            if not isinstance(interaction.user, discord.Member) or not config.is_authorized(interaction.user):
                await interaction.response.send_message(
                    "You are not authorized to manage ER:LC sessions.",
                    ephemeral=True,
                )
                return

            target_channel = self._resolve_status_channel(interaction.guild, config)
            if target_channel is None:
                await interaction.response.send_message(
                    "The configured status & session channel is missing or invalid. Run `/setup` to select a valid text channel.",
                    ephemeral=True,
                )
                return

            await interaction.response.defer(ephemeral=True, thinking=True)
            async with self.session_locks[interaction.guild.id]:
                data = await self.erlc.fetch_server_status(
                    config.authorization, config.server_key
                )
                server_name = config.resolve_server_name(data)
                join_key = config.resolve_join_key(data)
                if join_key:
                    config.session_join_key = join_key
                config.vote_voters.clear()
                config.session_state = "vote"
                config.session_server_name = server_name
                config.session_opened_by_id = interaction.user.id

                view = SessionView(
                    guild_id=interaction.guild.id,
                    state="vote",
                    server_name=server_name,
                    config=config,
                    data=data,
                    votes=0,
                    actor_id=interaction.user.id,
                )
                allowed_mentions = discord.AllowedMentions(
                    roles=[discord.Object(id=rid) for rid in config.ping_role_ids]
                )
                try:
                    msg = await target_channel.send(
                        view=view,
                        allowed_mentions=allowed_mentions,
                    )
                except discord.HTTPException:
                    await interaction.edit_original_response(
                        content=f"Could not post the session vote in {target_channel.mention}. Check my channel permissions."
                    )
                    return

                config.session_message_id = msg.id
                config.session_channel_id = target_channel.id
                await self.config_store.save_async()

            await interaction.edit_original_response(
                content=f"[Session vote]({msg.jump_url}) opened in {target_channel.mention}."
            )

        @self.tree.command(name="ss", description="Start the ER:LC session")
        @app_commands.guild_only()
        async def ss_cmd(interaction: discord.Interaction) -> None:
            assert interaction.guild is not None
            config = self.config_store.get(interaction.guild.id)
            if not config or not config.has_credentials():
                await interaction.response.send_message(
                    "This server is not configured. Run `/setup` first.",
                    ephemeral=True,
                )
                return
            if not isinstance(interaction.user, discord.Member) or not config.is_authorized(interaction.user):
                await interaction.response.send_message(
                    "You are not authorized to manage ER:LC sessions.",
                    ephemeral=True,
                )
                return

            target_channel = self._resolve_status_channel(interaction.guild, config)
            if target_channel is None:
                await interaction.response.send_message(
                    "The configured status & session channel is missing or invalid. Run `/setup` to select a valid text channel.",
                    ephemeral=True,
                )
                return

            await interaction.response.defer(ephemeral=True, thinking=True)
            async with self.session_locks[interaction.guild.id]:
                data = await self.erlc.fetch_server_status(
                    config.authorization, config.server_key, use_cache=False
                )
                if data is None:
                    await interaction.edit_original_response(
                        content="Could not verify ER:LC server status. Try again shortly."
                    )
                    return

                server_name = config.resolve_server_name(data)
                join_key = config.resolve_join_key(data)
                if join_key:
                    config.session_join_key = join_key
                config.vote_voters.clear()
                config.session_state = "up"
                config.session_server_name = server_name
                config.session_opened_by_id = interaction.user.id

                view = SessionView(
                    guild_id=interaction.guild.id,
                    state="up",
                    server_name=server_name,
                    config=config,
                    data=data,
                    actor_id=interaction.user.id,
                )
                allowed_mentions = discord.AllowedMentions(
                    roles=[discord.Object(id=rid) for rid in config.ping_role_ids]
                )
                try:
                    msg = await target_channel.send(
                        view=view,
                        allowed_mentions=allowed_mentions,
                    )
                except discord.HTTPException:
                    await interaction.edit_original_response(
                        content=f"Could not post the server startup in {target_channel.mention}. Check my channel permissions."
                    )
                    return

                config.session_message_id = msg.id
                config.session_channel_id = target_channel.id
                await self.config_store.save_async()

            await interaction.edit_original_response(
                content=f"[Server startup]({msg.jump_url}) announced in {target_channel.mention}."
            )

        @self.tree.command(name="ssd", description="Shut down the current ER:LC session")
        @app_commands.guild_only()
        async def ssd_cmd(interaction: discord.Interaction) -> None:
            assert interaction.guild is not None
            config = self.config_store.get(interaction.guild.id)
            if not config or not config.has_credentials():
                await interaction.response.send_message(
                    "This server is not configured. Run `/setup` first.",
                    ephemeral=True,
                )
                return
            if not isinstance(interaction.user, discord.Member) or not config.is_authorized(interaction.user):
                await interaction.response.send_message(
                    "You are not authorized to manage ER:LC sessions.",
                    ephemeral=True,
                )
                return

            target_channel = self._resolve_status_channel(interaction.guild, config)
            if target_channel is None:
                await interaction.response.send_message(
                    "The configured status & session channel is missing or invalid. Run `/setup` to select a valid text channel.",
                    ephemeral=True,
                )
                return

            await interaction.response.defer(ephemeral=True, thinking=True)
            async with self.session_locks[interaction.guild.id]:
                data = await self.erlc.fetch_server_status(
                    config.authorization, config.server_key
                )
                join_key = config.resolve_join_key(data)
                if join_key:
                    config.session_join_key = join_key

                ok, err = await self.erlc.run_command(
                    config.authorization, config.server_key, ":shutdown"
                )
                if not ok:
                    await interaction.edit_original_response(content=err)
                    return

                await self._log_ingame_command(
                    interaction.guild, config, interaction.user, ":shutdown"
                )

                server_name = config.resolve_server_name(data)
                config.vote_voters.clear()
                config.session_state = "ended"

                view = SessionView(
                    guild_id=interaction.guild.id,
                    state="ended",
                    server_name=server_name,
                    config=config,
                    data=data,
                    actor_id=interaction.user.id,
                )
                try:
                    msg = await target_channel.send(view=view)
                except discord.HTTPException:
                    await interaction.edit_original_response(
                        content=f"ER:LC server shut down, but I could not post in {target_channel.mention}."
                    )
                    return

                config.session_message_id = msg.id
                config.session_channel_id = target_channel.id
                await self.config_store.save_async()

            await interaction.edit_original_response(
                content=f"[Server shutdown]({msg.jump_url}) announced in {target_channel.mention}."
            )

        @self.tree.command(
            name="command",
            description="Run an in-game ER:LC command (supports ; or : prefix)",
        )
        @app_commands.describe(
            command="The in-game ER:LC command to run (e.g. ;h Hello or :h Hello)"
        )
        @app_commands.guild_only()
        async def command_cmd(interaction: discord.Interaction, command: str) -> None:
            assert interaction.guild is not None
            config = self.config_store.get(interaction.guild.id)
            if not config or not config.has_credentials():
                await interaction.response.send_message(
                    "This server is not configured yet. An admin can run `/setup`.",
                    ephemeral=True,
                )
                return

            if config.command_channel_ids and (
                interaction.channel is None
                or interaction.channel.id not in config.command_channel_ids
            ):
                await interaction.response.send_message(
                    "ER:LC commands can only be run in the configured command channels.",
                    ephemeral=True,
                )
                return

            if not isinstance(interaction.user, discord.Member) or not config.is_authorized(
                interaction.user
            ):
                await interaction.response.send_message(
                    "You are not authorized to run ER:LC commands.",
                    ephemeral=True,
                )
                return

            normalized = normalize_erlc_command(command)
            if normalized is None:
                await interaction.response.send_message(
                    "Please enter a valid command (e.g. `;h Your announcement here` or `:h Your announcement here`).",
                    ephemeral=True,
                )
                return

            await interaction.response.defer(ephemeral=True, thinking=True)
            ok, error_message = await self.erlc.run_command(
                config.authorization, config.server_key, normalized
            )
            if ok:
                await self._log_ingame_command(
                    interaction.guild, config, interaction.user, normalized
                )
                await interaction.edit_original_response(
                    content=f"✅ Ran command: `{normalized}`"
                )
            else:
                await interaction.edit_original_response(content=error_message)

        @self.tree.command(
            name="purge",
            description="Delete the last N messages in this channel (mods/staff only)",
        )
        @app_commands.describe(amount="Number of recent messages to delete (1-100)")
        @app_commands.guild_only()
        async def purge_cmd(
            interaction: discord.Interaction,
            amount: app_commands.Range[int, 1, 100],
        ) -> None:
            assert interaction.guild is not None
            config = self.config_store.get(interaction.guild.id)
            is_member = isinstance(interaction.user, discord.Member)
            authorized = is_member and (
                config.is_authorized(interaction.user)
                if config is not None
                else interaction.user.guild_permissions.manage_guild
            )
            if not authorized:
                await interaction.response.send_message(
                    "You are not authorized to purge messages.",
                    ephemeral=True,
                )
                return

            channel = interaction.channel
            if channel is None or not hasattr(channel, "purge"):
                await interaction.response.send_message(
                    "Messages cannot be purged in this channel.",
                    ephemeral=True,
                )
                return

            bot_member = getattr(interaction.guild, "me", None)
            if bot_member is not None and hasattr(channel, "permissions_for"):
                perms = channel.permissions_for(bot_member)
                if not (perms.manage_messages and perms.read_message_history):
                    await interaction.response.send_message(
                        "I need **Manage Messages** and **Read Message History** permissions to purge messages here.",
                        ephemeral=True,
                    )
                    return

            await interaction.response.defer(ephemeral=True, thinking=True)
            try:
                deleted = await channel.purge(limit=amount)  # type: ignore[union-attr]
            except discord.Forbidden:
                await interaction.edit_original_response(
                    content="I need **Manage Messages** and **Read Message History** permissions to purge messages here."
                )
                return
            except discord.HTTPException:
                await interaction.edit_original_response(
                    content="Could not purge messages (Discord does not allow bulk deleting messages older than 14 days)."
                )
                return

            count = len(deleted)
            await interaction.edit_original_response(
                content=f"🗑️ Purged **{count}** message{'s' if count != 1 else ''}."
            )

        async def _require_same_vc(
            interaction: discord.Interaction,
        ) -> tuple[bool, Any]:
            assert interaction.guild is not None
            player = self.music.get_player(interaction.guild.id)
            vc = player.voice_client
            if vc is None or not vc.is_connected():
                await interaction.response.send_message(
                    "Nothing is currently playing in a voice channel.",
                    ephemeral=True,
                )
                return False, player
            if (
                not isinstance(interaction.user, discord.Member)
                or interaction.user.voice is None
                or interaction.user.voice.channel != vc.channel
            ):
                await interaction.response.send_message(
                    f"Join **{vc.channel.name}** to control playback.",
                    ephemeral=True,
                )
                return False, player
            return True, player

        async def _handle_music_enqueue(
            interaction: discord.Interaction,
            query: str,
            *,
            shuffle: bool = False,
            require_link: bool = False,
        ) -> None:
            assert interaction.guild is not None
            if (
                not isinstance(interaction.user, discord.Member)
                or interaction.user.voice is None
                or interaction.user.voice.channel is None
            ):
                await interaction.response.send_message(
                    "Join a voice channel first before playing music.",
                    ephemeral=True,
                )
                return

            if require_link and detect_source(query) == "search":
                await interaction.response.send_message(
                    "Please provide an **Apple Music**, **Spotify**, or **YouTube** playlist/album link (or use `/play` to search by song name).",
                    ephemeral=True,
                )
                return

            voice_channel = interaction.user.voice.channel
            bot_member = interaction.guild.me
            if bot_member is not None:
                perms = voice_channel.permissions_for(bot_member)
                if not (perms.connect and perms.speak):
                    await interaction.response.send_message(
                        f"I need **Connect** and **Speak** permissions in **{voice_channel.name}**.",
                        ephemeral=True,
                    )
                    return

            await interaction.response.defer(ephemeral=True, thinking=True)

            try:
                resolved = await self.music.resolve_query(query, requester=interaction.user)
            except MusicSourceError as exc:
                await interaction.edit_original_response(content=f"❌ {exc}")
                return

            player = self.music.get_player(interaction.guild.id)
            fallback = (
                interaction.channel
                if isinstance(interaction.channel, discord.abc.Messageable)
                else None
            )
            try:
                await player.ensure_connected(voice_channel, fallback_channel=fallback)
            except MusicSourceError as exc:
                await interaction.edit_original_response(content=f"❌ {exc}")
                return

            count = await player.enqueue(resolved.tracks, shuffle=shuffle)

            if count > 1 or resolved.playlist_title:
                label = resolved.playlist_title or f"{resolved.source} Playlist"
                extras: list[str] = []
                if shuffle:
                    extras.append("shuffled")
                if resolved.truncated:
                    extras.append(f"capped at first {count} tracks")
                suffix = f" ({', '.join(extras)})" if extras else ""
                await interaction.edit_original_response(
                    content=(
                        f"🎶 Queued **{count}** track{'s' if count != 1 else ''} from "
                        f"**{label}** ({resolved.source}){suffix} in **{voice_channel.name}**.\n"
                        "Controls will appear in the voice channel chat."
                    )
                )
            else:
                track = resolved.tracks[0]
                await interaction.edit_original_response(
                    content=(
                        f"🎶 Queued **{track.display_title}** ({track.source}) in **{voice_channel.name}**.\n"
                        "Controls will appear in the voice channel chat."
                    )
                )

        @self.tree.command(
            name="play",
            description="Play a song or playlist from Apple Music, Spotify, YouTube, or search",
        )
        @app_commands.describe(
            query="Apple Music, Spotify, or YouTube link — or a song name to search",
            shuffle="Shuffle tracks when adding a playlist or album",
        )
        @app_commands.guild_only()
        async def play_cmd(
            interaction: discord.Interaction,
            query: str,
            shuffle: bool = False,
        ) -> None:
            await _handle_music_enqueue(interaction, query, shuffle=shuffle, require_link=False)

        @self.tree.command(
            name="playlist",
            description="Queue a playlist or album from Apple Music, Spotify, or YouTube",
        )
        @app_commands.describe(
            url="Apple Music, Spotify, or YouTube playlist/album link",
            shuffle="Shuffle the playlist before queueing",
        )
        @app_commands.guild_only()
        async def playlist_cmd(
            interaction: discord.Interaction,
            url: str,
            shuffle: bool = False,
        ) -> None:
            await _handle_music_enqueue(interaction, url, shuffle=shuffle, require_link=True)

        @self.tree.command(name="skip", description="Skip the currently playing song")
        @app_commands.guild_only()
        async def skip_cmd(interaction: discord.Interaction) -> None:
            ok, player = await _require_same_vc(interaction)
            if not ok:
                return
            skipped = player.skip()
            if skipped is None:
                await interaction.response.send_message(
                    "Nothing is currently playing to skip.",
                    ephemeral=True,
                )
                return
            await interaction.response.send_message(
                f"⏭️ Skipped **{skipped.display_title}**.",
                ephemeral=True,
            )

        @self.tree.command(name="shuffle", description="Shuffle the upcoming songs in the queue")
        @app_commands.guild_only()
        async def shuffle_cmd(interaction: discord.Interaction) -> None:
            ok, player = await _require_same_vc(interaction)
            if not ok:
                return
            count = await player.shuffle_queue()
            if count < 2:
                await interaction.response.send_message(
                    "Need at least 2 upcoming tracks in the queue to shuffle.",
                    ephemeral=True,
                )
                return
            await interaction.response.send_message(
                f"🔀 Shuffled **{count}** upcoming tracks in the queue!",
                ephemeral=True,
            )

        @self.tree.command(name="pause", description="Pause the currently playing song")
        @app_commands.guild_only()
        async def pause_cmd(interaction: discord.Interaction) -> None:
            ok, player = await _require_same_vc(interaction)
            if not ok:
                return
            if not player.pause():
                await interaction.response.send_message(
                    "Playback is already paused or nothing is playing.",
                    ephemeral=True,
                )
                return
            await player.refresh_now_playing()
            await interaction.response.send_message("⏸️ Playback paused.", ephemeral=True)

        @self.tree.command(name="resume", description="Resume the paused song")
        @app_commands.guild_only()
        async def resume_cmd(interaction: discord.Interaction) -> None:
            ok, player = await _require_same_vc(interaction)
            if not ok:
                return
            if not player.resume():
                await interaction.response.send_message(
                    "Playback is not paused.",
                    ephemeral=True,
                )
                return
            await player.refresh_now_playing()
            await interaction.response.send_message("▶️ Playback resumed.", ephemeral=True)

        @self.tree.command(
            name="volume",
            description="Set the music playback volume (0-200%)",
        )
        @app_commands.describe(level="Volume percentage from 0 to 200")
        @app_commands.guild_only()
        async def volume_cmd(
            interaction: discord.Interaction,
            level: app_commands.Range[int, MIN_VOLUME_PERCENT, MAX_VOLUME_PERCENT],
        ) -> None:
            ok, player = await _require_same_vc(interaction)
            if not ok:
                return
            actual = await player.set_volume(level)
            await interaction.response.send_message(
                f"🔊 Volume set to **{actual}%**.",
                ephemeral=True,
            )

        @self.tree.command(name="queue", description="Show the current song and upcoming queue")
        @app_commands.guild_only()
        async def queue_cmd(interaction: discord.Interaction) -> None:
            assert interaction.guild is not None
            player = self.music.get_player(interaction.guild.id)
            if player.current is None and not player.queue:
                await interaction.response.send_message(
                    "The music queue is currently empty.",
                    ephemeral=True,
                )
                return

            lines: list[str] = []
            if player.current is not None:
                state = "⏸️ Paused" if player.is_paused() else "🎵 Now Playing"
                lines.append(
                    f"**{state}:** {player.current.display_title} "
                    f"(`{player.current.formatted_duration}` • {player.current.source})"
                )

            if player.queue:
                lines.append("\n**Up Next:**")
                for idx, track in enumerate(list(player.queue)[:15], start=1):
                    lines.append(
                        f"`{idx}.` {track.display_title} (`{track.formatted_duration}`)"
                    )
                remaining = len(player.queue) - 15
                if remaining > 0:
                    lines.append(f"-# ...and {remaining} more track{'s' if remaining != 1 else ''}")

            embed = discord.Embed(
                title="📜 Music Queue",
                description="\n".join(lines),
                colour=discord.Colour.blurple(),
            )
            embed.set_footer(text=f"Volume: {player.volume_percent}%")
            await interaction.response.send_message(embed=embed, ephemeral=True)

        @self.tree.command(
            name="stop",
            description="Stop music playback, clear the queue, and leave the voice channel",
        )
        @app_commands.guild_only()
        async def stop_cmd(interaction: discord.Interaction) -> None:
            ok, player = await _require_same_vc(interaction)
            if not ok:
                return
            await interaction.response.defer(ephemeral=True)
            await player.stop_and_disconnect()
            await interaction.edit_original_response(
                content="⏹️ Stopped playback, cleared the queue, and disconnected."
            )

        self.tree.add_command(build_staff_group(self))
        self.tree.add_command(build_ticket_group(self))


def main() -> None:
    token = os.getenv("DISCORD_TOKEN", "").strip()
    if not token:
        raise RuntimeError("DISCORD_TOKEN must be set in .env.")
    bot = ErlcBot()
    bot.run(token, log_handler=None)


if __name__ == "__main__":
    main()
