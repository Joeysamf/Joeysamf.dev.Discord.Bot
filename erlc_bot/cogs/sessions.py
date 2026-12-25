"""ER:LC session lifecycle commands (/ssv, /ss, /ssd, /su reminder) with Mod Manager RBAC & status refresh."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

import discord
from discord import app_commands, ui

from erlc_bot.config import (
    DEFAULT_EMBED_ACCENT_COLOUR,
    GuildConfig,
    guild_embed_colour,
    resolve_embed_colour,
)
from erlc_bot.erlc_api import build_join_url
from erlc_bot.permissions import is_mod_manager
from erlc_bot.utils import safe_http_url
from erlc_bot.views import SessionView

if TYPE_CHECKING:
    from erlc_bot.main import ErlcBot

REMINDER_ACCENT_COLOUR = DEFAULT_EMBED_ACCENT_COLOUR


def _has_three_tier_permissions(config: GuildConfig) -> bool:
    return bool(
        config.mod_manager_role_ids
        or config.mod_manager_user_ids
        or config.admin_role_ids
        or config.admin_user_ids
        or config.mod_role_ids
        or config.mod_user_ids
    )


def _can_manage_sessions(
    user: object,
    config: GuildConfig,
    bot: ErlcBot,
) -> bool:
    """Enforce Mod Manager access for session commands with legacy fallback for unmigrated guilds."""
    if is_mod_manager(user, config, bot=bot):
        return True
    if not _has_three_tier_permissions(config) and isinstance(user, discord.Member):
        return config.is_authorized(user)
    return False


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
        if not _can_manage_sessions(interaction.user, config, bot):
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
        if not _can_manage_sessions(interaction.user, config, bot):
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
            await bot.db.run(
                bot.db.record_session_event,
                interaction.guild.id,
                "start",
                interaction.user.id,
                cohost_id=cohost_id,
            )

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
        if not _can_manage_sessions(interaction.user, config, bot):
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
                config.resolve_authorization(), config.server_key, use_cache=False
            )
            if fresh_data is not None:
                await bot.update_guild_status(
                    str(interaction.guild.id), config, prefetched_data=fresh_data
                )

        await interaction.edit_original_response(
            content=f"[Server shutdown]({msg.jump_url}) announced in {target_channel.mention}."
        )

    su_group = app_commands.Group(
        name="su",
        description="ER:LC session update and reminder commands",
        guild_only=True,
    )

    @su_group.command(
        name="reminder",
        description="Post a reminder that the ER:LC server session is still up and active",
    )
    @app_commands.describe(note="Optional custom note to include in the reminder")
    async def su_reminder_cmd(
        interaction: discord.Interaction,
        note: str | None = None,
    ) -> None:
        assert interaction.guild is not None
        config = bot.config_store.get(interaction.guild.id)
        if not config or not config.has_credentials():
            await interaction.response.send_message(
                "This server is not configured. Run `/setup` first.",
                ephemeral=True,
            )
            return
        if not _can_manage_sessions(interaction.user, config, bot):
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
                config.resolve_authorization(), config.server_key, use_cache=False
            )
            server_name = config.resolve_server_name(data)
            join_key = config.resolve_join_key(data)
            if join_key and join_key != config.session_join_key:
                config.session_join_key = join_key
                await bot.config_store.save_async(interaction.guild.id)

            cleaned_note = (note or "").strip()
            description = (
                f"**{server_name}** is still **up & active**! "
                "Jump in-game and join the active ER:LC roleplay session."
            )
            embed = discord.Embed(
                title=f"Session Reminder — {server_name}",
                description=description,
                colour=resolve_embed_colour(config, REMINDER_ACCENT_COLOUR),
                timestamp=datetime.now(timezone.utc),
            )
            if cleaned_note:
                embed.add_field(
                    name="Note",
                    value=cleaned_note[:1024],
                    inline=False,
                )
            if isinstance(data, dict):
                cur_players = int(data.get("CurrentPlayers") or 0)
                max_players = max(60, int(data.get("MaxPlayers") or 60))
                embed.add_field(
                    name="Players Online",
                    value=f"{cur_players} / {max_players}",
                    inline=True,
                )
            if join_key:
                embed.add_field(
                    name="Join Code",
                    value=f"`{join_key}`",
                    inline=True,
                )
            embed.add_field(
                name="Host",
                value=interaction.user.mention,
                inline=True,
            )

            banner_url = safe_http_url(config.reminder_banner_url) or safe_http_url(
                config.session_banner_url
            )
            if banner_url:
                embed.set_image(url=banner_url)

            embed.set_footer(text=f"{server_name} • Session Reminder")

            view: ui.View | None = None
            if join_key:
                view = ui.View()
                view.add_item(
                    ui.Button(
                        label="Join In-Game",
                        style=discord.ButtonStyle.link,
                        url=build_join_url(join_key),
                    )
                )

            ping_content = (
                " ".join(f"<@&{rid}>" for rid in config.ping_role_ids)
                if config.ping_role_ids
                else None
            )
            send_kwargs: dict[str, Any] = {
                "embed": embed,
                "allowed_mentions": discord.AllowedMentions(
                    everyone=False,
                    users=False,
                    roles=True,
                ),
            }
            if ping_content:
                send_kwargs["content"] = ping_content
            if view is not None:
                send_kwargs["view"] = view

            try:
                msg = await target_channel.send(**send_kwargs)
            except discord.HTTPException:
                await interaction.edit_original_response(
                    content=f"Could not post the session reminder in {target_channel.mention}. Check my channel permissions."
                )
                return

        await interaction.edit_original_response(
            content=f"[Session reminder]({msg.jump_url}) posted in {target_channel.mention}."
        )

    @su_group.command(
        name="stats",
        description="View top ER:LC session hosts in this server",
    )
    async def su_stats_cmd(interaction: discord.Interaction) -> None:
        assert interaction.guild is not None
        rows = await bot.db.run(bot.db.get_session_host_stats, interaction.guild.id, limit=15)
        if not rows:
            await interaction.response.send_message(
                "No hosted sessions have been logged yet.", ephemeral=True
            )
            return
        lines = [
            f"{idx}. <@{r['host_id']}> — **{r['hosted_count']}** session{'s' if r['hosted_count'] != 1 else ''}"
            for idx, r in enumerate(rows, start=1)
        ]
        embed = discord.Embed(
            title="📊 Session Host Leaderboard",
            description="\n".join(lines)[:4096],
            colour=guild_embed_colour(bot, interaction.guild.id, REMINDER_ACCENT_COLOUR),
        )
        await interaction.response.send_message(embed=embed, ephemeral=True)

    from erlc_bot.erlc_intel import build_ssu_schedule_group

    bot.tree.add_command(su_group)
    bot.tree.add_command(build_ssu_schedule_group(bot))
