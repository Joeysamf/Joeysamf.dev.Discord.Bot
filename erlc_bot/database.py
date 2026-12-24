"""SQLite persistence layer for guild configs, sessions, transcript index, shifts, and log cursors."""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class ShiftRecord:
    id: int
    guild_id: int
    user_id: int
    username: str
    started_at: float
    ended_at: float | None
    duration_seconds: float
    note: str | None
    break_started_at: float | None = None
    break_seconds: float = 0.0


@dataclass(slots=True)
class ShiftLeaderboardEntry:
    user_id: int
    username: str
    shift_count: int
    total_seconds: float


@dataclass(slots=True)
class TranscriptIndexRow:
    transcript_id: str
    guild_id: int
    guild_name: str
    channel_id: int
    channel_name: str
    category_key: str
    category_label: str
    category_emoji: str
    owner_id: int
    owner_name: str
    closed_by_id: int
    closed_by_name: str
    close_reason: str | None
    message_count: int
    created_at: str | None
    closed_at: str
    first_response_seconds: float | None = None
    duration_seconds: float | None = None


class BotDatabase:
    """Thread-safe SQLite database wrapper with async offload helpers."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = threading.RLock()
        self._fts_enabled = False
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self.path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute("PRAGMA synchronous=NORMAL;")
            self._conn.execute("PRAGMA foreign_keys=ON;")
            self._init_schema()

    def _ensure_column(self, table: str, column: str, definition: str) -> None:
        cols = {
            str(r["name"])
            for r in self._conn.execute(f"PRAGMA table_info({table})").fetchall()
        }
        if column not in cols:
            self._conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")

    def _init_schema(self) -> None:
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS guild_configs (
                guild_id TEXT PRIMARY KEY,
                config_json TEXT NOT NULL,
                removed_at REAL NULL,
                updated_at REAL NOT NULL
            );

            CREATE TABLE IF NOT EXISTS dashboard_sessions (
                session_id TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL,
                username TEXT NOT NULL,
                global_name TEXT NOT NULL,
                avatar_url TEXT NULL,
                guilds_json TEXT NOT NULL,
                csrf_token TEXT NOT NULL,
                expires_at REAL NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_dashboard_sessions_exp
                ON dashboard_sessions(expires_at);

            CREATE TABLE IF NOT EXISTS transcript_index (
                transcript_id TEXT PRIMARY KEY,
                guild_id INTEGER NOT NULL,
                guild_name TEXT NOT NULL,
                channel_id INTEGER NOT NULL,
                channel_name TEXT NOT NULL,
                category_key TEXT NOT NULL,
                category_label TEXT NOT NULL,
                category_emoji TEXT NOT NULL,
                owner_id INTEGER NOT NULL,
                owner_name TEXT NOT NULL,
                closed_by_id INTEGER NOT NULL,
                closed_by_name TEXT NOT NULL,
                close_reason TEXT NULL,
                message_count INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NULL,
                closed_at TEXT NOT NULL,
                search_text TEXT NOT NULL DEFAULT '',
                first_response_seconds REAL NULL,
                duration_seconds REAL NULL
            );
            CREATE INDEX IF NOT EXISTS idx_transcript_guild_closed
                ON transcript_index(guild_id, closed_at DESC);
            CREATE INDEX IF NOT EXISTS idx_transcript_guild_owner
                ON transcript_index(guild_id, owner_id);

            CREATE TABLE IF NOT EXISTS staff_shifts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                guild_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                username TEXT NOT NULL,
                started_at REAL NOT NULL,
                ended_at REAL NULL,
                duration_seconds REAL NOT NULL DEFAULT 0,
                note TEXT NULL,
                break_started_at REAL NULL,
                break_seconds REAL NOT NULL DEFAULT 0
            );
            CREATE INDEX IF NOT EXISTS idx_staff_shifts_guild_user
                ON staff_shifts(guild_id, user_id);
            CREATE INDEX IF NOT EXISTS idx_staff_shifts_active
                ON staff_shifts(guild_id, ended_at);

            CREATE TABLE IF NOT EXISTS erlc_log_cursors (
                guild_id INTEGER NOT NULL,
                feed_type TEXT NOT NULL,
                last_seen_key TEXT NOT NULL,
                updated_at REAL NOT NULL,
                PRIMARY KEY (guild_id, feed_type)
            );

            CREATE TABLE IF NOT EXISTS bot_meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS license_keys (
                id TEXT PRIMARY KEY,
                key_hash TEXT NOT NULL UNIQUE,
                key_prefix TEXT NOT NULL,
                label TEXT NOT NULL,
                notes TEXT NOT NULL DEFAULT '',
                key_type TEXT NOT NULL DEFAULT 'both',
                status TEXT NOT NULL DEFAULT 'active',
                max_guilds INTEGER NOT NULL DEFAULT 1,
                max_instances INTEGER NOT NULL DEFAULT 1,
                features_json TEXT NOT NULL,
                expires_at REAL NULL,
                created_at REAL NOT NULL,
                created_by INTEGER NOT NULL,
                revoked_at REAL NULL,
                last_used_at REAL NULL
            );

            CREATE TABLE IF NOT EXISTS license_guilds (
                guild_id TEXT PRIMARY KEY,
                license_id TEXT NOT NULL REFERENCES license_keys(id) ON DELETE CASCADE,
                mode TEXT NOT NULL,
                instance_id TEXT NULL,
                guild_name TEXT NOT NULL DEFAULT '',
                member_count INTEGER NOT NULL DEFAULT 0,
                icon_url TEXT NULL,
                enabled INTEGER NOT NULL DEFAULT 1,
                feature_overrides_json TEXT NOT NULL DEFAULT '{}',
                force_leave INTEGER NOT NULL DEFAULT 0,
                activated_at REAL NOT NULL,
                last_seen_at REAL NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_license_guilds_license
                ON license_guilds(license_id);

            CREATE TABLE IF NOT EXISTS license_instances (
                instance_id TEXT PRIMARY KEY,
                license_id TEXT NOT NULL REFERENCES license_keys(id) ON DELETE CASCADE,
                bot_user_id TEXT NULL,
                bot_username TEXT NOT NULL DEFAULT '',
                bot_version TEXT NOT NULL DEFAULT '',
                host_label TEXT NOT NULL DEFAULT '',
                last_ip TEXT NOT NULL DEFAULT '',
                guild_count INTEGER NOT NULL DEFAULT 0,
                uptime_seconds REAL NOT NULL DEFAULT 0,
                first_seen_at REAL NOT NULL,
                last_heartbeat_at REAL NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_license_instances_license
                ON license_instances(license_id);

            CREATE TABLE IF NOT EXISTS license_guild_snapshots (
                guild_id TEXT PRIMARY KEY,
                license_id TEXT NOT NULL REFERENCES license_keys(id) ON DELETE CASCADE,
                config_ciphertext TEXT NOT NULL,
                pending_override_ciphertext TEXT NULL,
                override_revision INTEGER NOT NULL DEFAULT 0,
                applied_revision INTEGER NOT NULL DEFAULT 0,
                updated_at REAL NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_license_snapshots_license
                ON license_guild_snapshots(license_id);

            CREATE TABLE IF NOT EXISTS license_usage_daily (
                day_utc TEXT NOT NULL,
                license_id TEXT NOT NULL,
                guild_id TEXT NOT NULL,
                command_name TEXT NOT NULL,
                count INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (day_utc, license_id, guild_id, command_name)
            );
            CREATE INDEX IF NOT EXISTS idx_license_usage_license_day
                ON license_usage_daily(license_id, day_utc);
            CREATE INDEX IF NOT EXISTS idx_license_usage_guild_day
                ON license_usage_daily(guild_id, day_utc);

            CREATE TABLE IF NOT EXISTS license_audit_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp REAL NOT NULL,
                actor TEXT NOT NULL,
                action TEXT NOT NULL,
                license_id TEXT NULL,
                guild_id TEXT NULL,
                details_json TEXT NOT NULL DEFAULT '{}'
            );
            CREATE INDEX IF NOT EXISTS idx_license_audit_license
                ON license_audit_log(license_id, timestamp DESC);
            CREATE INDEX IF NOT EXISTS idx_license_audit_guild
                ON license_audit_log(guild_id, timestamp DESC);

            CREATE TABLE IF NOT EXISTS update_notice_drafts (
                id TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                preview TEXT NOT NULL,
                action_required TEXT NOT NULL DEFAULT '',
                changelog_url TEXT NOT NULL DEFAULT '',
                default_scope TEXT NOT NULL DEFAULT 'licensed',
                status TEXT NOT NULL DEFAULT 'pending',
                created_by TEXT NOT NULL DEFAULT 'agent',
                created_at REAL NOT NULL,
                published_at REAL NULL
            );
            CREATE INDEX IF NOT EXISTS idx_update_drafts_status_created
                ON update_notice_drafts(status, created_at DESC);

            CREATE TABLE IF NOT EXISTS update_dm_opt_outs (
                user_id TEXT PRIMARY KEY,
                opted_out_at REAL NOT NULL
            );

            CREATE TABLE IF NOT EXISTS staff_infractions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                guild_id INTEGER NOT NULL,
                case_number INTEGER NOT NULL,
                target_user_id INTEGER NOT NULL,
                issuer_user_id INTEGER NOT NULL,
                action_type TEXT NOT NULL,
                reason TEXT NOT NULL,
                notes TEXT NULL,
                created_at REAL NOT NULL,
                voided INTEGER NOT NULL DEFAULT 0,
                voided_by INTEGER NULL,
                void_reason TEXT NULL,
                voided_at REAL NULL,
                UNIQUE (guild_id, case_number)
            );
            CREATE INDEX IF NOT EXISTS idx_staff_infractions_guild_target
                ON staff_infractions(guild_id, target_user_id, case_number DESC);
            CREATE INDEX IF NOT EXISTS idx_staff_infractions_guild_case
                ON staff_infractions(guild_id, case_number DESC);

            CREATE TABLE IF NOT EXISTS staff_rank_changes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                guild_id INTEGER NOT NULL,
                case_number INTEGER NOT NULL,
                target_user_id INTEGER NOT NULL,
                issuer_user_id INTEGER NOT NULL,
                change_type TEXT NOT NULL,
                old_role_id INTEGER NULL,
                new_role_id INTEGER NULL,
                reason TEXT NOT NULL,
                created_at REAL NOT NULL,
                UNIQUE (guild_id, case_number)
            );
            CREATE INDEX IF NOT EXISTS idx_staff_rank_changes_guild_target
                ON staff_rank_changes(guild_id, target_user_id, case_number DESC);
            CREATE INDEX IF NOT EXISTS idx_staff_rank_changes_guild_case
                ON staff_rank_changes(guild_id, case_number DESC);

            CREATE TABLE IF NOT EXISTS staff_loas (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                guild_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                username TEXT NOT NULL,
                duration_text TEXT NOT NULL,
                reason TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                reviewer_id INTEGER NULL,
                review_note TEXT NULL,
                created_at REAL NOT NULL,
                reviewed_at REAL NULL
            );
            CREATE INDEX IF NOT EXISTS idx_staff_loas_guild_status
                ON staff_loas(guild_id, status, created_at DESC);

            CREATE TABLE IF NOT EXISTS erlc_bolo_watchlist (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                guild_id INTEGER NOT NULL,
                identifier TEXT NOT NULL,
                identifier_lower TEXT NOT NULL,
                reason TEXT NOT NULL,
                added_by INTEGER NOT NULL,
                created_at REAL NOT NULL,
                UNIQUE (guild_id, identifier_lower)
            );
            CREATE INDEX IF NOT EXISTS idx_erlc_bolo_guild
                ON erlc_bolo_watchlist(guild_id);

            CREATE TABLE IF NOT EXISTS roblox_links (
                discord_user_id INTEGER PRIMARY KEY,
                roblox_user_id INTEGER NOT NULL,
                roblox_username TEXT NOT NULL,
                verified_at REAL NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_roblox_links_roblox_id
                ON roblox_links(roblox_user_id);

            CREATE TABLE IF NOT EXISTS ticket_blacklist (
                guild_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                reason TEXT NULL,
                added_by INTEGER NOT NULL,
                created_at REAL NOT NULL,
                PRIMARY KEY (guild_id, user_id)
            );

            CREATE TABLE IF NOT EXISTS saved_playlists (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                guild_id INTEGER NOT NULL,
                name TEXT NOT NULL,
                name_lower TEXT NOT NULL,
                created_by INTEGER NOT NULL,
                tracks_json TEXT NOT NULL,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL,
                UNIQUE (guild_id, name_lower)
            );
            CREATE INDEX IF NOT EXISTS idx_saved_playlists_guild
                ON saved_playlists(guild_id);

            CREATE TABLE IF NOT EXISTS session_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                guild_id INTEGER NOT NULL,
                event_type TEXT NOT NULL,
                host_id INTEGER NOT NULL,
                cohost_id INTEGER NULL,
                created_at REAL NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_session_history_guild
                ON session_history(guild_id, created_at DESC);
            """
        )
        # Safe additive migrations for existing databases
        self._ensure_column("staff_shifts", "break_started_at", "REAL NULL")
        self._ensure_column("staff_shifts", "break_seconds", "REAL NOT NULL DEFAULT 0")
        self._ensure_column("transcript_index", "first_response_seconds", "REAL NULL")
        self._ensure_column("transcript_index", "duration_seconds", "REAL NULL")

        # SQLite FTS5 virtual table for fast full-text transcript search
        try:
            self._conn.execute(
                """
                CREATE VIRTUAL TABLE IF NOT EXISTS transcript_fts USING fts5(
                    transcript_id UNINDEXED,
                    guild_id UNINDEXED,
                    channel_name,
                    owner_name,
                    closed_by_name,
                    close_reason,
                    search_text
                );
                """
            )
            self._fts_enabled = True
            self._backfill_transcript_fts()
        except sqlite3.OperationalError:
            self._fts_enabled = False
        self._conn.commit()

    def _backfill_transcript_fts(self) -> None:
        if not self._fts_enabled:
            return
        rows = self._conn.execute(
            """
            SELECT ti.transcript_id, ti.guild_id, ti.channel_name, ti.owner_name,
                   ti.closed_by_name, COALESCE(ti.close_reason, '') AS close_reason,
                   ti.search_text
            FROM transcript_index ti
            WHERE ti.transcript_id NOT IN (SELECT transcript_id FROM transcript_fts)
            """
        ).fetchall()
        if rows:
            self._conn.executemany(
                """
                INSERT INTO transcript_fts (
                    transcript_id, guild_id, channel_name, owner_name,
                    closed_by_name, close_reason, search_text
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        r["transcript_id"],
                        str(r["guild_id"]),
                        r["channel_name"],
                        r["owner_name"],
                        r["closed_by_name"],
                        r["close_reason"],
                        r["search_text"],
                    )
                    for r in rows
                ],
            )

    def ping(self) -> float:
        """Execute a lightweight query and return round-trip latency in milliseconds."""
        t0 = time.monotonic()
        with self._lock:
            self._conn.execute("SELECT 1").fetchone()
        return round((time.monotonic() - t0) * 1000.0, 2)

    def close(self) -> None:
        with self._lock:
            try:
                self._conn.close()
            except sqlite3.Error:
                pass

    # ------------------------------------------------------------------
    # Bot metadata
    # ------------------------------------------------------------------

    def get_meta(self, key: str) -> str | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT value FROM bot_meta WHERE key = ?", (key,)
            ).fetchone()
            return str(row["value"]) if row is not None else None

    def set_meta(self, key: str, value: str) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO bot_meta (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value),
            )
            self._conn.commit()

    # ------------------------------------------------------------------
    # Guild configs
    # ------------------------------------------------------------------

    def load_all_guild_configs(self) -> dict[str, dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT guild_id, config_json, removed_at FROM guild_configs"
            ).fetchall()
        result: dict[str, dict[str, Any]] = {}
        for row in rows:
            try:
                payload = json.loads(row["config_json"])
            except json.JSONDecodeError:
                continue
            if isinstance(payload, dict):
                if row["removed_at"] is not None and "removed_at" not in payload:
                    payload["removed_at"] = row["removed_at"]
                result[str(row["guild_id"])] = payload
        return result

    def upsert_guild_config(
        self,
        guild_id: str,
        payload: dict[str, Any],
        *,
        removed_at: float | None = None,
    ) -> None:
        now = time.time()
        encoded = json.dumps(payload)
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO guild_configs (guild_id, config_json, removed_at, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(guild_id) DO UPDATE SET
                    config_json = excluded.config_json,
                    removed_at = excluded.removed_at,
                    updated_at = excluded.updated_at
                """,
                (guild_id, encoded, removed_at, now),
            )
            self._conn.commit()

    def delete_guild_config(self, guild_id: str) -> None:
        with self._lock:
            self._conn.execute(
                "DELETE FROM guild_configs WHERE guild_id = ?", (guild_id,)
            )
            self._conn.commit()

    def prune_soft_deleted_guilds(self, cutoff_timestamp: float) -> list[str]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT guild_id FROM guild_configs WHERE removed_at IS NOT NULL AND removed_at <= ?",
                (cutoff_timestamp,),
            ).fetchall()
            guild_ids = [str(r["guild_id"]) for r in rows]
            if guild_ids:
                self._conn.execute(
                    "DELETE FROM guild_configs WHERE removed_at IS NOT NULL AND removed_at <= ?",
                    (cutoff_timestamp,),
                )
                self._conn.commit()
            return guild_ids

    # ------------------------------------------------------------------
    # Dashboard sessions
    # ------------------------------------------------------------------

    def save_session(
        self,
        *,
        session_id: str,
        user_id: int,
        username: str,
        global_name: str,
        avatar_url: str | None,
        guilds: list[dict[str, Any]],
        csrf_token: str,
        expires_at: float,
    ) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO dashboard_sessions (
                    session_id, user_id, username, global_name, avatar_url,
                    guilds_json, csrf_token, expires_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(session_id) DO UPDATE SET
                    user_id = excluded.user_id,
                    username = excluded.username,
                    global_name = excluded.global_name,
                    avatar_url = excluded.avatar_url,
                    guilds_json = excluded.guilds_json,
                    csrf_token = excluded.csrf_token,
                    expires_at = excluded.expires_at
                """,
                (
                    session_id,
                    user_id,
                    username,
                    global_name,
                    avatar_url,
                    json.dumps(guilds),
                    csrf_token,
                    expires_at,
                ),
            )
            self._conn.commit()

    def get_session(self, session_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM dashboard_sessions WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            if row is None:
                return None
            if float(row["expires_at"]) < time.time():
                self._conn.execute(
                    "DELETE FROM dashboard_sessions WHERE session_id = ?",
                    (session_id,),
                )
                self._conn.commit()
                return None
            try:
                guilds = json.loads(row["guilds_json"])
            except json.JSONDecodeError:
                guilds = []
            return {
                "session_id": str(row["session_id"]),
                "user_id": int(row["user_id"]),
                "username": str(row["username"]),
                "global_name": str(row["global_name"]),
                "avatar_url": row["avatar_url"],
                "guilds": guilds if isinstance(guilds, list) else [],
                "csrf_token": str(row["csrf_token"]),
                "expires_at": float(row["expires_at"]),
            }

    def delete_session(self, session_id: str) -> None:
        with self._lock:
            self._conn.execute(
                "DELETE FROM dashboard_sessions WHERE session_id = ?",
                (session_id,),
            )
            self._conn.commit()

    def prune_expired_sessions(self) -> int:
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM dashboard_sessions WHERE expires_at < ?",
                (time.time(),),
            )
            self._conn.commit()
            return int(cur.rowcount)

    # ------------------------------------------------------------------
    # Transcript index
    # ------------------------------------------------------------------

    def upsert_transcript_index(
        self,
        *,
        transcript_id: str,
        guild_id: int,
        guild_name: str,
        channel_id: int,
        channel_name: str,
        category_key: str,
        category_label: str,
        category_emoji: str,
        owner_id: int,
        owner_name: str,
        closed_by_id: int,
        closed_by_name: str,
        close_reason: str | None,
        message_count: int,
        created_at: str | None,
        closed_at: str,
        search_text: str,
        first_response_seconds: float | None = None,
        duration_seconds: float | None = None,
    ) -> None:
        trimmed_search = search_text[:20000]
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO transcript_index (
                    transcript_id, guild_id, guild_name, channel_id, channel_name,
                    category_key, category_label, category_emoji,
                    owner_id, owner_name, closed_by_id, closed_by_name,
                    close_reason, message_count, created_at, closed_at, search_text,
                    first_response_seconds, duration_seconds
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(transcript_id) DO UPDATE SET
                    guild_name = excluded.guild_name,
                    channel_name = excluded.channel_name,
                    category_key = excluded.category_key,
                    category_label = excluded.category_label,
                    category_emoji = excluded.category_emoji,
                    owner_name = excluded.owner_name,
                    closed_by_name = excluded.closed_by_name,
                    close_reason = excluded.close_reason,
                    message_count = excluded.message_count,
                    closed_at = excluded.closed_at,
                    search_text = excluded.search_text,
                    first_response_seconds = COALESCE(excluded.first_response_seconds, transcript_index.first_response_seconds),
                    duration_seconds = COALESCE(excluded.duration_seconds, transcript_index.duration_seconds)
                """,
                (
                    transcript_id,
                    guild_id,
                    guild_name,
                    channel_id,
                    channel_name,
                    category_key,
                    category_label,
                    category_emoji,
                    owner_id,
                    owner_name,
                    closed_by_id,
                    closed_by_name,
                    close_reason,
                    message_count,
                    created_at,
                    closed_at,
                    trimmed_search,
                    first_response_seconds,
                    duration_seconds,
                ),
            )
            if self._fts_enabled:
                self._conn.execute(
                    "DELETE FROM transcript_fts WHERE transcript_id = ?",
                    (transcript_id,),
                )
                self._conn.execute(
                    """
                    INSERT INTO transcript_fts (
                        transcript_id, guild_id, channel_name, owner_name,
                        closed_by_name, close_reason, search_text
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        transcript_id,
                        str(guild_id),
                        channel_name,
                        owner_name,
                        closed_by_name,
                        close_reason or "",
                        trimmed_search,
                    ),
                )
            self._conn.commit()

    def indexed_transcript_ids(self) -> set[str]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT transcript_id FROM transcript_index"
            ).fetchall()
        return {str(r["transcript_id"]) for r in rows}

    @staticmethod
    def _build_fts_query(raw: str) -> str | None:
        tokens = [
            "".join(ch for ch in part if ch.isalnum() or ch in {"_", "-"})
            for part in raw.strip().split()
        ]
        cleaned = [t for t in tokens if t]
        if not cleaned:
            return None
        return " AND ".join(f'"{t}"*' for t in cleaned[:12])

    @staticmethod
    def _escape_like(raw: str) -> str:
        return raw.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")

    def query_transcript_index(
        self,
        guild_id: int,
        *,
        owner_id: int | None = None,
        allowed_categories: set[str] | None = None,
        viewer_user_id: int | None = None,
        category_filter: str | None = None,
        search_query: str | None = None,
        page: int = 1,
        per_page: int = 20,
    ) -> tuple[list[TranscriptIndexRow], int]:
        clauses = ["guild_id = ?"]
        params: list[Any] = [guild_id]

        if owner_id is not None:
            clauses.append("owner_id = ?")
            params.append(owner_id)
        elif allowed_categories is not None:
            if allowed_categories:
                placeholders = ",".join("?" for _ in allowed_categories)
                if viewer_user_id is not None:
                    clauses.append(
                        f"(owner_id = ? OR category_key IN ({placeholders}))"
                    )
                    params.append(viewer_user_id)
                    params.extend(sorted(allowed_categories))
                else:
                    clauses.append(f"category_key IN ({placeholders})")
                    params.extend(sorted(allowed_categories))
            elif viewer_user_id is not None:
                clauses.append("owner_id = ?")
                params.append(viewer_user_id)
            else:
                return [], 0

        if category_filter and category_filter != "all":
            clauses.append("category_key = ?")
            params.append(category_filter)

        if search_query and search_query.strip():
            raw_q = search_query.strip()
            fts_q = self._build_fts_query(raw_q) if self._fts_enabled else None
            # Only use pure FTS5 when tokens are alphanumeric words; keep escaped LIKE fallback
            # so substring/punctuation queries (e.g. "ticket-123" or middle-of-word matches) still match.
            escaped_like = f"%{self._escape_like(raw_q.lower())}%"
            if fts_q is not None:
                clauses.append(
                    "(transcript_id IN (SELECT transcript_id FROM transcript_fts WHERE guild_id = ? AND transcript_fts MATCH ?) "
                    "OR LOWER(channel_name) LIKE ? ESCAPE '\\' OR LOWER(owner_name) LIKE ? ESCAPE '\\' "
                    "OR LOWER(closed_by_name) LIKE ? ESCAPE '\\' OR LOWER(COALESCE(close_reason, '')) LIKE ? ESCAPE '\\' "
                    "OR LOWER(search_text) LIKE ? ESCAPE '\\')"
                )
                params.extend([str(guild_id), fts_q, *([escaped_like] * 5)])
            else:
                clauses.append(
                    "(LOWER(channel_name) LIKE ? ESCAPE '\\' OR LOWER(owner_name) LIKE ? ESCAPE '\\' "
                    "OR LOWER(closed_by_name) LIKE ? ESCAPE '\\' OR LOWER(COALESCE(close_reason, '')) LIKE ? ESCAPE '\\' "
                    "OR LOWER(search_text) LIKE ? ESCAPE '\\')"
                )
                params.extend([escaped_like] * 5)

        where_sql = " AND ".join(clauses)
        safe_page = max(1, page)
        safe_per_page = max(1, min(per_page, 100))
        offset = (safe_page - 1) * safe_per_page

        with self._lock:
            count_row = self._conn.execute(
                f"SELECT COUNT(*) AS cnt FROM transcript_index WHERE {where_sql}",
                params,
            ).fetchone()
            total = int(count_row["cnt"]) if count_row is not None else 0

            rows = self._conn.execute(
                f"""
                SELECT transcript_id, guild_id, guild_name, channel_id, channel_name,
                       category_key, category_label, category_emoji,
                       owner_id, owner_name, closed_by_id, closed_by_name,
                       close_reason, message_count, created_at, closed_at,
                       first_response_seconds, duration_seconds
                FROM transcript_index
                WHERE {where_sql}
                ORDER BY closed_at DESC
                LIMIT ? OFFSET ?
                """,
                [*params, safe_per_page, offset],
            ).fetchall()

        items = [
            TranscriptIndexRow(
                transcript_id=str(r["transcript_id"]),
                guild_id=int(r["guild_id"]),
                guild_name=str(r["guild_name"]),
                channel_id=int(r["channel_id"]),
                channel_name=str(r["channel_name"]),
                category_key=str(r["category_key"]),
                category_label=str(r["category_label"]),
                category_emoji=str(r["category_emoji"]),
                owner_id=int(r["owner_id"]),
                owner_name=str(r["owner_name"]),
                closed_by_id=int(r["closed_by_id"]),
                closed_by_name=str(r["closed_by_name"]),
                close_reason=r["close_reason"],
                message_count=int(r["message_count"]),
                created_at=r["created_at"],
                closed_at=str(r["closed_at"]),
                first_response_seconds=(
                    float(r["first_response_seconds"])
                    if r["first_response_seconds"] is not None
                    else None
                ),
                duration_seconds=(
                    float(r["duration_seconds"])
                    if r["duration_seconds"] is not None
                    else None
                ),
            )
            for r in rows
        ]
        return items, total

    def get_ticket_sla_stats(self, guild_id: int) -> dict[str, Any]:
        """Return average first-response and close-duration metrics for a guild's closed tickets."""
        with self._lock:
            row = self._conn.execute(
                """
                SELECT COUNT(*) AS total,
                       AVG(first_response_seconds) AS avg_first_response,
                       AVG(duration_seconds) AS avg_duration
                FROM transcript_index
                WHERE guild_id = ?
                """,
                (int(guild_id),),
            ).fetchone()
        if row is None:
            return {"total": 0, "avg_first_response": None, "avg_duration": None}
        return {
            "total": int(row["total"] or 0),
            "avg_first_response": (
                float(row["avg_first_response"])
                if row["avg_first_response"] is not None
                else None
            ),
            "avg_duration": (
                float(row["avg_duration"])
                if row["avg_duration"] is not None
                else None
            ),
        }

    # ------------------------------------------------------------------
    # Staff shifts
    # ------------------------------------------------------------------

    def get_active_shift(self, guild_id: int, user_id: int) -> ShiftRecord | None:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT * FROM staff_shifts
                WHERE guild_id = ? AND user_id = ? AND ended_at IS NULL
                ORDER BY started_at DESC LIMIT 1
                """,
                (guild_id, user_id),
            ).fetchone()
        return self._row_to_shift(row) if row is not None else None

    def list_active_shifts(self, guild_id: int) -> list[ShiftRecord]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT * FROM staff_shifts
                WHERE guild_id = ? AND ended_at IS NULL
                ORDER BY started_at ASC
                """,
                (guild_id,),
            ).fetchall()
        return [self._row_to_shift(r) for r in rows]

    def start_shift(
        self,
        guild_id: int,
        user_id: int,
        username: str,
        *,
        note: str | None = None,
        now: float | None = None,
    ) -> ShiftRecord | None:
        ts = now if now is not None else time.time()
        with self._lock:
            existing = self._conn.execute(
                "SELECT id FROM staff_shifts WHERE guild_id = ? AND user_id = ? AND ended_at IS NULL",
                (guild_id, user_id),
            ).fetchone()
            if existing is not None:
                return None
            cur = self._conn.execute(
                """
                INSERT INTO staff_shifts (
                    guild_id, user_id, username, started_at, ended_at,
                    duration_seconds, note, break_started_at, break_seconds
                ) VALUES (?, ?, ?, ?, NULL, 0, ?, NULL, 0)
                """,
                (guild_id, user_id, username, ts, note),
            )
            self._conn.commit()
            shift_id = int(cur.lastrowid or 0)
        return ShiftRecord(
            id=shift_id,
            guild_id=guild_id,
            user_id=user_id,
            username=username,
            started_at=ts,
            ended_at=None,
            duration_seconds=0.0,
            note=note,
            break_started_at=None,
            break_seconds=0.0,
        )

    def start_shift_break(
        self,
        guild_id: int,
        user_id: int,
        *,
        now: float | None = None,
    ) -> ShiftRecord | None:
        ts = now if now is not None else time.time()
        with self._lock:
            row = self._conn.execute(
                """
                SELECT * FROM staff_shifts
                WHERE guild_id = ? AND user_id = ? AND ended_at IS NULL
                ORDER BY started_at DESC LIMIT 1
                """,
                (guild_id, user_id),
            ).fetchone()
            if row is None or row["break_started_at"] is not None:
                return None
            self._conn.execute(
                "UPDATE staff_shifts SET break_started_at = ? WHERE id = ?",
                (ts, int(row["id"])),
            )
            self._conn.commit()
            updated = self._conn.execute(
                "SELECT * FROM staff_shifts WHERE id = ?", (int(row["id"]),)
            ).fetchone()
        return self._row_to_shift(updated) if updated is not None else None

    def end_shift_break(
        self,
        guild_id: int,
        user_id: int,
        *,
        now: float | None = None,
    ) -> ShiftRecord | None:
        ts = now if now is not None else time.time()
        with self._lock:
            row = self._conn.execute(
                """
                SELECT * FROM staff_shifts
                WHERE guild_id = ? AND user_id = ? AND ended_at IS NULL
                ORDER BY started_at DESC LIMIT 1
                """,
                (guild_id, user_id),
            ).fetchone()
            if row is None or row["break_started_at"] is None:
                return None
            added_break = max(0.0, ts - float(row["break_started_at"]))
            total_break = float(row["break_seconds"] or 0.0) + added_break
            self._conn.execute(
                "UPDATE staff_shifts SET break_started_at = NULL, break_seconds = ? WHERE id = ?",
                (total_break, int(row["id"])),
            )
            self._conn.commit()
            updated = self._conn.execute(
                "SELECT * FROM staff_shifts WHERE id = ?", (int(row["id"]),)
            ).fetchone()
        return self._row_to_shift(updated) if updated is not None else None

    def end_shift(
        self,
        guild_id: int,
        user_id: int,
        *,
        end_note: str | None = None,
        now: float | None = None,
    ) -> ShiftRecord | None:
        ts = now if now is not None else time.time()
        with self._lock:
            row = self._conn.execute(
                """
                SELECT * FROM staff_shifts
                WHERE guild_id = ? AND user_id = ? AND ended_at IS NULL
                ORDER BY started_at DESC LIMIT 1
                """,
                (guild_id, user_id),
            ).fetchone()
            if row is None:
                return None
            total_break = float(row["break_seconds"] or 0.0)
            if row["break_started_at"] is not None:
                total_break += max(0.0, ts - float(row["break_started_at"]))
            raw_elapsed = max(0.0, ts - float(row["started_at"]))
            duration = max(0.0, raw_elapsed - total_break)
            combined_note = row["note"]
            if end_note:
                combined_note = f"{combined_note} | {end_note}" if combined_note else end_note
            self._conn.execute(
                """
                UPDATE staff_shifts
                SET ended_at = ?, duration_seconds = ?, note = ?,
                    break_started_at = NULL, break_seconds = ?
                WHERE id = ?
                """,
                (ts, duration, combined_note, total_break, int(row["id"])),
            )
            self._conn.commit()
            return ShiftRecord(
                id=int(row["id"]),
                guild_id=int(row["guild_id"]),
                user_id=int(row["user_id"]),
                username=str(row["username"]),
                started_at=float(row["started_at"]),
                ended_at=ts,
                duration_seconds=duration,
                note=combined_note,
                break_started_at=None,
                break_seconds=total_break,
            )

    def get_recent_shifts(
        self,
        guild_id: int,
        user_id: int,
        *,
        limit: int = 7,
    ) -> list[ShiftRecord]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT * FROM staff_shifts
                WHERE guild_id = ? AND user_id = ? AND ended_at IS NOT NULL
                ORDER BY started_at DESC
                LIMIT ?
                """,
                (guild_id, user_id, max(1, int(limit))),
            ).fetchall()
        return [self._row_to_shift(r) for r in rows]

    def get_user_shift_summary(
        self,
        guild_id: int,
        user_id: int,
        *,
        quota_since_ts: float | None = None,
        recent_limit: int = 7,
        now: float | None = None,
    ) -> dict[str, Any]:
        ts = now if now is not None else time.time()
        with self._lock:
            active_row = self._conn.execute(
                """
                SELECT * FROM staff_shifts
                WHERE guild_id = ? AND user_id = ? AND ended_at IS NULL
                ORDER BY started_at DESC LIMIT 1
                """,
                (guild_id, user_id),
            ).fetchone()
            totals_row = self._conn.execute(
                """
                SELECT COUNT(*) AS cnt,
                       COALESCE(SUM(duration_seconds), 0) AS total_shift,
                       COALESCE(SUM(break_seconds), 0) AS total_break,
                       MAX(ended_at) AS last_ended_at
                FROM staff_shifts
                WHERE guild_id = ? AND user_id = ? AND ended_at IS NOT NULL
                """,
                (guild_id, user_id),
            ).fetchone()
            if quota_since_ts is not None:
                period_row = self._conn.execute(
                    """
                    SELECT COALESCE(SUM(duration_seconds), 0) AS period_shift
                    FROM staff_shifts
                    WHERE guild_id = ? AND user_id = ? AND ended_at IS NOT NULL AND started_at >= ?
                    """,
                    (guild_id, user_id, quota_since_ts),
                ).fetchone()
                period_shift = float(period_row["period_shift"]) if period_row is not None else 0.0
            else:
                period_shift = float(totals_row["total_shift"]) if totals_row is not None else 0.0
            recent_rows = self._conn.execute(
                """
                SELECT * FROM staff_shifts
                WHERE guild_id = ? AND user_id = ? AND ended_at IS NOT NULL
                ORDER BY started_at DESC
                LIMIT ?
                """,
                (guild_id, user_id, max(1, int(recent_limit))),
            ).fetchall()

        active = self._row_to_shift(active_row) if active_row is not None else None
        total_shift = float(totals_row["total_shift"]) if totals_row is not None else 0.0
        total_break = float(totals_row["total_break"]) if totals_row is not None else 0.0
        shift_count = int(totals_row["cnt"]) if totals_row is not None else 0
        last_ended_at = (
            float(totals_row["last_ended_at"])
            if totals_row is not None and totals_row["last_ended_at"] is not None
            else None
        )

        # Include live active shift elapsed time & break time in totals
        if active is not None:
            active_break = active.break_seconds
            if active.break_started_at is not None:
                active_break += max(0.0, ts - active.break_started_at)
            active_elapsed = max(0.0, (ts - active.started_at) - active_break)
            total_shift += active_elapsed
            total_break += active_break
            if quota_since_ts is None or active.started_at >= quota_since_ts:
                period_shift += active_elapsed

        return {
            "active_shift": active,
            "shift_count": shift_count,
            "total_shift_seconds": total_shift,
            "total_break_seconds": total_break,
            "period_shift_seconds": period_shift,
            "last_ended_at": last_ended_at,
            "recent_shifts": [self._row_to_shift(r) for r in recent_rows],
        }

    def get_user_shift_stats(
        self,
        guild_id: int,
        user_id: int,
        *,
        since_ts: float | None = None,
    ) -> tuple[int, float]:
        with self._lock:
            if since_ts is not None:
                row = self._conn.execute(
                    """
                    SELECT COUNT(*) AS cnt, COALESCE(SUM(duration_seconds), 0) AS total
                    FROM staff_shifts
                    WHERE guild_id = ? AND user_id = ? AND ended_at IS NOT NULL AND started_at >= ?
                    """,
                    (guild_id, user_id, since_ts),
                ).fetchone()
            else:
                row = self._conn.execute(
                    """
                    SELECT COUNT(*) AS cnt, COALESCE(SUM(duration_seconds), 0) AS total
                    FROM staff_shifts
                    WHERE guild_id = ? AND user_id = ? AND ended_at IS NOT NULL
                    """,
                    (guild_id, user_id),
                ).fetchone()
        if row is None:
            return 0, 0.0
        return int(row["cnt"]), float(row["total"])

    def get_shift_leaderboard(
        self,
        guild_id: int,
        *,
        since_ts: float | None = None,
        limit: int = 15,
    ) -> list[ShiftLeaderboardEntry]:
        with self._lock:
            if since_ts is not None:
                rows = self._conn.execute(
                    """
                    SELECT user_id, MAX(username) AS username,
                           COUNT(*) AS shift_count,
                           COALESCE(SUM(duration_seconds), 0) AS total_seconds
                    FROM staff_shifts
                    WHERE guild_id = ? AND ended_at IS NOT NULL AND started_at >= ?
                    GROUP BY user_id
                    ORDER BY total_seconds DESC
                    LIMIT ?
                    """,
                    (guild_id, since_ts, limit),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    """
                    SELECT user_id, MAX(username) AS username,
                           COUNT(*) AS shift_count,
                           COALESCE(SUM(duration_seconds), 0) AS total_seconds
                    FROM staff_shifts
                    WHERE guild_id = ? AND ended_at IS NOT NULL
                    GROUP BY user_id
                    ORDER BY total_seconds DESC
                    LIMIT ?
                    """,
                    (guild_id, limit),
                ).fetchall()
        return [
            ShiftLeaderboardEntry(
                user_id=int(r["user_id"]),
                username=str(r["username"]),
                shift_count=int(r["shift_count"]),
                total_seconds=float(r["total_seconds"]),
            )
            for r in rows
        ]

    @staticmethod
    def _row_to_shift(row: sqlite3.Row) -> ShiftRecord:
        keys = row.keys()
        break_started = (
            float(row["break_started_at"])
            if "break_started_at" in keys and row["break_started_at"] is not None
            else None
        )
        break_secs = (
            float(row["break_seconds"] or 0.0)
            if "break_seconds" in keys
            else 0.0
        )
        return ShiftRecord(
            id=int(row["id"]),
            guild_id=int(row["guild_id"]),
            user_id=int(row["user_id"]),
            username=str(row["username"]),
            started_at=float(row["started_at"]),
            ended_at=float(row["ended_at"]) if row["ended_at"] is not None else None,
            duration_seconds=float(row["duration_seconds"]),
            note=row["note"],
            break_started_at=break_started,
            break_seconds=break_secs,
        )

    # ------------------------------------------------------------------
    # ER:LC live log cursors
    # ------------------------------------------------------------------

    def get_log_cursor(self, guild_id: int, feed_type: str) -> str | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT last_seen_key FROM erlc_log_cursors WHERE guild_id = ? AND feed_type = ?",
                (guild_id, feed_type),
            ).fetchone()
            return str(row["last_seen_key"]) if row is not None else None

    def set_log_cursor(self, guild_id: int, feed_type: str, last_seen_key: str) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO erlc_log_cursors (guild_id, feed_type, last_seen_key, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(guild_id, feed_type) DO UPDATE SET
                    last_seen_key = excluded.last_seen_key,
                    updated_at = excluded.updated_at
                """,
                (guild_id, feed_type, last_seen_key, time.time()),
            )
            self._conn.commit()

    # ------------------------------------------------------------------
    # Licensing & Owner Control Plane
    # ------------------------------------------------------------------

    @staticmethod
    def _row_to_license_key(row: sqlite3.Row) -> dict[str, Any]:
        try:
            features = json.loads(row["features_json"])
        except (TypeError, json.JSONDecodeError):
            features = {}
        return {
            "id": str(row["id"]),
            "key_hash": str(row["key_hash"]),
            "key_prefix": str(row["key_prefix"]),
            "label": str(row["label"]),
            "notes": str(row["notes"]),
            "key_type": str(row["key_type"]),
            "status": str(row["status"]),
            "max_guilds": int(row["max_guilds"]),
            "max_instances": int(row["max_instances"]),
            "features": features if isinstance(features, dict) else {},
            "expires_at": float(row["expires_at"]) if row["expires_at"] is not None else None,
            "created_at": float(row["created_at"]),
            "created_by": int(row["created_by"]),
            "revoked_at": float(row["revoked_at"]) if row["revoked_at"] is not None else None,
            "last_used_at": float(row["last_used_at"]) if row["last_used_at"] is not None else None,
        }

    @staticmethod
    def _row_to_license_guild(row: sqlite3.Row) -> dict[str, Any]:
        try:
            overrides = json.loads(row["feature_overrides_json"])
        except (TypeError, json.JSONDecodeError):
            overrides = {}
        return {
            "guild_id": str(row["guild_id"]),
            "license_id": str(row["license_id"]),
            "mode": str(row["mode"]),
            "instance_id": str(row["instance_id"]) if row["instance_id"] is not None else None,
            "guild_name": str(row["guild_name"]),
            "member_count": int(row["member_count"]),
            "icon_url": str(row["icon_url"]) if row["icon_url"] is not None else None,
            "enabled": bool(row["enabled"]),
            "feature_overrides": overrides if isinstance(overrides, dict) else {},
            "force_leave": bool(row["force_leave"]),
            "activated_at": float(row["activated_at"]),
            "last_seen_at": float(row["last_seen_at"]),
        }

    @staticmethod
    def _row_to_license_instance(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "instance_id": str(row["instance_id"]),
            "license_id": str(row["license_id"]),
            "bot_user_id": str(row["bot_user_id"]) if row["bot_user_id"] is not None else None,
            "bot_username": str(row["bot_username"]),
            "bot_version": str(row["bot_version"]),
            "host_label": str(row["host_label"]),
            "last_ip": str(row["last_ip"]),
            "guild_count": int(row["guild_count"]),
            "uptime_seconds": float(row["uptime_seconds"]),
            "first_seen_at": float(row["first_seen_at"]),
            "last_heartbeat_at": float(row["last_heartbeat_at"]),
        }

    def create_license_key(
        self,
        *,
        license_id: str,
        key_hash: str,
        key_prefix: str,
        label: str,
        notes: str,
        key_type: str,
        max_guilds: int,
        max_instances: int,
        features: dict[str, bool],
        expires_at: float | None,
        created_by: int,
        now: float | None = None,
    ) -> dict[str, Any]:
        ts = time.time() if now is None else now
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO license_keys (
                    id, key_hash, key_prefix, label, notes, key_type, status,
                    max_guilds, max_instances, features_json, expires_at,
                    created_at, created_by
                ) VALUES (?, ?, ?, ?, ?, ?, 'active', ?, ?, ?, ?, ?, ?)
                """,
                (
                    license_id,
                    key_hash,
                    key_prefix,
                    label,
                    notes,
                    key_type,
                    max(1, int(max_guilds)),
                    max(1, int(max_instances)),
                    json.dumps(features),
                    expires_at,
                    ts,
                    int(created_by),
                ),
            )
            self._conn.commit()
            row = self._conn.execute(
                "SELECT * FROM license_keys WHERE id = ?", (license_id,)
            ).fetchone()
        assert row is not None
        return self._row_to_license_key(row)

    def get_license_key_by_id(self, license_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM license_keys WHERE id = ?", (license_id,)
            ).fetchone()
        return self._row_to_license_key(row) if row is not None else None

    def get_license_key_by_hash(self, key_hash: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM license_keys WHERE key_hash = ?", (key_hash,)
            ).fetchone()
        return self._row_to_license_key(row) if row is not None else None

    def list_license_keys(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM license_keys ORDER BY created_at DESC"
            ).fetchall()
        return [self._row_to_license_key(r) for r in rows]

    def update_license_key(
        self,
        license_id: str,
        *,
        label: str,
        notes: str,
        key_type: str,
        max_guilds: int,
        max_instances: int,
        features: dict[str, bool],
        expires_at: float | None,
    ) -> dict[str, Any] | None:
        with self._lock:
            cur = self._conn.execute(
                """
                UPDATE license_keys
                SET label = ?, notes = ?, key_type = ?, max_guilds = ?,
                    max_instances = ?, features_json = ?, expires_at = ?
                WHERE id = ?
                """,
                (
                    label,
                    notes,
                    key_type,
                    max(1, int(max_guilds)),
                    max(1, int(max_instances)),
                    json.dumps(features),
                    expires_at,
                    license_id,
                ),
            )
            self._conn.commit()
            if cur.rowcount == 0:
                return None
            row = self._conn.execute(
                "SELECT * FROM license_keys WHERE id = ?", (license_id,)
            ).fetchone()
        return self._row_to_license_key(row) if row is not None else None

    def set_license_key_status(
        self,
        license_id: str,
        status: str,
        *,
        revoked_at: float | None = None,
    ) -> dict[str, Any] | None:
        with self._lock:
            cur = self._conn.execute(
                "UPDATE license_keys SET status = ?, revoked_at = ? WHERE id = ?",
                (status, revoked_at, license_id),
            )
            self._conn.commit()
            if cur.rowcount == 0:
                return None
            row = self._conn.execute(
                "SELECT * FROM license_keys WHERE id = ?", (license_id,)
            ).fetchone()
        return self._row_to_license_key(row) if row is not None else None

    def touch_license_key_last_used(
        self, license_id: str, now: float | None = None
    ) -> None:
        ts = time.time() if now is None else now
        with self._lock:
            self._conn.execute(
                "UPDATE license_keys SET last_used_at = ? WHERE id = ?",
                (ts, license_id),
            )
            self._conn.commit()

    def delete_license_key(self, license_id: str) -> bool:
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM license_keys WHERE id = ?", (license_id,)
            )
            self._conn.commit()
            return cur.rowcount > 0

    def upsert_license_guild(
        self,
        *,
        guild_id: str,
        license_id: str,
        mode: str,
        instance_id: str | None = None,
        guild_name: str = "",
        member_count: int = 0,
        icon_url: str | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        ts = time.time() if now is None else now
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO license_guilds (
                    guild_id, license_id, mode, instance_id, guild_name,
                    member_count, icon_url, enabled, feature_overrides_json,
                    force_leave, activated_at, last_seen_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 1, '{}', 0, ?, ?)
                ON CONFLICT(guild_id) DO UPDATE SET
                    license_id = excluded.license_id,
                    mode = excluded.mode,
                    instance_id = excluded.instance_id,
                    guild_name = CASE WHEN excluded.guild_name != '' THEN excluded.guild_name ELSE license_guilds.guild_name END,
                    member_count = CASE WHEN excluded.member_count > 0 THEN excluded.member_count ELSE license_guilds.member_count END,
                    icon_url = COALESCE(excluded.icon_url, license_guilds.icon_url),
                    last_seen_at = excluded.last_seen_at
                """,
                (
                    str(guild_id),
                    license_id,
                    mode,
                    instance_id,
                    guild_name,
                    int(member_count),
                    icon_url,
                    ts,
                    ts,
                ),
            )
            self._conn.commit()
            row = self._conn.execute(
                "SELECT * FROM license_guilds WHERE guild_id = ?", (str(guild_id),)
            ).fetchone()
        assert row is not None
        return self._row_to_license_guild(row)

    def get_license_guild(self, guild_id: str | int) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM license_guilds WHERE guild_id = ?", (str(guild_id),)
            ).fetchone()
        return self._row_to_license_guild(row) if row is not None else None

    def list_license_guilds(
        self, *, license_id: str | None = None
    ) -> list[dict[str, Any]]:
        with self._lock:
            if license_id is not None:
                rows = self._conn.execute(
                    "SELECT * FROM license_guilds WHERE license_id = ? ORDER BY last_seen_at DESC",
                    (license_id,),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM license_guilds ORDER BY last_seen_at DESC"
                ).fetchall()
        return [self._row_to_license_guild(r) for r in rows]

    def count_license_guilds(self, license_id: str) -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) AS cnt FROM license_guilds WHERE license_id = ?",
                (license_id,),
            ).fetchone()
        return int(row["cnt"]) if row is not None else 0

    def update_license_guild_access(
        self,
        guild_id: str | int,
        *,
        enabled: bool,
        feature_overrides: dict[str, bool],
    ) -> dict[str, Any] | None:
        with self._lock:
            cur = self._conn.execute(
                """
                UPDATE license_guilds
                SET enabled = ?, feature_overrides_json = ?
                WHERE guild_id = ?
                """,
                (1 if enabled else 0, json.dumps(feature_overrides), str(guild_id)),
            )
            self._conn.commit()
            if cur.rowcount == 0:
                return None
            row = self._conn.execute(
                "SELECT * FROM license_guilds WHERE guild_id = ?", (str(guild_id),)
            ).fetchone()
        return self._row_to_license_guild(row) if row is not None else None

    def set_license_guild_force_leave(
        self, guild_id: str | int, force_leave: bool
    ) -> bool:
        with self._lock:
            cur = self._conn.execute(
                "UPDATE license_guilds SET force_leave = ? WHERE guild_id = ?",
                (1 if force_leave else 0, str(guild_id)),
            )
            self._conn.commit()
            return cur.rowcount > 0

    def delete_license_guild(self, guild_id: str | int) -> bool:
        with self._lock:
            self._conn.execute(
                "DELETE FROM license_guild_snapshots WHERE guild_id = ?",
                (str(guild_id),),
            )
            cur = self._conn.execute(
                "DELETE FROM license_guilds WHERE guild_id = ?", (str(guild_id),)
            )
            self._conn.commit()
            return cur.rowcount > 0

    def upsert_license_instance(
        self,
        *,
        instance_id: str,
        license_id: str,
        bot_user_id: str | None = None,
        bot_username: str = "",
        bot_version: str = "",
        host_label: str = "",
        last_ip: str = "",
        guild_count: int = 0,
        uptime_seconds: float = 0.0,
        now: float | None = None,
    ) -> dict[str, Any]:
        ts = time.time() if now is None else now
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO license_instances (
                    instance_id, license_id, bot_user_id, bot_username,
                    bot_version, host_label, last_ip, guild_count,
                    uptime_seconds, first_seen_at, last_heartbeat_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(instance_id) DO UPDATE SET
                    license_id = excluded.license_id,
                    bot_user_id = COALESCE(excluded.bot_user_id, license_instances.bot_user_id),
                    bot_username = CASE WHEN excluded.bot_username != '' THEN excluded.bot_username ELSE license_instances.bot_username END,
                    bot_version = CASE WHEN excluded.bot_version != '' THEN excluded.bot_version ELSE license_instances.bot_version END,
                    host_label = CASE WHEN excluded.host_label != '' THEN excluded.host_label ELSE license_instances.host_label END,
                    last_ip = CASE WHEN excluded.last_ip != '' THEN excluded.last_ip ELSE license_instances.last_ip END,
                    guild_count = excluded.guild_count,
                    uptime_seconds = excluded.uptime_seconds,
                    last_heartbeat_at = excluded.last_heartbeat_at
                """,
                (
                    instance_id,
                    license_id,
                    bot_user_id,
                    bot_username,
                    bot_version,
                    host_label,
                    last_ip,
                    int(guild_count),
                    float(uptime_seconds),
                    ts,
                    ts,
                ),
            )
            self._conn.commit()
            row = self._conn.execute(
                "SELECT * FROM license_instances WHERE instance_id = ?",
                (instance_id,),
            ).fetchone()
        assert row is not None
        return self._row_to_license_instance(row)

    def list_license_instances(
        self, *, license_id: str | None = None
    ) -> list[dict[str, Any]]:
        with self._lock:
            if license_id is not None:
                rows = self._conn.execute(
                    "SELECT * FROM license_instances WHERE license_id = ? ORDER BY last_heartbeat_at DESC",
                    (license_id,),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM license_instances ORDER BY last_heartbeat_at DESC"
                ).fetchall()
        return [self._row_to_license_instance(r) for r in rows]

    def upsert_license_guild_snapshot(
        self,
        *,
        guild_id: str | int,
        license_id: str,
        config_ciphertext: str,
        now: float | None = None,
    ) -> None:
        ts = time.time() if now is None else now
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO license_guild_snapshots (
                    guild_id, license_id, config_ciphertext, updated_at
                ) VALUES (?, ?, ?, ?)
                ON CONFLICT(guild_id) DO UPDATE SET
                    license_id = excluded.license_id,
                    config_ciphertext = excluded.config_ciphertext,
                    updated_at = excluded.updated_at
                """,
                (str(guild_id), license_id, config_ciphertext, ts),
            )
            self._conn.commit()

    def get_license_guild_snapshot(self, guild_id: str | int) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM license_guild_snapshots WHERE guild_id = ?",
                (str(guild_id),),
            ).fetchone()
        if row is None:
            return None
        return {
            "guild_id": str(row["guild_id"]),
            "license_id": str(row["license_id"]),
            "config_ciphertext": str(row["config_ciphertext"]),
            "pending_override_ciphertext": (
                str(row["pending_override_ciphertext"])
                if row["pending_override_ciphertext"] is not None
                else None
            ),
            "override_revision": int(row["override_revision"]),
            "applied_revision": int(row["applied_revision"]),
            "updated_at": float(row["updated_at"]),
        }

    def set_license_guild_override(
        self,
        *,
        guild_id: str | int,
        license_id: str,
        override_ciphertext: str,
        now: float | None = None,
    ) -> int:
        ts = time.time() if now is None else now
        with self._lock:
            existing = self._conn.execute(
                "SELECT override_revision FROM license_guild_snapshots WHERE guild_id = ?",
                (str(guild_id),),
            ).fetchone()
            next_rev = (int(existing["override_revision"]) + 1) if existing is not None else 1
            if existing is not None:
                self._conn.execute(
                    """
                    UPDATE license_guild_snapshots
                    SET config_ciphertext = ?,
                        pending_override_ciphertext = ?,
                        override_revision = ?,
                        updated_at = ?
                    WHERE guild_id = ?
                    """,
                    (override_ciphertext, override_ciphertext, next_rev, ts, str(guild_id)),
                )
            else:
                self._conn.execute(
                    """
                    INSERT INTO license_guild_snapshots (
                        guild_id, license_id, config_ciphertext,
                        pending_override_ciphertext, override_revision,
                        applied_revision, updated_at
                    ) VALUES (?, ?, ?, ?, ?, 0, ?)
                    """,
                    (
                        str(guild_id),
                        license_id,
                        override_ciphertext,
                        override_ciphertext,
                        next_rev,
                        ts,
                    ),
                )
            self._conn.commit()
            return next_rev

    def mark_license_guild_override_applied(
        self, guild_id: str | int, applied_revision: int
    ) -> None:
        with self._lock:
            self._conn.execute(
                """
                UPDATE license_guild_snapshots
                SET applied_revision = MAX(applied_revision, ?),
                    pending_override_ciphertext = CASE
                        WHEN ? >= override_revision THEN NULL
                        ELSE pending_override_ciphertext
                    END
                WHERE guild_id = ?
                """,
                (int(applied_revision), int(applied_revision), str(guild_id)),
            )
            self._conn.commit()

    def increment_license_usage_batch(
        self,
        *,
        day_utc: str,
        license_id: str,
        guild_id: str | int,
        counts: dict[str, int],
    ) -> None:
        if not counts:
            return
        with self._lock:
            for cmd_name, delta in counts.items():
                if not cmd_name or delta <= 0:
                    continue
                self._conn.execute(
                    """
                    INSERT INTO license_usage_daily (day_utc, license_id, guild_id, command_name, count)
                    VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(day_utc, license_id, guild_id, command_name)
                    DO UPDATE SET count = count + excluded.count
                    """,
                    (day_utc, license_id, str(guild_id), str(cmd_name)[:80], int(delta)),
                )
            self._conn.commit()

    def get_license_usage_totals(
        self,
        *,
        license_id: str | None = None,
        guild_id: str | int | None = None,
        since_day_utc: str | None = None,
    ) -> int:
        clauses: list[str] = []
        params: list[Any] = []
        if license_id is not None:
            clauses.append("license_id = ?")
            params.append(license_id)
        if guild_id is not None:
            clauses.append("guild_id = ?")
            params.append(str(guild_id))
        if since_day_utc is not None:
            clauses.append("day_utc >= ?")
            params.append(since_day_utc)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._lock:
            row = self._conn.execute(
                f"SELECT COALESCE(SUM(count), 0) AS total FROM license_usage_daily {where}",
                params,
            ).fetchone()
        return int(row["total"]) if row is not None else 0

    def get_license_usage_by_command(
        self,
        *,
        license_id: str | None = None,
        guild_id: str | int | None = None,
        since_day_utc: str | None = None,
        limit: int = 25,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if license_id is not None:
            clauses.append("license_id = ?")
            params.append(license_id)
        if guild_id is not None:
            clauses.append("guild_id = ?")
            params.append(str(guild_id))
        if since_day_utc is not None:
            clauses.append("day_utc >= ?")
            params.append(since_day_utc)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(int(limit))
        with self._lock:
            rows = self._conn.execute(
                f"""
                SELECT command_name, SUM(count) AS total
                FROM license_usage_daily
                {where}
                GROUP BY command_name
                ORDER BY total DESC, command_name ASC
                LIMIT ?
                """,
                params,
            ).fetchall()
        return [
            {"command_name": str(r["command_name"]), "count": int(r["total"])}
            for r in rows
        ]

    def get_license_usage_by_license(
        self, *, since_day_utc: str | None = None
    ) -> dict[str, int]:
        with self._lock:
            if since_day_utc is not None:
                rows = self._conn.execute(
                    "SELECT license_id, SUM(count) AS total FROM license_usage_daily WHERE day_utc >= ? GROUP BY license_id",
                    (since_day_utc,),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT license_id, SUM(count) AS total FROM license_usage_daily GROUP BY license_id"
                ).fetchall()
        return {str(r["license_id"]): int(r["total"]) for r in rows}

    def get_license_usage_by_guild(
        self,
        *,
        license_id: str | None = None,
        since_day_utc: str | None = None,
    ) -> dict[str, int]:
        clauses: list[str] = []
        params: list[Any] = []
        if license_id is not None:
            clauses.append("license_id = ?")
            params.append(license_id)
        if since_day_utc is not None:
            clauses.append("day_utc >= ?")
            params.append(since_day_utc)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._lock:
            rows = self._conn.execute(
                f"SELECT guild_id, SUM(count) AS total FROM license_usage_daily {where} GROUP BY guild_id",
                params,
            ).fetchall()
        return {str(r["guild_id"]): int(r["total"]) for r in rows}

    def add_license_audit(
        self,
        *,
        actor: str,
        action: str,
        license_id: str | None = None,
        guild_id: str | int | None = None,
        details: dict[str, Any] | None = None,
        now: float | None = None,
    ) -> None:
        ts = time.time() if now is None else now
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO license_audit_log (timestamp, actor, action, license_id, guild_id, details_json)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    ts,
                    str(actor),
                    str(action),
                    license_id,
                    str(guild_id) if guild_id is not None else None,
                    json.dumps(details or {}),
                ),
            )
            self._conn.commit()

    def list_license_audit(
        self,
        *,
        license_id: str | None = None,
        guild_id: str | int | None = None,
        action: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if license_id is not None:
            clauses.append("license_id = ?")
            params.append(license_id)
        if guild_id is not None:
            clauses.append("guild_id = ?")
            params.append(str(guild_id))
        if action is not None:
            clauses.append("action = ?")
            params.append(action)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(int(limit))
        with self._lock:
            rows = self._conn.execute(
                f"SELECT * FROM license_audit_log {where} ORDER BY timestamp DESC, id DESC LIMIT ?",
                params,
            ).fetchall()
        result: list[dict[str, Any]] = []
        for r in rows:
            try:
                details = json.loads(r["details_json"])
            except (TypeError, json.JSONDecodeError):
                details = {}
            result.append(
                {
                    "id": int(r["id"]),
                    "timestamp": float(r["timestamp"]),
                    "actor": str(r["actor"]),
                    "action": str(r["action"]),
                    "license_id": str(r["license_id"]) if r["license_id"] is not None else None,
                    "guild_id": str(r["guild_id"]) if r["guild_id"] is not None else None,
                    "details": details if isinstance(details, dict) else {},
                }
            )
        return result

    # ------------------------------------------------------------------
    # Pending Update Notice Drafts
    # ------------------------------------------------------------------

    @staticmethod
    def _row_to_update_draft(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": str(row["id"]),
            "title": str(row["title"]),
            "preview": str(row["preview"]),
            "action_required": str(row["action_required"]),
            "changelog_url": str(row["changelog_url"]),
            "default_scope": str(row["default_scope"]),
            "status": str(row["status"]),
            "created_by": str(row["created_by"]),
            "created_at": float(row["created_at"]),
            "published_at": float(row["published_at"]) if row["published_at"] is not None else None,
        }

    def create_update_draft(
        self,
        *,
        draft_id: str,
        title: str,
        preview: str,
        action_required: str = "",
        changelog_url: str = "",
        default_scope: str = "licensed",
        created_by: str = "agent",
        now: float | None = None,
    ) -> dict[str, Any]:
        ts = time.time() if now is None else now
        scope = default_scope if default_scope in ("licensed", "all") else "licensed"
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO update_notice_drafts (
                    id, title, preview, action_required, changelog_url,
                    default_scope, status, created_by, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, 'pending', ?, ?)
                """,
                (
                    draft_id,
                    title.strip()[:180],
                    preview.strip()[:3000],
                    action_required.strip()[:1000],
                    changelog_url.strip()[:500],
                    scope,
                    created_by.strip()[:80] or "agent",
                    ts,
                ),
            )
            self._conn.commit()
            row = self._conn.execute(
                "SELECT * FROM update_notice_drafts WHERE id = ?", (draft_id,)
            ).fetchone()
        assert row is not None
        return self._row_to_update_draft(row)

    def get_update_draft(self, draft_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM update_notice_drafts WHERE id = ?", (draft_id,)
            ).fetchone()
        return self._row_to_update_draft(row) if row is not None else None

    def list_update_drafts(
        self, *, status: str | None = "pending", limit: int = 25
    ) -> list[dict[str, Any]]:
        with self._lock:
            if status is not None:
                rows = self._conn.execute(
                    "SELECT * FROM update_notice_drafts WHERE status = ? ORDER BY created_at DESC LIMIT ?",
                    (status, int(limit)),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM update_notice_drafts ORDER BY created_at DESC LIMIT ?",
                    (int(limit),),
                ).fetchall()
        return [self._row_to_update_draft(r) for r in rows]

    def count_pending_update_drafts(self) -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) AS cnt FROM update_notice_drafts WHERE status = 'pending'"
            ).fetchone()
        return int(row["cnt"]) if row is not None else 0

    def is_update_dm_opted_out(self, user_id: int) -> bool:
        with self._lock:
            row = self._conn.execute(
                "SELECT 1 FROM update_dm_opt_outs WHERE user_id = ?",
                (str(user_id),),
            ).fetchone()
        return row is not None

    def set_update_dm_opt_out(self, user_id: int, opted_out: bool = True) -> None:
        with self._lock:
            if opted_out:
                self._conn.execute(
                    """
                    INSERT INTO update_dm_opt_outs (user_id, opted_out_at)
                    VALUES (?, ?)
                    ON CONFLICT(user_id) DO UPDATE SET opted_out_at = excluded.opted_out_at
                    """,
                    (str(user_id), time.time()),
                )
            else:
                self._conn.execute(
                    "DELETE FROM update_dm_opt_outs WHERE user_id = ?",
                    (str(user_id),),
                )
            self._conn.commit()

    def list_update_dm_opt_outs(self) -> set[int]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT user_id FROM update_dm_opt_outs"
            ).fetchall()
        out: set[int] = set()
        for r in rows:
            raw = str(r["user_id"])
            if raw.isdigit():
                out.add(int(raw))
        return out

    def update_draft_status(
        self,
        draft_id: str,
        status: str,
        *,
        title: str | None = None,
        preview: str | None = None,
        action_required: str | None = None,
        changelog_url: str | None = None,
        published_at: float | None = None,
    ) -> dict[str, Any] | None:
        with self._lock:
            existing = self._conn.execute(
                "SELECT * FROM update_notice_drafts WHERE id = ?", (draft_id,)
            ).fetchone()
            if existing is None:
                return None
            self._conn.execute(
                """
                UPDATE update_notice_drafts
                SET status = ?,
                    title = ?,
                    preview = ?,
                    action_required = ?,
                    changelog_url = ?,
                    published_at = ?
                WHERE id = ?
                """,
                (
                    status,
                    (title.strip()[:180] if title is not None else existing["title"]),
                    (preview.strip()[:3000] if preview is not None else existing["preview"]),
                    (
                        action_required.strip()[:1000]
                        if action_required is not None
                        else existing["action_required"]
                    ),
                    (
                        changelog_url.strip()[:500]
                        if changelog_url is not None
                        else existing["changelog_url"]
                    ),
                    published_at if published_at is not None else existing["published_at"],
                    draft_id,
                ),
            )
            self._conn.commit()
            row = self._conn.execute(
                "SELECT * FROM update_notice_drafts WHERE id = ?", (draft_id,)
            ).fetchone()
        return self._row_to_update_draft(row) if row is not None else None

    # ------------------------------------------------------------------
    # Staff Management (Infractions & Rank Changes)
    # ------------------------------------------------------------------

    @staticmethod
    def _row_to_infraction(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": int(row["id"]),
            "guild_id": int(row["guild_id"]),
            "case_number": int(row["case_number"]),
            "target_user_id": int(row["target_user_id"]),
            "issuer_user_id": int(row["issuer_user_id"]),
            "action_type": str(row["action_type"]),
            "reason": str(row["reason"]),
            "notes": str(row["notes"]) if row["notes"] is not None else None,
            "created_at": float(row["created_at"]),
            "voided": bool(row["voided"]),
            "voided_by": int(row["voided_by"]) if row["voided_by"] is not None else None,
            "void_reason": (
                str(row["void_reason"]) if row["void_reason"] is not None else None
            ),
            "voided_at": (
                float(row["voided_at"]) if row["voided_at"] is not None else None
            ),
        }

    def create_infraction(
        self,
        guild_id: int,
        target_user_id: int,
        issuer_user_id: int,
        action_type: str,
        reason: str,
        notes: str | None = None,
    ) -> dict[str, Any]:
        now = time.time()
        cleaned_notes = notes.strip() if isinstance(notes, str) else None
        if cleaned_notes == "":
            cleaned_notes = None
        with self._lock:
            case_row = self._conn.execute(
                "SELECT COALESCE(MAX(case_number), 0) + 1 AS next_case "
                "FROM staff_infractions WHERE guild_id = ?",
                (int(guild_id),),
            ).fetchone()
            case_number = int(case_row["next_case"]) if case_row is not None else 1
            cur = self._conn.execute(
                """
                INSERT INTO staff_infractions (
                    guild_id, case_number, target_user_id, issuer_user_id,
                    action_type, reason, notes, created_at,
                    voided, voided_by, void_reason, voided_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, NULL, NULL, NULL)
                """,
                (
                    int(guild_id),
                    case_number,
                    int(target_user_id),
                    int(issuer_user_id),
                    action_type.strip(),
                    reason.strip(),
                    cleaned_notes,
                    now,
                ),
            )
            self._conn.commit()
            row = self._conn.execute(
                "SELECT * FROM staff_infractions WHERE id = ?",
                (int(cur.lastrowid or 0),),
            ).fetchone()
        assert row is not None
        return self._row_to_infraction(row)

    def get_infraction(self, guild_id: int, case_number: int) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM staff_infractions WHERE guild_id = ? AND case_number = ?",
                (int(guild_id), int(case_number)),
            ).fetchone()
        return self._row_to_infraction(row) if row is not None else None

    def list_infractions(
        self,
        guild_id: int,
        target_user_id: int | None = None,
        include_voided: bool = True,
        limit: int = 25,
    ) -> list[dict[str, Any]]:
        clauses = ["guild_id = ?"]
        params: list[Any] = [int(guild_id)]
        if target_user_id is not None:
            clauses.append("target_user_id = ?")
            params.append(int(target_user_id))
        if not include_voided:
            clauses.append("voided = 0")
        safe_limit = max(1, int(limit))
        params.append(safe_limit)
        where_sql = " AND ".join(clauses)
        with self._lock:
            rows = self._conn.execute(
                f"""
                SELECT * FROM staff_infractions
                WHERE {where_sql}
                ORDER BY case_number DESC
                LIMIT ?
                """,
                params,
            ).fetchall()
        return [self._row_to_infraction(r) for r in rows]

    def void_infraction(
        self,
        guild_id: int,
        case_number: int,
        voided_by: int,
        void_reason: str | None = None,
    ) -> dict[str, Any] | None:
        now = time.time()
        cleaned_reason = void_reason.strip() if isinstance(void_reason, str) else None
        if cleaned_reason == "":
            cleaned_reason = None
        with self._lock:
            existing = self._conn.execute(
                "SELECT id FROM staff_infractions WHERE guild_id = ? AND case_number = ?",
                (int(guild_id), int(case_number)),
            ).fetchone()
            if existing is None:
                return None
            self._conn.execute(
                """
                UPDATE staff_infractions
                SET voided = 1, voided_by = ?, void_reason = ?, voided_at = ?
                WHERE guild_id = ? AND case_number = ?
                """,
                (
                    int(voided_by),
                    cleaned_reason,
                    now,
                    int(guild_id),
                    int(case_number),
                ),
            )
            self._conn.commit()
            row = self._conn.execute(
                "SELECT * FROM staff_infractions WHERE guild_id = ? AND case_number = ?",
                (int(guild_id), int(case_number)),
            ).fetchone()
        return self._row_to_infraction(row) if row is not None else None

    @staticmethod
    def _row_to_rank_change(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": int(row["id"]),
            "guild_id": int(row["guild_id"]),
            "case_number": int(row["case_number"]),
            "target_user_id": int(row["target_user_id"]),
            "issuer_user_id": int(row["issuer_user_id"]),
            "change_type": str(row["change_type"]),
            "old_role_id": (
                int(row["old_role_id"]) if row["old_role_id"] is not None else None
            ),
            "new_role_id": (
                int(row["new_role_id"]) if row["new_role_id"] is not None else None
            ),
            "reason": str(row["reason"]),
            "created_at": float(row["created_at"]),
        }

    def create_rank_change(
        self,
        guild_id: int,
        target_user_id: int,
        issuer_user_id: int,
        change_type: str,
        old_role_id: int | None,
        new_role_id: int | None,
        reason: str,
    ) -> dict[str, Any]:
        now = time.time()
        with self._lock:
            case_row = self._conn.execute(
                "SELECT COALESCE(MAX(case_number), 0) + 1 AS next_case "
                "FROM staff_rank_changes WHERE guild_id = ?",
                (int(guild_id),),
            ).fetchone()
            case_number = int(case_row["next_case"]) if case_row is not None else 1
            cur = self._conn.execute(
                """
                INSERT INTO staff_rank_changes (
                    guild_id, case_number, target_user_id, issuer_user_id,
                    change_type, old_role_id, new_role_id, reason, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    int(guild_id),
                    case_number,
                    int(target_user_id),
                    int(issuer_user_id),
                    change_type.strip(),
                    int(old_role_id) if old_role_id is not None else None,
                    int(new_role_id) if new_role_id is not None else None,
                    reason.strip(),
                    now,
                ),
            )
            self._conn.commit()
            row = self._conn.execute(
                "SELECT * FROM staff_rank_changes WHERE id = ?",
                (int(cur.lastrowid or 0),),
            ).fetchone()
        assert row is not None
        return self._row_to_rank_change(row)

    def list_rank_changes(
        self,
        guild_id: int,
        target_user_id: int | None = None,
        limit: int = 25,
    ) -> list[dict[str, Any]]:
        clauses = ["guild_id = ?"]
        params: list[Any] = [int(guild_id)]
        if target_user_id is not None:
            clauses.append("target_user_id = ?")
            params.append(int(target_user_id))
        safe_limit = max(1, int(limit))
        params.append(safe_limit)
        where_sql = " AND ".join(clauses)
        with self._lock:
            rows = self._conn.execute(
                f"""
                SELECT * FROM staff_rank_changes
                WHERE {where_sql}
                ORDER BY case_number DESC
                LIMIT ?
                """,
                params,
            ).fetchall()
        return [self._row_to_rank_change(r) for r in rows]

    # ------------------------------------------------------------------
    # Staff Leave of Absence (LOA)
    # ------------------------------------------------------------------

    @staticmethod
    def _row_to_loa(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": int(row["id"]),
            "guild_id": int(row["guild_id"]),
            "user_id": int(row["user_id"]),
            "username": str(row["username"]),
            "duration_text": str(row["duration_text"]),
            "reason": str(row["reason"]),
            "status": str(row["status"]),
            "reviewer_id": int(row["reviewer_id"]) if row["reviewer_id"] is not None else None,
            "review_note": str(row["review_note"]) if row["review_note"] is not None else None,
            "created_at": float(row["created_at"]),
            "reviewed_at": float(row["reviewed_at"]) if row["reviewed_at"] is not None else None,
        }

    def create_loa(
        self,
        guild_id: int,
        user_id: int,
        username: str,
        duration_text: str,
        reason: str,
    ) -> dict[str, Any]:
        now = time.time()
        with self._lock:
            cur = self._conn.execute(
                """
                INSERT INTO staff_loas (
                    guild_id, user_id, username, duration_text, reason, status, created_at
                ) VALUES (?, ?, ?, ?, ?, 'pending', ?)
                """,
                (
                    int(guild_id),
                    int(user_id),
                    username.strip()[:100],
                    duration_text.strip()[:120],
                    reason.strip()[:1000],
                    now,
                ),
            )
            self._conn.commit()
            row = self._conn.execute(
                "SELECT * FROM staff_loas WHERE id = ?", (int(cur.lastrowid or 0),)
            ).fetchone()
        assert row is not None
        return self._row_to_loa(row)

    def get_loa(self, loa_id: int) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM staff_loas WHERE id = ?", (int(loa_id),)
            ).fetchone()
        return self._row_to_loa(row) if row is not None else None

    def update_loa_status(
        self,
        loa_id: int,
        status: str,
        *,
        reviewer_id: int | None = None,
        review_note: str | None = None,
    ) -> dict[str, Any] | None:
        now = time.time()
        cleaned_note = review_note.strip()[:500] if isinstance(review_note, str) and review_note.strip() else None
        with self._lock:
            cur = self._conn.execute(
                """
                UPDATE staff_loas
                SET status = ?, reviewer_id = ?, review_note = ?, reviewed_at = ?
                WHERE id = ?
                """,
                (status.strip().lower(), reviewer_id, cleaned_note, now, int(loa_id)),
            )
            self._conn.commit()
            if cur.rowcount == 0:
                return None
            row = self._conn.execute(
                "SELECT * FROM staff_loas WHERE id = ?", (int(loa_id),)
            ).fetchone()
        return self._row_to_loa(row) if row is not None else None

    def list_loas(
        self,
        guild_id: int,
        *,
        status: str | None = None,
        user_id: int | None = None,
        limit: int = 25,
    ) -> list[dict[str, Any]]:
        clauses = ["guild_id = ?"]
        params: list[Any] = [int(guild_id)]
        if status:
            clauses.append("status = ?")
            params.append(status.strip().lower())
        if user_id is not None:
            clauses.append("user_id = ?")
            params.append(int(user_id))
        params.append(max(1, int(limit)))
        where_sql = " AND ".join(clauses)
        with self._lock:
            rows = self._conn.execute(
                f"SELECT * FROM staff_loas WHERE {where_sql} ORDER BY created_at DESC LIMIT ?",
                params,
            ).fetchall()
        return [self._row_to_loa(r) for r in rows]

    # ------------------------------------------------------------------
    # ER:LC BOLO / Watchlist
    # ------------------------------------------------------------------

    @staticmethod
    def _row_to_bolo(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": int(row["id"]),
            "guild_id": int(row["guild_id"]),
            "identifier": str(row["identifier"]),
            "reason": str(row["reason"]),
            "added_by": int(row["added_by"]),
            "created_at": float(row["created_at"]),
        }

    def add_bolo(
        self,
        guild_id: int,
        identifier: str,
        reason: str,
        added_by: int,
    ) -> dict[str, Any]:
        cleaned = identifier.strip()[:100]
        now = time.time()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO erlc_bolo_watchlist (
                    guild_id, identifier, identifier_lower, reason, added_by, created_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(guild_id, identifier_lower) DO UPDATE SET
                    identifier = excluded.identifier,
                    reason = excluded.reason,
                    added_by = excluded.added_by,
                    created_at = excluded.created_at
                """,
                (int(guild_id), cleaned, cleaned.lower(), reason.strip()[:500], int(added_by), now),
            )
            self._conn.commit()
            row = self._conn.execute(
                "SELECT * FROM erlc_bolo_watchlist WHERE guild_id = ? AND identifier_lower = ?",
                (int(guild_id), cleaned.lower()),
            ).fetchone()
        assert row is not None
        return self._row_to_bolo(row)

    def remove_bolo(self, guild_id: int, identifier: str) -> bool:
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM erlc_bolo_watchlist WHERE guild_id = ? AND identifier_lower = ?",
                (int(guild_id), identifier.strip().lower()),
            )
            self._conn.commit()
            return cur.rowcount > 0

    def list_bolos(self, guild_id: int, *, limit: int = 50) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM erlc_bolo_watchlist WHERE guild_id = ? ORDER BY created_at DESC LIMIT ?",
                (int(guild_id), max(1, int(limit))),
            ).fetchall()
        return [self._row_to_bolo(r) for r in rows]

    def find_matching_bolos(self, guild_id: int, raw_player: str) -> list[dict[str, Any]]:
        """Match a raw ER:LC player string ('Name:12345' or 'Name') against guild BOLOs."""
        cleaned = raw_player.strip()
        if not cleaned:
            return []
        candidates = {cleaned.lower()}
        if ":" in cleaned:
            name, uid = cleaned.rsplit(":", 1)
            if name.strip():
                candidates.add(name.strip().lower())
            if uid.strip():
                candidates.add(uid.strip().lower())
        placeholders = ",".join("?" for _ in candidates)
        with self._lock:
            rows = self._conn.execute(
                f"SELECT * FROM erlc_bolo_watchlist WHERE guild_id = ? AND identifier_lower IN ({placeholders})",
                [int(guild_id), *sorted(candidates)],
            ).fetchall()
        return [self._row_to_bolo(r) for r in rows]

    # ------------------------------------------------------------------
    # Roblox <-> Discord Account Links
    # ------------------------------------------------------------------

    def set_roblox_link(
        self,
        discord_user_id: int,
        roblox_user_id: int,
        roblox_username: str,
    ) -> dict[str, Any]:
        now = time.time()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO roblox_links (discord_user_id, roblox_user_id, roblox_username, verified_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(discord_user_id) DO UPDATE SET
                    roblox_user_id = excluded.roblox_user_id,
                    roblox_username = excluded.roblox_username,
                    verified_at = excluded.verified_at
                """,
                (int(discord_user_id), int(roblox_user_id), roblox_username.strip()[:64], now),
            )
            self._conn.commit()
        return {
            "discord_user_id": int(discord_user_id),
            "roblox_user_id": int(roblox_user_id),
            "roblox_username": roblox_username.strip()[:64],
            "verified_at": now,
        }

    def get_roblox_link(self, discord_user_id: int) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM roblox_links WHERE discord_user_id = ?",
                (int(discord_user_id),),
            ).fetchone()
        if row is None:
            return None
        return {
            "discord_user_id": int(row["discord_user_id"]),
            "roblox_user_id": int(row["roblox_user_id"]),
            "roblox_username": str(row["roblox_username"]),
            "verified_at": float(row["verified_at"]),
        }

    def get_roblox_link_by_roblox(self, roblox_user_id: int) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM roblox_links WHERE roblox_user_id = ?",
                (int(roblox_user_id),),
            ).fetchone()
        if row is None:
            return None
        return {
            "discord_user_id": int(row["discord_user_id"]),
            "roblox_user_id": int(row["roblox_user_id"]),
            "roblox_username": str(row["roblox_username"]),
            "verified_at": float(row["verified_at"]),
        }

    def delete_roblox_link(self, discord_user_id: int) -> bool:
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM roblox_links WHERE discord_user_id = ?",
                (int(discord_user_id),),
            )
            self._conn.commit()
            return cur.rowcount > 0

    # ------------------------------------------------------------------
    # Ticket Blacklist
    # ------------------------------------------------------------------

    def add_ticket_blacklist(
        self,
        guild_id: int,
        user_id: int,
        added_by: int,
        *,
        reason: str | None = None,
    ) -> dict[str, Any]:
        now = time.time()
        cleaned = reason.strip()[:500] if isinstance(reason, str) and reason.strip() else None
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO ticket_blacklist (guild_id, user_id, reason, added_by, created_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(guild_id, user_id) DO UPDATE SET
                    reason = excluded.reason,
                    added_by = excluded.added_by,
                    created_at = excluded.created_at
                """,
                (int(guild_id), int(user_id), cleaned, int(added_by), now),
            )
            self._conn.commit()
        return {
            "guild_id": int(guild_id),
            "user_id": int(user_id),
            "reason": cleaned,
            "added_by": int(added_by),
            "created_at": now,
        }

    def remove_ticket_blacklist(self, guild_id: int, user_id: int) -> bool:
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM ticket_blacklist WHERE guild_id = ? AND user_id = ?",
                (int(guild_id), int(user_id)),
            )
            self._conn.commit()
            return cur.rowcount > 0

    def get_ticket_blacklist_entry(
        self, guild_id: int, user_id: int
    ) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM ticket_blacklist WHERE guild_id = ? AND user_id = ?",
                (int(guild_id), int(user_id)),
            ).fetchone()
        if row is None:
            return None
        return {
            "guild_id": int(row["guild_id"]),
            "user_id": int(row["user_id"]),
            "reason": str(row["reason"]) if row["reason"] is not None else None,
            "added_by": int(row["added_by"]),
            "created_at": float(row["created_at"]),
        }

    def list_ticket_blacklist(self, guild_id: int) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM ticket_blacklist WHERE guild_id = ? ORDER BY created_at DESC",
                (int(guild_id),),
            ).fetchall()
        return [
            {
                "guild_id": int(r["guild_id"]),
                "user_id": int(r["user_id"]),
                "reason": str(r["reason"]) if r["reason"] is not None else None,
                "added_by": int(r["added_by"]),
                "created_at": float(r["created_at"]),
            }
            for r in rows
        ]

    # ------------------------------------------------------------------
    # Saved Server Music Playlists
    # ------------------------------------------------------------------

    def save_playlist(
        self,
        guild_id: int,
        name: str,
        created_by: int,
        tracks: list[dict[str, Any]],
    ) -> dict[str, Any]:
        now = time.time()
        cleaned = name.strip()[:80]
        encoded = json.dumps(tracks[:100])
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO saved_playlists (
                    guild_id, name, name_lower, created_by, tracks_json, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(guild_id, name_lower) DO UPDATE SET
                    name = excluded.name,
                    created_by = excluded.created_by,
                    tracks_json = excluded.tracks_json,
                    updated_at = excluded.updated_at
                """,
                (int(guild_id), cleaned, cleaned.lower(), int(created_by), encoded, now, now),
            )
            self._conn.commit()
        return {
            "guild_id": int(guild_id),
            "name": cleaned,
            "created_by": int(created_by),
            "tracks": tracks[:100],
            "updated_at": now,
        }

    def get_playlist(self, guild_id: int, name: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM saved_playlists WHERE guild_id = ? AND name_lower = ?",
                (int(guild_id), name.strip().lower()),
            ).fetchone()
        if row is None:
            return None
        try:
            tracks = json.loads(row["tracks_json"])
        except (TypeError, json.JSONDecodeError):
            tracks = []
        return {
            "id": int(row["id"]),
            "guild_id": int(row["guild_id"]),
            "name": str(row["name"]),
            "created_by": int(row["created_by"]),
            "tracks": tracks if isinstance(tracks, list) else [],
            "created_at": float(row["created_at"]),
            "updated_at": float(row["updated_at"]),
        }

    def list_playlists(self, guild_id: int) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM saved_playlists WHERE guild_id = ? ORDER BY updated_at DESC",
                (int(guild_id),),
            ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            try:
                tracks = json.loads(r["tracks_json"])
            except (TypeError, json.JSONDecodeError):
                tracks = []
            out.append(
                {
                    "id": int(r["id"]),
                    "guild_id": int(r["guild_id"]),
                    "name": str(r["name"]),
                    "created_by": int(r["created_by"]),
                    "track_count": len(tracks) if isinstance(tracks, list) else 0,
                    "updated_at": float(r["updated_at"]),
                }
            )
        return out

    def delete_playlist(self, guild_id: int, name: str) -> bool:
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM saved_playlists WHERE guild_id = ? AND name_lower = ?",
                (int(guild_id), name.strip().lower()),
            )
            self._conn.commit()
            return cur.rowcount > 0

    # ------------------------------------------------------------------
    # Session Host History
    # ------------------------------------------------------------------

    def record_session_event(
        self,
        guild_id: int,
        event_type: str,
        host_id: int,
        *,
        cohost_id: int | None = None,
    ) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO session_history (guild_id, event_type, host_id, cohost_id, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (int(guild_id), event_type.strip().lower(), int(host_id), cohost_id, time.time()),
            )
            self._conn.commit()

    def get_session_host_stats(
        self, guild_id: int, *, since_ts: float | None = None, limit: int = 15
    ) -> list[dict[str, Any]]:
        with self._lock:
            if since_ts is not None:
                rows = self._conn.execute(
                    """
                    SELECT host_id, COUNT(*) AS hosted_count
                    FROM session_history
                    WHERE guild_id = ? AND event_type = 'start' AND created_at >= ?
                    GROUP BY host_id
                    ORDER BY hosted_count DESC
                    LIMIT ?
                    """,
                    (int(guild_id), since_ts, max(1, int(limit))),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    """
                    SELECT host_id, COUNT(*) AS hosted_count
                    FROM session_history
                    WHERE guild_id = ? AND event_type = 'start'
                    GROUP BY host_id
                    ORDER BY hosted_count DESC
                    LIMIT ?
                    """,
                    (int(guild_id), max(1, int(limit))),
                ).fetchall()
        return [
            {"host_id": int(r["host_id"]), "hosted_count": int(r["hosted_count"])}
            for r in rows
        ]

    # ------------------------------------------------------------------
    # Async offload convenience
    # ------------------------------------------------------------------

    async def run(self, fn: Any, *args: Any, **kwargs: Any) -> Any:
        return await asyncio.to_thread(fn, *args, **kwargs)
