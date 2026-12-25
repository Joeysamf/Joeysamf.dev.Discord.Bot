"""Auto-roles (join roles) and reaction-role panel management for V4."""

from __future__ import annotations

import logging
import re
from typing import TYPE_CHECKING, Any

import discord
from discord import app_commands, ui

from erlc_bot.config import DEFAULT_EMBED_ACCENT_COLOUR, GuildConfig, resolve_embed_colour
from erlc_bot.emojis import btn_emoji, em
from erlc_bot.utils import is_bot_owner, resolve_text_channel

if TYPE_CHECKING:
    from erlc_bot.main import ErlcBot

logger = logging.getLogger(__name__)

AUTOROLE_ACCENT_COLOUR = DEFAULT_EMBED_ACCENT_COLOUR
DEFAULT_PANEL_TITLE = "Self-Assignable Roles"
DEFAULT_PANEL_DESCRIPTION = "React with an emoji below to claim or remove a role."
MAX_REACTION_ROLES = 20

_CUSTOM_EMOJI_RE = re.compile(r"^<(a?):([^:>]+):(\d+)>$")
_NAME_ID_EMOJI_RE = re.compile(r"^([^:\s]+):(\d+)$")

__all__ = [
    "AUTOROLE_ACCENT_COLOUR",
    "DEFAULT_PANEL_DESCRIPTION",
    "DEFAULT_PANEL_TITLE",
    "MAX_REACTION_ROLES",
    "build_autorole_group",
    "build_reaction_roles_embed",
    "handle_member_join_autoroles",
    "handle_raw_reaction_role",
    "post_or_update_reaction_role_panel",
]


def _normalize_unicode_emoji(value: str) -> str:
    """Normalize a unicode emoji string by stripping whitespace and variation selector-16."""
    return value.strip().replace("\ufe0f", "")


def _parse_emoji_parts(raw: str) -> tuple[str, int | None, str | None]:
    """Return ``(cleaned_str, emoji_id, emoji_name)`` for a configured emoji string."""
    cleaned = raw.strip()
    match = _CUSTOM_EMOJI_RE.fullmatch(cleaned)
    if match:
        return cleaned, int(match.group(3)), match.group(2)

    name_id = _NAME_ID_EMOJI_RE.fullmatch(cleaned)
    if name_id:
        return cleaned, int(name_id.group(2)), name_id.group(1)

    if cleaned.isdigit():
        return cleaned, int(cleaned), None

    if cleaned.startswith(":") and cleaned.endswith(":") and len(cleaned) > 2:
        return cleaned, None, cleaned[1:-1]

    return cleaned, None, cleaned


def _emoji_matches(mapping_emoji: str, payload_emoji: Any) -> bool:
    """Return True if ``payload_emoji`` matches a stored ``mapping_emoji`` string."""
    cleaned, map_id, map_name = _parse_emoji_parts(mapping_emoji)
    if not cleaned:
        return False

    payload_str = str(payload_emoji).strip()
    if payload_str == cleaned:
        return True

    payload_id = getattr(payload_emoji, "id", None)
    payload_name = getattr(payload_emoji, "name", None)

    if isinstance(payload_id, int) and not isinstance(payload_id, bool):
        if map_id is not None:
            return payload_id == map_id
        if map_name and isinstance(payload_name, str):
            return map_name.lower() == payload_name.lower()
        return False

    # Unicode emoji comparison (tolerates optional U+FE0F variation selector).
    if _normalize_unicode_emoji(payload_str) == _normalize_unicode_emoji(cleaned):
        return True
    if isinstance(payload_name, str) and _normalize_unicode_emoji(payload_name) == _normalize_unicode_emoji(cleaned):
        return True
    return False


def _same_configured_emoji(first: str, second: str) -> bool:
    """Return True if two configured emoji strings represent the same emoji."""
    c1, id1, name1 = _parse_emoji_parts(first)
    c2, id2, name2 = _parse_emoji_parts(second)
    if not c1 or not c2:
        return False
    if c1 == c2:
        return True
    if id1 is not None and id2 is not None:
        return id1 == id2
    if id1 is None and id2 is None:
        return _normalize_unicode_emoji(c1) == _normalize_unicode_emoji(c2) or (
            name1 is not None and name2 is not None and name1.lower() == name2.lower()
        )
    return False


