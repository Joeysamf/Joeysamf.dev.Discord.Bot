from __future__ import annotations

import asyncio
import logging
import time
from collections import OrderedDict
from typing import Any
from urllib.parse import quote

import aiohttp

logger = logging.getLogger(__name__)

ERLC_API_BASE = "https://api.erlc.gg/v2/server"
ERLC_COMMAND_URL = f"{ERLC_API_BASE}/command"
ERLC_SERVER_URL = ERLC_API_BASE
ERLC_JOINLOGS_URL = f"{ERLC_API_BASE}/joinlogs"
ERLC_KILLLOGS_URL = f"{ERLC_API_BASE}/killlogs"
ERLC_COMMANDLOGS_URL = f"{ERLC_API_BASE}/commandlogs"
ERLC_MODCALLS_URL = f"{ERLC_API_BASE}/modcalls"
ERLC_BANS_URL = f"{ERLC_API_BASE}/bans"
ERLC_VEHICLES_URL = f"{ERLC_API_BASE}/vehicles"
ROBLOX_USER_URL = "https://users.roblox.com/v1/users/{}"
ERLC_GAME_ICON_URL = (
    "https://tr.rbxcdn.com/180DAY-9b8420e17d4aab446e2c1410a2054c1b/"
    "512/512/Image/Png/noFilter"
)
STAFF_PERMISSIONS = frozenset(
    {
        "Server Owner",
        "Server Administrator",
        "Server Moderator",
        "Server Helper",
    }
)

FEED_PARAM_MAP: dict[str, tuple[str, str]] = {
    "joinlogs": ("JoinLogs", "JoinLogs"),
    "killlogs": ("KillLogs", "KillLogs"),
    "commandlogs": ("CommandLogs", "CommandLogs"),
    "modcalls": ("ModCalls", "ModCalls"),
}


def build_join_url(join_key: str) -> str:
    return f"https://erlc.gg/join?code={quote(join_key, safe='')}"


def _parse_retry_after(header_value: str | None, default: float = 5.0) -> float:
    if not header_value:
        return default
    try:
        parsed = float(header_value.strip())
        return max(1.0, min(parsed, 120.0))
    except ValueError:
        return default


