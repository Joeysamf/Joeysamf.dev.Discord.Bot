"""Three-tier RBAC permission checks for ER:LC bot moderation and management."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from erlc_bot.utils import is_bot_owner

if TYPE_CHECKING:
    from erlc_bot.config import GuildConfig

ERLC_ADMIN_ONLY_COMMANDS: frozenset[str] = frozenset(
    {
        "ban",
        "unban",
        "banid",
        "unbanid",
        "shutdown",
        "kickall",
        "killall",
        "serverlock",
        "admin",
        "unadmin",
        "mod",
        "unmod",
        "helper",
        "unhelper",
    }
)


def _member_id(member: object) -> int | None:
    raw_id = getattr(member, "id", None)
    if isinstance(raw_id, int) and not isinstance(raw_id, bool):
        return raw_id
    return None


def _member_role_ids(member: object) -> set[int]:
    roles = getattr(member, "roles", None)
    if not roles:
        return set()
    result: set[int] = set()
    for role in roles:
        rid = getattr(role, "id", None)
        if isinstance(rid, int) and not isinstance(rid, bool):
            result.add(rid)
    return result


def _has_guild_admin_permission(member: object) -> bool:
    perms = getattr(member, "guild_permissions", None)
    if perms is None:
        return False
    return bool(getattr(perms, "administrator", False)) or bool(
        getattr(perms, "manage_guild", False)
    )


def is_mod_manager(
    member: object,
    config: GuildConfig | None,
    bot: Any = None,
) -> bool:
    """Return True if ``member`` has Tier 3 (Mod Manager / server admin) access."""
    if is_bot_owner(member, bot):
        return True
    if _has_guild_admin_permission(member):
        return True
    if config is None:
        return False
    uid = _member_id(member)
    if uid is not None and uid in config.mod_manager_user_ids:
        return True
    role_ids = _member_role_ids(member)
    return bool(role_ids and any(rid in config.mod_manager_role_ids for rid in role_ids))


def is_erlc_admin(
    member: object,
    config: GuildConfig | None,
    bot: Any = None,
) -> bool:
    """Return True if ``member`` has Tier 2 (ER:LC Admin) or higher access."""
    if is_mod_manager(member, config, bot=bot):
        return True
    if config is None:
        return False
    uid = _member_id(member)
    if uid is not None and uid in config.admin_user_ids:
        return True
    role_ids = _member_role_ids(member)
    if not role_ids:
        return False
    return any(
        rid in config.admin_role_ids or rid in config.allowed_role_ids
        for rid in role_ids
    )


def is_erlc_mod(
    member: object,
    config: GuildConfig | None,
    bot: Any = None,
) -> bool:
    """Return True if ``member`` has Tier 1 (ER:LC Mod) or higher access."""
    if is_erlc_admin(member, config, bot=bot):
        return True
    if config is None:
        return False
    uid = _member_id(member)
    if uid is not None and uid in config.mod_user_ids:
        return True
    role_ids = _member_role_ids(member)
    return bool(role_ids and any(rid in config.mod_role_ids for rid in role_ids))


def extract_erlc_command_name(normalized_cmd: str) -> str:
    """Strip leading ``:`` / ``;`` prefixes and return the lowercase command name."""
    cleaned = normalized_cmd.strip()
    while cleaned and cleaned[0] in {":", ";"}:
        cleaned = cleaned[1:].strip()
    if not cleaned:
        return ""
    return cleaned.split(None, 1)[0].lower()


def can_run_erlc_command(
    member: object,
    config: GuildConfig | None,
    normalized_cmd: str,
    bot: Any = None,
) -> tuple[bool, str | None]:
    """Check whether ``member`` may run ``normalized_cmd`` under the 3-tier RBAC model.

    Returns ``(allowed, denial_reason)``.
    """
    if is_erlc_admin(member, config, bot=bot):
        return (True, None)

    cmd_name = extract_erlc_command_name(normalized_cmd)
    if is_erlc_mod(member, config, bot=bot):
        if cmd_name in ERLC_ADMIN_ONLY_COMMANDS:
            return (
                False,
                f"The `:{cmd_name}` command is restricted to **ER:LC Admins** and **Mod Managers**.",
            )
        return (True, None)

    return (
        False,
        "You do not have permission to run ER:LC commands.",
    )