def _get_join_role_ids(config: GuildConfig | Any) -> list[int]:
    raw = getattr(config, "join_role_ids", None)
    if not isinstance(raw, list):
        return []
    result: list[int] = []
    for item in raw:
        if isinstance(item, int) and not isinstance(item, bool) and item not in result:
            result.append(item)
    return result


def _get_reaction_role_mappings(config: GuildConfig | Any) -> list[dict[str, Any]]:
    raw = getattr(config, "reaction_role_mappings", None)
    if not isinstance(raw, list):
        return []
    result: list[dict[str, Any]] = []
    for entry in raw:
        if not isinstance(entry, dict):
            continue
        emoji_val = entry.get("emoji")
        role_id = entry.get("role_id")
        label_val = entry.get("label")
        if (
            not isinstance(emoji_val, str)
            or not emoji_val.strip()
            or not isinstance(role_id, int)
            or isinstance(role_id, bool)
        ):
            continue
        result.append(
            {
                "emoji": emoji_val.strip(),
                "role_id": role_id,
                "label": str(label_val).strip() if isinstance(label_val, str) else "",
            }
        )
    return result


def _is_autorole_manager(
    member: object,
    config: GuildConfig | None,
    bot: Any = None,
) -> bool:
    """Return True if ``member`` is a Mod Manager, Manage Server admin, or bot owner."""
    try:
        from erlc_bot.permissions import is_mod_manager  # type: ignore[import-not-found]

        return bool(is_mod_manager(member, config, bot=bot))
    except ImportError:
        pass

    if is_bot_owner(member, bot):
        return True

    perms = getattr(member, "guild_permissions", None)
    if perms is not None and (
        bool(getattr(perms, "administrator", False))
        or bool(getattr(perms, "manage_guild", False))
    ):
        return True

    if config is None:
        return False

    member_id = getattr(member, "id", None)
    manager_users = getattr(config, "mod_manager_user_ids", None)
    if isinstance(member_id, int) and isinstance(manager_users, list) and member_id in manager_users:
        return True

    manager_roles = getattr(config, "mod_manager_role_ids", None)
    if isinstance(manager_roles, list) and manager_roles:
        manager_role_set = {
            rid for rid in manager_roles if isinstance(rid, int) and not isinstance(rid, bool)
        }
        member_roles = getattr(member, "roles", None) or ()
        for role in member_roles:
            rid = getattr(role, "id", None)
            if isinstance(rid, int) and rid in manager_role_set:
                return True

    return False


def _is_unassignable_role(guild: discord.Guild, role: Any) -> bool:
    """Return True if a role cannot/should not be assigned (e.g. @everyone or managed)."""
    role_id = getattr(role, "id", None)
    guild_id = getattr(guild, "id", None)
    if isinstance(role_id, int) and isinstance(guild_id, int) and role_id == guild_id:
        return True
    is_default = getattr(role, "is_default", None)
    if callable(is_default) and is_default():
        return True
    if bool(getattr(role, "managed", False)):
        return True
    return False


def _is_above_bot_top_role(guild: discord.Guild, role: Any) -> bool:
    """Return True if ``role`` sits at or above the bot's highest role in the guild."""
    me = getattr(guild, "me", None)
    if me is None:
        return False
    top_role = getattr(me, "top_role", None)
    if top_role is None:
        return False
    role_pos = getattr(role, "position", None)
    top_pos = getattr(top_role, "position", None)
    if (
        isinstance(role_pos, int)
        and not isinstance(role_pos, bool)
        and isinstance(top_pos, int)
        and not isinstance(top_pos, bool)
    ):
        return role_pos >= top_pos
    return False


def _resolve_guild_icon_url(guild: discord.Guild) -> str | None:
    icon = getattr(guild, "icon", None)
    if icon is not None:
        url = getattr(icon, "url", None)
        if url:
            return str(url)
    return None


async def _save_guild_config(bot: Any, guild_id: int, config: Any) -> None:
    store = getattr(bot, "config_store", None)
    if store is None:
        return
    set_async = getattr(store, "set_async", None)
    if callable(set_async):
        await set_async(guild_id, config)
        return
    save_async = getattr(store, "save_async", None)
    if callable(save_async):
        await save_async(guild_id)
        return
    set_sync = getattr(store, "set", None)
    if callable(set_sync):
        set_sync(guild_id, config)


