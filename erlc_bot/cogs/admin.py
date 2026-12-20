"""Admin & moderation utility commands (/setup, /customize, /purge, /sync)."""

from __future__ import annotations

from typing import TYPE_CHECKING

import discord
from discord import app_commands

from erlc_bot.views import CustomizeHubView, SetupWizardView

if TYPE_CHECKING:
    from erlc_bot.main import ErlcBot


def register_admin_commands(bot: ErlcBot) -> None:
    @bot.tree.command(
        name="setup",
        description="Configure ER:LC keys, staff roles, channels, DJ roles, log feeds, and tickets",
    )
    @app_commands.guild_only()
    @app_commands.default_permissions(manage_guild=True)
    async def setup_cmd(interaction: discord.Interaction) -> None:
        assert interaction.guild is not None
        if (
            not isinstance(interaction.user, discord.Member)
            or not interaction.user.guild_permissions.manage_guild
        ):
            await interaction.response.send_message(
                "You need **Manage Server** permission to run `/setup`.",
                ephemeral=True,
            )
            return

        existing = bot.config_store.get(interaction.guild.id)
        wizard = SetupWizardView(bot, interaction.guild, interaction.user.id, existing)
        await interaction.response.send_message(
            wizard.main_prompt(),
            view=wizard,
            ephemeral=True,
        )

    @bot.tree.command(
        name="customize",
        description="Customize bot name/avatar, vote threshold, banners, tickets, schedule, and footer",
    )
    @app_commands.guild_only()
    @app_commands.default_permissions(manage_guild=True)
    async def customize_cmd(interaction: discord.Interaction) -> None:
        assert interaction.guild is not None
        config = bot.config_store.get(interaction.guild.id)
        if not config:
            await interaction.response.send_message(
                "Run `/setup` first before customizing cards.",
                ephemeral=True,
            )
            return
        if not isinstance(interaction.user, discord.Member) or not config.is_authorized(
            interaction.user
        ):
            await interaction.response.send_message(
                "You are not authorized to customize ER:LC cards.",
                ephemeral=True,
            )
            return

        hub = CustomizeHubView(bot, interaction.guild.id, interaction.user.id, config)
        await interaction.response.send_message(
            f"Current `/ssv` vote threshold: **{config.vote_threshold} votes**.\n"
            "Choose what you'd like to customize:",
            view=hub,
            ephemeral=True,
        )

    @bot.tree.command(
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
        config = bot.config_store.get(interaction.guild.id)
        user = interaction.user
        authorized = isinstance(user, discord.Member) and (
            config.is_authorized(user)
            if config is not None
            else user.guild_permissions.manage_guild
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

    @bot.tree.command(
        name="sync",
        description="Sync slash commands for this server or globally (Manage Server / Bot Owner)",
    )
    @app_commands.describe(scope="Sync commands to this server immediately or globally")
    @app_commands.choices(
        scope=[
            app_commands.Choice(name="This Server (Instant)", value="guild"),
            app_commands.Choice(name="Global (Bot Owner Only)", value="global"),
        ]
    )
    @app_commands.guild_only()
    @app_commands.default_permissions(manage_guild=True)
    async def sync_cmd(
        interaction: discord.Interaction,
        scope: str = "guild",
    ) -> None:
        assert interaction.guild is not None
        is_owner = await bot.is_owner(interaction.user)
        is_admin = (
            isinstance(interaction.user, discord.Member)
            and interaction.user.guild_permissions.manage_guild
        )
        if not (is_owner or is_admin):
            await interaction.response.send_message(
                "You need **Manage Server** permission to sync commands.",
                ephemeral=True,
            )
            return

        if scope == "global" and not is_owner:
            await interaction.response.send_message(
                "Only the bot owner can trigger a global command sync.",
                ephemeral=True,
            )
            return

        await interaction.response.defer(ephemeral=True, thinking=True)
        if scope == "global":
            synced = await bot.sync_commands_if_needed(force=True)
            await interaction.edit_original_response(
                content=f"✅ Synced **{len(synced)}** global slash commands."
            )
        else:
            bot.tree.copy_global_to(guild=interaction.guild)
            synced = await bot.tree.sync(guild=interaction.guild)
            await interaction.edit_original_response(
                content=f"✅ Synced **{len(synced)}** slash commands to **{interaction.guild.name}**."
            )
