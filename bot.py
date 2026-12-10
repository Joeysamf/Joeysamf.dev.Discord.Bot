import asyncio
import json
import logging
import os
import time
from collections import defaultdict
from pathlib import Path
from urllib.parse import quote

import aiohttp
import discord
from discord.ext import commands, tasks
from dotenv import load_dotenv


load_dotenv()
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

TOKEN = os.getenv("DISCORD_TOKEN")
ERLC_COMMAND_URL = "https://api.erlc.gg/v2/server/command"
ERLC_SERVER_URL = "https://api.erlc.gg/v2/server"
ROBLOX_USER_URL = "https://users.roblox.com/v1/users/{}"
ERLC_GAME_ICON_URL = (
    "https://tr.rbxcdn.com/180DAY-9b8420e17d4aab446e2c1410a2054c1b/"
    "512/512/Image/Png/noFilter"
)
STAFF_PERMISSIONS = {
    "Server Owner",
    "Server Administrator",
    "Server Moderator",
    "Server Helper",
}
CONFIG_PATH = Path(__file__).with_name("guilds.json")
SETUP_EXPIRY_SECONDS = 15 * 60
SESSION_VOTE_THRESHOLD = 15
SESSION_VOTE_PROMPT = "React with ✅ if you’re ready to play."
pending_setups: dict[int, dict[str, object]] = {}
owner_names: dict[int, str] = {}
session_locks: dict[int, asyncio.Lock] = defaultdict(asyncio.Lock)

if not TOKEN:
    raise RuntimeError("DISCORD_TOKEN must be set in .env.")

intents = discord.Intents.default()
intents.message_content = True
bot = commands.Bot(command_prefix=";", intents=intents, help_command=None)


def load_guild_configs() -> dict[str, dict[str, object]]:
    if not CONFIG_PATH.exists():
        return {}

    try:
        data = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        logging.exception("Could not load %s", CONFIG_PATH)
        return {}

    return data if isinstance(data, dict) else {}


guild_configs = load_guild_configs()


def save_guild_configs() -> None:
    temporary_path = CONFIG_PATH.with_suffix(".tmp")
    temporary_path.write_text(
        json.dumps(guild_configs, indent=2), encoding="utf-8"
    )
    temporary_path.replace(CONFIG_PATH)


def is_authorized(member: discord.Member, config: dict[str, object]) -> bool:
    allowed_role_ids = config.get("allowed_role_ids", [])
    return isinstance(allowed_role_ids, list) and any(
        role.id in allowed_role_ids for role in member.roles
    )


async def reply_temporary(message: discord.Message, content: str) -> None:
    await message.reply(content, delete_after=10)


async def fetch_server_status(config: dict[str, object]) -> dict[str, object] | None:
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(
                ERLC_SERVER_URL,
                params={"Queue": "true", "Players": "true"},
                headers={
                    "Authorization": str(config["authorization"]),
                    "server-key": str(config["server_key"]),
                },
                timeout=aiohttp.ClientTimeout(total=15),
            ) as response:
                if response.status != 200:
                    return None
                data = await response.json(content_type=None)
                return data if isinstance(data, dict) else None
    except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
        logging.exception("Could not contact the ER:LC API")
        return None


async def run_erlc_command(config: dict[str, object], command: str) -> tuple[bool, str]:
    try:
        async with aiohttp.ClientSession() as session:
            async with session.post(
                ERLC_COMMAND_URL,
                headers={
                    "Authorization": str(config["authorization"]),
                    "server-key": str(config["server_key"]),
                },
                json={"command": command},
                timeout=aiohttp.ClientTimeout(total=15),
            ) as response:
                try:
                    data = await response.json(content_type=None)
                except ValueError:
                    data = {}
    except (aiohttp.ClientError, asyncio.TimeoutError):
        logging.exception("Could not contact the ER:LC API")
        return False, "Could not contact the ER:LC API. Try again shortly."

    if response.status == 200:
        logging.info("Ran ER:LC command: %s", command)
        return True, ""

    error_message = (
        data.get("message", "Unknown ER:LC API error")
        if isinstance(data, dict)
        else "Unknown ER:LC API error"
    )
    return False, f"ER:LC rejected the command ({response.status}): {error_message}"


