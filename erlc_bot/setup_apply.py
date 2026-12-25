"""Shared, validated /setup apply logic used by the web setup wizard.

The web UI sends a JSON payload whose keys mirror :class:`GuildConfig` fields.
Discord IDs travel as *strings* (JavaScript cannot represent 64-bit ints) and are
validated against the live guild before anything is written.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import discord

from erlc_bot.config import (
    ALL_SETUP_FEATURES,
    DEFAULT_AUTO_HINT_MESSAGES,
    DEFAULT_AUTO_JOIN_PM_MESSAGE,
    VALID_ERLC_LOG_FEEDS,
    GuildConfig,
    _as_ticket_categories,
    get_global_erlc_authorization,
    normalize_hex_color,
)
from erlc_bot.utils import is_valid_http_url

if TYPE_CHECKING:
    from erlc_bot.main import ErlcBot

logger = logging.getLogger(__name__)

MAX_TICKET_TYPES = 25
MAX_REACTION_MAPPINGS = 20

ROLE_LIST_FIELDS = (
    "mod_role_ids",
    "admin_role_ids",
    "mod_manager_role_ids",
    "ping_role_ids",
    "dj_role_ids",
    "join_role_ids",
    "ticket_general_role_ids",
    "ticket_ia_role_ids",
    "ticket_executive_role_ids",
)
USER_LIST_FIELDS = ("mod_user_ids", "admin_user_ids", "mod_manager_user_ids")
# Only people with real Manage Server may change who the Mod Managers are.
PRIVILEGED_FIELDS = ("mod_manager_role_ids", "mod_manager_user_ids")
CHANNEL_FIELDS = (
    "status_channel_id",
    "log_channel_id",
    "erlc_log_channel_id",
    "feedback_channel_id",
    "feedback_panel_channel_id",
    "ticket_panel_channel_id",
    "ticket_category_id",
    "ticket_general_category_id",
    "ticket_ia_category_id",
    "ticket_executive_category_id",
    "mod_scene_lobby_vc_id",
    "staff_promotions_channel_id",
    "staff_infractions_channel_id",
    "staff_shifts_channel_id",
    "reaction_role_channel_id",
    "welcome_channel_id",
    "member_count_channel_id",
    "join_code_channel_id",
    "staff_ratio_alert_channel_id",
)
CHANNEL_LIST_FIELDS = ("command_channel_ids",)
URL_FIELDS = (
    "status_banner_url",
    "vote_banner_url",
    "session_banner_url",
    "shutdown_banner_url",
    "reminder_banner_url",
    "ticket_banner_url",
    "ticket_logo_url",
    "bot_avatar_url",
)
TEXT_FIELDS: dict[str, int] = {
    "schedule_text": 500,
    "status_footer_text": 500,
    "welcome_message": 1000,
    "reaction_role_title": 256,
    "reaction_role_description": 2000,
    "member_count_format": 100,
    "join_code_format": 100,
    "bot_nickname": 32,
    "auto_join_pm_message": 400,
}
BOOL_FIELDS = (
    "ticket_per_category_limit",
    "ticket_require_modal",
    "auto_join_pm_enabled",
    "auto_hint_enabled",
    "staff_ratio_alert_enabled",
)

_SLUG_RE = re.compile(r"[^a-z0-9]+")


@dataclass
class ApplyResult:
    ok: bool
    config: GuildConfig | None = None
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    applied: list[str] = field(default_factory=list)
    license: dict[str, Any] | None = None


def to_id(value: object) -> int | None:
    """Parse a Discord snowflake sent as ``str`` or ``int``."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    if isinstance(value, str) and value.strip().isdigit():
        parsed = int(value.strip())
        return parsed if parsed > 0 else None
    return None


def id_list(value: object) -> list[int]:
    if not isinstance(value, list):
        return []
    out: list[int] = []
    for item in value:
        parsed = to_id(item)
        if parsed is not None and parsed not in out:
            out.append(parsed)
    return out


