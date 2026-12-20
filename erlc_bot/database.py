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


class BotDatabase:
    """Thread-safe SQLite database wrapper with async offload helpers."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = threading.RLock()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self.path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute("PRAGMA synchronous=NORMAL;")
            self._init_schema()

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
                search_text TEXT NOT NULL DEFAULT ''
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
                note TEXT NULL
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
            """
        )
        self._conn.commit()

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
    ) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO transcript_index (
                    transcript_id, guild_id, guild_name, channel_id, channel_name,
                    category_key, category_label, category_emoji,
                    owner_id, owner_name, closed_by_id, closed_by_name,
                    close_reason, message_count, created_at, closed_at, search_text
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                    search_text = excluded.search_text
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
                    search_text[:20000],
                ),
            )
            self._conn.commit()

    def indexed_transcript_ids(self) -> set[str]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT transcript_id FROM transcript_index"
            ).fetchall()
        return {str(r["transcript_id"]) for r in rows}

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
            like_pattern = f"%{search_query.strip().lower()}%"
            clauses.append(
                "(LOWER(channel_name) LIKE ? OR LOWER(owner_name) LIKE ? "
                "OR LOWER(closed_by_name) LIKE ? OR LOWER(COALESCE(close_reason, '')) LIKE ? "
                "OR LOWER(search_text) LIKE ?)"
            )
            params.extend([like_pattern] * 5)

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
                       close_reason, message_count, created_at, closed_at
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
            )
            for r in rows
        ]
        return items, total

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
                INSERT INTO staff_shifts (guild_id, user_id, username, started_at, ended_at, duration_seconds, note)
                VALUES (?, ?, ?, ?, NULL, 0, ?)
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
        )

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
            duration = max(0.0, ts - float(row["started_at"]))
            combined_note = row["note"]
            if end_note:
                combined_note = f"{combined_note} | {end_note}" if combined_note else end_note
            self._conn.execute(
                """
                UPDATE staff_shifts
                SET ended_at = ?, duration_seconds = ?, note = ?
                WHERE id = ?
                """,
                (ts, duration, combined_note, int(row["id"])),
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
            )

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
        return ShiftRecord(
            id=int(row["id"]),
            guild_id=int(row["guild_id"]),
            user_id=int(row["user_id"]),
            username=str(row["username"]),
            started_at=float(row["started_at"]),
            ended_at=float(row["ended_at"]) if row["ended_at"] is not None else None,
            duration_seconds=float(row["duration_seconds"]),
            note=row["note"],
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
    # Async offload convenience
    # ------------------------------------------------------------------

    async def run(self, fn: Any, *args: Any, **kwargs: Any) -> Any:
        return await asyncio.to_thread(fn, *args, **kwargs)