async def start_session(interaction: discord.Interaction) -> None:
    if interaction.guild is None or not isinstance(interaction.user, discord.Member):
        await interaction.response.send_message(
            "Session starts can only be run in a server.", ephemeral=True
        )
        return

    config = guild_configs.get(str(interaction.guild.id))
    if not config:
        await interaction.response.send_message(
            "This server is not configured. Run `;setup` first.", ephemeral=True
        )
        return

    if not is_authorized(interaction.user, config):
        await interaction.response.send_message(
            "You are not authorized to manage ER:LC sessions.", ephemeral=True
        )
        return

    await interaction.response.defer(ephemeral=True, thinking=True)
    async with session_locks[interaction.guild.id]:
        data = await fetch_server_status(config)
        if data is None:
            await interaction.edit_original_response(
                content="Could not verify ER:LC server status. Try again shortly."
            )
            return

        try:
            message = await open_session(interaction.guild, config, data)
        except discord.HTTPException:
            logging.exception("Could not publish the session open embed")
            message = None

        if message is None:
            await interaction.edit_original_response(
                content="Could not publish the session announcement. Check the configured status channel and my permissions."
            )
            return

    await interaction.edit_original_response(
        content=f"[Session announcement]({message.jump_url}) updated."
    )


async def start_session_vote(interaction: discord.Interaction) -> None:
    if (
        interaction.guild is None
        or interaction.channel is None
        or not isinstance(interaction.user, discord.Member)
    ):
        await interaction.response.send_message(
            "Session votes can only be started in a server.", ephemeral=True
        )
        return

    config = guild_configs.get(str(interaction.guild.id))
    if not config:
        await interaction.response.send_message(
            "This server is not configured. Run `;setup` first.", ephemeral=True
        )
        return

    if not is_authorized(interaction.user, config):
        await interaction.response.send_message(
            "You are not authorized to manage ER:LC sessions.", ephemeral=True
        )
        return

    await interaction.response.defer(ephemeral=True, thinking=True)
    async with session_locks[interaction.guild.id]:
        if config.get("session_state") == "vote":
            message = get_session_message(interaction.guild.id, config)
            if message is not None:
                try:
                    await message.fetch()
                except discord.NotFound:
                    pass
                except discord.HTTPException:
                    await interaction.edit_original_response(
                        content="Could not check the existing session vote."
                    )
                    return
                else:
                    await interaction.edit_original_response(
                        content=f"A [session vote]({message.jump_url}) is already open."
                    )
                    return

        data = await fetch_server_status(config)
        server_name = session_server_name(config, data)
        embed = create_session_vote_embed(server_name)
        embed.add_field(name="Opened by", value=interaction.user.mention, inline=True)
        vote_message = None
        try:
            vote_message = await interaction.channel.send(embed=embed)
            await vote_message.add_reaction("✅")
        except discord.HTTPException:
            logging.exception("Could not publish the session vote")
            if vote_message is not None:
                try:
                    await vote_message.delete()
                except discord.HTTPException:
                    logging.warning("Could not remove the incomplete session vote", exc_info=True)
            await interaction.edit_original_response(
                content="Could not open the session vote. Check that I can post embeds and add reactions in this channel."
            )
            return

        save_session_message(config, vote_message, server_name, "vote")

    await interaction.edit_original_response(
        content=f"[Session vote]({vote_message.jump_url}) opened."
    )


async def shutdown_session(interaction: discord.Interaction) -> None:
    if (
        interaction.guild is None
        or interaction.channel is None
        or not isinstance(interaction.user, discord.Member)
    ):
        await interaction.response.send_message(
            "Session shutdowns can only be run in a server.", ephemeral=True
        )
        return

    config = guild_configs.get(str(interaction.guild.id))
    if not config:
        await interaction.response.send_message(
            "This server is not configured. Run `;setup` first.", ephemeral=True
        )
        return

    if not is_authorized(interaction.user, config):
        await interaction.response.send_message(
            "You are not authorized to manage ER:LC sessions.", ephemeral=True
        )
        return

    await interaction.response.defer(ephemeral=True, thinking=True)
    async with session_locks[interaction.guild.id]:
        data = None
        if not (config.get("session_server_name") or config.get("server_name")):
            data = await fetch_server_status(config)
        server_name = session_server_name(config, data)

        success, error_message = await run_erlc_command(config, ":shutdown")
        if not success:
            await interaction.edit_original_response(content=error_message)
            return

        was_voting = config.get("session_state") == "vote"
        config["session_state"] = "ended"
        save_guild_configs()
        embed = create_session_embed(
            "🔴 Session Ended",
            "This ER:LC session has ended.",
            discord.Colour.red(),
            server_name,
        )
        embed.add_field(name="Ended by", value=interaction.user.mention, inline=True)

        announcement = None
        previous_message = get_session_message(interaction.guild.id, config)
        if previous_message is not None:
            try:
                announcement = await previous_message.edit(embed=embed, view=None)
            except discord.HTTPException:
                logging.warning("Could not update the previous session announcement", exc_info=True)
            else:
                if was_voting:
                    await clear_vote_reactions(announcement)

        if announcement is None or announcement.channel.id != interaction.channel.id:
            try:
                announcement = await interaction.channel.send(embed=embed)
            except discord.HTTPException:
                logging.exception("Could not post the session shutdown embed")

        if announcement is None:
            await interaction.edit_original_response(
                content="The ER:LC session ended, but I couldn’t post the Discord announcement."
            )
            return

        save_session_message(config, announcement, server_name, "ended")

    await interaction.edit_original_response(
        content=f"[Session announcement]({announcement.jump_url}) updated."
    )