def build_reaction_roles_embed(
    guild: discord.Guild,
    config: GuildConfig,
) -> discord.Embed:
    """Build a clean embed listing each reaction emoji, label, and role mention."""
    raw_title = getattr(config, "reaction_role_title", None)
    title = (
        str(raw_title).strip()[:256]
        if isinstance(raw_title, str) and raw_title.strip()
        else DEFAULT_PANEL_TITLE
    )

    raw_desc = getattr(config, "reaction_role_description", None)
    intro = (
        str(raw_desc).strip()
        if isinstance(raw_desc, str) and raw_desc.strip()
        else DEFAULT_PANEL_DESCRIPTION
    )

    mappings = _get_reaction_role_mappings(config)
    lines: list[str] = [intro, ""]

    if mappings:
        for entry in mappings:
            emoji_str = entry["emoji"]
            role_id = entry["role_id"]
            label = entry["label"]
            role = guild.get_role(role_id) if hasattr(guild, "get_role") else None
            role_mention = getattr(role, "mention", f"<@&{role_id}>")
            display_label = label or getattr(role, "name", "")
            if display_label:
                lines.append(f"{emoji_str} — **{display_label}** ({role_mention})")
            else:
                lines.append(f"{emoji_str} — {role_mention}")
    else:
        lines.append(
            f"{em('info', 'ℹ️')} No reaction roles are configured yet. "
            "An administrator can add roles with `/autorole add`."
        )

    description = "\n".join(lines).strip()
    if len(description) > 4096:
        description = f"{description[:4093]}..."

    embed = discord.Embed(
        title=title,
        description=description,
        colour=resolve_embed_colour(config, AUTOROLE_ACCENT_COLOUR),
    )

    guild_name = getattr(guild, "name", "Server") or "Server"
    embed.set_footer(
        text=f"{guild_name} • React to toggle roles",
        icon_url=_resolve_guild_icon_url(guild),
    )
    return embed


async def post_or_update_reaction_role_panel(
    guild: discord.Guild,
    config: GuildConfig,
    channel: discord.abc.Messageable,
) -> discord.Message:
    """Post or edit the reaction-role panel embed and attach every configured reaction."""
    embed = build_reaction_roles_embed(guild, config)
    target_channel_id = getattr(channel, "id", None)
    existing_channel_id = getattr(config, "reaction_role_channel_id", None)
    existing_message_id = getattr(config, "reaction_role_message_id", None)

    message: discord.Message | None = None
    if (
        isinstance(existing_message_id, int)
        and not isinstance(existing_message_id, bool)
        and (
            existing_channel_id is None
            or existing_channel_id == target_channel_id
        )
        and hasattr(channel, "fetch_message")
    ):
        try:
            fetched = await channel.fetch_message(existing_message_id)
            await fetched.edit(embed=embed)
            message = fetched
        except (discord.NotFound, discord.Forbidden, discord.HTTPException) as exc:
            logger.info(
                "Could not edit existing reaction-role panel message %s in guild %s (%s); posting a new one.",
                existing_message_id,
                guild.id,
                exc,
            )

    if message is None:
        message = await channel.send(embed=embed)

    for entry in _get_reaction_role_mappings(config):
        emoji_str = entry["emoji"]
        try:
            await message.add_reaction(emoji_str)
        except (discord.HTTPException, TypeError, ValueError) as exc:
            logger.warning(
                "Could not add reaction %r to reaction-role panel %s in guild %s: %s",
                emoji_str,
                getattr(message, "id", None),
                guild.id,
                exc,
            )

    if isinstance(target_channel_id, int) and not isinstance(target_channel_id, bool):
        setattr(config, "reaction_role_channel_id", target_channel_id)
    msg_id = getattr(message, "id", None)
    if isinstance(msg_id, int) and not isinstance(msg_id, bool):
        setattr(config, "reaction_role_message_id", msg_id)

    return message


async def handle_member_join_autoroles(
    member: discord.Member,
    config: GuildConfig,
) -> list[int]:
    """Assign all valid configured ``join_role_ids`` to a newly joined human member."""
    if getattr(member, "bot", False):
        return []

    guild = getattr(member, "guild", None)
    if guild is None:
        return []

    join_role_ids = _get_join_role_ids(config)
    if not join_role_ids:
        return []

    existing_role_ids = {
        rid
        for role in (getattr(member, "roles", None) or ())
        if isinstance((rid := getattr(role, "id", None)), int)
    }

    assigned: list[int] = []
    for role_id in join_role_ids:
        if role_id in existing_role_ids:
            continue

        role = guild.get_role(role_id) if hasattr(guild, "get_role") else None
        if role is None:
            continue
        if _is_unassignable_role(guild, role) or _is_above_bot_top_role(guild, role):
            logger.debug(
                "Skipping unassignable join auto-role %s in guild %s.",
                role_id,
                guild.id,
            )
            continue

        try:
            await member.add_roles(role, reason="Join auto-role")
            assigned.append(role_id)
            existing_role_ids.add(role_id)
        except discord.HTTPException as exc:
            logger.warning(
                "Failed to assign join auto-role %s to member %s in guild %s: %s",
                role_id,
                getattr(member, "id", None),
                guild.id,
                exc,
            )

    return assigned


