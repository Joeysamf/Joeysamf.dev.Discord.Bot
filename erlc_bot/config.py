from __future__ import annotations

import asyncio
import json
import logging
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import discord

try:
    from cryptography.fernet import Fernet, InvalidToken
except ImportError:  # pragma: no cover - optional fallback if cryptography is absent
    Fernet = None  # type: ignore[assignment]
    InvalidToken = Exception  # type: ignore[assignment,misc]

logger = logging.getLogger(__name__)

ENCRYPTED_PREFIX = "enc:v1:"
DEFAULT_VOTE_THRESHOLD = 15
DEFAULT_STATUS_FOOTER = (
    "Make sure to read through our Game Rules before joining any session. "
    "Sessions are hosted when staff are available, so do not ping staff to request one."
)


def _as_int_list(value: object) -> list[int]:
    if not isinstance(value, list):
        return []
    result: list[int] = []
    for item in value:
        if isinstance(item, int) and not isinstance(item, bool):
            result.append(item)
    return result


def _as_optional_int(value: object) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    return None


def _as_optional_str(value: object) -> str | None:
    if isinstance(value, str):
        stripped = value.strip()
        return stripped or None
    return None


class SecretCipher:
    """Optional Fernet encryption wrapper for sensitive ER:LC keys stored on disk."""

    def __init__(self, key: str | None = None) -> None:
        raw_key = (key if key is not None else os.getenv("CONFIG_ENCRYPTION_KEY", "")).strip()
        self._fernet: Any = None
        if raw_key:
            if Fernet is None:
                raise RuntimeError(
                    "CONFIG_ENCRYPTION_KEY is set, but 'cryptography' is not installed."
                )
            self._fernet = Fernet(raw_key.encode("utf-8"))

    @property
    def enabled(self) -> bool:
        return self._fernet is not None

    def encrypt(self, plaintext: str) -> str:
        if not plaintext or not self._fernet:
            return plaintext
        if plaintext.startswith(ENCRYPTED_PREFIX):
            return plaintext
        token = self._fernet.encrypt(plaintext.encode("utf-8")).decode("utf-8")
        return f"{ENCRYPTED_PREFIX}{token}"

    def decrypt(self, value: str) -> str:
        if not value or not value.startswith(ENCRYPTED_PREFIX):
            return value
        if not self._fernet:
            logger.error(
                "Encrypted credentials found in guilds.json, but CONFIG_ENCRYPTION_KEY is not set."
            )
            return ""
        token = value[len(ENCRYPTED_PREFIX) :].encode("utf-8")
        try:
            return self._fernet.decrypt(token).decode("utf-8")
        except InvalidToken:
            logger.error("Failed to decrypt credential with CONFIG_ENCRYPTION_KEY.")
            return ""