@bot.tree.command(name="ssv", description="Start an ER:LC session start-up vote")
async def ssv_command(interaction: discord.Interaction) -> None:
    await start_session_vote(interaction)


@bot.tree.command(name="ss", description="Start the ER:LC session after the vote")
async def ss_command(interaction: discord.Interaction) -> None:
    await start_session(interaction)


@bot.tree.command(name="ssd", description="Shut down the current ER:LC session")
async def ssd_command(interaction: discord.Interaction) -> None:
    await shutdown_session(interaction)


async def get_owner_name(data: dict[str, object]) -> str:
    owner_id = data.get("OwnerId")
    if not isinstance(owner_id, int):
        return "Unknown"

    players = data.get("Players", [])
    for player in players if isinstance(players, list) else []:
        if not isinstance(player, dict):
            continue
        player_data = player.get("Player")
        if isinstance(player_data, str) and player_data.rsplit(":", 1)[-1] == str(owner_id):
            return player_data.rsplit(":", 1)[0]

    if owner_id in owner_names:
        return owner_names[owner_id]

    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(
                ROBLOX_USER_URL.format(owner_id), timeout=aiohttp.ClientTimeout(total=10)
            ) as response:
                if response.status != 200:
                    return f"Roblox user {owner_id}"
                user = await response.json()
    except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
        return f"Roblox user {owner_id}"

    name = user.get("name") if isinstance(user, dict) else None
    if isinstance(name, str):
        owner_names[owner_id] = name
        return name
    return f"Roblox user {owner_id}"


def create_status_embed(data: dict[str, object], owner_name: str) -> discord.Embed:
    server_name = str(data.get("Name", "ER:LC Server"))
    current_players = data.get("CurrentPlayers", 0)
    max_players = data.get("MaxPlayers", 0)
    queue = data.get("Queue", [])
    queue_count = len(queue) if isinstance(queue, list) else 0
    join_key = data.get("JoinKey")
    players = data.get("Players", [])
    staff_count = (
        sum(
            1
            for player in players
            if isinstance(player, dict) and player.get("Permission") in STAFF_PERMISSIONS
        )
        if isinstance(players, list)
        else 0
    )

    embed = discord.Embed(
        title="ER:LC Server Status",
        colour=discord.Colour.blurple(),
        timestamp=discord.utils.utcnow(),
    )
    embed.add_field(name="Server", value=server_name, inline=True)
    embed.add_field(name="Owner", value=owner_name, inline=True)
    embed.add_field(name="Join Code", value=f"`{join_key or 'Unavailable'}`", inline=True)
    embed.add_field(name="Players", value=f"{current_players} / {max_players}", inline=True)
    embed.add_field(name="Staff In-Game", value=str(staff_count), inline=True)
    embed.add_field(name="Queue", value=str(queue_count), inline=True)
    if isinstance(join_key, str) and join_key:
        join_url = f"https://erlc.gg/join?code={quote(join_key, safe='')}"
        embed.add_field(name="Join", value=f"[Join Server]({join_url})", inline=False)
    else:
        embed.add_field(name="Join", value="Unavailable", inline=False)
    embed.set_thumbnail(url=ERLC_GAME_ICON_URL)
    embed.set_footer(text="Live status")
    embed.add_field(
        name="Next Update", value=f"<t:{int(time.time()) + 30}:R>", inline=False
    )
    return embed