async def handle_raw_reaction_role(
    bot: ErlcBot,
    payload: discord.RawReactionActionEvent,
    *,
    add: bool,
) -> bool:
    """Handle raw reaction add/remove events for a guild's reaction-role panel."""
    guild_id = getattr(payload, "guild_id", None)
    if not isinstance(guild_id, int) or isinstance(guild_id, bool):
        return False

    bot_user = getattr(bot, "user", None)
    bot_user_id = getattr(bot_user, "id", None)
    user_id = getattr(payload, "user_id", None)
    if not isinstance(user_id, int) or isinstance(user_id, bool):
        return False
    if isinstance(bot_user_id, int) and user_id == bot_user_id:
        return False

    config_store = getattr(bot, "config_store", None)
    config = config_store.get(guild_id) if config_store is not None else None
    if config is None:
        return False

    panel_message_id = getattr(config, "reaction_role_message_id", None)
    if not isinstance(panel_message_id, int) or payload.message_id != panel_message_id:
        return False

    mappings = _get_reaction_role_mappings(config)
    if not mappings:
        return False

    matched_role_ids = [
        entry["role_id"]
        for entry in mappings
        if _emoji_matches(entry["emoji"], payload.emoji)
    ]
    if not matched_role_ids:
        return False

    guild = bot.get_guild(guild_id)
    if guild is None:
        return False

    member: Any = getattr(payload, "member", None)
    if member is None:
        member = guild.get_member(user_id) if hasattr(guild, "get_member") else None
    if member is None and hasattr(guild, "fetch_member"):
        try:
            member = await guild.fetch_member(user_id)
        except discord.HTTPException:
            return False

    if member is None or getattr(member, "bot", False):
        return False

    changed = False
    for role_id in matched_role_ids:
        role = guild.get_role(role_id) if hasattr(guild, "get_role") else None
        if role is None or _is_unassignable_role(guild, role):
            continue
        try:
            if add:
                await member.add_roles(role, reason="Reaction role added")
            else:
                await member.remove_roles(role, reason="Reaction role removed")
            changed = True
        except discord.HTTPException as exc:
            logger.warning(
                "Could not %s reaction role %s for user %s in guild %s: %s",
                "add" if add else "remove",
                role_id,
                user_id,
                guild_id,
                exc,
            )

    return changed


