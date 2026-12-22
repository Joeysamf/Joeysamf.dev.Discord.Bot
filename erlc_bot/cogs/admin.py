"""Admin & moderation utility commands (/setup, /customize, /upload, /purge, /activate, /license)."""

from __future__ import annotations

from typing import TYPE_CHECKING

import discord
from discord import app_commands

from erlc_bot.config import GuildConfig
from erlc_bot.emojis import em
from erlc_bot.licensing import ALL_FEATURES, FEATURE_LABELS
from erlc_bot.permissions import is_erlc_mod, is_mod_manager
from erlc_bot.uploads import save_uploaded_attachment
from erlc_bot.utils import is_bot_owner
from erlc_bot.views import (
    CustomizeHubView,
    V4SetupFlowView,
    apply_uploaded_image_to_config,
    get_upload_public_base_url,
)
from erlc_bot.web_setup import build_setup_url, web_setup_enabled

if TYPE_CHECKING:
    from erlc_bot.main import ErlcBot

UPLOAD_SLOT_CHOICES: list[app_commands.Choice[str]] = [
    app_commands.Choice(name="Status Banner", value="status_banner"),
    app_commands.Choice(name="Vote Banner", value="vote_banner"),
    app_commands.Choice(name="Session Startup Banner", value="session_banner"),
    app_commands.Choice(name="Shutdown Banner", value="shutdown_banner"),
    app_commands.Choice(name="SSU Reminder Banner", value="reminder_banner"),
    app_commands.Choice(name="Ticket Banner", value="ticket_banner"),
    app_commands.Choice(name="Ticket Logo", value="ticket_logo"),
    app_commands.Choice(name="Bot Profile Picture", value="bot_avatar"),
]