async def update_status_embed(guild_id: str, config: dict[str, object]) -> None:
    channel_id = config.get("status_channel_id")
    if not isinstance(channel_id, int):
        return

    channel = bot.get_channel(channel_id)
    if not isinstance(channel, discord.TextChannel):
        logging.warning("Status channel %s is unavailable for guild %s", channel_id, guild_id)
        return

    data = await fetch_server_status(config)
    if not isinstance(data, dict):
        logging.warning("Could not fetch ER:LC status for guild %s", guild_id)
        return

    embed = create_status_embed(data, await get_owner_name(data))
    message_id = config.get("status_message_id")
    if isinstance(message_id, int):
        try:
            status_message = await channel.fetch_message(message_id)
            await status_message.edit(embed=embed)
            return
        except discord.NotFound:
            pass
        except discord.Forbidden:
            logging.warning("Cannot edit the status message for guild %s", guild_id)
            return
        except discord.HTTPException:
            logging.exception("Could not edit the status message for guild %s", guild_id)
            return

    try:
        status_message = await channel.send(embed=embed)
    except discord.Forbidden:
        logging.warning("Cannot post the status message for guild %s", guild_id)
        return
    except discord.HTTPException:
        logging.exception("Could not post the status message for guild %s", guild_id)
        return

    config["status_message_id"] = status_message.id
    save_guild_configs()


@tasks.loop(seconds=30)
async def status_updates() -> None:
    for guild_id, config in list(guild_configs.items()):
        try:
            await update_status_embed(guild_id, config)
        except (KeyError, TypeError, ValueError):
            logging.exception("Could not update the status embed for guild %s", guild_id)


async def start_setup(message: discord.Message) -> None:
    if not isinstance(message.author, discord.Member) or not message.author.guild_permissions.manage_guild:
        await reply_temporary(message, "You need the Manage Server permission to configure this bot.")
        return

    pending_setups[message.author.id] = {
        "guild_id": message.guild.id,
        "step": "roles",
        "expires_at": time.monotonic() + SETUP_EXPIRY_SECONDS,
    }
    try:
        await message.author.send(
            f"Let's configure **{message.guild.name}**. Reply with the role ID or "
            "comma-separated role IDs that can run ER:LC commands.\n\n"
            "Type `;cancel` at any time to cancel setup."
        )
    except discord.Forbidden:
        pending_setups.pop(message.author.id, None)
        await reply_temporary(message, "I could not DM you. Enable DMs from server members and try again.")
        return

    await reply_temporary(message, "I sent you a DM with the private setup instructions.")


async def continue_setup(message: discord.Message) -> None:
    setup = pending_setups.get(message.author.id)
    if not setup:
        await reply_temporary(message, "Run `;setup` in a server to begin configuration.")
        return

    if time.monotonic() > setup["expires_at"]:
        pending_setups.pop(message.author.id, None)
        await reply_temporary(message, "Setup expired. Run `;setup` in the server again.")
        return

    if message.content.strip() == ";cancel":
        pending_setups.pop(message.author.id, None)
        await message.reply("Setup cancelled.")
        return

    guild = bot.get_guild(int(setup["guild_id"]))
    if not guild:
        pending_setups.pop(message.author.id, None)
        await reply_temporary(message, "I can no longer access that server. Run `;setup` there again.")
        return

    if setup["step"] == "roles":
        try:
            role_ids = list({int(role_id.strip()) for role_id in message.content.split(",")})
        except ValueError:
            await reply_temporary(message, "Role IDs must be numbers separated by commas.")
            return

        if not role_ids or any(guild.get_role(role_id) is None for role_id in role_ids):
            await reply_temporary(message, "One or more role IDs do not belong to that server.")
            return

        setup["role_ids"] = role_ids
        setup["step"] = "server_key"
        await message.reply("Now reply with the ER:LC API key for this private server.")
        return

    if setup["step"] == "server_key":
        server_key = message.content.strip()
        if not server_key:
            await reply_temporary(message, "The ER:LC API key cannot be empty. Reply with the key.")
            return

        setup["server_key"] = server_key
        setup["step"] = "authorization"
        await message.reply("Finally, reply with the ER:LC Bot Authorization key.")
        return

    if setup["step"] == "authorization":
        authorization = message.content.strip()
        if not authorization:
            await reply_temporary(
                message, "The ER:LC Bot Authorization key cannot be empty. Reply with the key."
            )
            return

        setup["authorization"] = authorization
        setup["step"] = "status_channel"
        await message.reply(
            "Reply with the channel ID where I should post the live server-status embed."
        )
        return

    try:
        status_channel_id = int(message.content.strip())
    except ValueError:
        await reply_temporary(message, "The status channel ID must be a number. Reply with the channel ID.")
        return

    status_channel = guild.get_channel(status_channel_id)
    if not isinstance(status_channel, discord.TextChannel):
        await reply_temporary(message, "That channel ID does not belong to a text channel in that server.")
        return

    bot_member = guild.me
    permissions = status_channel.permissions_for(bot_member) if bot_member else None
    if not permissions or not (permissions.view_channel and permissions.send_messages and permissions.embed_links):
        await reply_temporary(
            message,
            "I need View Channel, Send Messages, and Embed Links permissions in that channel.",
        )
        return

    guild_configs[str(guild.id)] = {
        "allowed_role_ids": setup["role_ids"],
        "server_key": setup["server_key"],
        "authorization": setup["authorization"],
        "status_channel_id": status_channel_id,
    }
    save_guild_configs()
    pending_setups.pop(message.author.id, None)
    await update_status_embed(str(guild.id), guild_configs[str(guild.id)])
    await message.reply(f"Configured ER:LC Integration for **{guild.name}** and posted its status embed.")
    logging.info("Configured ER:LC access for guild %s", guild.id)