def build_autorole_group(bot: ErlcBot) -> app_commands.Group:
    """Build the `/autorole` slash command group (Mod Manager / Manage Server / bot owner only)."""
    group = app_commands.Group(
        name="autorole",
        description="Manage join auto-roles and reaction-role panels",
        guild_only=True,
    )

    def _get_or_create_config(guild_id: int) -> GuildConfig:
        existing = bot.config_store.get(guild_id)
        if existing is not None:
            return existing
        return GuildConfig()

    async def _require_manager(
        interaction: discord.Interaction,
    ) -> tuple[discord.Guild, GuildConfig | None] | None:
        if interaction.guild is None:
            await interaction.response.send_message(
                "Use this command inside a server.",
                ephemeral=True,
            )
            return None
        config = bot.config_store.get(interaction.guild.id)
        if not _is_autorole_manager(interaction.user, config, bot=bot):
            await interaction.response.send_message(
                f"{em('failure', '❌')} Only Mod Managers or administrators with **Manage Server** can manage auto-roles.",
                ephemeral=True,
            )
            return None
        return interaction.guild, config

    @group.command(name="add", description="Add or update a reaction-role mapping")
    @app_commands.describe(
        emoji="Emoji users react with (Unicode or custom server emoji)",
        role="Role granted when users react with this emoji",
        label="Optional display label shown on the reaction-role panel",
    )
    async def autorole_add_cmd(
        interaction: discord.Interaction,
        emoji: str,
        role: discord.Role,
        label: str | None = None,
    ) -> None:
        checked = await _require_manager(interaction)
        if checked is None:
            return
        guild, existing_config = checked
        config = existing_config or _get_or_create_config(guild.id)

        cleaned_emoji = emoji.strip()
        if not cleaned_emoji:
            await interaction.response.send_message(
                f"{em('failure', '❌')} Please provide a valid emoji.",
                ephemeral=True,
            )
            return

        if _is_unassignable_role(guild, role):
            await interaction.response.send_message(
                f"{em('failure', '❌')} {role.mention} cannot be assigned as a reaction role.",
                ephemeral=True,
            )
            return

        mappings = _get_reaction_role_mappings(config)
        resolved_label = (label or "").strip()[:80] or getattr(role, "name", "")
        new_entry: dict[str, Any] = {
            "emoji": cleaned_emoji,
            "role_id": role.id,
            "label": resolved_label,
        }

        updated = False
        for idx, entry in enumerate(mappings):
            if _same_configured_emoji(entry["emoji"], cleaned_emoji):
                mappings[idx] = new_entry
                updated = True
                break

        if not updated:
            if len(mappings) >= MAX_REACTION_ROLES:
                await interaction.response.send_message(
                    f"{em('failure', '❌')} You can configure at most **{MAX_REACTION_ROLES}** reaction roles per panel.",
                    ephemeral=True,
                )
                return
            mappings.append(new_entry)

        setattr(config, "reaction_role_mappings", mappings)
        await _save_guild_config(bot, guild.id, config)

        verb = "Updated" if updated else "Added"
        await interaction.response.send_message(
            f"{em('checkmark', '✅')} {verb} reaction role: {cleaned_emoji} → **{resolved_label}** ({role.mention}).\n"
            "Run `/autorole panel` to post or refresh the panel.",
            ephemeral=True,
        )

    @group.command(name="remove", description="Remove a reaction-role mapping by emoji")
    @app_commands.describe(emoji="Emoji of the reaction-role mapping to remove")
    async def autorole_remove_cmd(
        interaction: discord.Interaction,
        emoji: str,
    ) -> None:
        checked = await _require_manager(interaction)
        if checked is None:
            return
        guild, config = checked
        if config is None:
            await interaction.response.send_message(
                f"{em('failure', '❌')} No reaction roles are configured for this server.",
                ephemeral=True,
            )
            return

        cleaned_emoji = emoji.strip()
        mappings = _get_reaction_role_mappings(config)
        remaining = [
            entry for entry in mappings if not _same_configured_emoji(entry["emoji"], cleaned_emoji)
        ]

        if len(remaining) == len(mappings):
            await interaction.response.send_message(
                f"{em('failure', '❌')} No reaction-role mapping found for {cleaned_emoji or 'that emoji'}.",
                ephemeral=True,
            )
            return

        setattr(config, "reaction_role_mappings", remaining)
        await _save_guild_config(bot, guild.id, config)

        await interaction.response.send_message(
            f"{em('checkmark', '✅')} Removed reaction-role mapping for {cleaned_emoji}.\n"
            "Run `/autorole panel` to refresh the panel.",
            ephemeral=True,
        )

    @group.command(name="list", description="List configured join roles and reaction-role mappings")
    async def autorole_list_cmd(interaction: discord.Interaction) -> None:
        checked = await _require_manager(interaction)
        if checked is None:
            return
        guild, config = checked

        join_role_ids = _get_join_role_ids(config) if config is not None else []
        mappings = _get_reaction_role_mappings(config) if config is not None else []

        embed = discord.Embed(
            title="Auto-Roles Configuration",
            colour=resolve_embed_colour(config, AUTOROLE_ACCENT_COLOUR),
        )

        if join_role_ids:
            join_lines = []
            for rid in join_role_ids:
                role = guild.get_role(rid) if hasattr(guild, "get_role") else None
                join_lines.append(role.mention if role is not None else f"<@&{rid}> *(missing)*")
            join_value = "\n".join(join_lines)
        else:
            join_value = "*None configured.* Use `/autorole joinrole` to toggle join roles."
        embed.add_field(name="Join Auto-Roles", value=join_value[:1024], inline=False)

        if mappings:
            rr_lines = []
            for entry in mappings:
                rid = entry["role_id"]
                role = guild.get_role(rid) if hasattr(guild, "get_role") else None
                role_text = role.mention if role is not None else f"<@&{rid}> *(missing)*"
                label = entry["label"]
                suffix = f"**{label}** ({role_text})" if label else role_text
                rr_lines.append(f"{entry['emoji']} — {suffix}")
            rr_value = "\n".join(rr_lines)
        else:
            rr_value = "*None configured.* Use `/autorole add` to add reaction roles."
        embed.add_field(
            name=f"Reaction Roles ({len(mappings)}/{MAX_REACTION_ROLES})",
            value=rr_value[:1024],
            inline=False,
        )

        panel_ch_id = getattr(config, "reaction_role_channel_id", None) if config is not None else None
        panel_msg_id = getattr(config, "reaction_role_message_id", None) if config is not None else None
        if isinstance(panel_ch_id, int) and isinstance(panel_msg_id, int):
            jump = f"https://discord.com/channels/{guild.id}/{panel_ch_id}/{panel_msg_id}"
            embed.add_field(
                name="Active Panel",
                value=f"<#{panel_ch_id}> • [Jump to Panel]({jump})",
                inline=False,
            )

        embed.set_footer(
            text=getattr(guild, "name", "Server") or "Server",
            icon_url=_resolve_guild_icon_url(guild),
        )
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @group.command(name="panel", description="Post or refresh the reaction-role panel")
    @app_commands.describe(channel="Target channel for the panel (defaults to saved or current channel)")
    async def autorole_panel_cmd(
        interaction: discord.Interaction,
        channel: discord.TextChannel | None = None,
    ) -> None:
        checked = await _require_manager(interaction)
        if checked is None:
            return
        guild, existing_config = checked
        config = existing_config or _get_or_create_config(guild.id)

        target_channel: Any = channel
        if target_channel is None:
            saved_ch_id = getattr(config, "reaction_role_channel_id", None)
            target_channel = resolve_text_channel(guild, saved_ch_id, bot=bot)
        if target_channel is None:
            target_channel = interaction.channel

        if target_channel is None or not hasattr(target_channel, "send"):
            await interaction.response.send_message(
                f"{em('failure', '❌')} Could not find a text channel to post the reaction-role panel.",
                ephemeral=True,
            )
            return

        try:
            message = await post_or_update_reaction_role_panel(guild, config, target_channel)
        except discord.HTTPException as exc:
            await interaction.response.send_message(
                f"{em('failure', '❌')} Failed to post reaction-role panel: {exc}",
                ephemeral=True,
            )
            return

        await _save_guild_config(bot, guild.id, config)

        channel_mention = getattr(target_channel, "mention", f"<#{getattr(target_channel, 'id', 0)}>")
        jump_url = getattr(message, "jump_url", None)
        view: ui.View | None = None
        if isinstance(jump_url, str) and jump_url:
            view = ui.View()
            view.add_item(
                ui.Button(
                    label="View Panel",
                    url=jump_url,
                    emoji=btn_emoji("checkmark", "🔗"),
                )
            )
            confirmation = (
                f"{em('checkmark', '✅')} Updated the [reaction-role panel]({jump_url}) in {channel_mention}."
            )
        else:
            confirmation = f"{em('checkmark', '✅')} Updated the reaction-role panel in {channel_mention}."

        if view is not None:
            await interaction.response.send_message(confirmation, view=view, ephemeral=True)
        else:
            await interaction.response.send_message(confirmation, ephemeral=True)

    @group.command(name="joinrole", description="Toggle a role automatically assigned to new members")
    @app_commands.describe(role="Role to add or remove from join auto-roles")
    async def autorole_joinrole_cmd(
        interaction: discord.Interaction,
        role: discord.Role,
    ) -> None:
        checked = await _require_manager(interaction)
        if checked is None:
            return
        guild, existing_config = checked
        config = existing_config or _get_or_create_config(guild.id)

        if _is_unassignable_role(guild, role):
            await interaction.response.send_message(
                f"{em('failure', '❌')} {role.mention} cannot be used as a join auto-role.",
                ephemeral=True,
            )
            return

        join_roles = _get_join_role_ids(config)
        if role.id in join_roles:
            join_roles = [rid for rid in join_roles if rid != role.id]
            action_text = f"Removed {role.mention} from join auto-roles."
        else:
            join_roles.append(role.id)
            action_text = f"Added {role.mention} to join auto-roles."

        setattr(config, "join_role_ids", join_roles)
        await _save_guild_config(bot, guild.id, config)

        await interaction.response.send_message(
            f"{em('checkmark', '✅')} {action_text} ({len(join_roles)} configured)",
            ephemeral=True,
        )

    return group