def register_admin_commands(bot: ErlcBot) -> None:
    @bot.tree.command(
        name="setup",
        description="Configure ER:LC features, 3-tier permissions, channels, tickets, and branding",
    )
    @app_commands.guild_only()
    async def setup_cmd(interaction: discord.Interaction) -> None:
        assert interaction.guild is not None
        existing = bot.config_store.get(interaction.guild.id)
        if not is_mod_manager(interaction.user, existing, bot):
            await interaction.response.send_message(
                "You need **Manage Server** permission or a **Mod Manager** role to run `/setup`.",
                ephemeral=True,
            )
            return

        if web_setup_enabled(bot):
            url = build_setup_url(interaction.guild.id)
            embed = discord.Embed(
                title="Set up your server",
                description=(
                    f"Configure **{interaction.guild.name}** on the setup page: pick your "
                    "features, permissions, channels, tickets, branding and more.\n\n"
                    "Sign in with Discord when prompted — only people with **Manage Server** "
                    "or a **Mod Manager** role can open it."
                ),
                colour=discord.Colour.from_rgb(235, 88, 22),
            )
            view = discord.ui.View()
            view.add_item(
                discord.ui.Button(
                    label="Open Setup Page",
                    style=discord.ButtonStyle.link,
                    url=url,
                )
            )
            await interaction.response.send_message(embed=embed, view=view, ephemeral=True)
            return

        # Fallback for self-hosters without the website configured.
        wizard = V4SetupFlowView(bot, interaction.guild, interaction.user.id, existing)
        await interaction.response.send_message(
            wizard.build_prompt(),
            view=wizard,
            ephemeral=True,
        )

    @bot.tree.command(
        name="customize",
        description="Customize bot name/avatar, vote threshold, banners, tickets, schedule, and footer",
    )
    @app_commands.guild_only()
    async def customize_cmd(interaction: discord.Interaction) -> None:
        assert interaction.guild is not None
        config = bot.config_store.get(interaction.guild.id)
        if not config:
            await interaction.response.send_message(
                "Run `/setup` first before customizing cards.",
                ephemeral=True,
            )
            return
        if not is_mod_manager(interaction.user, config, bot):
            await interaction.response.send_message(
                "You need **Manage Server** permission or a **Mod Manager** role to customize ER:LC cards.",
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
        name="upload",
        description="Upload a banner, ticket logo, or bot profile picture directly from your device",
    )
    @app_commands.describe(
        slot="Which image slot to update",
        image="Image file to upload (PNG, JPG, GIF, or WebP, max 8 MB)",
    )
    @app_commands.choices(slot=UPLOAD_SLOT_CHOICES)
    @app_commands.guild_only()
    async def upload_cmd(
        interaction: discord.Interaction,
        slot: app_commands.Choice[str],
        image: discord.Attachment,
    ) -> None:
        assert interaction.guild is not None
        existing = bot.config_store.get(interaction.guild.id)
        if not is_mod_manager(interaction.user, existing, bot):
            await interaction.response.send_message(
                "You need **Manage Server** permission or a **Mod Manager** role to run `/upload`.",
                ephemeral=True,
            )
            return

        slot_value = slot.value if isinstance(slot, app_commands.Choice) else str(slot)
        await interaction.response.defer(ephemeral=True, thinking=True)

        try:
            url, raw_bytes = await save_uploaded_attachment(
                image,
                interaction.guild.id,
                slot_value,
                public_base_url=get_upload_public_base_url(),
            )
        except ValueError as exc:
            await interaction.edit_original_response(
                content=f"{em('failure', '❌')} {exc}"
            )
            return
        except Exception:
            await interaction.edit_original_response(
                content=f"{em('failure', '❌')} Could not read the uploaded image attachment. Please try again."
            )
            return

        config = existing if existing is not None else GuildConfig()
        ok, message = await apply_uploaded_image_to_config(
            bot,
            interaction.guild,
            config,
            slot_value,
            url,
            raw_bytes,
            actor_label=str(interaction.user),
        )
        prefix = "" if ok else f"{em('failure', '❌')} "
        await interaction.edit_original_response(content=f"{prefix}{message}")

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
        if not is_erlc_mod(interaction.user, config, bot):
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
            content=f"{em('trashcan', '🗑️')} Purged **{count}** message{'s' if count != 1 else ''}."
        )

    @bot.tree.command(
        name="activate",
        description="Activate this server with a bot license key (Manage Server only)",
    )
    @app_commands.describe(key="The license key provided by the bot owner")
    @app_commands.guild_only()
    async def activate_cmd(interaction: discord.Interaction, key: str) -> None:
        assert interaction.guild is not None
        if not is_bot_owner(interaction.user, bot) and (
            not isinstance(interaction.user, discord.Member)
            or not interaction.user.guild_permissions.manage_guild
        ):
            await interaction.response.send_message(
                "You need **Manage Server** permission to run `/activate`.",
                ephemeral=True,
            )
            return

        await interaction.response.defer(ephemeral=True, thinking=True)
        ok, msg = await bot.license.activate_guild(
            key,
            interaction.guild,
            actor=f"user:{interaction.user.id}",
        )
        prefix = f"{em('checkmark', '✅')} " if ok else f"{em('failure', '❌')} "
        await interaction.edit_original_response(content=f"{prefix}{msg}")

    @bot.tree.command(
        name="license",
        description="View this server's bot license status and enabled features",
    )
    @app_commands.guild_only()
    async def license_cmd(interaction: discord.Interaction) -> None:
        assert interaction.guild is not None
        if not is_bot_owner(interaction.user, bot) and (
            not isinstance(interaction.user, discord.Member)
            or not interaction.user.guild_permissions.manage_guild
        ):
            await interaction.response.send_message(
                "You need **Manage Server** permission to run `/license`.",
                ephemeral=True,
            )
            return

        info = bot.license.get_guild_status_summary(interaction.guild.id)
        active = bool(info.get("active"))
        embed = discord.Embed(
            title="🔑 Server License Status",
            colour=discord.Colour.green() if active else discord.Colour.red(),
        )
        embed.add_field(
            name="Status",
            value=(
                f"{em('checkmark', '✅')} Active"
                if active
                else f"{em('failure', '❌')} Inactive / Restricted"
            ),
            inline=True,
        )
        embed.add_field(
            name="Mode",
            value=f"`{info.get('mode', 'unknown')}`",
            inline=True,
        )
        if info.get("key_prefix"):
            embed.add_field(
                name="Key",
                value=f"`{info['key_prefix']}` ({info.get('label', '')})",
                inline=False,
            )
        exp = info.get("expires_at")
        if exp is not None:
            embed.add_field(
                name="Expires",
                value=f"<t:{int(exp)}:F> (<t:{int(exp)}:R>)",
                inline=False,
            )
        features = info.get("features") or {}
        feature_lines = [
            f"{em('checkmark', '✅') if features.get(f, False) else em('failure', '🚫')} **{FEATURE_LABELS.get(f, f)}**"
            for f in ALL_FEATURES
        ]
        embed.add_field(
            name="Feature Access",
            value="\n".join(feature_lines),
            inline=False,
        )
        await interaction.response.send_message(embed=embed, ephemeral=True)