@bot.event
async def on_ready() -> None:
    logging.info("Logged in as %s (%s)", bot.user, bot.user.id)
    if not status_updates.is_running():
        status_updates.start()
    await bot.tree.sync()


@bot.event
async def on_message(message: discord.Message) -> None:
    if message.author.bot:
        return

    if message.guild is None:
        await continue_setup(message)
        return

    if not message.content.startswith(";"):
        return

    command = message.content[1:].strip()

    if command == "setup":
        await start_setup(message)
        return

    if not command:
        await reply_temporary(message, "Usage: `;h Your announcement here`")
        return

    config = guild_configs.get(str(message.guild.id))
    if not config:
        await reply_temporary(
            message,
            "This server is not configured. A server manager can run `;setup`.",
        )
        return

    if not isinstance(message.author, discord.Member) or not is_authorized(message.author, config):
        await reply_temporary(message, "You are not authorized to run ER:LC commands.")
        return

    if not command.startswith(":"):
        command = f":{command}"

    success, error_message = await run_erlc_command(config, command)
    if success:
        await message.add_reaction("✅")
    else:
        await reply_temporary(message, error_message)


@bot.event
async def on_raw_reaction_add(payload: discord.RawReactionActionEvent) -> None:
    await refresh_session_vote(payload)


@bot.event
async def on_raw_reaction_remove(payload: discord.RawReactionActionEvent) -> None:
    await refresh_session_vote(payload)


async def refresh_session_vote(payload: discord.RawReactionActionEvent) -> None:
    if payload.guild_id is None or payload.emoji.name != "✅" or payload.user_id == bot.user.id:
        return

    async with session_locks[payload.guild_id]:
        config = guild_configs.get(str(payload.guild_id))
        if (
            not config
            or config.get("session_state") != "vote"
            or config.get("session_message_id") != payload.message_id
        ):
            return

        channel = bot.get_partial_messageable(payload.channel_id, guild_id=payload.guild_id)
        try:
            vote_message = await channel.fetch_message(payload.message_id)
            reaction = discord.utils.get(vote_message.reactions, emoji="✅")
            voters = [user async for user in reaction.users() if not user.bot] if reaction else []

            if len(voters) >= SESSION_VOTE_THRESHOLD:
                data = await fetch_server_status(config)
                if data is not None:
                    await mark_session_up(vote_message, config, data)
                    mentions = " ".join(user.mention for user in voters[:SESSION_VOTE_THRESHOLD])
                    await channel.send(content=f"Session open! {mentions}", delete_after=3)
                    return

            embed = vote_message.embeds[0]
            if len(voters) >= SESSION_VOTE_THRESHOLD:
                embed.description = "Vote target reached. Waiting for the ER:LC server status."
            else:
                embed.description = SESSION_VOTE_PROMPT
            embed.set_field_at(
                1, name="Votes", value=f"**{len(voters)} / {SESSION_VOTE_THRESHOLD}**", inline=True
            )
            await vote_message.edit(embed=embed)
        except discord.HTTPException:
            logging.exception("Could not update the session vote")


