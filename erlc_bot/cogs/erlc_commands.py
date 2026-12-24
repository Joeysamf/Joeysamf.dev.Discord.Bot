"""ER:LC in-game command relay, player lookup, server info, and quick moderation commands."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import discord
from discord import app_commands, ui

from erlc_bot.config import GuildConfig
from erlc_bot.emojis import em, em_prefix
from erlc_bot.erlc_api import STAFF_PERMISSIONS, build_join_url
from erlc_bot.permissions import can_run_erlc_command, is_erlc_mod
from erlc_bot.utils import is_bot_owner
from erlc_bot.views import count_staff_players

if TYPE_CHECKING:
    from erlc_bot.main import ErlcBot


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


def _format_player_row(player: dict[str, Any]) -> str:
    raw_player = str(player.get("Player") or "Unknown")
    if ":" in raw_player:
        name, uid = raw_player.rsplit(":", 1)
        label = f"**{name}** (`{uid}`)"
    else:
        label = f"**{raw_player}**"
    team = str(player.get("Team") or "Civilian")
    perm = str(player.get("Permission") or "Normal")
    callsign = player.get("Callsign")
    wanted = player.get("WantedStars")

    badges: list[str] = [team]
    if perm in STAFF_PERMISSIONS:
        badges.append(f"🛡️ {perm}")
    if isinstance(callsign, str) and callsign.strip():
        badges.append(f"`{callsign.strip()}`")
    if isinstance(wanted, int) and wanted > 0:
        badges.append("⭐" * min(wanted, 5))
    return f"• {label} — {' • '.join(badges)}"


class PlayersPaginationView(ui.View):
    """Paginated online ER:LC player list."""

    def __init__(
        self,
        server_name: str,
        players: list[dict[str, Any]],
        *,
        author_id: int,
        team_filter: str | None = None,
        per_page: int = 12,
    ) -> None:
        super().__init__(timeout=180)
        self.server_name = server_name
        self.players = players
        self.author_id = author_id
        self.team_filter = team_filter
        self.per_page = per_page
        self.page = 1
        self._sync_buttons()

    def build_embed(self) -> discord.Embed:
        total_pages = max(1, (len(self.players) + self.per_page - 1) // self.per_page)
        self.page = max(1, min(self.page, total_pages))
        start = (self.page - 1) * self.per_page
        chunk = self.players[start : start + self.per_page]

        title = f"👥 Online Players — {self.server_name}"
        if self.team_filter:
            title += f" ({self.team_filter})"

        body = (
            "\n".join(_format_player_row(p) for p in chunk)
            if chunk
            else "No matching players are currently online."
        )
        embed = discord.Embed(
            title=title,
            description=body,
            colour=discord.Colour.from_rgb(235, 88, 22),
        )
        embed.set_footer(
            text=f"Page {self.page}/{total_pages} • {len(self.players)} player{'s' if len(self.players) != 1 else ''}"
        )
        return embed

    def _sync_buttons(self) -> discord.Embed:
        embed = self.build_embed()
        total_pages = max(1, (len(self.players) + self.per_page - 1) // self.per_page)
        self.prev_btn.disabled = self.page <= 1
        self.next_btn.disabled = self.page >= total_pages
        return embed

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message(
                "Run `/players` yourself to browse pages.", ephemeral=True
            )
            return False
        return True

    @ui.button(label="Previous", emoji="⬅️", style=discord.ButtonStyle.secondary)
    async def prev_btn(
        self, interaction: discord.Interaction, button: ui.Button[PlayersPaginationView]
    ) -> None:
        self.page = max(1, self.page - 1)
        await interaction.response.edit_message(embed=self._sync_buttons(), view=self)

    @ui.button(label="Next", emoji="➡️", style=discord.ButtonStyle.secondary)
    async def next_btn(
        self, interaction: discord.Interaction, button: ui.Button[PlayersPaginationView]
    ) -> None:
        self.page += 1
        await interaction.response.edit_message(embed=self._sync_buttons(), view=self)


def _require_configured_erlc(
    bot: ErlcBot, interaction: discord.Interaction
) -> tuple[GuildConfig | None, str | None]:
    assert interaction.guild is not None
    config = bot.config_store.get(interaction.guild.id)
    if not config or not config.has_credentials():
        return None, "This server is not configured yet. An admin can run `/setup`."
    return config, None


def _check_erlc_command_rbac(
    bot: ErlcBot,
    interaction: discord.Interaction,
    config: GuildConfig,
    normalized_cmd: str,
) -> tuple[bool, str | None]:
    allowed, reason = can_run_erlc_command(
        interaction.user, config, normalized_cmd, bot=bot
    )
    if allowed:
        return True, None
    if reason and is_erlc_mod(interaction.user, config, bot=bot):
        return False, reason
    return False, "You are not authorized to run ER:LC commands."


def register_erlc_commands(bot: ErlcBot) -> None:
    @bot.tree.command(
        name="command",
        description="Run an in-game ER:LC command (supports ; or : prefix)",
    )
    @app_commands.describe(
        command="The in-game ER:LC command to run (e.g. ;h Hello or :h Hello)"
    )
    @app_commands.guild_only()
    async def command_cmd(interaction: discord.Interaction, command: str) -> None:
        assert interaction.guild is not None
        config = bot.config_store.get(interaction.guild.id)
        if not config or not config.has_credentials():
            await interaction.response.send_message(
                "This server is not configured yet. An admin can run `/setup`.",
                ephemeral=True,
            )
            return

        owner_override = is_bot_owner(interaction.user, bot)
        if not owner_override and config.command_channel_ids and (
            interaction.channel is None
            or interaction.channel.id not in config.command_channel_ids
        ):
            await interaction.response.send_message(
                "ER:LC commands can only be run in the configured command channels.",
                ephemeral=True,
            )
            return

        normalized = normalize_erlc_command(command)
        if normalized is None:
            if not is_erlc_mod(interaction.user, config, bot=bot):
                await interaction.response.send_message(
                    "You are not authorized to run ER:LC commands.",
                    ephemeral=True,
                )
                return
            await interaction.response.send_message(
                "Please enter a valid command (e.g. `;h Your announcement here` or `:h Your announcement here`).",
                ephemeral=True,
            )
            return

        allowed, denial_reason = _check_erlc_command_rbac(
            bot, interaction, config, normalized
        )
        if not allowed:
            await interaction.response.send_message(
                denial_reason or "You are not authorized to run ER:LC commands.",
                ephemeral=True,
            )
            return

        await interaction.response.defer(ephemeral=True, thinking=True)
        ok, error_message = await bot.erlc.run_command(
            config.resolve_authorization(), config.server_key, normalized
        )
        if ok:
            await bot._log_ingame_command(
                interaction.guild, config, interaction.user, normalized
            )
            await interaction.edit_original_response(
                content=f"{em('checkmark', '✅')} Ran command: `{normalized}`"
            )
        else:
            await interaction.edit_original_response(content=error_message)

    @bot.tree.command(
        name="players",
        description="List players currently online in the ER:LC server",
    )
    @app_commands.describe(
        team="Optional team filter (e.g. Police, Sheriff, Fire, DOT, Civilian, or Staff)"
    )
    @app_commands.guild_only()
    async def players_cmd(
        interaction: discord.Interaction,
        team: str | None = None,
    ) -> None:
        assert interaction.guild is not None
        config = bot.config_store.get(interaction.guild.id)
        if not config or not config.has_credentials():
            await interaction.response.send_message(
                "This server is not configured yet. An admin can run `/setup`.",
                ephemeral=True,
            )
            return

        await interaction.response.defer(ephemeral=True, thinking=True)
        data = await bot.erlc.fetch_server_status(
            config.resolve_authorization(), config.server_key, use_cache=True
        )
        if data is None:
            await interaction.edit_original_response(
                content=f"{em_prefix('nowifi')}Could not fetch online players from the ER:LC API. Try again shortly."
            )
            return

        raw_players = data.get("Players")
        players: list[dict[str, Any]] = (
            [p for p in raw_players if isinstance(p, dict)]
            if isinstance(raw_players, list)
            else []
        )

        cleaned_team = (team or "").strip() or None
        if cleaned_team:
            needle = cleaned_team.lower()
            if needle == "staff":
                players = [
                    p for p in players if p.get("Permission") in STAFF_PERMISSIONS
                ]
            else:
                players = [
                    p
                    for p in players
                    if needle in str(p.get("Team") or "").lower()
                ]

        server_name = config.resolve_server_name(data)
        view = PlayersPaginationView(
            server_name,
            players,
            author_id=interaction.user.id,
            team_filter=cleaned_team,
        )
        await interaction.edit_original_response(embed=view.build_embed(), view=view)

    @bot.tree.command(
        name="serverinfo",
        description="Show detailed live ER:LC private server statistics",
    )
    @app_commands.guild_only()
    async def serverinfo_cmd(interaction: discord.Interaction) -> None:
        assert interaction.guild is not None
        config = bot.config_store.get(interaction.guild.id)
        if not config or not config.has_credentials():
            await interaction.response.send_message(
                "This server is not configured yet. An admin can run `/setup`.",
                ephemeral=True,
            )
            return

        await interaction.response.defer(ephemeral=True, thinking=True)
        data = await bot.erlc.fetch_server_details(
            config.resolve_authorization(), config.server_key
        )
        if data is None:
            await interaction.edit_original_response(
                content=f"{em_prefix('nowifi')}Could not contact the ER:LC API. Try again shortly."
            )
            return

        server_name = config.resolve_server_name(data)
        owner_name = await bot.erlc.get_owner_name(data)
        join_key = config.resolve_join_key(data)
        cur_players = int(data.get("CurrentPlayers") or 0)
        max_players = max(60, int(data.get("MaxPlayers") or 60))
        staff_count = count_staff_players(data)
        queue_count = len(data["Queue"]) if isinstance(data.get("Queue"), list) else 0
        vehicles_count = len(data["Vehicles"]) if isinstance(data.get("Vehicles"), list) else 0
        bans_raw = data.get("Bans")
        bans_count = len(bans_raw) if isinstance(bans_raw, (dict, list)) else 0
        modcalls_raw = data.get("ModCalls")
        modcalls_count = len(modcalls_raw) if isinstance(modcalls_raw, list) else 0

        embed = discord.Embed(
            title=f"🌐 {server_name}",
            colour=discord.Colour.from_rgb(235, 88, 22),
        )
        embed.add_field(name="Owner", value=owner_name, inline=True)
        embed.add_field(
            name="Join Code",
            value=f"[`{join_key}`]({build_join_url(join_key)})" if join_key else "Unavailable",
            inline=True,
        )
        embed.add_field(name="Players", value=f"{cur_players} / {max_players}", inline=True)
        embed.add_field(name="Staff Online", value=str(staff_count), inline=True)
        embed.add_field(name="Queue", value=str(queue_count), inline=True)
        embed.add_field(name="Active Vehicles", value=str(vehicles_count), inline=True)
        embed.add_field(name="Server Bans", value=str(bans_count), inline=True)
        embed.add_field(name="Recent Mod Calls", value=str(modcalls_count), inline=True)
        await interaction.edit_original_response(embed=embed)

    erlc_group = app_commands.Group(
        name="erlc",
        description="Quick ER:LC in-game moderation and broadcast helpers",
        guild_only=True,
    )

    @erlc_group.command(name="kick", description="Kick a player from the ER:LC server")
    @app_commands.describe(
        player="Roblox username or user ID to kick",
        reason="Optional kick reason",
    )
    async def erlc_kick_cmd(
        interaction: discord.Interaction,
        player: str,
        reason: str | None = None,
    ) -> None:
        assert interaction.guild is not None
        config, err = _require_configured_erlc(bot, interaction)
        if config is None:
            await interaction.response.send_message(err or "Unauthorized.", ephemeral=True)
            return
        cleaned_player = player.strip().replace("\n", " ")
        cleaned_reason = (reason or "").strip().replace("\n", " ")
        cmd = f":kick {cleaned_player}" + (f" {cleaned_reason}" if cleaned_reason else "")
        allowed, denial_reason = _check_erlc_command_rbac(bot, interaction, config, cmd)
        if not allowed:
            await interaction.response.send_message(
                denial_reason or "You are not authorized to run ER:LC commands.",
                ephemeral=True,
            )
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        ok, err_msg = await bot.erlc.run_command(config.resolve_authorization(), config.server_key, cmd)
        if ok:
            await bot._log_ingame_command(interaction.guild, config, interaction.user, cmd)
            await interaction.edit_original_response(
                content=f"{em('checkmark', '✅')} Kicked **{cleaned_player}** (`{cmd}`)."
            )
        else:
            await interaction.edit_original_response(content=err_msg)

    @erlc_group.command(name="ban", description="Ban a player from the ER:LC server")
    @app_commands.describe(player="Roblox username or user ID to ban")
    async def erlc_ban_cmd(
        interaction: discord.Interaction,
        player: str,
    ) -> None:
        assert interaction.guild is not None
        config, err = _require_configured_erlc(bot, interaction)
        if config is None:
            await interaction.response.send_message(err or "Unauthorized.", ephemeral=True)
            return
        cleaned_player = player.strip().replace("\n", " ")
        cmd = f":ban {cleaned_player}"
        allowed, denial_reason = _check_erlc_command_rbac(bot, interaction, config, cmd)
        if not allowed:
            await interaction.response.send_message(
                denial_reason or "You are not authorized to run ER:LC commands.",
                ephemeral=True,
            )
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        ok, err_msg = await bot.erlc.run_command(config.resolve_authorization(), config.server_key, cmd)
        if ok:
            await bot._log_ingame_command(interaction.guild, config, interaction.user, cmd)
            await interaction.edit_original_response(content=f"🔨 Banned **{cleaned_player}** (`{cmd}`).")
        else:
            await interaction.edit_original_response(content=err_msg)

    @erlc_group.command(name="hint", description="Display a top-bar hint message in-game")
    @app_commands.describe(message="Hint text to show in-game")
    async def erlc_hint_cmd(interaction: discord.Interaction, message: str) -> None:
        assert interaction.guild is not None
        config, err = _require_configured_erlc(bot, interaction)
        if config is None:
            await interaction.response.send_message(err or "Unauthorized.", ephemeral=True)
            return
        cmd = f":h {message.strip()}"
        allowed, denial_reason = _check_erlc_command_rbac(bot, interaction, config, cmd)
        if not allowed:
            await interaction.response.send_message(
                denial_reason or "You are not authorized to run ER:LC commands.",
                ephemeral=True,
            )
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        ok, err_msg = await bot.erlc.run_command(config.resolve_authorization(), config.server_key, cmd)
        if ok:
            await bot._log_ingame_command(interaction.guild, config, interaction.user, cmd)
            await interaction.edit_original_response(content=f"📢 Sent hint: `{cmd}`")
        else:
            await interaction.edit_original_response(content=err_msg)

    @erlc_group.command(name="modcalls", description="View recent in-game ER:LC mod calls")
    async def erlc_modcalls_cmd(interaction: discord.Interaction) -> None:
        assert interaction.guild is not None
        config, err = _require_configured_erlc(bot, interaction)
        if config is None:
            await interaction.response.send_message(err or "Unauthorized.", ephemeral=True)
            return
        if not is_erlc_mod(interaction.user, config, bot=bot):
            await interaction.response.send_message(
                "You are not authorized to view ER:LC mod calls.",
                ephemeral=True,
            )
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        calls = await bot.erlc.fetch_mod_calls(config.resolve_authorization(), config.server_key)
        if not calls:
            await interaction.edit_original_response(content="No recent mod calls found.")
            return
        lines: list[str] = []
        for entry in calls[-10:][::-1]:
            caller = str(entry.get("Caller") or "Unknown")
            mod = str(entry.get("Moderator") or "Unclaimed")
            raw_ts = entry.get("Timestamp")
            ts_str = f"<t:{int(raw_ts)}:R>" if isinstance(raw_ts, (int, float)) else ""
            lines.append(f"🚨 **{caller}** → Mod: `{mod}` {ts_str}")
        embed = discord.Embed(
            title="🚨 Recent ER:LC Mod Calls",
            description="\n".join(lines),
            colour=discord.Colour.gold(),
        )
        await interaction.edit_original_response(embed=embed)

    async def _online_player_autocomplete(
        interaction: discord.Interaction,
        current: str,
    ) -> list[app_commands.Choice[str]]:
        guild = interaction.guild
        if guild is None:
            return []
        config = bot.config_store.get(guild.id)
        if config is None or not config.has_credentials():
            return []
        data = await bot.erlc.fetch_server_status(
            config.resolve_authorization(), config.server_key, use_cache=True
        )
        if not isinstance(data, dict):
            return []
        raw_players = data.get("Players")
        if not isinstance(raw_players, list):
            return []
        needle = current.strip().lower()
        choices: list[app_commands.Choice[str]] = []
        for entry in raw_players:
            if not isinstance(entry, dict):
                continue
            raw_name = str(entry.get("Player") or "").strip()
            if not raw_name:
                continue
            uname = raw_name.rsplit(":", 1)[0] if ":" in raw_name else raw_name
            team = str(entry.get("Team") or "Civilian")
            if needle and needle not in uname.lower() and needle not in raw_name.lower():
                continue
            choices.append(
                app_commands.Choice(name=f"{uname} ({team})"[:100], value=uname[:100])
            )
            if len(choices) >= 25:
                break
        return choices

    erlc_kick_cmd.autocomplete("player")(_online_player_autocomplete)
    erlc_ban_cmd.autocomplete("player")(_online_player_autocomplete)

    @erlc_group.command(name="unban", description="Unban a player from the ER:LC server (Admin+)")
    @app_commands.describe(player="Roblox username or user ID to unban")
    async def erlc_unban_cmd(interaction: discord.Interaction, player: str) -> None:
        assert interaction.guild is not None
        config, err = _require_configured_erlc(bot, interaction)
        if config is None:
            await interaction.response.send_message(err or "Unauthorized.", ephemeral=True)
            return
        cleaned_player = player.strip().replace("\n", " ")
        cmd = f":unban {cleaned_player}"
        allowed, denial_reason = _check_erlc_command_rbac(bot, interaction, config, cmd)
        if not allowed:
            await interaction.response.send_message(
                denial_reason or "You are not authorized to run ER:LC commands.",
                ephemeral=True,
            )
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        ok, err_msg = await bot.erlc.run_command(config.resolve_authorization(), config.server_key, cmd)
        if ok:
            await bot._log_ingame_command(interaction.guild, config, interaction.user, cmd)
            await interaction.edit_original_response(
                content=f"{em('checkmark', '✅')} Unbanned **{cleaned_player}** (`{cmd}`)."
            )
        else:
            await interaction.edit_original_response(content=err_msg)

    @erlc_group.command(name="pm", description="Send an in-game private message to a player")
    @app_commands.describe(
        player="Roblox username or user ID",
        message="Private message text to send in-game",
    )
    @app_commands.autocomplete(player=_online_player_autocomplete)
    async def erlc_pm_cmd(
        interaction: discord.Interaction, player: str, message: str
    ) -> None:
        assert interaction.guild is not None
        config, err = _require_configured_erlc(bot, interaction)
        if config is None:
            await interaction.response.send_message(err or "Unauthorized.", ephemeral=True)
            return
        cleaned_player = player.strip().replace("\n", " ")
        cleaned_msg = message.strip().replace("\n", " ")
        cmd = f":pm {cleaned_player} {cleaned_msg}"
        allowed, denial_reason = _check_erlc_command_rbac(bot, interaction, config, cmd)
        if not allowed:
            await interaction.response.send_message(
                denial_reason or "You are not authorized to run ER:LC commands.",
                ephemeral=True,
            )
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        ok, err_msg = await bot.erlc.run_command(config.resolve_authorization(), config.server_key, cmd)
        if ok:
            await bot._log_ingame_command(interaction.guild, config, interaction.user, cmd)
            await interaction.edit_original_response(
                content=f"✉️ Sent PM to **{cleaned_player}**: `{cleaned_msg}`"
            )
        else:
            await interaction.edit_original_response(content=err_msg)

    @erlc_group.command(name="announce", description="Broadcast a full-screen announcement (:m) in-game")
    @app_commands.describe(message="Announcement text to broadcast to all players")
    async def erlc_announce_cmd(interaction: discord.Interaction, message: str) -> None:
        assert interaction.guild is not None
        config, err = _require_configured_erlc(bot, interaction)
        if config is None:
            await interaction.response.send_message(err or "Unauthorized.", ephemeral=True)
            return
        cmd = f":m {message.strip()}"
        allowed, denial_reason = _check_erlc_command_rbac(bot, interaction, config, cmd)
        if not allowed:
            await interaction.response.send_message(
                denial_reason or "You are not authorized to run ER:LC commands.",
                ephemeral=True,
            )
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        ok, err_msg = await bot.erlc.run_command(config.resolve_authorization(), config.server_key, cmd)
        if ok:
            await bot._log_ingame_command(interaction.guild, config, interaction.user, cmd)
            await interaction.edit_original_response(content=f"📣 Broadcasted announcement: `{cmd}`")
        else:
            await interaction.edit_original_response(content=err_msg)

    @erlc_group.command(name="vehicles", description="List currently spawned vehicles in the ER:LC server")
    async def erlc_vehicles_cmd(interaction: discord.Interaction) -> None:
        assert interaction.guild is not None
        config, err = _require_configured_erlc(bot, interaction)
        if config is None:
            await interaction.response.send_message(err or "Unauthorized.", ephemeral=True)
            return
        if not is_erlc_mod(interaction.user, config, bot=bot):
            await interaction.response.send_message(
                "You are not authorized to view ER:LC server vehicles.",
                ephemeral=True,
            )
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        details = await bot.erlc.fetch_server_details(
            config.resolve_authorization(),
            config.server_key,
            include_vehicles=True,
            include_bans=False,
            include_modcalls=False,
        )
        if details is None:
            await interaction.edit_original_response(
                content=f"{em_prefix('nowifi')}Could not contact the ER:LC API. Try again shortly."
            )
            return
        vehicles = details.get("Vehicles")
        if not isinstance(vehicles, list) or not vehicles:
            await interaction.edit_original_response(content="No active vehicles are currently spawned.")
            return
        lines: list[str] = []
        for v in vehicles[:25]:
            if not isinstance(v, dict):
                continue
            name = str(v.get("Name") or "Vehicle")
            owner = str(v.get("Owner") or "Unknown")
            texture = str(v.get("Texture") or "").strip()
            tex_part = f" ({texture})" if texture and texture.lower() != "default" else ""
            lines.append(f"🚗 **{name}**{tex_part} — Owner: `{owner}`")
        embed = discord.Embed(
            title=f"🚗 Active Vehicles ({len(vehicles)})",
            description="\n".join(lines)[:4096],
            colour=discord.Colour.from_rgb(235, 88, 22),
        )
        if len(vehicles) > 25:
            embed.set_footer(text=f"Showing first 25 of {len(vehicles)} spawned vehicles")
        await interaction.edit_original_response(embed=embed)

    @erlc_group.command(name="bans", description="View the current ER:LC server ban list")
    async def erlc_bans_cmd(interaction: discord.Interaction) -> None:
        assert interaction.guild is not None
        config, err = _require_configured_erlc(bot, interaction)
        if config is None:
            await interaction.response.send_message(err or "Unauthorized.", ephemeral=True)
            return
        if not is_erlc_mod(interaction.user, config, bot=bot):
            await interaction.response.send_message(
                "You are not authorized to view ER:LC server bans.",
                ephemeral=True,
            )
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        details = await bot.erlc.fetch_server_details(
            config.resolve_authorization(),
            config.server_key,
            include_vehicles=False,
            include_bans=True,
            include_modcalls=False,
        )
        if details is None:
            await interaction.edit_original_response(
                content=f"{em_prefix('nowifi')}Could not contact the ER:LC API. Try again shortly."
            )
            return
        bans = details.get("Bans")
        entries: list[str] = []
        if isinstance(bans, dict):
            for uid, uname in list(bans.items())[:25]:
                entries.append(f"🔨 **{uname}** (`{uid}`)")
        elif isinstance(bans, list):
            for item in bans[:25]:
                entries.append(f"🔨 `{item}`")
        if not entries:
            await interaction.edit_original_response(content="There are currently no server bans.")
            return
        total = len(bans) if isinstance(bans, (dict, list)) else len(entries)
        embed = discord.Embed(
            title=f"🔨 ER:LC Server Bans ({total})",
            description="\n".join(entries)[:4096],
            colour=discord.Colour.red(),
        )
        if total > 25:
            embed.set_footer(text=f"Showing first 25 of {total} banned players")
        await interaction.edit_original_response(embed=embed)

    bot.tree.add_command(erlc_group)

    # ------------------------------------------------------------------
    # /roblox account linking group
    # ------------------------------------------------------------------
    roblox_group = app_commands.Group(
        name="roblox",
        description="Link and look up Roblox accounts for ER:LC tickets and moderation",
        guild_only=True,
    )

    @roblox_group.command(name="link", description="Link your Roblox username to your Discord account")
    @app_commands.describe(username="Your Roblox username")
    async def roblox_link_cmd(interaction: discord.Interaction, username: str) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        resolved = await bot.erlc.lookup_roblox_user(username)
        if resolved is None:
            await interaction.edit_original_response(
                content=f"{em('failure', '❌')} Could not find a Roblox user named `{username.strip()}`. Double-check spelling and try again."
            )
            return
        roblox_id, canonical_name = resolved
        await bot.db.run(
            bot.db.set_roblox_link, interaction.user.id, roblox_id, canonical_name
        )
        await interaction.edit_original_response(
            content=(
                f"{em('checkmark', '✅')} Linked your Discord account to Roblox user "
                f"**[{canonical_name}](https://www.roblox.com/users/{roblox_id}/profile)** (`{roblox_id}`).\n"
                "Your Roblox username will now auto-fill in support tickets."
            )
        )

    @roblox_group.command(name="unlink", description="Unlink your Roblox account from Discord")
    async def roblox_unlink_cmd(interaction: discord.Interaction) -> None:
        removed = await bot.db.run(bot.db.delete_roblox_link, interaction.user.id)
        if not removed:
            await interaction.response.send_message(
                "You don't have a linked Roblox account.", ephemeral=True
            )
            return
        await interaction.response.send_message(
            f"{em('checkmark', '✅')} Unlinked your Roblox account.", ephemeral=True
        )

    @roblox_group.command(name="whois", description="Check a member's linked Roblox account")
    @app_commands.describe(member="Discord member to inspect (defaults to yourself)")
    async def roblox_whois_cmd(
        interaction: discord.Interaction,
        member: discord.Member | None = None,
    ) -> None:
        target = member or interaction.user
        link = await bot.db.run(bot.db.get_roblox_link, target.id)
        if link is None:
            await interaction.response.send_message(
                f"{target.mention} has not linked a Roblox account yet (`/roblox link`).",
                ephemeral=True,
            )
            return
        embed = discord.Embed(
            title="🪪 Linked Roblox Account",
            colour=discord.Colour.from_rgb(235, 88, 22),
        )
        embed.add_field(name="Discord", value=target.mention, inline=True)
        embed.add_field(
            name="Roblox",
            value=f"[{link['roblox_username']}](https://www.roblox.com/users/{link['roblox_user_id']}/profile)",
            inline=True,
        )
        embed.add_field(name="Roblox ID", value=f"`{link['roblox_user_id']}`", inline=True)
        await interaction.response.send_message(embed=embed, ephemeral=True)

    bot.tree.add_command(roblox_group)

    # ------------------------------------------------------------------
    # /bolo watchlist group
    # ------------------------------------------------------------------
    bolo_group = app_commands.Group(
        name="bolo",
        description="Manage ER:LC BOLO watchlist alerts when flagged players join",
        guild_only=True,
    )

    @bolo_group.command(name="add", description="Add a Roblox username or ID to the BOLO watchlist")
    @app_commands.describe(
        player="Roblox username or user ID to watch for",
        reason="Reason why staff should be alerted if this player joins",
    )
    async def bolo_add_cmd(
        interaction: discord.Interaction, player: str, reason: str
    ) -> None:
        assert interaction.guild is not None
        config = bot.config_store.get(interaction.guild.id)
        if not is_erlc_mod(interaction.user, config, bot=bot):
            await interaction.response.send_message(
                "You are not authorized to manage the BOLO watchlist.", ephemeral=True
            )
            return
        cleaned_player = player.strip()
        cleaned_reason = reason.strip()
        if not cleaned_player or not cleaned_reason:
            await interaction.response.send_message(
                "Please provide both a player username/ID and a reason.", ephemeral=True
            )
            return
        entry = await bot.db.run(
            bot.db.add_bolo,
            interaction.guild.id,
            cleaned_player,
            cleaned_reason,
            interaction.user.id,
        )
        await interaction.response.send_message(
            f"🚨 Added **`{entry['identifier']}`** to the BOLO watchlist.\nReason: {entry['reason']}",
            ephemeral=True,
        )

    @bolo_group.command(name="remove", description="Remove a player from the BOLO watchlist")
    @app_commands.describe(player="Roblox username or user ID to remove")
    async def bolo_remove_cmd(interaction: discord.Interaction, player: str) -> None:
        assert interaction.guild is not None
        config = bot.config_store.get(interaction.guild.id)
        if not is_erlc_mod(interaction.user, config, bot=bot):
            await interaction.response.send_message(
                "You are not authorized to manage the BOLO watchlist.", ephemeral=True
            )
            return
        removed = await bot.db.run(bot.db.remove_bolo, interaction.guild.id, player.strip())
        if not removed:
            await interaction.response.send_message(
                f"No BOLO entry found for `{player.strip()}`.", ephemeral=True
            )
            return
        await interaction.response.send_message(
            f"{em('checkmark', '✅')} Removed **`{player.strip()}`** from the BOLO watchlist.",
            ephemeral=True,
        )

    @bolo_group.command(name="list", description="List all active ER:LC BOLO watchlist entries")
    async def bolo_list_cmd(interaction: discord.Interaction) -> None:
        assert interaction.guild is not None
        config = bot.config_store.get(interaction.guild.id)
        if not is_erlc_mod(interaction.user, config, bot=bot):
            await interaction.response.send_message(
                "You are not authorized to view the BOLO watchlist.", ephemeral=True
            )
            return
        rows = await bot.db.run(bot.db.list_bolos, interaction.guild.id, limit=30)
        if not rows:
            await interaction.response.send_message(
                "The BOLO watchlist is currently empty.", ephemeral=True
            )
            return
        lines = [
            f"🚨 **`{r['identifier']}`** — {r['reason']} (by <@{r['added_by']}>, <t:{int(r['created_at'])}:d>)"
            for r in rows
        ]
        embed = discord.Embed(
            title=f"🚨 ER:LC BOLO Watchlist ({len(rows)})",
            description="\n".join(lines)[:4096],
            colour=discord.Colour.red(),
        )
        await interaction.response.send_message(embed=embed, ephemeral=True)

    bot.tree.add_command(bolo_group)