@dataclass
class GuildConfig:
    allowed_role_ids: list[int] = field(default_factory=list)
    server_key: str = ""
    authorization: str = ""
    status_channel_id: int | None = None
    log_channel_id: int | None = None
    status_message_id: int | None = None
    session_message_id: int | None = None
    session_channel_id: int | None = None
    session_server_name: str | None = None
    session_join_key: str | None = None
    session_state: str | None = None
    session_opened_by_id: int | None = None
    vote_threshold: int = DEFAULT_VOTE_THRESHOLD
    vote_voters: list[int] = field(default_factory=list)
    ping_role_ids: list[int] = field(default_factory=list)
    command_channel_ids: list[int] = field(default_factory=list)
    status_banner_url: str | None = None
    session_banner_url: str | None = None
    shutdown_banner_url: str | None = None
    schedule_text: str | None = None
    status_footer_text: str | None = None
    server_name: str | None = None
    game_icon_url: str | None = None
    feedback_channel_id: int | None = None
    ticket_category_id: int | None = None
    ticket_banner_url: str | None = None
    ticket_logo_url: str | None = None
    ticket_general_role_ids: list[int] = field(default_factory=list)
    ticket_ia_role_ids: list[int] = field(default_factory=list)
    ticket_executive_role_ids: list[int] = field(default_factory=list)
    mod_scene_lobby_vc_id: int | None = None
    active_mod_scene_vc_ids: list[int] = field(default_factory=list)
    bot_nickname: str | None = None
    bot_avatar_url: str | None = None

    @classmethod
    def from_dict(
        cls, data: dict[str, Any], cipher: SecretCipher | None = None
    ) -> GuildConfig:
        threshold = _as_optional_int(data.get("vote_threshold"))
        if threshold is None or threshold < 1:
            threshold = DEFAULT_VOTE_THRESHOLD

        raw_server_key = str(data.get("server_key") or "")
        raw_authorization = str(data.get("authorization") or "")
        if cipher is not None:
            raw_server_key = cipher.decrypt(raw_server_key)
            raw_authorization = cipher.decrypt(raw_authorization)

        return cls(
            allowed_role_ids=_as_int_list(data.get("allowed_role_ids")),
            server_key=raw_server_key,
            authorization=raw_authorization,
            status_channel_id=_as_optional_int(data.get("status_channel_id")),
            log_channel_id=_as_optional_int(data.get("log_channel_id")),
            status_message_id=_as_optional_int(data.get("status_message_id")),
            session_message_id=_as_optional_int(data.get("session_message_id")),
            session_channel_id=_as_optional_int(data.get("session_channel_id")),
            session_server_name=_as_optional_str(data.get("session_server_name")),
            session_join_key=_as_optional_str(data.get("session_join_key")),
            session_state=_as_optional_str(data.get("session_state")),
            session_opened_by_id=_as_optional_int(data.get("session_opened_by_id")),
            vote_threshold=threshold,
            vote_voters=_as_int_list(data.get("vote_voters")),
            ping_role_ids=_as_int_list(data.get("ping_role_ids")),
            command_channel_ids=_as_int_list(data.get("command_channel_ids")),
            status_banner_url=_as_optional_str(data.get("status_banner_url")),
            session_banner_url=_as_optional_str(data.get("session_banner_url")),
            shutdown_banner_url=_as_optional_str(data.get("shutdown_banner_url")),
            schedule_text=_as_optional_str(data.get("schedule_text")),
            status_footer_text=_as_optional_str(data.get("status_footer_text")),
            server_name=_as_optional_str(data.get("server_name")),
            game_icon_url=_as_optional_str(data.get("game_icon_url")),
            feedback_channel_id=_as_optional_int(data.get("feedback_channel_id")),
            ticket_category_id=_as_optional_int(data.get("ticket_category_id")),
            ticket_banner_url=_as_optional_str(data.get("ticket_banner_url")),
            ticket_logo_url=_as_optional_str(data.get("ticket_logo_url")),
            ticket_general_role_ids=_as_int_list(data.get("ticket_general_role_ids")),
            ticket_ia_role_ids=_as_int_list(data.get("ticket_ia_role_ids")),
            ticket_executive_role_ids=_as_int_list(data.get("ticket_executive_role_ids")),
            mod_scene_lobby_vc_id=_as_optional_int(data.get("mod_scene_lobby_vc_id")),
            active_mod_scene_vc_ids=_as_int_list(data.get("active_mod_scene_vc_ids")),
            bot_nickname=_as_optional_str(data.get("bot_nickname")),
            bot_avatar_url=_as_optional_str(data.get("bot_avatar_url")),
        )

    def to_dict(self, cipher: SecretCipher | None = None) -> dict[str, Any]:
        stored_server_key = (
            cipher.encrypt(self.server_key) if cipher is not None else self.server_key
        )
        stored_authorization = (
            cipher.encrypt(self.authorization)
            if cipher is not None
            else self.authorization
        )
        payload: dict[str, Any] = {
            "allowed_role_ids": self.allowed_role_ids,
            "server_key": stored_server_key,
            "authorization": stored_authorization,
        }
        optional_fields: dict[str, Any] = {
            "status_channel_id": self.status_channel_id,
            "log_channel_id": self.log_channel_id,
            "status_message_id": self.status_message_id,
            "session_message_id": self.session_message_id,
            "session_channel_id": self.session_channel_id,
            "session_server_name": self.session_server_name,
            "session_join_key": self.session_join_key,
            "session_state": self.session_state,
            "session_opened_by_id": self.session_opened_by_id,
            "server_name": self.server_name,
            "status_banner_url": self.status_banner_url,
            "session_banner_url": self.session_banner_url,
            "shutdown_banner_url": self.shutdown_banner_url,
            "schedule_text": self.schedule_text,
            "status_footer_text": self.status_footer_text,
            "game_icon_url": self.game_icon_url,
            "feedback_channel_id": self.feedback_channel_id,
            "ticket_category_id": self.ticket_category_id,
            "ticket_banner_url": self.ticket_banner_url,
            "ticket_logo_url": self.ticket_logo_url,
            "mod_scene_lobby_vc_id": self.mod_scene_lobby_vc_id,
            "bot_nickname": self.bot_nickname,
            "bot_avatar_url": self.bot_avatar_url,
        }
        for key, value in optional_fields.items():
            if value is not None:
                payload[key] = value

        if self.vote_threshold != DEFAULT_VOTE_THRESHOLD:
            payload["vote_threshold"] = self.vote_threshold
        if self.vote_voters:
            payload["vote_voters"] = self.vote_voters
        if self.ping_role_ids:
            payload["ping_role_ids"] = self.ping_role_ids
        if self.command_channel_ids:
            payload["command_channel_ids"] = self.command_channel_ids
        if self.active_mod_scene_vc_ids:
            payload["active_mod_scene_vc_ids"] = self.active_mod_scene_vc_ids
        if self.ticket_general_role_ids:
            payload["ticket_general_role_ids"] = self.ticket_general_role_ids
        if self.ticket_ia_role_ids:
            payload["ticket_ia_role_ids"] = self.ticket_ia_role_ids
        if self.ticket_executive_role_ids:
            payload["ticket_executive_role_ids"] = self.ticket_executive_role_ids
        return payload

    def has_credentials(self) -> bool:
        return bool(self.server_key and self.authorization)

    def credential_pair(self) -> tuple[str, str]:
        return (self.authorization, self.server_key)

    def is_authorized(self, member: discord.Member) -> bool:
        if member.guild_permissions.manage_guild:
            return True
        return any(role.id in self.allowed_role_ids for role in member.roles)

    def ticket_roles_for_category(self, category_key: str) -> list[int]:
        if category_key == "general":
            return list(self.ticket_general_role_ids)
        if category_key == "internal_affairs":
            return list(self.ticket_ia_role_ids)
        if category_key == "executive":
            return list(self.ticket_executive_role_ids)
        return []

    def resolve_server_name(self, data: dict[str, Any] | None = None) -> str:
        return str(
            (data or {}).get("Name")
            or self.session_server_name
            or self.server_name
            or "ER:LC Server"
        )

    def resolve_join_key(self, data: dict[str, Any] | None = None) -> str | None:
        raw = (data or {}).get("JoinKey")
        if isinstance(raw, str) and raw.strip() and raw != "Unavailable":
            return raw.strip()
        if self.session_join_key and self.session_join_key != "Unavailable":
            return self.session_join_key
        return None