def config_to_web(config: GuildConfig | None) -> dict[str, Any]:
    """Serialize a config for the browser (IDs as strings, secrets never included)."""
    cfg = config or GuildConfig()

    def s(value: int | None) -> str | None:
        return str(value) if value is not None else None

    def sl(values: list[int]) -> list[str]:
        return [str(v) for v in values]

    out: dict[str, Any] = {
        "enabled_features": list(cfg.enabled_features),
        "vote_threshold": cfg.vote_threshold,
        "shift_quota_minutes": cfg.shift_quota_minutes,
        "ticket_auto_close_hours": cfg.ticket_auto_close_hours,
        "erlc_log_feeds": list(cfg.erlc_log_feeds),
        "auto_hint_mode": cfg.auto_hint_mode,
        "auto_hint_interval_minutes": cfg.auto_hint_interval_minutes,
        "auto_hint_messages": list(cfg.auto_hint_messages),
        "staff_ratio_min_players": cfg.staff_ratio_min_players,
        "staff_ratio_min_staff": cfg.staff_ratio_min_staff,
        "staff_ratio_cooldown_minutes": cfg.staff_ratio_cooldown_minutes,
        "staff_ratio_alert_role_id": s(cfg.staff_ratio_alert_role_id),
        "default_auto_join_pm_message": DEFAULT_AUTO_JOIN_PM_MESSAGE,
        "default_auto_hint_messages": list(DEFAULT_AUTO_HINT_MESSAGES),
        "ticket_categories": [
            {
                **c,
                "role_ids": sl(c.get("role_ids", [])),
                "category_id": s(to_id(c.get("category_id"))),
            }
            for c in cfg.ticket_categories
        ],
        "reaction_role_mappings": [
            {
                "emoji": m.get("emoji", ""),
                "role_id": str(m.get("role_id")),
                "label": m.get("label", ""),
            }
            for m in cfg.reaction_role_mappings
        ],
        "has_server_key": bool(cfg.server_key),
        "has_authorization": bool(cfg.authorization),
        "uses_global_authorization": bool(get_global_erlc_authorization()),
        "server_name": cfg.server_name,
        "embed_accent_color": normalize_hex_color(cfg.embed_accent_color),
        "configured": bool(cfg.enabled_features or cfg.server_key or cfg.status_channel_id),
    }
    for name in ROLE_LIST_FIELDS + USER_LIST_FIELDS + CHANNEL_LIST_FIELDS:
        out[name] = sl(getattr(cfg, name))
    for name in CHANNEL_FIELDS:
        out[name] = s(getattr(cfg, name))
    for name in URL_FIELDS:
        out[name] = getattr(cfg, name)
    for name in TEXT_FIELDS:
        out[name] = getattr(cfg, name)
    for name in BOOL_FIELDS:
        out[name] = bool(getattr(cfg, name))
    return out


def _slugify(label: str) -> str:
    return _SLUG_RE.sub("_", label.lower()).strip("_")[:24] or "ticket"


def _clean_text(value: object, limit: int) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("expected text")
    cleaned = value.strip()[:limit]
    return cleaned or None