def session_server_name(
    config: dict[str, object], data: dict[str, object] | None = None
) -> str:
    return str(
        (data or {}).get("Name")
        or config.get("session_server_name")
        or config.get("server_name")
        or "ER:LC Server"
    )


def create_session_embed(
    title: str, description: str, colour: discord.Colour, server_name: str
) -> discord.Embed:
    embed = discord.Embed(
        title=title, description=description, colour=colour, timestamp=discord.utils.utcnow()
    )
    embed.add_field(name="Server", value=server_name, inline=False)
    embed.set_thumbnail(url=ERLC_GAME_ICON_URL)
    return embed


def create_session_vote_embed(server_name: str) -> discord.Embed:
    embed = create_session_embed(
        "🟡 Session Vote",
        SESSION_VOTE_PROMPT,
        discord.Colour.gold(),
        server_name,
    )
    embed.add_field(name="Votes", value=f"**0 / {SESSION_VOTE_THRESHOLD}**", inline=True)
    return embed


def create_session_open_message(
    server_name: str, data: dict[str, object]
) -> tuple[discord.Embed, discord.ui.View | None]:
    embed = create_session_embed(
        "🟢 Session Open", "The ER:LC server is accepting players.", discord.Colour.green(), server_name
    )
    current_players = data.get("CurrentPlayers")
    max_players = data.get("MaxPlayers")
    if current_players is not None and max_players is not None:
        embed.add_field(name="Players", value=f"{current_players} / {max_players}", inline=True)

    join_key = data.get("JoinKey")
    if isinstance(join_key, str) and join_key and join_key != "Unavailable":
        embed.add_field(name="Join Code", value=f"`{join_key}`", inline=True)
        view = discord.ui.View(timeout=None)
        view.add_item(
            discord.ui.Button(
                label="Join Server",
                url=f"https://erlc.gg/join?code={quote(join_key, safe='')}",
            )
        )
        return embed, view

    embed.add_field(name="Join Code", value="Unavailable", inline=True)
    return embed, None


def get_session_message(
    guild_id: int, config: dict[str, object]
) -> discord.PartialMessage | None:
    message_id = config.get("session_message_id")
    channel_id = config.get("session_channel_id", config.get("status_channel_id"))
    if isinstance(message_id, int) and isinstance(channel_id, int):
        channel = bot.get_partial_messageable(channel_id, guild_id=guild_id)
        return channel.get_partial_message(message_id)
    return None


def save_session_message(
    config: dict[str, object], message: discord.Message, server_name: str, state: str
) -> None:
    config["session_message_id"] = message.id
    config["session_channel_id"] = message.channel.id
    config["session_server_name"] = server_name
    config["session_state"] = state
    save_guild_configs()


async def clear_vote_reactions(message: discord.Message) -> None:
    try:
        await message.clear_reactions()
    except discord.Forbidden:
        logging.info(
            "Vote closed in channel %s; reactions remain because clearing them requires Manage Messages.",
            message.channel.id,
        )
    except discord.HTTPException:
        logging.warning("Could not clear reactions from the closed vote", exc_info=True)


async def mark_session_up(
    message: discord.PartialMessage,
    config: dict[str, object],
    data: dict[str, object],
) -> discord.Message:
    server_name = session_server_name(config, data)
    embed, view = create_session_open_message(server_name, data)
    announcement = await message.edit(embed=embed, view=view)
    was_voting = config.get("session_state") == "vote"
    save_session_message(config, announcement, server_name, "up")
    if was_voting:
        await clear_vote_reactions(announcement)
    return announcement


async def open_session(
    guild: discord.Guild, config: dict[str, object], data: dict[str, object]
) -> discord.Message | None:
    message = get_session_message(guild.id, config)
    if message is not None and config.get("session_state") != "ended":
        try:
            return await mark_session_up(message, config, data)
        except discord.HTTPException:
            logging.warning("Could not update the previous session announcement", exc_info=True)

    channel_id = config.get("status_channel_id")
    channel = guild.get_channel(channel_id) if isinstance(channel_id, int) else None
    if not isinstance(channel, discord.TextChannel):
        return None

    server_name = session_server_name(config, data)
    embed, view = create_session_open_message(server_name, data)
    announcement = await channel.send(embed=embed, view=view)
    save_session_message(config, announcement, server_name, "up")
    return announcement


@bot.event
async def on_guild_remove(guild: discord.Guild) -> None:
    guild_configs.pop(str(guild.id), None)
    save_guild_configs()


bot.run(TOKEN)