class ConfigStore:
    """Thread/async-safe atomic JSON store for per-guild configurations."""

    def __init__(self, path: Path, cipher: SecretCipher | None = None) -> None:
        self.path = path
        self.cipher = cipher if cipher is not None else SecretCipher()
        self._write_lock = asyncio.Lock()
        self.guilds: dict[str, GuildConfig] = self._load()

    def _load(self) -> dict[str, GuildConfig]:
        if not self.path.exists():
            return {}

        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            logger.exception("Could not load %s", self.path)
            return {}

        if not isinstance(raw, dict):
            return {}

        configs: dict[str, GuildConfig] = {}
        for guild_id, entry in raw.items():
            if isinstance(guild_id, str) and isinstance(entry, dict):
                configs[guild_id] = GuildConfig.from_dict(entry, cipher=self.cipher)
        return configs

    def _write_snapshot(self, serialized: dict[str, Any]) -> None:
        temporary_path = self.path.with_suffix(".tmp")
        temporary_path.write_text(json.dumps(serialized, indent=2), encoding="utf-8")
        temporary_path.replace(self.path)

    def save(self) -> None:
        serialized = {
            guild_id: config.to_dict(cipher=self.cipher)
            for guild_id, config in self.guilds.items()
        }
        self._write_snapshot(serialized)

    async def save_async(self) -> None:
        async with self._write_lock:
            serialized = {
                guild_id: config.to_dict(cipher=self.cipher)
                for guild_id, config in self.guilds.items()
            }
            await asyncio.to_thread(self._write_snapshot, serialized)

    def get(self, guild_id: int) -> GuildConfig | None:
        return self.guilds.get(str(guild_id))

    def set(self, guild_id: int, config: GuildConfig) -> None:
        self.guilds[str(guild_id)] = config
        self.save()

    async def set_async(self, guild_id: int, config: GuildConfig) -> None:
        self.guilds[str(guild_id)] = config
        await self.save_async()

    async def remove_async(self, guild_id: int) -> None:
        if self.guilds.pop(str(guild_id), None) is not None:
            await self.save_async()

    def items(self) -> list[tuple[str, GuildConfig]]:
        return list(self.guilds.items())