async def apply_setup_payload(
    bot: ErlcBot,
    guild: discord.Guild,
    payload: dict[str, Any],
    *,
    actor_label: str,
    can_edit_privileged: bool,
    post_reaction_panel: bool = False,
    actor_user_id: int = 0,
) -> ApplyResult:
    """Validate ``payload`` against ``guild`` and persist it. Never raises on bad input."""
    result = ApplyResult(ok=False)
    existing = bot.config_store.get(guild.id)
    config = existing if existing is not None else GuildConfig()
    errors = result.errors
    warnings = result.warnings

    def role_ok(rid: int) -> bool:
        role = guild.get_role(rid)
        return role is not None and not role.is_default()

    def chan_ok(cid: int) -> bool:
        return guild.get_channel(cid) is not None

    async def user_ok(uid: int) -> bool:
        if guild.get_member(uid) is not None:
            return True
        try:
            await guild.fetch_member(uid)
        except discord.HTTPException:
            return False
        return True

    # ---- features -------------------------------------------------------
    if "enabled_features" in payload:
        raw = payload["enabled_features"]
        if not isinstance(raw, list):
            errors.append("enabled_features must be a list.")
        else:
            config.enabled_features = [
                f for f in ALL_SETUP_FEATURES if f in {str(x) for x in raw}
            ]

    # ---- role & user lists ---------------------------------------------
    for name in ROLE_LIST_FIELDS:
        if name not in payload:
            continue
        if name in PRIVILEGED_FIELDS and not can_edit_privileged:
            warnings.append("Only members with Manage Server can change Mod Managers.")
            continue
        ids = id_list(payload[name])
        bad = [i for i in ids if not role_ok(i)]
        if bad:
            errors.append(f"{name}: unknown or invalid role(s).")
            continue
        setattr(config, name, ids)

    for name in USER_LIST_FIELDS:
        if name not in payload:
            continue
        if name in PRIVILEGED_FIELDS and not can_edit_privileged:
            warnings.append("Only members with Manage Server can change Mod Managers.")
            continue
        ids = id_list(payload[name])[:25]
        checks = [await user_ok(i) for i in ids]
        if not all(checks):
            errors.append(f"{name}: one or more members are not in this server.")
            continue
        setattr(config, name, ids)

    # ---- channels ----------------------------------------------------------
    prev_ticket_panel_ch = config.ticket_panel_channel_id
    prev_feedback_panel_ch = config.feedback_panel_channel_id
    for name in CHANNEL_FIELDS:
        if name not in payload:
            continue
        raw_val = payload[name]
        if raw_val in (None, ""):
            setattr(config, name, None)
            continue
        cid = to_id(raw_val)
        if cid is None or not chan_ok(cid):
            errors.append(f"{name}: channel not found in this server.")
            continue
        setattr(config, name, cid)
    for name in CHANNEL_LIST_FIELDS:
        if name not in payload:
            continue
        ids = id_list(payload[name])
        if not all(chan_ok(i) for i in ids):
            errors.append(f"{name}: unknown channel(s).")
            continue
        setattr(config, name, ids)

    if "ticket_panel_channel_id" in payload and prev_ticket_panel_ch != config.ticket_panel_channel_id:
        config.ticket_panel_message_id = None
    if "feedback_panel_channel_id" in payload and prev_feedback_panel_ch != config.feedback_panel_channel_id:
        config.feedback_panel_message_id = None

    if payload.get("status_channel_id") not in (None, "") and "status_channel_id" in payload:
        if config.session_channel_id is None or "session_channel_id" not in payload:
            config.session_channel_id = config.status_channel_id
        config.status_message_id = (
            None
            if existing is not None and existing.status_channel_id != config.status_channel_id
            else config.status_message_id
        )

    # ---- urls / text / numbers / bools -------------------------------------
    for name in URL_FIELDS:
        if name not in payload:
            continue
        raw_val = payload[name]
        if raw_val in (None, ""):
            setattr(config, name, None)
        elif isinstance(raw_val, str) and is_valid_http_url(raw_val.strip()):
            setattr(config, name, raw_val.strip()[:500])
        else:
            errors.append(f"{name}: must be a valid http(s) URL.")

    for name, limit in TEXT_FIELDS.items():
        if name not in payload:
            continue
        try:
            setattr(config, name, _clean_text(payload[name], limit))
        except ValueError:
            errors.append(f"{name}: invalid text.")

    if "embed_accent_color" in payload:
        raw_color = payload["embed_accent_color"]
        if raw_color in (None, ""):
            config.embed_accent_color = None
        else:
            normalized_color = normalize_hex_color(raw_color)
            if normalized_color is None:
                errors.append(
                    "Embed accent color must be a valid 6-digit hex color (e.g. #281F1A)."
                )
            else:
                config.embed_accent_color = normalized_color

    if "vote_threshold" in payload:
        try:
            threshold = int(payload["vote_threshold"])
            if not 1 <= threshold <= 100:
                raise ValueError
            config.vote_threshold = threshold
        except (TypeError, ValueError):
            errors.append("Vote threshold must be a whole number between 1 and 100.")

    if "shift_quota_minutes" in payload:
        raw_quota = payload["shift_quota_minutes"]
        if raw_quota in (None, ""):
            config.shift_quota_minutes = 240
        else:
            try:
                quota_val = int(raw_quota)
                if not 0 <= quota_val <= 10080:
                    raise ValueError
                config.shift_quota_minutes = quota_val
            except (TypeError, ValueError):
                errors.append("Shift quota must be between 0 and 10080 minutes.")

    if "ticket_auto_close_hours" in payload:
        raw_ac = payload["ticket_auto_close_hours"]
        if raw_ac in (None, "", 0, "0"):
            config.ticket_auto_close_hours = None
        else:
            try:
                ac_val = int(raw_ac)
                if not 1 <= ac_val <= 720:
                    raise ValueError
                config.ticket_auto_close_hours = ac_val
            except (TypeError, ValueError):
                errors.append("Ticket auto-close hours must be between 1 and 720 (or blank to disable).")

    for name in BOOL_FIELDS:
        if name in payload:
            setattr(config, name, bool(payload[name]))

    if "erlc_log_feeds" in payload and isinstance(payload["erlc_log_feeds"], list):
        config.erlc_log_feeds = [
            f for f in VALID_ERLC_LOG_FEEDS if f in {str(x) for x in payload["erlc_log_feeds"]}
        ]

    # ---- ER:LC in-game automation ------------------------------------------
    if "auto_hint_mode" in payload:
        raw_mode = str(payload["auto_hint_mode"] or "hint").strip().lower()
        if raw_mode in {"hint", "message"}:
            config.auto_hint_mode = raw_mode
        else:
            errors.append("Auto-hint mode must be 'hint' or 'message'.")

    for int_field, lo, hi, label in (
        ("auto_hint_interval_minutes", 1, 1440, "Auto-hint interval"),
        ("staff_ratio_min_players", 1, 100, "Staff-ratio min players"),
        ("staff_ratio_min_staff", 1, 50, "Staff-ratio min staff"),
        ("staff_ratio_cooldown_minutes", 1, 1440, "Staff-ratio alert cooldown"),
    ):
        if int_field not in payload:
            continue
        try:
            val = int(payload[int_field])
            if not lo <= val <= hi:
                raise ValueError
            setattr(config, int_field, val)
        except (TypeError, ValueError):
            errors.append(f"{label} must be between {lo} and {hi}.")

    if "auto_hint_messages" in payload:
        raw_hints = payload["auto_hint_messages"]
        if isinstance(raw_hints, str):
            raw_list: list[Any] = raw_hints.splitlines()
        elif isinstance(raw_hints, list):
            raw_list = raw_hints
        else:
            raw_list = []
        cleaned_hints = [
            " ".join(str(line).split())[:300]
            for line in raw_list
            if isinstance(line, str) and line.strip()
        ][:25]
        config.auto_hint_messages = cleaned_hints

    if "staff_ratio_alert_role_id" in payload:
        raw_role = payload["staff_ratio_alert_role_id"]
        if raw_role in (None, ""):
            config.staff_ratio_alert_role_id = None
        else:
            rid = to_id(raw_role)
            if rid is None or not role_ok(rid):
                errors.append("staff_ratio_alert_role_id: unknown or invalid role.")
            else:
                config.staff_ratio_alert_role_id = rid

    # ---- ticket types -------------------------------------------------------
    if "ticket_categories" in payload:
        raw_cats = payload["ticket_categories"]
        if not isinstance(raw_cats, list):
            errors.append("ticket_categories must be a list.")
        else:
            prepared: list[dict[str, Any]] = []
            for item in raw_cats[:MAX_TICKET_TYPES]:
                if not isinstance(item, dict):
                    continue
                label = str(item.get("label") or "").strip()[:80]
                if not label:
                    continue
                role_ids = id_list(item.get("role_ids"))
                if not all(role_ok(r) for r in role_ids):
                    errors.append(f"Ticket type '{label}' has an unknown role.")
                    continue
                raw_cat_id = item.get("category_id")
                cat_cid: int | None = None
                if raw_cat_id not in (None, ""):
                    cat_cid = to_id(raw_cat_id)
                    if cat_cid is None or not chan_ok(cat_cid):
                        errors.append(f"Ticket type '{label}' has an unknown Discord category.")
                        continue
                entry: dict[str, Any] = {
                    "key": str(item.get("key") or "").strip() or _slugify(label),
                    "short_slug": str(item.get("short_slug") or "").strip()
                    or _slugify(label)[:16],
                    "label": label,
                    "emoji": str(item.get("emoji") or "").strip()[:64] or "🎫",
                    "description": str(item.get("description") or "").strip()[:500],
                    "select_description": str(item.get("select_description") or "").strip()[:100],
                    "role_ids": role_ids,
                }
                if cat_cid is not None:
                    entry["category_id"] = cat_cid
                prepared.append(entry)
            config.ticket_categories = _as_ticket_categories(prepared)

    # ---- reaction roles -----------------------------------------------------
    if "reaction_role_mappings" in payload:
        raw_maps = payload["reaction_role_mappings"]
        if not isinstance(raw_maps, list):
            errors.append("reaction_role_mappings must be a list.")
        else:
            maps: list[dict[str, Any]] = []
            seen: set[str] = set()
            for item in raw_maps[:MAX_REACTION_MAPPINGS]:
                if not isinstance(item, dict):
                    continue
                emoji = str(item.get("emoji") or "").strip()[:64]
                rid = to_id(item.get("role_id"))
                if not emoji or rid is None or emoji in seen:
                    continue
                if not role_ok(rid):
                    errors.append(f"Reaction role {emoji}: unknown role.")
                    continue
                seen.add(emoji)
                label = str(item.get("label") or "").strip()[:80]
                maps.append({"emoji": emoji, "role_id": rid, "label": label})
            config.reaction_role_mappings = maps

    # ---- ER:LC credentials (write-only) ---------------------------------------
    new_key = payload.get("server_key")
    if isinstance(new_key, str) and new_key.strip():
        new_auth = payload.get("authorization")
        authorization = (
            new_auth.strip()
            if isinstance(new_auth, str) and new_auth.strip()
            else (config.authorization or get_global_erlc_authorization())
        )
        if not authorization:
            errors.append("No ER:LC Authorization Key is configured.")
        else:
            ok, data = await bot.erlc.validate_credentials(authorization, new_key.strip())
            if not ok:
                errors.append(f"ER:LC credential check failed: {data}")
            else:
                config.server_key = new_key.strip()
                if isinstance(new_auth, str) and new_auth.strip():
                    config.authorization = new_auth.strip()
                elif get_global_erlc_authorization():
                    config.authorization = ""
                if isinstance(data, dict):
                    if isinstance(data.get("Name"), str):
                        config.server_name = data["Name"]
                    join_key = config.resolve_join_key(data)
                    if join_key:
                        config.session_join_key = join_key

    if errors:
        return result

    # ---- role hierarchy warnings -----------------------------------------------
    me = getattr(guild, "me", None)
    top = getattr(me, "top_role", None)
    if top is not None:
        assignable_ids = list(config.join_role_ids) + [
            int(m["role_id"]) for m in config.reaction_role_mappings
        ]
        for rid in dict.fromkeys(assignable_ids):
            role = guild.get_role(rid)
            if role is not None and role >= top:
                warnings.append(
                    f"I can't assign @{role.name} — move my role above it in Server Settings → Roles."
                )

    # ---- persist ------------------------------------------------------------------
    await bot.config_store.set_async(guild.id, config)
    result.config = config
    result.applied.append("config")

    # Auto-generate a license key and activate this server if not yet provisioned.
    license_gate = getattr(bot, "license", None)
    if license_gate is not None and hasattr(license_gate, "auto_activate_guild_on_setup"):
        try:
            auto_lic = await license_gate.auto_activate_guild_on_setup(
                guild, actor_user_id=actor_user_id
            )
            if auto_lic is not None:
                result.license = auto_lic
                result.applied.append("license")
        except Exception as exc:
            logger.warning("Auto-license provisioning failed for guild %s: %s", guild.id, exc)
            warnings.append(
                "Setup saved, but automatic license activation failed — please contact the bot owner."
            )

    # Bot nickname (best effort).
    if me is not None and "bot_nickname" in payload:
        try:
            if getattr(me, "nick", None) != config.bot_nickname:
                await me.edit(nick=config.bot_nickname, reason=f"Web setup by {actor_label}")
                result.applied.append("nickname")
        except discord.HTTPException:
            warnings.append("Couldn't change my nickname — I need the Change Nickname permission.")

    # Bot avatar from an external URL (uploaded files are applied at upload time).
    if (
        me is not None
        and "bot_avatar_url" in payload
        and existing is not None
        and existing.bot_avatar_url != config.bot_avatar_url
        and config.bot_avatar_url
        and "/uploads/" not in config.bot_avatar_url
    ):
        try:
            from erlc_bot.views import fetch_avatar_image_bytes

            raw = await fetch_avatar_image_bytes(config.bot_avatar_url)
            await me.edit(avatar=raw, reason=f"Web setup by {actor_label}")
            result.applied.append("avatar")
        except Exception as exc:  # network / validation / discord errors
            warnings.append(f"Couldn't apply the bot profile picture: {exc}")

    # Reaction-role panel.
    accent_changed = (
        existing is not None
        and normalize_hex_color(existing.embed_accent_color)
        != normalize_hex_color(config.embed_accent_color)
    )
    should_refresh_reaction_panel = (
        post_reaction_panel or (accent_changed and config.reaction_role_message_id is not None)
    )
    if should_refresh_reaction_panel and config.reaction_role_channel_id and config.reaction_role_mappings:
        channel = guild.get_channel(config.reaction_role_channel_id)
        if isinstance(channel, discord.abc.Messageable):
            try:
                from erlc_bot.autoroles import post_or_update_reaction_role_panel

                await post_or_update_reaction_role_panel(guild, config, channel)
                await bot.config_store.set_async(guild.id, config)
                result.applied.append("reaction_panel")
            except Exception as exc:
                warnings.append(f"Couldn't post the reaction-role panel: {exc}")
        else:
            warnings.append("The reaction-role channel isn't a text channel I can post in.")

    # Ticket Support embed panel (auto-posted & auto-updated).
    posted_ticket_panel = False
    if config.ticket_panel_channel_id:
        license_gate = getattr(bot, "license", None)
        tickets_allowed = (
            license_gate is None
            or license_gate.check_guild_access(guild.id, feature="tickets").allowed
        )
        if tickets_allowed:
            channel = guild.get_channel(config.ticket_panel_channel_id)
            if (
                channel is not None
                and hasattr(channel, "send")
                and not isinstance(channel, (discord.CategoryChannel, discord.ForumChannel))
            ):
                try:
                    from erlc_bot.tickets import post_or_update_ticket_panel

                    await post_or_update_ticket_panel(guild, config, channel)
                    await bot.config_store.set_async(guild.id, config)
                    result.applied.append("ticket_panel")
                    posted_ticket_panel = True
                except Exception as exc:
                    warnings.append(f"Couldn't post the ticket support embed: {exc}")
            else:
                warnings.append("The ticket embed channel isn't a text channel I can post in.")

    # Staff Feedback embed panel (auto-posted & auto-updated).
    posted_feedback_panel = False
    if config.feedback_panel_channel_id:
        license_gate = getattr(bot, "license", None)
        feedback_allowed = (
            license_gate is None
            or license_gate.check_guild_access(guild.id, feature="feedback").allowed
        )
        if feedback_allowed:
            channel = guild.get_channel(config.feedback_panel_channel_id)
            if (
                channel is not None
                and hasattr(channel, "send")
                and not isinstance(channel, (discord.CategoryChannel, discord.ForumChannel))
            ):
                try:
                    from erlc_bot.feedback import post_or_update_feedback_panel

                    await post_or_update_feedback_panel(guild, config, channel)
                    await bot.config_store.set_async(guild.id, config)
                    result.applied.append("feedback_panel")
                    posted_feedback_panel = True
                except Exception as exc:
                    warnings.append(f"Couldn't post the staff feedback embed: {exc}")
            else:
                warnings.append("The staff feedback embed channel isn't a text channel I can post in.")

    # Live stats channels.
    try:
        from erlc_bot.stats_channels import update_join_code_channel, update_member_count_channel

        if config.member_count_channel_id:
            await update_member_count_channel(guild, config, force=True)
        if config.join_code_channel_id:
            await update_join_code_channel(guild, config, config.session_join_key, force=True)
    except Exception:
        logger.debug("Stats channel refresh after web setup failed", exc_info=True)

    # Refresh live embeds.
    if config.status_channel_id is not None or config.session_message_id is not None:
        try:
            if posted_ticket_panel or posted_feedback_panel:
                await bot.refresh_guild_embeds(guild.id, config, include_panels=False)
            else:
                await bot.refresh_guild_embeds(guild.id, config)
            result.applied.append("embeds")
        except Exception:
            logger.debug("Embed refresh after web setup failed", exc_info=True)

    result.ok = True
    return result