class ErlcClient:
    """Async HTTP client for the ER:LC v2 API with rate-limit backoff & response deduplication."""

    def __init__(
        self,
        session: aiohttp.ClientSession | None = None,
        owner_cache_size: int = 256,
        status_cache_ttl: float = 10.0,
    ) -> None:
        self._session = session
        self._owns_session = session is None
        self._owner_cache: OrderedDict[int, str] = OrderedDict()
        self._owner_cache_size = owner_cache_size
        self._status_cache_ttl = status_cache_ttl
        self._rate_limit_until: dict[tuple[str, str], float] = {}
        self._status_cache: dict[tuple[str, str], tuple[float, dict[str, Any]]] = {}
        self._inflight_status: dict[
            tuple[str, str], asyncio.Future[tuple[bool, dict[str, Any] | str]]
        ] = {}

    async def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=15)
            )
            self._owns_session = True
        return self._session

    async def close(self) -> None:
        if self._owns_session and self._session is not None and not self._session.closed:
            await self._session.close()
            self._session = None

    def _check_cooldown(self, cred_key: tuple[str, str]) -> float:
        until = self._rate_limit_until.get(cred_key, 0.0)
        remaining = until - time.monotonic()
        if remaining <= 0:
            self._rate_limit_until.pop(cred_key, None)
            return 0.0
        return remaining

    async def _get_json(
        self,
        url: str,
        authorization: str,
        server_key: str,
        *,
        params: dict[str, str] | None = None,
    ) -> tuple[bool, Any]:
        cred_key = (authorization, server_key)
        cooldown = self._check_cooldown(cred_key)
        if cooldown > 0:
            return (
                False,
                f"ER:LC API rate-limited. Retrying automatically in {int(cooldown) + 1}s.",
            )

        session = await self._get_session()
        try:
            async with session.get(
                url,
                params=params,
                headers={
                    "Authorization": authorization,
                    "server-key": server_key,
                },
            ) as response:
                try:
                    data = await response.json(content_type=None)
                except ValueError:
                    data = None

                if response.status == 200 and data is not None:
                    self._rate_limit_until.pop(cred_key, None)
                    return True, data

                if response.status == 429:
                    retry_after = _parse_retry_after(
                        response.headers.get("Retry-After"), default=15.0
                    )
                    self._rate_limit_until[cred_key] = time.monotonic() + retry_after
                    logger.warning(
                        "ER:LC API returned 429 rate limit; backing off for %.1fs",
                        retry_after,
                    )
                    return (
                        False,
                        f"ER:LC API rate-limited (429). Try again in {int(retry_after)}s.",
                    )

                message = (
                    data.get("message", "Unexpected ER:LC API response")
                    if isinstance(data, dict)
                    else f"HTTP {response.status}"
                )
                return False, f"ER:LC API rejected request ({response.status}): {message}"
        except (aiohttp.ClientError, asyncio.TimeoutError):
            logger.exception("Could not contact the ER:LC API (%s)", url)
            return False, "Could not contact the ER:LC API. Try again shortly."

    async def fetch_server_status(
        self,
        authorization: str,
        server_key: str,
        *,
        use_cache: bool = True,
    ) -> dict[str, Any] | None:
        cred_key = (authorization, server_key)
        now = time.monotonic()

        if use_cache:
            cached = self._status_cache.get(cred_key)
            if cached is not None and now - cached[0] < self._status_cache_ttl:
                return cached[1]

        inflight = self._inflight_status.get(cred_key)
        if inflight is not None:
            ok, result = await inflight
            return result if ok and isinstance(result, dict) else None

        loop = asyncio.get_running_loop()
        future: asyncio.Future[tuple[bool, dict[str, Any] | str]] = loop.create_future()
        self._inflight_status[cred_key] = future
        try:
            ok, result = await self.validate_credentials(authorization, server_key)
            if ok and isinstance(result, dict):
                self._status_cache[cred_key] = (time.monotonic(), result)
            if not future.done():
                future.set_result((ok, result))
            return result if ok and isinstance(result, dict) else None
        except Exception as exc:
            if not future.done():
                future.set_exception(exc)
            raise
        finally:
            self._inflight_status.pop(cred_key, None)

    async def fetch_server_details(
        self,
        authorization: str,
        server_key: str,
        *,
        include_vehicles: bool = True,
        include_bans: bool = True,
        include_modcalls: bool = True,
    ) -> dict[str, Any] | None:
        """Fetch expanded ER:LC v2 server details in a single request."""
        params: dict[str, str] = {"Players": "true", "Queue": "true"}
        if include_vehicles:
            params["Vehicles"] = "true"
        if include_bans:
            params["Bans"] = "true"
        if include_modcalls:
            params["ModCalls"] = "true"
        ok, data = await self._get_json(
            ERLC_SERVER_URL, authorization, server_key, params=params
        )
        return data if ok and isinstance(data, dict) else None

    async def fetch_server_logs(
        self,
        authorization: str,
        server_key: str,
        feeds: list[str],
    ) -> dict[str, list[dict[str, Any]]]:
        """Fetch one or more ER:LC v2 log feeds in a single batched server request."""
        params: dict[str, str] = {}
        active_feeds: list[str] = []
        for feed in feeds:
            mapping = FEED_PARAM_MAP.get(feed)
            if mapping is not None:
                params[mapping[0]] = "true"
                active_feeds.append(feed)
        if not params:
            return {}

        ok, data = await self._get_json(
            ERLC_SERVER_URL, authorization, server_key, params=params
        )
        if not ok or not isinstance(data, dict):
            return {}

        out: dict[str, list[dict[str, Any]]] = {}
        for feed in active_feeds:
            resp_key = FEED_PARAM_MAP[feed][1]
            raw = data.get(resp_key)
            if isinstance(raw, list):
                out[feed] = [entry for entry in raw if isinstance(entry, dict)]
            else:
                out[feed] = []
        return out

    async def fetch_server_bundle(
        self,
        authorization: str,
        server_key: str,
        feeds: list[str] | None = None,
    ) -> tuple[dict[str, Any] | None, dict[str, list[dict[str, Any]]]]:
        """Fetch live status (Players + Queue) AND requested log feeds in a single ER:LC v2 request."""
        params: dict[str, str] = {"Queue": "true", "Players": "true"}
        active_feeds: list[str] = []
        for feed in feeds or ():
            mapping = FEED_PARAM_MAP.get(feed)
            if mapping is not None:
                params[mapping[0]] = "true"
                active_feeds.append(feed)

        ok, data = await self._get_json(
            ERLC_SERVER_URL, authorization, server_key, params=params
        )
        if not ok or not isinstance(data, dict):
            return None, {}

        cred_key = (authorization, server_key)
        self._status_cache[cred_key] = (time.monotonic(), data)

        logs_out: dict[str, list[dict[str, Any]]] = {}
        for feed in active_feeds:
            resp_key = FEED_PARAM_MAP[feed][1]
            raw = data.get(resp_key)
            if isinstance(raw, list):
                logs_out[feed] = [entry for entry in raw if isinstance(entry, dict)]
            else:
                logs_out[feed] = []
        return data, logs_out

    async def lookup_roblox_user(self, username: str) -> tuple[int, str] | None:
        """Resolve a Roblox username to ``(user_id, canonical_username)`` via Roblox Users API."""
        cleaned = username.strip()
        if not cleaned or len(cleaned) > 64:
            return None
        session = await self._get_session()
        try:
            async with session.post(
                "https://users.roblox.com/v1/usernames/users",
                json={"usernames": [cleaned], "excludeBannedUsers": False},
                timeout=aiohttp.ClientTimeout(total=10),
            ) as response:
                if response.status != 200:
                    return None
                payload = await response.json(content_type=None)
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
            return None
        rows = payload.get("data") if isinstance(payload, dict) else None
        if isinstance(rows, list) and rows and isinstance(rows[0], dict):
            uid = rows[0].get("id")
            uname = rows[0].get("name")
            if isinstance(uid, int) and isinstance(uname, str) and uname:
                self._remember_owner(uid, uname)
                return uid, uname
        return None

    def rate_limit_status(self) -> dict[str, Any]:
        """Return active ER:LC rate-limit backoff diagnostics for health checks."""
        now = time.monotonic()
        active = [
            max(0.0, until - now)
            for until in self._rate_limit_until.values()
            if until > now
        ]
        return {
            "rate_limited_servers": len(active),
            "max_retry_after_seconds": round(max(active), 1) if active else 0.0,
            "cached_statuses": len(self._status_cache),
        }

    async def fetch_join_logs(
        self, authorization: str, server_key: str
    ) -> list[dict[str, Any]]:
        result = await self.fetch_server_logs(authorization, server_key, ["joinlogs"])
        return result.get("joinlogs", [])

    async def fetch_kill_logs(
        self, authorization: str, server_key: str
    ) -> list[dict[str, Any]]:
        result = await self.fetch_server_logs(authorization, server_key, ["killlogs"])
        return result.get("killlogs", [])

    async def fetch_command_logs(
        self, authorization: str, server_key: str
    ) -> list[dict[str, Any]]:
        result = await self.fetch_server_logs(authorization, server_key, ["commandlogs"])
        return result.get("commandlogs", [])

    async def fetch_mod_calls(
        self, authorization: str, server_key: str
    ) -> list[dict[str, Any]]:
        result = await self.fetch_server_logs(authorization, server_key, ["modcalls"])
        return result.get("modcalls", [])

    async def validate_credentials(
        self, authorization: str, server_key: str
    ) -> tuple[bool, dict[str, Any] | str]:
        ok, data = await self._get_json(
            ERLC_SERVER_URL,
            authorization,
            server_key,
            params={"Queue": "true", "Players": "true"},
        )
        if ok and isinstance(data, dict):
            return True, data
        if isinstance(data, str):
            return False, data.replace("rejected request", "rejected credentials")
        return False, "Unexpected ER:LC API response"

    async def run_command(
        self, authorization: str, server_key: str, command: str
    ) -> tuple[bool, str]:
        cred_key = (authorization, server_key)
        cooldown = self._check_cooldown(cred_key)
        if cooldown > 0:
            return (
                False,
                f"ER:LC API is rate-limited. Try again in {int(cooldown) + 1}s.",
            )

        session = await self._get_session()
        try:
            async with session.post(
                ERLC_COMMAND_URL,
                headers={
                    "Authorization": authorization,
                    "server-key": server_key,
                },
                json={"command": command},
            ) as response:
                try:
                    data = await response.json(content_type=None)
                except ValueError:
                    data = {}

                if response.status == 200:
                    logger.debug("Ran ER:LC command: %s", command)
                    return True, ""

                if response.status == 429:
                    retry_after = _parse_retry_after(
                        response.headers.get("Retry-After"), default=10.0
                    )
                    self._rate_limit_until[cred_key] = time.monotonic() + retry_after
                    return (
                        False,
                        f"ER:LC API rate-limited (429). Try again in {int(retry_after)}s.",
                    )

                error_message = (
                    data.get("message", "Unknown ER:LC API error")
                    if isinstance(data, dict)
                    else "Unknown ER:LC API error"
                )
                return False, f"ER:LC rejected the command ({response.status}): {error_message}"
        except (aiohttp.ClientError, asyncio.TimeoutError):
            logger.exception("Could not contact the ER:LC API")
            return False, "Could not contact the ER:LC API. Try again shortly."

    def _remember_owner(self, owner_id: int, name: str) -> None:
        self._owner_cache[owner_id] = name
        self._owner_cache.move_to_end(owner_id)
        while len(self._owner_cache) > self._owner_cache_size:
            self._owner_cache.popitem(last=False)

    async def get_owner_name(self, data: dict[str, Any]) -> str:
        owner_id = data.get("OwnerId")
        if not isinstance(owner_id, int) or isinstance(owner_id, bool):
            return "Unknown"

        players = data.get("Players", [])
        if isinstance(players, list):
            for player in players:
                if not isinstance(player, dict):
                    continue
                player_data = player.get("Player")
                if (
                    isinstance(player_data, str)
                    and player_data.rsplit(":", 1)[-1] == str(owner_id)
                ):
                    name = player_data.rsplit(":", 1)[0]
                    self._remember_owner(owner_id, name)
                    return name

        if owner_id in self._owner_cache:
            self._owner_cache.move_to_end(owner_id)
            return self._owner_cache[owner_id]

        session = await self._get_session()
        try:
            async with session.get(
                ROBLOX_USER_URL.format(owner_id),
                timeout=aiohttp.ClientTimeout(total=10),
            ) as response:
                if response.status != 200:
                    return f"Roblox user {owner_id}"
                user = await response.json(content_type=None)
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
            return f"Roblox user {owner_id}"

        fetched_name = user.get("name") if isinstance(user, dict) else None
        if isinstance(fetched_name, str) and fetched_name:
            self._remember_owner(owner_id, fetched_name)
            return fetched_name
        return f"Roblox user {owner_id}"
