"""ER:LC session lifecycle commands (/ssv, /ss, /ssd) with co-host support & immediate status refresh."""

from __future__ import annotations

from typing import TYPE_CHECKING

import discord
from discord import app_commands

from erlc_bot.utils import is_bot_owner
from erlc_bot.views import SessionView

if TYPE_CHECKING:
    from erlc_bot.main import ErlcBot


def register_session_commands(bot: ErlcBot) -> None:
    @bot.tree.command(name="ssv", description="Start an ER:LC session start-up vote")
    @app_commands.describe(co_host="Optional co-host for this session")
    @app_commands.guild_only()
    async def ssv_cmd(
        interaction: discord.Interaction,
        co_host: discord.Member | None = None,
    ) -> None:
        assert interaction.guild is not None
        config = bot.config_store.get(interaction.guild.id)
        if not config or not config.has_credentials():
            await interaction.response.send_message(
                "This server is not configured. Run `/setup` first.",
                ephemeral=True,
            )
            return
        if not is_bot_owner(interaction.user, bot) and (
            not isinstance(interaction.user, discord.Member)
            or not config.is_authorized(interaction.user)
        ):
            await interaction.response.send_message(
                "You are not authorized to manage ER:LC sessions.",
                ephemeral=True,
            )
            return

        target_channel = bot._resolve_status_channel(interaction.guild, config)
        if target_channel is None:
            await interaction.response.send_message(
                "The configured status & session channel is missing or invalid. Run `/setup` to select a valid text channel.",
                ephemeral=True,
            )
            return

        cohost_id = (
            co_host.id
            if co_host is not None and not co_host.bot and co_host.id != interaction.user.id
            else None
        )

        await interaction.response.defer(ephemeral=True, thinking=True)
        async with bot.session_locks[interaction.guild.id]:
            data = await bot.erlc.fetch_server_status(
                config.resolve_authorization(), config.server_key
            )
            server_name = config.resolve_server_name(data)
            join_key = config.resolve_join_key(data)
            if join_key:
                config.session_join_key = join_key
            config.vote_voters.clear()
            config.session_state = "vote"
            config.session_server_name = server_name
            config.session_opened_by_id = interaction.user.id
            config.session_cohost_id = cohost_id

            view = SessionView(
                guild_id=interaction.guild.id,
                state="vote",
                server_name=server_name,
                config=config,
                data=data,
                votes=0,
                actor_id=interaction.user.id,
                cohost_id=cohost_id,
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
            await bot.config_store.save_async(interaction.guild.id)

        await interaction.edit_original_response(
            content=f"[Session vote]({msg.jump_url}) opened in {target_channel.mention}."
        )

    @bot.tree.command(name="ss", description="Start the ER:LC session")
    @app_commands.describe(co_host="Optional co-host for this session")
    @app_commands.guild_only()
    async def ss_cmd(
        interaction: discord.Interaction,
        co_host: discord.Member | None = None,
    ) -> None:
        assert interaction.guild is not None
        config = bot.config_store.get(interaction.guild.id)
        if not config or not config.has_credentials():
            await interaction.response.send_message(
                "This server is not configured. Run `/setup` first.",
                ephemeral=True,
            )
            return
        if not is_bot_owner(interaction.user, bot) and (
            not isinstance(interaction.user, discord.Member)
            or not config.is_authorized(interaction.user)
        ):
            await interaction.response.send_message(
                "You are not authorized to manage ER:LC sessions.",
                ephemeral=True,
            )
            return

        target_channel = bot._resolve_status_channel(interaction.guild, config)
        if target_channel is None:
            await interaction.response.send_message(
                "The configured status & session channel is missing or invalid. Run `/setup` to select a valid text channel.",
                ephemeral=True,
            )
            return

        cohost_id = (
            co_host.id
            if co_host is not None and not co_host.bot and co_host.id != interaction.user.id
            else None
        )

        await interaction.response.defer(ephemeral=True, thinking=True)
        async with bot.session_locks[interaction.guild.id]:
            data = await bot.erlc.fetch_server_status(
                config.resolve_authorization(), config.server_key, use_cache=False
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
            config.session_cohost_id = cohost_id

            view = SessionView(
                guild_id=interaction.guild.id,
                state="up",
                server_name=server_name,
                config=config,
                data=data,
                actor_id=interaction.user.id,
                cohost_id=cohost_id,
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
            await bot.config_store.save_async(interaction.guild.id)

            # Immediately refresh the live status panel so it stays in sync
            await bot.update_guild_status(
                str(interaction.guild.id), config, prefetched_data=data
            )

        await interaction.edit_original_response(
            content=f"[Server startup]({msg.jump_url}) announced in {target_channel.mention}."
        )

    @bot.tree.command(name="ssd", description="Shut down the current ER:LC session")
    @app_commands.guild_only()
    async def ssd_cmd(interaction: discord.Interaction) -> None:
        assert interaction.guild is not None
        config = bot.config_store.get(interaction.guild.id)
        if not config or not config.has_credentials():
            await interaction.response.send_message(
                "This server is not configured. Run `/setup` first.",
                ephemeral=True,
            )
            return
        if not is_bot_owner(interaction.user, bot) and (
            not isinstance(interaction.user, discord.Member)
            or not config.is_authorized(interaction.user)
        ):
            await interaction.response.send_message(
                "You are not authorized to manage ER:LC sessions.",
                ephemeral=True,
            )
            return

        target_channel = bot._resolve_status_channel(interaction.guild, config)
        if target_channel is None:
            await interaction.response.send_message(
                "The configured status & session channel is missing or invalid. Run `/setup` to select a valid text channel.",
                ephemeral=True,
            )
            return

        await interaction.response.defer(ephemeral=True, thinking=True)
        async with bot.session_locks[interaction.guild.id]:
            data = await bot.erlc.fetch_server_status(
                config.resolve_authorization(), config.server_key
            )
            join_key = config.resolve_join_key(data)
            if join_key:
                config.session_join_key = join_key

            ok, err = await bot.erlc.run_command(
                config.resolve_authorization(), config.server_key, ":shutdown"
            )
            if not ok:
                await interaction.edit_original_response(content=err)
                return

            await bot._log_ingame_command(
                interaction.guild, config, interaction.user, ":shutdown"
            )

            server_name = config.resolve_server_name(data)
            config.vote_voters.clear()
            config.session_state = "ended"
            config.session_cohost_id = None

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
            await bot.config_store.save_async(interaction.guild.id)

            # Immediately refresh live status panel after shutdown
            fresh_data = await bot.erlc.fetch_server_status(
                config.authorization, config.server_key, use_cache=False
            )
            if fresh_data is not None:
                await bot.update_guild_status(
                    str(interaction.guild.id), config, prefetched_data=fresh_data
                )

        await interaction.edit_original_response(
            content=f"[Server shutdown]({msg.jump_url}) announced in {target_channel.mention}."
        )
