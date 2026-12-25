"""Staff Operations Upgrades: Staff Applications, Unified Staff Profile,
Weekly Auto-Quota Digest, and Infraction Expiry & Strike Escalation.
"""

from __future__ import annotations

import hmac
import html
import json
import logging
import re
import sqlite3
import time
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

import discord
from aiohttp import web
from discord import app_commands, ui

from erlc_bot.config import GuildConfig, guild_embed_colour, resolve_embed_colour
from erlc_bot.emojis import em
from erlc_bot.permissions import is_erlc_admin, is_erlc_mod
from erlc_bot.staff_management import is_staff_mod_manager
from erlc_bot.staff_shifts import (
    DEFAULT_SHIFT_QUOTA_MINUTES,
    QUOTA_WINDOW_SECONDS,
    format_duration_human,
)
from erlc_bot.transcripts import get_dashboard_base_url
from erlc_bot.utils import (
    is_bot_owner,
    resolve_log_channel,
    resolve_text_channel,
    safe_http_url,
)

if TYPE_CHECKING:
    from erlc_bot.dashboard import DashboardSession, TicketDashboardServer
    from erlc_bot.database import BotDatabase
    from erlc_bot.main import ErlcBot

logger = logging.getLogger(__name__)

# Colours
APP_PENDING_COLOUR = discord.Colour.from_rgb(88, 101, 242)
APP_INTERVIEW_COLOUR = discord.Colour.from_rgb(241, 196, 15)
APP_ACCEPTED_COLOUR = discord.Colour.from_rgb(46, 204, 113)
APP_DENIED_COLOUR = discord.Colour.from_rgb(237, 66, 69)
ESCALATION_ALERT_COLOUR = discord.Colour.from_rgb(231, 76, 60)

APP_STATUS_COLOURS: dict[str, discord.Colour] = {
    "pending": APP_PENDING_COLOUR,
    "interview": APP_INTERVIEW_COLOUR,
    "accepted": APP_ACCEPTED_COLOUR,
    "denied": APP_DENIED_COLOUR,
}

APP_STATUS_BADGES: dict[str, str] = {
    "pending": "⏳ Pending Review",
    "interview": "💬 Interview Stage",
    "accepted": "✅ Accepted",
    "denied": "❌ Denied",
}

MAX_QUESTIONS_PER_FORM = 20
MAX_MODAL_QUESTIONS = 5
MAX_ANSWER_LENGTH = 1000
MAX_REVIEW_NOTE_LENGTH = 500
DEFAULT_LOA_DURATION_SECONDS = 7 * 24 * 60 * 60

_DURATION_TOKEN_RE = re.compile(
    r"(\d+(?:\.\d+)?)\s*(months?|mos?|weeks?|wks?|w|days?|d|hours?|hrs?|h)\b",
    re.IGNORECASE,
)
_ISO_DATE_RE = re.compile(r"\b(\d{4}-\d{2}-\d{2})\b")

__all__ = [
    "APP_ACCEPTED_COLOUR",
    "APP_DENIED_COLOUR",
    "APP_INTERVIEW_COLOUR",
    "APP_PENDING_COLOUR",
    "ApplicationDecisionModal",
    "ApplicationReviewActionButton",
    "ApplicationReviewView",
    "ApplicationSubmitModal",
    "ESCALATION_ALERT_COLOUR",
    "STAFF_OPS_DYNAMIC_ITEMS",
    "StaffOpsStore",
    "attach_shift_digest_command",
    "attach_staff_profile_command",
    "build_application_review_embed",
    "build_application_review_view",
    "build_applications_group",
    "build_apply_command",
    "build_staff_profile_embed",
    "build_weekly_quota_digest_embed",
    "count_active_infractions",
    "create_infraction_with_expiry",
    "ensure_infraction_expiry_column",
    "estimate_loa_end_ts",
    "get_staff_ops_store",
    "init_staff_ops_tables",
    "is_infraction_active",
    "is_loa_overlapping_window",
    "iso_week_key",
    "list_active_infractions",
    "maybe_post_strike_escalation",
    "post_application_review_card",
    "register_staff_apps_commands",
    "register_staff_apps_routes",
    "run_manual_quota_digest",
    "run_weekly_quota_digest_tick",
]


# ----------------------------------------------------------------------
# Internal formatting & permission helpers
# ----------------------------------------------------------------------


def _truncate(text: str, limit: int) -> str:
    cleaned = text.strip()
    if len(cleaned) <= limit:
        return cleaned
    return f"{cleaned[: max(1, limit - 3)].rstrip()}..."


def _format_joined_lines(lines: list[str], *, limit: int = 1024) -> str:
    if not lines:
        return "None"
    kept: list[str] = []
    total = 0
    for idx, line in enumerate(lines):
        remaining = len(lines) - idx
        suffix = f"\n...and {remaining} more"
        add_len = len(line) + (1 if kept else 0)
        if total + add_len > limit:
            if not kept:
                return _truncate(line, limit)
            if total + len(suffix) <= limit:
                kept.append(f"...and {remaining} more")
            else:
                while (
                    kept
                    and sum(len(x) for x in kept) + len(kept) + len(suffix) > limit
                ):
                    kept.pop()
                    remaining += 1
                    suffix = f"\n...and {remaining} more"
                if kept:
                    kept.append(f"...and {remaining} more")
                else:
                    return _truncate(line, limit)
            break
        kept.append(line)
        total += add_len
    return "\n".join(kept)


def _is_voided_record(record: dict[str, Any]) -> bool:
    if bool(record.get("voided")):
        return True
    if record.get("voided_at") is not None:
        return True
    if record.get("voided_by") is not None:
        return True
    return False


def _can_review_applications(
    member: object, config: GuildConfig | None, bot: Any = None
) -> bool:
    if is_staff_mod_manager(member, config, bot=bot):
        return True
    if is_erlc_admin(member, config, bot=bot):
        return True
    return False


def _is_any_staff(
    member: object, config: GuildConfig | None, bot: Any = None
) -> bool:
    if is_staff_mod_manager(member, config, bot=bot):
        return True
    if is_erlc_mod(member, config, bot=bot):
        return True
    if config is not None and isinstance(member, discord.Member):
        return bool(config.is_authorized(member))
    return False


def _resolve_avatar_url(user: object) -> str | None:
    avatar = getattr(user, "display_avatar", None)
    url = getattr(avatar, "url", None)
    if url:
        return safe_http_url(str(url))
    return None


def _resolve_guild_icon_url(guild: discord.Guild | None) -> str | None:
    if guild is None:
        return None
    icon = getattr(guild, "icon", None)
    url = getattr(icon, "url", None)
    if url:
        return safe_http_url(str(url))
    return None


def _parse_int_id(value: object) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    if isinstance(value, str):
        cleaned = value.strip()
        if cleaned.isdigit():
            return int(cleaned)
    return None


def _extract_id_set(value: object) -> set[int]:
    if not isinstance(value, (list, tuple, set, frozenset)):
        return set()
    return {
        item for item in value if isinstance(item, int) and not isinstance(item, bool)
    }


def _member_role_ids(member: object) -> set[int]:
    roles = getattr(member, "roles", None)
    if not isinstance(roles, (list, tuple, set)):
        return set()
    out: set[int] = set()
    for role in roles:
        rid = getattr(role, "id", None)
        if isinstance(rid, int) and not isinstance(rid, bool):
            out.add(rid)
    return out


# ----------------------------------------------------------------------
# 1. SQLite Schema & Store
# ----------------------------------------------------------------------


def ensure_infraction_expiry_column(conn: sqlite3.Connection) -> bool:
    """Idempotently add ``expires_at REAL`` to ``staff_infractions`` if missing.

    Returns ``True`` if the column was added, ``False`` if it already existed
    or the ``staff_infractions`` table does not exist yet.
    """
    rows = conn.execute("PRAGMA table_info(staff_infractions)").fetchall()
    if not rows:
        return False
    col_names = {
        str(r["name"]) if isinstance(r, sqlite3.Row) else str(r[1]) for r in rows
    }
    if "expires_at" in col_names:
        return False
    conn.execute("ALTER TABLE staff_infractions ADD COLUMN expires_at REAL")
    conn.commit()
    return True


def init_staff_ops_tables(conn: sqlite3.Connection) -> None:
    """Create Staff Operations tables and run idempotent column migrations."""
    ensure_infraction_expiry_column(conn)
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS app_forms (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            guild_id TEXT NOT NULL,
            name TEXT NOT NULL,
            description TEXT NOT NULL DEFAULT '',
            questions_json TEXT NOT NULL,
            review_channel_id TEXT,
            accepted_role_id TEXT,
            enabled INTEGER NOT NULL DEFAULT 1,
            created_at REAL NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_app_forms_guild
            ON app_forms(guild_id, enabled);

        CREATE TABLE IF NOT EXISTS app_submissions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            guild_id TEXT NOT NULL,
            form_id INTEGER NOT NULL,
            user_id TEXT NOT NULL,
            username TEXT NOT NULL,
            answers_json TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            reviewer_id TEXT,
            review_note TEXT NOT NULL DEFAULT '',
            message_id TEXT,
            channel_id TEXT,
            created_at REAL NOT NULL,
            reviewed_at REAL
        );
        CREATE INDEX IF NOT EXISTS idx_app_submissions_guild
            ON app_submissions(guild_id, status, created_at DESC);
        CREATE INDEX IF NOT EXISTS idx_app_submissions_form
            ON app_submissions(form_id, created_at DESC);

        CREATE TABLE IF NOT EXISTS staff_feedback_records (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            guild_id TEXT NOT NULL,
            staff_id TEXT NOT NULL,
            reviewer_id TEXT NOT NULL,
            rating INTEGER NOT NULL,
            review TEXT NOT NULL DEFAULT '',
            created_at REAL NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_staff_feedback_guild_staff
            ON staff_feedback_records(guild_id, staff_id, created_at DESC);

        CREATE TABLE IF NOT EXISTS quota_digest_runs (
            guild_id TEXT NOT NULL,
            week_key TEXT NOT NULL,
            sent_at REAL NOT NULL,
            PRIMARY KEY (guild_id, week_key)
        );
        """
    )
    conn.commit()


class StaffOpsStore:
    """SQLite persistence helper for Staff Applications, Feedback records, and Quota Digests."""

    def __init__(self, db: BotDatabase) -> None:
        self.db = db
        self._conn = db._conn
        self._lock = db._lock
        with self._lock:
            init_staff_ops_tables(self._conn)

    @staticmethod
    def _row_to_form(row: sqlite3.Row) -> dict[str, Any]:
        try:
            raw_questions = json.loads(row["questions_json"])
        except (TypeError, json.JSONDecodeError):
            raw_questions = []
        questions = (
            [str(q).strip() for q in raw_questions if str(q).strip()]
            if isinstance(raw_questions, list)
            else []
        )
        return {
            "id": int(row["id"]),
            "guild_id": str(row["guild_id"]),
            "name": str(row["name"]),
            "description": str(row["description"] or ""),
            "questions": questions,
            "review_channel_id": (
                str(row["review_channel_id"])
                if row["review_channel_id"] is not None
                else None
            ),
            "accepted_role_id": (
                str(row["accepted_role_id"])
                if row["accepted_role_id"] is not None
                else None
            ),
            "enabled": bool(row["enabled"]),
            "created_at": float(row["created_at"]),
        }

    @staticmethod
    def _row_to_submission(row: sqlite3.Row) -> dict[str, Any]:
        try:
            answers = json.loads(row["answers_json"])
        except (TypeError, json.JSONDecodeError):
            answers = []
        return {
            "id": int(row["id"]),
            "guild_id": str(row["guild_id"]),
            "form_id": int(row["form_id"]),
            "user_id": str(row["user_id"]),
            "username": str(row["username"]),
            "answers": answers if isinstance(answers, (list, dict)) else [],
            "status": str(row["status"] or "pending"),
            "reviewer_id": (
                str(row["reviewer_id"]) if row["reviewer_id"] is not None else None
            ),
            "review_note": str(row["review_note"] or ""),
            "message_id": (
                str(row["message_id"]) if row["message_id"] is not None else None
            ),
            "channel_id": (
                str(row["channel_id"]) if row["channel_id"] is not None else None
            ),
            "created_at": float(row["created_at"]),
            "reviewed_at": (
                float(row["reviewed_at"]) if row["reviewed_at"] is not None else None
            ),
        }

    @staticmethod
    def _row_to_feedback(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": int(row["id"]),
            "guild_id": str(row["guild_id"]),
            "staff_id": str(row["staff_id"]),
            "reviewer_id": str(row["reviewer_id"]),
            "rating": int(row["rating"]),
            "review": str(row["review"] or ""),
            "created_at": float(row["created_at"]),
        }

    # --- Forms ---

    def create_form(
        self,
        guild_id: int | str,
        name: str,
        questions: list[str],
        *,
        description: str = "",
        review_channel_id: int | str | None = None,
        accepted_role_id: int | str | None = None,
        enabled: bool = True,
        now: float | None = None,
    ) -> dict[str, Any]:
        cleaned_name = name.strip()[:100]
        if not cleaned_name:
            raise ValueError("Application form name cannot be empty.")
        cleaned_questions = [
            str(q).strip()[:250]
            for q in questions
            if isinstance(q, str) and q.strip()
        ][:MAX_QUESTIONS_PER_FORM]
        if not cleaned_questions:
            raise ValueError("At least one question is required.")
        ts = time.time() if now is None else float(now)
        rev_ch = str(review_channel_id).strip() if review_channel_id is not None else None
        if rev_ch == "":
            rev_ch = None
        acc_role = str(accepted_role_id).strip() if accepted_role_id is not None else None
        if acc_role == "":
            acc_role = None

        with self._lock:
            cur = self._conn.execute(
                """
                INSERT INTO app_forms (
                    guild_id, name, description, questions_json,
                    review_channel_id, accepted_role_id, enabled, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    str(guild_id),
                    cleaned_name,
                    description.strip()[:500],
                    json.dumps(cleaned_questions),
                    rev_ch,
                    acc_role,
                    1 if enabled else 0,
                    ts,
                ),
            )
            self._conn.commit()
            row = self._conn.execute(
                "SELECT * FROM app_forms WHERE id = ?",
                (int(cur.lastrowid or 0),),
            ).fetchone()
        assert row is not None
        return self._row_to_form(row)

    def get_form(self, form_id: int) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM app_forms WHERE id = ?", (int(form_id),)
            ).fetchone()
        return self._row_to_form(row) if row is not None else None

    def list_forms(
        self, guild_id: int | str, *, enabled_only: bool = False
    ) -> list[dict[str, Any]]:
        with self._lock:
            if enabled_only:
                rows = self._conn.execute(
                    "SELECT * FROM app_forms WHERE guild_id = ? AND enabled = 1 ORDER BY id ASC",
                    (str(guild_id),),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM app_forms WHERE guild_id = ? ORDER BY id ASC",
                    (str(guild_id),),
                ).fetchall()
        return [self._row_to_form(r) for r in rows]

    def toggle_form(
        self,
        guild_id: int | str,
        form_id: int,
        *,
        enabled: bool | None = None,
    ) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM app_forms WHERE id = ? AND guild_id = ?",
                (int(form_id), str(guild_id)),
            ).fetchone()
            if row is None:
                return None
            new_enabled = (not bool(row["enabled"])) if enabled is None else bool(enabled)
            self._conn.execute(
                "UPDATE app_forms SET enabled = ? WHERE id = ? AND guild_id = ?",
                (1 if new_enabled else 0, int(form_id), str(guild_id)),
            )
            self._conn.commit()
            updated = self._conn.execute(
                "SELECT * FROM app_forms WHERE id = ?", (int(form_id),)
            ).fetchone()
        return self._row_to_form(updated) if updated is not None else None

    def delete_form(self, guild_id: int | str, form_id: int) -> bool:
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM app_forms WHERE id = ? AND guild_id = ?",
                (int(form_id), str(guild_id)),
            )
            self._conn.commit()
            return cur.rowcount > 0

    # --- Submissions ---

    def create_submission(
        self,
        guild_id: int | str,
        form_id: int,
        user_id: int | str,
        username: str,
        answers: list[dict[str, str]] | dict[str, str],
        *,
        message_id: int | str | None = None,
        channel_id: int | str | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        ts = time.time() if now is None else float(now)
        with self._lock:
            cur = self._conn.execute(
                """
                INSERT INTO app_submissions (
                    guild_id, form_id, user_id, username, answers_json,
                    status, reviewer_id, review_note, message_id, channel_id,
                    created_at, reviewed_at
                ) VALUES (?, ?, ?, ?, ?, 'pending', NULL, '', ?, ?, ?, NULL)
                """,
                (
                    str(guild_id),
                    int(form_id),
                    str(user_id),
                    username.strip()[:100] or str(user_id),
                    json.dumps(answers),
                    str(message_id) if message_id is not None else None,
                    str(channel_id) if channel_id is not None else None,
                    ts,
                ),
            )
            self._conn.commit()
            row = self._conn.execute(
                "SELECT * FROM app_submissions WHERE id = ?",
                (int(cur.lastrowid or 0),),
            ).fetchone()
        assert row is not None
        return self._row_to_submission(row)

    def get_submission(self, submission_id: int) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM app_submissions WHERE id = ?", (int(submission_id),)
            ).fetchone()
        return self._row_to_submission(row) if row is not None else None

    def list_submissions(
        self,
        guild_id: int | str,
        *,
        form_id: int | None = None,
        status: str | None = None,
        user_id: int | str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        clauses = ["guild_id = ?"]
        params: list[Any] = [str(guild_id)]
        if form_id is not None:
            clauses.append("form_id = ?")
            params.append(int(form_id))
        if status:
            clauses.append("status = ?")
            params.append(status.strip().lower())
        if user_id is not None:
            clauses.append("user_id = ?")
            params.append(str(user_id))
        params.append(max(1, min(int(limit), 200)))
        where_sql = " AND ".join(clauses)
        with self._lock:
            rows = self._conn.execute(
                f"SELECT * FROM app_submissions WHERE {where_sql} ORDER BY created_at DESC LIMIT ?",
                params,
            ).fetchall()
        return [self._row_to_submission(r) for r in rows]

    def set_submission_message(
        self,
        submission_id: int,
        *,
        channel_id: int | str | None,
        message_id: int | str | None,
    ) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE app_submissions SET channel_id = ?, message_id = ? WHERE id = ?",
                (
                    str(channel_id) if channel_id is not None else None,
                    str(message_id) if message_id is not None else None,
                    int(submission_id),
                ),
            )
            self._conn.commit()

    def update_submission_status(
        self,
        submission_id: int,
        status: str,
        *,
        reviewer_id: int | str | None = None,
        review_note: str = "",
        now: float | None = None,
    ) -> dict[str, Any] | None:
        cleaned_status = status.strip().lower()
        if cleaned_status not in APP_STATUS_BADGES:
            raise ValueError(f"Unsupported application status: {status}")
        ts = time.time() if now is None else float(now)
        with self._lock:
            cur = self._conn.execute(
                """
                UPDATE app_submissions
                SET status = ?, reviewer_id = ?, review_note = ?, reviewed_at = ?
                WHERE id = ?
                """,
                (
                    cleaned_status,
                    str(reviewer_id) if reviewer_id is not None else None,
                    review_note.strip()[:MAX_REVIEW_NOTE_LENGTH],
                    ts,
                    int(submission_id),
                ),
            )
            self._conn.commit()
            if cur.rowcount == 0:
                return None
            row = self._conn.execute(
                "SELECT * FROM app_submissions WHERE id = ?", (int(submission_id),)
            ).fetchone()
        return self._row_to_submission(row) if row is not None else None

    # --- Staff Feedback Records ---

    def record_staff_feedback(
        self,
        guild_id: int | str,
        staff_id: int | str,
        reviewer_id: int | str,
        rating: int,
        review: str = "",
        *,
        now: float | None = None,
    ) -> dict[str, Any]:
        clamped = max(1, min(5, int(rating)))
        ts = time.time() if now is None else float(now)
        with self._lock:
            cur = self._conn.execute(
                """
                INSERT INTO staff_feedback_records (
                    guild_id, staff_id, reviewer_id, rating, review, created_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    str(guild_id),
                    str(staff_id),
                    str(reviewer_id),
                    clamped,
                    (review or "").strip()[:2000],
                    ts,
                ),
            )
            self._conn.commit()
            row = self._conn.execute(
                "SELECT * FROM staff_feedback_records WHERE id = ?",
                (int(cur.lastrowid or 0),),
            ).fetchone()
        assert row is not None
        return self._row_to_feedback(row)

    def get_staff_feedback_summary(
        self,
        guild_id: int | str,
        staff_id: int | str,
        *,
        since_ts: float | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            if since_ts is not None:
                agg = self._conn.execute(
                    """
                    SELECT COUNT(*) AS cnt, AVG(rating) AS avg_rating
                    FROM staff_feedback_records
                    WHERE guild_id = ? AND staff_id = ? AND created_at >= ?
                    """,
                    (str(guild_id), str(staff_id), float(since_ts)),
                ).fetchone()
                rows = self._conn.execute(
                    """
                    SELECT * FROM staff_feedback_records
                    WHERE guild_id = ? AND staff_id = ? AND created_at >= ?
                    ORDER BY created_at DESC LIMIT 5
                    """,
                    (str(guild_id), str(staff_id), float(since_ts)),
                ).fetchall()
            else:
                agg = self._conn.execute(
                    """
                    SELECT COUNT(*) AS cnt, AVG(rating) AS avg_rating
                    FROM staff_feedback_records
                    WHERE guild_id = ? AND staff_id = ?
                    """,
                    (str(guild_id), str(staff_id)),
                ).fetchone()
                rows = self._conn.execute(
                    """
                    SELECT * FROM staff_feedback_records
                    WHERE guild_id = ? AND staff_id = ?
                    ORDER BY created_at DESC LIMIT 5
                    """,
                    (str(guild_id), str(staff_id)),
                ).fetchall()
        count = int(agg["cnt"]) if agg is not None else 0
        avg_rating = (
            round(float(agg["avg_rating"]), 2)
            if agg is not None and agg["avg_rating"] is not None
            else None
        )
        return {
            "count": count,
            "avg_rating": avg_rating,
            "recent": [self._row_to_feedback(r) for r in rows],
        }

    def get_guild_feedback_summary(
        self, guild_id: int | str, *, since_ts: float | None = None
    ) -> dict[str, Any]:
        with self._lock:
            if since_ts is not None:
                row = self._conn.execute(
                    """
                    SELECT COUNT(*) AS cnt, AVG(rating) AS avg_rating
                    FROM staff_feedback_records
                    WHERE guild_id = ? AND created_at >= ?
                    """,
                    (str(guild_id), float(since_ts)),
                ).fetchone()
            else:
                row = self._conn.execute(
                    """
                    SELECT COUNT(*) AS cnt, AVG(rating) AS avg_rating
                    FROM staff_feedback_records
                    WHERE guild_id = ?
                    """,
                    (str(guild_id),),
                ).fetchone()
        if row is None:
            return {"count": 0, "avg_rating": None}
        return {
            "count": int(row["cnt"] or 0),
            "avg_rating": (
                round(float(row["avg_rating"]), 2)
                if row["avg_rating"] is not None
                else None
            ),
        }

    # --- Quota Digest Runs ---

    def has_quota_digest_run(self, guild_id: int | str, week_key: str) -> bool:
        with self._lock:
            row = self._conn.execute(
                "SELECT 1 FROM quota_digest_runs WHERE guild_id = ? AND week_key = ?",
                (str(guild_id), week_key),
            ).fetchone()
        return row is not None

    def record_quota_digest_run(
        self,
        guild_id: int | str,
        week_key: str,
        *,
        sent_at: float | None = None,
    ) -> bool:
        ts = time.time() if sent_at is None else float(sent_at)
        with self._lock:
            cur = self._conn.execute(
                """
                INSERT OR IGNORE INTO quota_digest_runs (guild_id, week_key, sent_at)
                VALUES (?, ?, ?)
                """,
                (str(guild_id), week_key, ts),
            )
            self._conn.commit()
            return cur.rowcount > 0


def get_staff_ops_store(db: BotDatabase) -> StaffOpsStore:
    """Return (or lazily attach) a ``StaffOpsStore`` bound to ``db``."""
    existing = getattr(db, "_staff_ops_store", None)
    if isinstance(existing, StaffOpsStore):
        return existing
    store = StaffOpsStore(db)
    setattr(db, "_staff_ops_store", store)
    return store


# ----------------------------------------------------------------------
# 5. Infraction Expiry & Strike Escalation
# ----------------------------------------------------------------------


def _row_to_infraction_with_expiry(row: sqlite3.Row) -> dict[str, Any]:
    keys = row.keys()
    expires_at = (
        float(row["expires_at"])
        if "expires_at" in keys and row["expires_at"] is not None
        else None
    )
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
        "expires_at": expires_at,
    }


def is_infraction_active(
    record: dict[str, Any], now: float | None = None
) -> bool:
    """Return True if an infraction is neither voided nor expired."""
    if _is_voided_record(record):
        return False
    expires_at = record.get("expires_at")
    if isinstance(expires_at, (int, float)) and not isinstance(expires_at, bool):
        ts = time.time() if now is None else float(now)
        if float(expires_at) <= ts:
            return False
    return True


def create_infraction_with_expiry(
    db: BotDatabase,
    guild_id: int,
    target_user_id: int,
    issuer_user_id: int,
    action_type: str,
    reason: str,
    *,
    notes: str | None = None,
    expires_at: float | None = None,
    expires_in_days: float | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Create a staff infraction with an optional ``expires_at`` UTC epoch timestamp."""
    ts = time.time() if now is None else float(now)
    resolved_expires = expires_at
    if resolved_expires is None and expires_in_days is not None and expires_in_days > 0:
        resolved_expires = ts + float(expires_in_days) * 86400.0

    cleaned_notes = notes.strip() if isinstance(notes, str) else None
    if cleaned_notes == "":
        cleaned_notes = None

    with db._lock:
        ensure_infraction_expiry_column(db._conn)
        case_row = db._conn.execute(
            "SELECT COALESCE(MAX(case_number), 0) + 1 AS next_case "
            "FROM staff_infractions WHERE guild_id = ?",
            (int(guild_id),),
        ).fetchone()
        case_number = int(case_row["next_case"]) if case_row is not None else 1
        cur = db._conn.execute(
            """
            INSERT INTO staff_infractions (
                guild_id, case_number, target_user_id, issuer_user_id,
                action_type, reason, notes, created_at,
                voided, voided_by, void_reason, voided_at, expires_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, NULL, NULL, NULL, ?)
            """,
            (
                int(guild_id),
                case_number,
                int(target_user_id),
                int(issuer_user_id),
                action_type.strip(),
                reason.strip(),
                cleaned_notes,
                ts,
                float(resolved_expires) if resolved_expires is not None else None,
            ),
        )
        db._conn.commit()
        row = db._conn.execute(
            "SELECT * FROM staff_infractions WHERE id = ?",
            (int(cur.lastrowid or 0),),
        ).fetchone()
    assert row is not None
    return _row_to_infraction_with_expiry(row)


def _list_infractions_with_expiry(
    db: BotDatabase,
    guild_id: int,
    user_id: int,
    *,
    limit: int = 100,
) -> list[dict[str, Any]]:
    with db._lock:
        ensure_infraction_expiry_column(db._conn)
        rows = db._conn.execute(
            """
            SELECT * FROM staff_infractions
            WHERE guild_id = ? AND target_user_id = ?
            ORDER BY case_number DESC
            LIMIT ?
            """,
            (int(guild_id), int(user_id), max(1, int(limit))),
        ).fetchall()
    return [_row_to_infraction_with_expiry(r) for r in rows]


def list_active_infractions(
    db: BotDatabase,
    guild_id: int,
    user_id: int,
    *,
    now: float | None = None,
    limit: int = 50,
) -> list[dict[str, Any]]:
    """Return non-voided, non-expired infractions for ``user_id`` in ``guild_id``."""
    ts = time.time() if now is None else float(now)
    with db._lock:
        ensure_infraction_expiry_column(db._conn)
        rows = db._conn.execute(
            """
            SELECT * FROM staff_infractions
            WHERE guild_id = ?
              AND target_user_id = ?
              AND voided = 0
              AND (expires_at IS NULL OR expires_at > ?)
            ORDER BY case_number DESC
            LIMIT ?
            """,
            (int(guild_id), int(user_id), ts, max(1, int(limit))),
        ).fetchall()
    return [_row_to_infraction_with_expiry(r) for r in rows]


def count_active_infractions(
    db: BotDatabase,
    guild_id: int,
    user_id: int,
    *,
    now: float | None = None,
) -> int:
    """Count active (non-voided, non-expired) infractions for ``user_id`` in ``guild_id``."""
    ts = time.time() if now is None else float(now)
    with db._lock:
        ensure_infraction_expiry_column(db._conn)
        row = db._conn.execute(
            """
            SELECT COUNT(*) AS cnt FROM staff_infractions
            WHERE guild_id = ?
              AND target_user_id = ?
              AND voided = 0
              AND (expires_at IS NULL OR expires_at > ?)
            """,
            (int(guild_id), int(user_id), ts),
        ).fetchone()
    return int(row["cnt"]) if row is not None else 0


async def maybe_post_strike_escalation(
    bot: Any,
    guild: discord.Guild,
    cfg: GuildConfig | Any | None,
    target: discord.abc.User | Any,
    active_count: int,
    latest_record: dict[str, Any] | None = None,
) -> discord.Message | None:
    """Post a red management-review alert embed when active infractions reach threshold."""
    if cfg is None:
        return None
    raw_threshold = getattr(cfg, "infraction_escalation_threshold", 0)
    try:
        threshold = int(raw_threshold or 0)
    except (TypeError, ValueError):
        threshold = 0
    if threshold <= 0 or active_count < threshold:
        return None

    channel: Any = None
    for attr in (
        "infraction_escalation_channel_id",
        "infraction_channel_id",
        "staff_infractions_channel_id",
        "mod_log_channel_id",
        "log_channel_id",
    ):
        cid = _parse_int_id(getattr(cfg, attr, None))
        if cid is not None:
            channel = resolve_text_channel(guild, cid, bot=bot)
            if channel is not None:
                break
    if channel is None:
        return None

    target_mention = getattr(target, "mention", None) or f"<@{getattr(target, 'id', 0)}>"
    target_id = getattr(target, "id", "unknown")
    guild_name = getattr(guild, "name", None) or "Staff Management"

    embed = discord.Embed(
        title="🚨 Infraction Escalation Alert — Management Review Required",
        description=(
            f"{target_mention} (`{target_id}`) has reached **{active_count}** active "
            f"infraction{'s' if active_count != 1 else ''} (threshold: **{threshold}**).\n"
            "Senior management review is recommended."
        ),
        colour=ESCALATION_ALERT_COLOUR,
        timestamp=datetime.now(timezone.utc),
    )
    avatar_url = _resolve_avatar_url(target)
    if avatar_url:
        embed.set_thumbnail(url=avatar_url)

    embed.add_field(
        name="Staff Member",
        value=f"{target_mention} (`{target_id}`)",
        inline=True,
    )
    embed.add_field(
        name="Active Infractions",
        value=f"**{active_count}** / {threshold}",
        inline=True,
    )
    if latest_record:
        case_num = latest_record.get("case_number") or latest_record.get("id") or "?"
        action_type = str(latest_record.get("action_type") or "Infraction")
        reason = _truncate(str(latest_record.get("reason") or "No reason provided."), 400)
        exp = latest_record.get("expires_at")
        exp_line = (
            f"\nExpires: <t:{int(exp)}:R>"
            if isinstance(exp, (int, float)) and not isinstance(exp, bool) and exp > 0
            else ""
        )
        embed.add_field(
            name="Latest Infraction",
            value=f"**Case #{case_num}** • **{action_type}** — {reason}{exp_line}",
            inline=False,
        )
    embed.set_footer(
        text=f"{guild_name} • Strike Escalation",
        icon_url=_resolve_guild_icon_url(guild),
    )

    try:
        sent: discord.Message = await channel.send(
            embed=embed,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        return sent
    except discord.HTTPException as exc:
        logger.warning(
            "Failed to post strike escalation alert in guild %s: %s",
            getattr(guild, "id", "unknown"),
            exc,
        )
        return None


# ----------------------------------------------------------------------
# 2. Staff Applications (Review Embeds, Persistent Dynamic Buttons, Modals)
# ----------------------------------------------------------------------


def _normalize_answers(
    raw_answers: Any, questions: list[str]
) -> list[tuple[str, str]]:
    pairs: list[tuple[str, str]] = []
    if isinstance(raw_answers, list):
        for idx, item in enumerate(raw_answers):
            if isinstance(item, dict):
                q = str(item.get("question") or (questions[idx] if idx < len(questions) else f"Question {idx + 1}"))
                a = str(item.get("answer") or "")
                pairs.append((q, a))
            else:
                q = questions[idx] if idx < len(questions) else f"Question {idx + 1}"
                pairs.append((q, str(item)))
    elif isinstance(raw_answers, dict):
        for q, a in raw_answers.items():
            pairs.append((str(q), str(a)))
    return pairs


def build_application_review_embed(
    form: dict[str, Any],
    submission: dict[str, Any],
    *,
    guild: discord.Guild | None = None,
    applicant: discord.abc.User | None = None,
    config: GuildConfig | None = None,
) -> discord.Embed:
    """Build the review card embed for a submitted staff application."""
    del config  # Status colour intentionally reflects application review stage.
    status = str(submission.get("status") or "pending").lower()
    colour = APP_STATUS_COLOURS.get(status, APP_PENDING_COLOUR)
    badge = APP_STATUS_BADGES.get(status, status.title())
    form_name = str(form.get("name") or "Staff Application")
    sub_id = submission.get("id", "?")
    created_at = float(submission.get("created_at") or time.time())

    embed = discord.Embed(
        title=f"Staff Application — {form_name}",
        colour=colour,
        timestamp=datetime.fromtimestamp(created_at, tz=timezone.utc),
    )

    avatar_url = _resolve_avatar_url(applicant) if applicant is not None else None
    if avatar_url:
        embed.set_thumbnail(url=avatar_url)

    user_id = str(submission.get("user_id") or "")
    username = str(submission.get("username") or user_id)
    embed.add_field(
        name="Applicant",
        value=f"<@{user_id}> (`{username}`)" if user_id.isdigit() else username,
        inline=True,
    )
    embed.add_field(name="Department", value=form_name[:256], inline=True)
    embed.add_field(name="Status", value=badge, inline=True)

    questions = list(form.get("questions") or [])
    qa_pairs = _normalize_answers(submission.get("answers"), questions)
    max_qa_fields = 18
    for idx, (question, answer) in enumerate(qa_pairs[:max_qa_fields], start=1):
        field_name = _truncate(f"Q{idx}. {question}", 256)
        field_val = _truncate(answer or "No response provided.", 1024)
        embed.add_field(name=field_name, value=field_val, inline=False)

    if len(qa_pairs) > max_qa_fields:
        overflow_lines = [
            f"**Q{idx}. {_truncate(q, 100)}**\n{_truncate(a or 'N/A', 220)}"
            for idx, (q, a) in enumerate(qa_pairs[max_qa_fields:], start=max_qa_fields + 1)
        ]
        embed.add_field(
            name="Additional Responses",
            value=_format_joined_lines(overflow_lines, limit=1024),
            inline=False,
        )

    if submission.get("reviewer_id"):
        reviewer_id = str(submission["reviewer_id"])
        reviewed_at = submission.get("reviewed_at")
        when_str = (
            f" (<t:{int(reviewed_at)}:R>)"
            if isinstance(reviewed_at, (int, float)) and reviewed_at > 0
            else ""
        )
        embed.add_field(
            name="Reviewed By",
            value=f"<@{reviewer_id}>{when_str}",
            inline=True,
        )
    review_note = str(submission.get("review_note") or "").strip()
    if review_note:
        embed.add_field(
            name="Review Note",
            value=_truncate(review_note, 1024),
            inline=False,
        )

    guild_name = getattr(guild, "name", None) or "Vector Applications"
    embed.set_footer(
        text=f"{guild_name} • Application #{sub_id}",
        icon_url=_resolve_guild_icon_url(guild),
    )
    return embed


class ApplicationDecisionModal(ui.Modal):
    """Modal prompting a staff reviewer for an optional note/reason before updating an application."""

    def __init__(
        self,
        *,
        action: str,
        submission_id: int,
        source_message: discord.Message | None = None,
    ) -> None:
        title_map = {
            "accept": f"Accept Application #{submission_id}",
            "interview": f"Interview Application #{submission_id}",
            "deny": f"Deny Application #{submission_id}",
        }
        super().__init__(title=title_map.get(action, f"Review Application #{submission_id}")[:45])
        self.action = action
        self.submission_id = submission_id
        self.source_message = source_message
        self.note_input: ui.TextInput[ApplicationDecisionModal] = ui.TextInput(
            label="Review Note / Reason (Optional)",
            style=discord.TextStyle.paragraph,
            placeholder="Optional feedback or next steps to include on the card and DM...",
            required=False,
            max_length=MAX_REVIEW_NOTE_LENGTH,
        )
        self.add_item(self.note_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if interaction.guild is None:
            await interaction.response.send_message(
                "This action can only be completed inside a server.",
                ephemeral=True,
            )
            return

        bot: Any = interaction.client
        guild = interaction.guild
        config = bot.config_store.get(guild.id)
        if not _can_review_applications(interaction.user, config, bot=bot):
            await interaction.response.send_message(
                f"{em('failure', '❌')} You do not have permission to review staff applications.",
                ephemeral=True,
            )
            return

        store = get_staff_ops_store(bot.db)
        sub = await bot.db.run(store.get_submission, self.submission_id)
        if sub is None or str(sub["guild_id"]) != str(guild.id):
            await interaction.response.send_message(
                f"{em('failure', '❌')} Application #{self.submission_id} could not be found.",
                ephemeral=True,
            )
            return

        if str(sub["status"]).lower() in {"accepted", "denied"}:
            await interaction.response.send_message(
                f"Application **#{self.submission_id}** has already been finalized as **{sub['status']}**.",
                ephemeral=True,
            )
            return

        status_map = {
            "accept": "accepted",
            "interview": "interview",
            "deny": "denied",
        }
        new_status = status_map[self.action]
        note = str(self.note_input.value or "").strip()

        updated = await bot.db.run(
            store.update_submission_status,
            self.submission_id,
            new_status,
            reviewer_id=interaction.user.id,
            review_note=note,
        )
        if updated is None:
            await interaction.response.send_message(
                f"{em('failure', '❌')} Could not update application #{self.submission_id}.",
                ephemeral=True,
            )
            return

        form = await bot.db.run(store.get_form, int(updated["form_id"])) or {
            "id": updated["form_id"],
            "name": "Staff Application",
            "questions": [],
            "accepted_role_id": None,
        }

        applicant_id = _parse_int_id(updated.get("user_id"))
        applicant_member: Any = None
        if applicant_id is not None:
            if hasattr(guild, "get_member"):
                applicant_member = guild.get_member(applicant_id)
            if applicant_member is None and hasattr(guild, "fetch_member"):
                try:
                    applicant_member = await guild.fetch_member(applicant_id)
                except (discord.NotFound, discord.HTTPException):
                    applicant_member = None

        # Assign accepted_role_id on Accept (best-effort)
        role_note = ""
        if new_status == "accepted" and form.get("accepted_role_id"):
            role_id = _parse_int_id(form.get("accepted_role_id"))
            role = (
                guild.get_role(role_id)
                if role_id is not None and hasattr(guild, "get_role")
                else None
            )
            if role is not None and applicant_member is not None and hasattr(applicant_member, "add_roles"):
                try:
                    await applicant_member.add_roles(
                        role,
                        reason=f"Staff application #{self.submission_id} accepted by {interaction.user}",
                    )
                    role_note = f" Assigned role <@&{role.id}>."
                except (discord.Forbidden, discord.HTTPException) as exc:
                    logger.warning(
                        "Could not assign accepted role %s for application #%s in guild %s: %s",
                        role.id,
                        self.submission_id,
                        guild.id,
                        exc,
                    )
                    role_note = " Could not assign accepted role (check bot role hierarchy)."

        # Edit review card message (embed colour, status badge, and buttons)
        embed = build_application_review_embed(
            form,
            updated,
            guild=guild,
            applicant=applicant_member,
            config=config,
        )
        view = build_application_review_view(self.submission_id, status=new_status)

        target_msg = self.source_message or getattr(interaction, "message", None)
        edited_card = False
        if target_msg is not None and hasattr(target_msg, "edit"):
            try:
                await target_msg.edit(embed=embed, view=view)
                edited_card = True
            except discord.HTTPException:
                pass
        if not edited_card:
            ch_id = _parse_int_id(updated.get("channel_id"))
            msg_id = _parse_int_id(updated.get("message_id"))
            ch = resolve_text_channel(guild, ch_id, bot=bot) if ch_id is not None else None
            if ch is not None and msg_id is not None:
                try:
                    if hasattr(ch, "get_partial_message"):
                        await ch.get_partial_message(msg_id).edit(embed=embed, view=view)
                    elif hasattr(ch, "fetch_message"):
                        fetched = await ch.fetch_message(msg_id)
                        await fetched.edit(embed=embed, view=view)
                except discord.HTTPException:
                    pass

        # Best-effort DM to applicant
        dm_target: Any = applicant_member
        if dm_target is None and applicant_id is not None:
            if hasattr(bot, "get_user"):
                dm_target = bot.get_user(applicant_id)
            if dm_target is None and hasattr(bot, "fetch_user"):
                try:
                    dm_target = await bot.fetch_user(applicant_id)
                except discord.HTTPException:
                    dm_target = None

        dm_sent = False
        if dm_target is not None and hasattr(dm_target, "send"):
            dm_embed = discord.Embed(
                title=f"Application Update — {form.get('name', 'Staff Application')}",
                description=(
                    f"Your staff application **#{self.submission_id}** for **{guild.name}** "
                    f"has been updated to **{APP_STATUS_BADGES.get(new_status, new_status.title())}**."
                ),
                colour=APP_STATUS_COLOURS.get(new_status, APP_PENDING_COLOUR),
                timestamp=datetime.now(timezone.utc),
            )
            if note:
                dm_embed.add_field(name="Reviewer Note", value=note[:1024], inline=False)
            dm_embed.set_footer(
                text=f"{guild.name} • Application #{self.submission_id}",
                icon_url=_resolve_guild_icon_url(guild),
            )
            try:
                await dm_target.send(embed=dm_embed)
                dm_sent = True
            except (discord.Forbidden, discord.HTTPException):
                dm_sent = False

        dm_status = "Applicant notified via DM." if dm_sent else "Applicant DMs were closed."
        await interaction.response.send_message(
            f"{em('checkmark', '✅')} Application **#{self.submission_id}** marked as "
            f"**{APP_STATUS_BADGES.get(new_status, new_status.title())}**.{role_note} {dm_status}",
            ephemeral=True,
        )


class ApplicationReviewActionButton(
    ui.DynamicItem[ui.Button],
    template=r"vector:app:(?P<action>accept|interview|deny):(?P<sub_id>[0-9]+)",
):
    """Persistent button for Accept / Interview / Deny on staff application review cards."""

    def __init__(
        self,
        action: str,
        sub_id: int,
        *,
        disabled: bool = False,
    ) -> None:
        meta: dict[str, tuple[str, discord.ButtonStyle, str]] = {
            "accept": ("Accept", discord.ButtonStyle.success, "✅"),
            "interview": ("Interview", discord.ButtonStyle.primary, "💬"),
            "deny": ("Deny", discord.ButtonStyle.danger, "❌"),
        }
        label, style, emoji = meta[action]
        super().__init__(
            ui.Button(
                label=label,
                style=style,
                emoji=emoji,
                custom_id=f"vector:app:{action}:{sub_id}",
                disabled=disabled,
            )
        )
        self.action = action
        self.sub_id = int(sub_id)

    @classmethod
    async def from_custom_id(  # type: ignore[override]
        cls,
        interaction: discord.Interaction,
        item: ui.Button[Any],
        match: re.Match[str],
    ) -> ApplicationReviewActionButton:
        return cls(
            action=match["action"],
            sub_id=int(match["sub_id"]),
            disabled=bool(getattr(item, "disabled", False)),
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        if interaction.guild is None:
            await interaction.response.send_message(
                "This application card can only be reviewed inside a server.",
                ephemeral=True,
            )
            return

        bot: Any = interaction.client
        config = bot.config_store.get(interaction.guild.id)
        if not _can_review_applications(interaction.user, config, bot=bot):
            await interaction.response.send_message(
                f"{em('failure', '❌')} Only authorized staff or Mod Managers can review applications.",
                ephemeral=True,
            )
            return

        store = get_staff_ops_store(bot.db)
        sub = await bot.db.run(store.get_submission, self.sub_id)
        if sub is None or str(sub["guild_id"]) != str(interaction.guild.id):
            await interaction.response.send_message(
                f"{em('failure', '❌')} Application #{self.sub_id} was not found.",
                ephemeral=True,
            )
            return

        if str(sub["status"]).lower() in {"accepted", "denied"}:
            await interaction.response.send_message(
                f"Application **#{self.sub_id}** is already finalized (**{sub['status']}**).",
                ephemeral=True,
            )
            return

        modal = ApplicationDecisionModal(
            action=self.action,
            submission_id=self.sub_id,
            source_message=interaction.message,
        )
        await interaction.response.send_modal(modal)


class ApplicationReviewView(ui.View):
    """Persistent review action bar attached to application review embeds."""

    def __init__(self, submission_id: int, *, status: str = "pending") -> None:
        super().__init__(timeout=None)
        norm = status.strip().lower()
        finalized = norm in {"accepted", "denied"}
        in_interview = norm == "interview"
        self.add_item(
            ApplicationReviewActionButton("accept", submission_id, disabled=finalized)
        )
        self.add_item(
            ApplicationReviewActionButton(
                "interview", submission_id, disabled=finalized or in_interview
            )
        )
        self.add_item(
            ApplicationReviewActionButton("deny", submission_id, disabled=finalized)
        )


def build_application_review_view(
    submission_id: int, *, status: str = "pending"
) -> ApplicationReviewView:
    """Construct the persistent review button view for ``submission_id``."""
    return ApplicationReviewView(submission_id, status=status)


STAFF_OPS_DYNAMIC_ITEMS = (ApplicationReviewActionButton,)


async def post_application_review_card(
    bot: Any,
    guild: discord.Guild,
    form: dict[str, Any],
    submission: dict[str, Any],
    *,
    applicant: discord.abc.User | None = None,
) -> discord.Message | None:
    """Post the review embed + persistent buttons into ``form['review_channel_id']``."""
    ch_id = _parse_int_id(form.get("review_channel_id"))
    if ch_id is None:
        return None
    channel = resolve_text_channel(guild, ch_id, bot=bot)
    if channel is None:
        return None

    config = bot.config_store.get(guild.id) if hasattr(bot, "config_store") else None
    embed = build_application_review_embed(
        form,
        submission,
        guild=guild,
        applicant=applicant,
        config=config,
    )
    view = build_application_review_view(
        int(submission["id"]), status=str(submission.get("status") or "pending")
    )
    try:
        sent: discord.Message = await channel.send(
            embed=embed,
            view=view,
            allowed_mentions=discord.AllowedMentions.none(),
        )
    except discord.HTTPException as exc:
        logger.warning(
            "Could not post application #%s review card in guild %s: %s",
            submission.get("id"),
            guild.id,
            exc,
        )
        return None

    store = get_staff_ops_store(bot.db)
    await bot.db.run(
        store.set_submission_message,
        int(submission["id"]),
        channel_id=getattr(channel, "id", ch_id),
        message_id=getattr(sent, "id", None),
    )
    return sent


class ApplicationSubmitModal(ui.Modal):
    """Discord modal for forms with <= 5 questions."""

    def __init__(self, form: dict[str, Any]) -> None:
        super().__init__(title=_truncate(f"Apply: {form['name']}", 45))
        self.form = form
        self.questions: list[str] = list(form.get("questions") or [])[:MAX_MODAL_QUESTIONS]
        self.inputs: list[ui.TextInput[ApplicationSubmitModal]] = []
        for idx, question in enumerate(self.questions, start=1):
            label = _truncate(question, 45)
            inp: ui.TextInput[ApplicationSubmitModal] = ui.TextInput(
                label=label,
                style=discord.TextStyle.paragraph,
                placeholder=_truncate(question, 100),
                required=True,
                max_length=MAX_ANSWER_LENGTH,
                custom_id=f"app_q_{idx}",
            )
            self.inputs.append(inp)
            self.add_item(inp)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if interaction.guild is None:
            await interaction.response.send_message(
                "Applications can only be submitted inside a server.",
                ephemeral=True,
            )
            return

        bot: Any = interaction.client
        store = get_staff_ops_store(bot.db)
        answers = [
            {"question": q, "answer": str(inp.value or "").strip()}
            for q, inp in zip(self.questions, self.inputs, strict=False)
        ]
        username = (
            getattr(interaction.user, "display_name", None)
            or getattr(interaction.user, "name", None)
            or str(interaction.user.id)
        )
        sub = await bot.db.run(
            store.create_submission,
            interaction.guild.id,
            int(self.form["id"]),
            interaction.user.id,
            username,
            answers,
        )
        await post_application_review_card(
            bot,
            interaction.guild,
            self.form,
            sub,
            applicant=interaction.user,
        )
        await interaction.response.send_message(
            f"{em('checkmark', '✅')} Your **{self.form['name']}** application "
            f"(**#{sub['id']}**) has been submitted for staff review!",
            ephemeral=True,
        )


# ----------------------------------------------------------------------
# Discord Commands: /apply and /applications
# ----------------------------------------------------------------------


def _application_portal_url(guild_id: int, form_id: int | None = None) -> str:
    base = get_dashboard_base_url().rstrip("/")
    if form_id is not None:
        return f"{base}/apply/{guild_id}/{form_id}"
    return f"{base}/apply/{guild_id}"


def build_apply_command(bot: ErlcBot) -> app_commands.Command[Any, ..., Any]:
    """Build the `/apply [department]` slash command with enabled-form autocomplete."""

    @app_commands.command(
        name="apply",
        description="Apply for an open staff department via Discord modal or web form",
    )
    @app_commands.guild_only()
    @app_commands.describe(department="Department application form to open")
    async def apply_cmd(
        interaction: discord.Interaction,
        department: str | None = None,
    ) -> None:
        if interaction.guild is None:
            await interaction.response.send_message(
                "This command can only be used inside a server.",
                ephemeral=True,
            )
            return

        store = get_staff_ops_store(bot.db)
        forms = await bot.db.run(store.list_forms, interaction.guild.id, enabled_only=True)
        if not forms:
            await interaction.response.send_message(
                "There are currently no open staff applications in this server.",
                ephemeral=True,
            )
            return

        selected: dict[str, Any] | None = None
        if department:
            cleaned = department.strip().lower()
            for f in forms:
                if str(f["id"]) == cleaned or str(f["name"]).strip().lower() == cleaned:
                    selected = f
                    break
            if selected is None:
                for f in forms:
                    if cleaned in str(f["name"]).strip().lower():
                        selected = f
                        break
            if selected is None:
                await interaction.response.send_message(
                    f"{em('failure', '❌')} Could not find an open application matching `{department}`.",
                    ephemeral=True,
                )
                return
        elif len(forms) == 1:
            selected = forms[0]

        if selected is None:
            portal_url = _application_portal_url(interaction.guild.id)
            lines = [
                f"• **{f['name']}** ({len(f['questions'])} question{'s' if len(f['questions']) != 1 else ''}) — "
                f"[Apply on Web]({_application_portal_url(interaction.guild.id, int(f['id']))})"
                + (f"\n  _{_truncate(f['description'], 120)}_" if f.get("description") else "")
                for f in forms
            ]
            embed = discord.Embed(
                title=f"📋 Open Staff Applications — {interaction.guild.name}",
                description=(
                    f"Run `/apply department:<name>` or apply directly on the web portal:\n"
                    f"**[Open Application Portal]({portal_url})**\n\n"
                    + "\n".join(lines)
                )[:4096],
                colour=guild_embed_colour(bot, interaction.guild.id, APP_PENDING_COLOUR),
            )
            view = ui.View()
            view.add_item(
                ui.Button(
                    label="Open Web Applications",
                    style=discord.ButtonStyle.link,
                    url=portal_url,
                )
            )
            await interaction.response.send_message(embed=embed, view=view, ephemeral=True)
            return

        questions = list(selected.get("questions") or [])
        web_url = _application_portal_url(interaction.guild.id, int(selected["id"]))
        if len(questions) <= MAX_MODAL_QUESTIONS:
            await interaction.response.send_modal(ApplicationSubmitModal(selected))
            return

        embed = discord.Embed(
            title=f"📋 Apply — {selected['name']}",
            description=(
                (f"{selected['description']}\n\n" if selected.get("description") else "")
                + f"This application has **{len(questions)} questions**, so please complete it using our web form:\n"
                f"👉 **[Open {selected['name']} Application]({web_url})**"
            )[:4096],
            colour=guild_embed_colour(bot, interaction.guild.id, APP_PENDING_COLOUR),
        )
        view = ui.View()
        view.add_item(
            ui.Button(
                label=f"Apply for {selected['name']}"[:80],
                style=discord.ButtonStyle.link,
                url=web_url,
            )
        )
        await interaction.response.send_message(embed=embed, view=view, ephemeral=True)

    @apply_cmd.autocomplete("department")
    async def apply_department_autocomplete(
        interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        if interaction.guild is None:
            return []
        store = get_staff_ops_store(bot.db)
        forms = await bot.db.run(store.list_forms, interaction.guild.id, enabled_only=True)
        needle = current.strip().lower()
        choices: list[app_commands.Choice[str]] = []
        for f in forms:
            name = str(f["name"])
            if not needle or needle in name.lower():
                choices.append(app_commands.Choice(name=name[:100], value=str(f["id"])))
            if len(choices) >= 25:
                break
        return choices

    return apply_cmd


def build_applications_group(bot: ErlcBot) -> app_commands.Group:
    """Build the `/applications` admin/mod-manager management command group."""
    group = app_commands.Group(
        name="applications",
        description="Create and manage department staff application forms",
        guild_only=True,
    )

    @group.command(
        name="create",
        description="Create a new staff application form (pipe-separated questions)",
    )
    @app_commands.describe(
        name="Department or role name (e.g. Moderator)",
        review_channel="Channel where submitted applications will be posted for review",
        questions="Pipe-separated list of questions (e.g. 'Why do you want to join? | Age? | Timezone?')",
        accepted_role="Optional role automatically granted when an application is accepted",
        description="Optional short description shown on the application page",
    )
    async def apps_create_cmd(
        interaction: discord.Interaction,
        name: str,
        review_channel: discord.TextChannel,
        questions: str,
        accepted_role: discord.Role | None = None,
        description: str = "",
    ) -> None:
        assert interaction.guild is not None
        config = bot.config_store.get(interaction.guild.id)
        if not is_staff_mod_manager(interaction.user, config, bot=bot):
            await interaction.response.send_message(
                f"{em('failure', '❌')} Only Mod Managers or server administrators can manage application forms.",
                ephemeral=True,
            )
            return

        parsed_questions = [q.strip() for q in questions.split("|") if q.strip()]
        if not parsed_questions:
            await interaction.response.send_message(
                f"{em('failure', '❌')} Provide at least one question separated by `|`.",
                ephemeral=True,
            )
            return
        if len(parsed_questions) > MAX_QUESTIONS_PER_FORM:
            await interaction.response.send_message(
                f"{em('failure', '❌')} A form can have at most {MAX_QUESTIONS_PER_FORM} questions.",
                ephemeral=True,
            )
            return

        store = get_staff_ops_store(bot.db)
        form = await bot.db.run(
            store.create_form,
            interaction.guild.id,
            name,
            parsed_questions,
            description=description,
            review_channel_id=review_channel.id,
            accepted_role_id=accepted_role.id if accepted_role is not None else None,
        )
        web_url = _application_portal_url(interaction.guild.id, int(form["id"]))
        mode_note = (
            "Discord Modal + Web Form"
            if len(form["questions"]) <= MAX_MODAL_QUESTIONS
            else "Web Form (>5 questions)"
        )
        embed = discord.Embed(
            title=f"{em('checkmark', '✅')} Application Form Created — {form['name']}",
            description=(
                f"**Form ID:** `{form['id']}`\n"
                f"**Mode:** {mode_note}\n"
                f"**Review Channel:** <#{review_channel.id}>\n"
                f"**Accepted Role:** {accepted_role.mention if accepted_role else 'None'}\n"
                f"**Web Link:** {web_url}"
            ),
            colour=guild_embed_colour(bot, interaction.guild.id, APP_ACCEPTED_COLOUR),
        )
        q_lines = [f"{i}. {q}" for i, q in enumerate(form["questions"], start=1)]
        embed.add_field(
            name=f"Questions ({len(form['questions'])})",
            value=_format_joined_lines(q_lines),
            inline=False,
        )
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @group.command(name="list", description="List all configured staff application forms")
    async def apps_list_cmd(interaction: discord.Interaction) -> None:
        assert interaction.guild is not None
        config = bot.config_store.get(interaction.guild.id)
        if not _can_review_applications(interaction.user, config, bot=bot):
            await interaction.response.send_message(
                f"{em('failure', '❌')} Only authorized staff or Mod Managers can view application forms.",
                ephemeral=True,
            )
            return

        store = get_staff_ops_store(bot.db)
        forms = await bot.db.run(store.list_forms, interaction.guild.id, enabled_only=False)
        if not forms:
            await interaction.response.send_message(
                "No application forms configured yet. Use `/applications create` to add one.",
                ephemeral=True,
            )
            return

        lines: list[str] = []
        for f in forms:
            status_tag = "🟢 Open" if f["enabled"] else "🔴 Closed"
            rev_ch = f"<#{f['review_channel_id']}>" if f.get("review_channel_id") else "Not set"
            role_txt = f"<@&{f['accepted_role_id']}>" if f.get("accepted_role_id") else "None"
            url = _application_portal_url(interaction.guild.id, int(f["id"]))
            lines.append(
                f"• **`#{f['id']}` {f['name']}** — {status_tag} • {len(f['questions'])} Qs\n"
                f"  Review: {rev_ch} • Role: {role_txt} • [Web Form]({url})"
            )

        embed = discord.Embed(
            title=f"📋 Application Forms ({len(forms)})",
            description="\n".join(lines)[:4096],
            colour=guild_embed_colour(bot, interaction.guild.id, APP_PENDING_COLOUR),
        )
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @group.command(name="toggle", description="Open or close an application form")
    @app_commands.describe(form_id="ID of the application form to toggle")
    async def apps_toggle_cmd(
        interaction: discord.Interaction,
        form_id: int,
    ) -> None:
        assert interaction.guild is not None
        config = bot.config_store.get(interaction.guild.id)
        if not is_staff_mod_manager(interaction.user, config, bot=bot):
            await interaction.response.send_message(
                f"{em('failure', '❌')} Only Mod Managers or server administrators can toggle application forms.",
                ephemeral=True,
            )
            return

        store = get_staff_ops_store(bot.db)
        updated = await bot.db.run(store.toggle_form, interaction.guild.id, form_id)
        if updated is None:
            await interaction.response.send_message(
                f"{em('failure', '❌')} Application form `#{form_id}` was not found.",
                ephemeral=True,
            )
            return
        state_word = "OPEN (enabled)" if updated["enabled"] else "CLOSED (disabled)"
        await interaction.response.send_message(
            f"{em('checkmark', '✅')} Application form **`#{updated['id']}` ({updated['name']})** is now **{state_word}**.",
            ephemeral=True,
        )

    @group.command(name="delete", description="Permanently delete an application form")
    @app_commands.describe(form_id="ID of the application form to delete")
    async def apps_delete_cmd(
        interaction: discord.Interaction,
        form_id: int,
    ) -> None:
        assert interaction.guild is not None
        config = bot.config_store.get(interaction.guild.id)
        if not is_staff_mod_manager(interaction.user, config, bot=bot):
            await interaction.response.send_message(
                f"{em('failure', '❌')} Only Mod Managers or server administrators can delete application forms.",
                ephemeral=True,
            )
            return

        store = get_staff_ops_store(bot.db)
        deleted = await bot.db.run(store.delete_form, interaction.guild.id, form_id)
        if not deleted:
            await interaction.response.send_message(
                f"{em('failure', '❌')} Application form `#{form_id}` was not found.",
                ephemeral=True,
            )
            return
        await interaction.response.send_message(
            f"{em('checkmark', '✅')} Deleted application form `#{form_id}`.",
            ephemeral=True,
        )

    return group


def register_staff_apps_commands(bot: ErlcBot) -> None:
    """Register `/apply` and `/applications` slash commands on ``bot.tree``."""
    existing = {cmd.name for cmd in bot.tree.get_commands()}
    if "apply" not in existing:
        bot.tree.add_command(build_apply_command(bot))
    if "applications" not in existing:
        bot.tree.add_command(build_applications_group(bot))


# ----------------------------------------------------------------------
# Web Routes for Staff Applications
# ----------------------------------------------------------------------


def register_staff_apps_routes(
    server: TicketDashboardServer, app: web.Application
) -> None:
    """Attach public `/apply` and staff `/dashboard/{guild_id}/applications` routes."""
    from erlc_bot.dashboard import _layout_page

    async def _check_applicant_membership(
        guild: discord.Guild, session: DashboardSession
    ) -> tuple[bool, discord.Member | None]:
        if is_bot_owner(session.user_id, server.bot):
            member, _ = await server._resolve_guild_member(guild, session.user_id)
            return True, member
        member, confirmed_missing = await server._resolve_guild_member(
            guild, session.user_id
        )
        if confirmed_missing:
            return False, None
        if member is not None:
            return True, member
        in_oauth = any(
            str(g.get("id")) == str(guild.id) for g in (session.guilds or [])
        )
        return in_oauth, None

    async def handle_apply_index(request: web.Request) -> web.StreamResponse:
        guild_id = _parse_int_id(request.match_info.get("guild_id"))
        if guild_id is None:
            raise web.HTTPNotFound(text="Server not found.")
        guild = server.bot.get_guild(guild_id)
        if guild is None:
            raise web.HTTPNotFound(text="Server not found.")

        session = await server._get_session_async(request)
        store = get_staff_ops_store(server.bot.db)
        forms = await server.bot.db.run(store.list_forms, guild_id, enabled_only=True)

        login_prompt = ""
        if session is None:
            next_q = quote(f"/apply/{guild_id}", safe="/")
            login_prompt = (
                '<div class="alert alert-info" style="display:flex;justify-content:space-between;align-items:center;gap:12px;flex-wrap:wrap;">'
                "<span>Sign in with Discord to submit an application.</span>"
                f'<a class="btn btn-primary btn-sm" href="/auth/login?next={next_q}">Log in with Discord</a>'
                "</div>"
            )

        if forms:
            cards = []
            for f in forms:
                desc_html = (
                    f'<p class="muted" style="font-size:13.5px;margin:0;">{html.escape(f["description"])}</p>'
                    if f.get("description")
                    else ""
                )
                q_count = len(f["questions"])
                cards.append(
                    f"""
                    <div class="card card-clickable">
                      <div class="card-top" style="justify-content:space-between;">
                        <div class="card-title">{html.escape(f['name'])}</div>
                        <span class="pill pill-open">Open</span>
                      </div>
                      {desc_html}
                      <div class="pills">
                        <span class="pill">{q_count} question{"s" if q_count != 1 else ""}</span>
                      </div>
                      <div>
                        <a class="btn btn-primary btn-sm" href="/apply/{guild_id}/{f['id']}">Start Application →</a>
                      </div>
                    </div>
                    """
                )
            forms_html = f'<div class="grid">{"".join(cards)}</div>'
        else:
            forms_html = '<div class="empty">There are currently no open department applications for this server.</div>'

        body = f"""
        <div class="section-head" style="margin-top:0;">
          <div>
            <h1>Staff Applications — {html.escape(guild.name)}</h1>
            <p class="muted" style="margin:4px 0 0;">Select an open department below to apply.</p>
          </div>
        </div>
        {login_prompt}
        {forms_html}
        """
        return web.Response(
            text=_layout_page(
                title=f"Apply — {guild.name}",
                body_html=body,
                session=session,
                is_owner=server._is_owner_session(session),
            ),
            content_type="text/html",
        )

    def _render_apply_form_html(
        guild: discord.Guild,
        form: dict[str, Any],
        session: DashboardSession,
        *,
        error_msg: str = "",
        prefill: dict[int, str] | None = None,
    ) -> str:
        err_html = (
            f'<div class="alert">{html.escape(error_msg)}</div>' if error_msg else ""
        )
        desc_html = (
            f'<p class="muted" style="margin:6px 0 0;">{html.escape(form["description"])}</p>'
            if form.get("description")
            else ""
        )
        fields_html: list[str] = []
        for idx, question in enumerate(form["questions"]):
            val = (prefill or {}).get(idx, "")
            fields_html.append(
                f"""
                <div class="field">
                  <label for="q_{idx}">{idx + 1}. {html.escape(question)}</label>
                  <textarea class="input" id="q_{idx}" name="q_{idx}" rows="4" maxlength="{MAX_ANSWER_LENGTH}" required>{html.escape(val)}</textarea>
                </div>
                """
            )
        return f"""
        <div style="margin-bottom:14px;">
          <a class="meta-pill" href="/apply/{guild.id}">← All Departments</a>
        </div>
        <div class="card">
          <div>
            <h1 style="margin:0;">{html.escape(form['name'])} Application</h1>
            <div class="muted" style="font-size:13px;margin-top:4px;">{html.escape(guild.name)} • Applying as <strong>{html.escape(session.global_name)}</strong></div>
            {desc_html}
          </div>
          {err_html}
          <form method="post" action="/apply/{guild.id}/{form['id']}" style="display:flex;flex-direction:column;gap:16px;margin-top:12px;">
            <input type="hidden" name="csrf_token" value="{html.escape(session.csrf_token)}">
            {"".join(fields_html)}
            <div>
              <button class="btn btn-primary" type="submit">Submit Application</button>
            </div>
          </form>
        </div>
        """

    async def handle_apply_form_get(request: web.Request) -> web.StreamResponse:
        guild_id = _parse_int_id(request.match_info.get("guild_id"))
        form_id = _parse_int_id(request.match_info.get("form_id"))
        if guild_id is None or form_id is None:
            raise web.HTTPNotFound(text="Application form not found.")

        session = await server._get_session_async(request)
        if session is None:
            next_path = quote(f"/apply/{guild_id}/{form_id}", safe="/")
            raise web.HTTPFound(f"/auth/login?next={next_path}")

        guild = server.bot.get_guild(guild_id)
        if guild is None:
            raise web.HTTPNotFound(text="Server not found.")

        store = get_staff_ops_store(server.bot.db)
        form = await server.bot.db.run(store.get_form, form_id)
        if form is None or str(form["guild_id"]) != str(guild_id) or not form["enabled"]:
            body = (
                '<div class="alert">This application form does not exist or is currently closed.</div>'
                f'<a class="btn btn-ghost" href="/apply/{guild_id}">← Back to Applications</a>'
            )
            return web.Response(
                status=404,
                text=_layout_page(
                    title="Application Closed",
                    body_html=body,
                    session=session,
                    is_owner=server._is_owner_session(session),
                ),
                content_type="text/html",
            )

        is_member, _ = await _check_applicant_membership(guild, session)
        if not is_member:
            body = (
                f'<div class="alert">You must be a member of <strong>{html.escape(guild.name)}</strong> to submit an application.</div>'
                f'<a class="btn btn-ghost" href="/apply/{guild_id}">← Back</a>'
            )
            return web.Response(
                status=403,
                text=_layout_page(
                    title="Server Membership Required",
                    body_html=body,
                    session=session,
                    is_owner=server._is_owner_session(session),
                ),
                content_type="text/html",
            )

        body = _render_apply_form_html(guild, form, session)
        return web.Response(
            text=_layout_page(
                title=f"{form['name']} — {guild.name}",
                body_html=body,
                session=session,
                is_owner=server._is_owner_session(session),
            ),
            content_type="text/html",
        )

    async def handle_apply_form_post(request: web.Request) -> web.StreamResponse:
        guild_id = _parse_int_id(request.match_info.get("guild_id"))
        form_id = _parse_int_id(request.match_info.get("form_id"))
        if guild_id is None or form_id is None:
            raise web.HTTPNotFound(text="Application form not found.")

        session = await server._get_session_async(request)
        if session is None:
            next_path = quote(f"/apply/{guild_id}/{form_id}", safe="/")
            raise web.HTTPFound(f"/auth/login?next={next_path}")

        guild = server.bot.get_guild(guild_id)
        if guild is None:
            raise web.HTTPNotFound(text="Server not found.")

        post_data = await request.post()
        submitted_csrf = str(post_data.get("csrf_token", "")).strip()
        if not submitted_csrf or not hmac.compare_digest(
            submitted_csrf, session.csrf_token
        ):
            raise web.HTTPForbidden(text="Invalid CSRF token.")

        store = get_staff_ops_store(server.bot.db)
        form = await server.bot.db.run(store.get_form, form_id)
        if form is None or str(form["guild_id"]) != str(guild_id) or not form["enabled"]:
            raise web.HTTPNotFound(text="Application form not found or closed.")

        is_member, member_obj = await _check_applicant_membership(guild, session)
        if not is_member:
            raise web.HTTPForbidden(
                text="You must be a member of this server to submit an application."
            )

        questions = list(form["questions"])
        answers: list[dict[str, str]] = []
        prefill: dict[int, str] = {}
        missing = False
        for idx, question in enumerate(questions):
            val = str(post_data.get(f"q_{idx}", "")).strip()[:MAX_ANSWER_LENGTH]
            prefill[idx] = val
            if not val:
                missing = True
            answers.append({"question": question, "answer": val})

        if missing:
            body = _render_apply_form_html(
                guild,
                form,
                session,
                error_msg="Please answer all questions before submitting.",
                prefill=prefill,
            )
            return web.Response(
                status=400,
                text=_layout_page(
                    title=f"{form['name']} — {guild.name}",
                    body_html=body,
                    session=session,
                    is_owner=server._is_owner_session(session),
                ),
                content_type="text/html",
            )

        sub = await server.bot.db.run(
            store.create_submission,
            guild_id,
            form_id,
            session.user_id,
            session.global_name or session.username,
            answers,
        )
        await post_application_review_card(
            server.bot,
            guild,
            form,
            sub,
            applicant=member_obj,
        )

        body = f"""
        <div class="card">
          <div class="alert alert-ok" style="margin-bottom:12px;">
            Your <strong>{html.escape(form['name'])}</strong> application (<strong>#{sub['id']}</strong>) has been submitted!
          </div>
          <p class="muted" style="margin:0 0 16px;">
            The staff team for <strong>{html.escape(guild.name)}</strong> has been notified and will review your application soon.
            Keep your Discord DMs open to receive status updates.
          </p>
          <div style="display:flex;gap:8px;flex-wrap:wrap;">
            <a class="btn btn-primary" href="/apply/{guild_id}">← Back to Applications</a>
            <a class="btn btn-ghost" href="/dashboard/{guild_id}">Open Server Dashboard</a>
          </div>
        </div>
        """
        return web.Response(
            text=_layout_page(
                title=f"Application Submitted — {guild.name}",
                body_html=body,
                session=session,
                is_owner=server._is_owner_session(session),
            ),
            content_type="text/html",
        )

    async def handle_dashboard_applications(request: web.Request) -> web.StreamResponse:
        guild_id = _parse_int_id(request.match_info.get("guild_id"))
        if guild_id is None:
            raise web.HTTPNotFound(text="Server not found.")

        session = await server._get_session_async(request)
        if session is None:
            next_path = quote(f"/dashboard/{guild_id}/applications", safe="/")
            raise web.HTTPFound(f"/auth/login?next={next_path}")

        oauth_guild = next(
            (g for g in session.guilds if str(g.get("id")) == str(guild_id)),
            None,
        )
        guild = server.bot.get_guild(guild_id)
        owner_override = is_bot_owner(session.user_id, server.bot)
        if guild is None or (oauth_guild is None and not owner_override):
            raise web.HTTPNotFound(text="Server not found.")

        is_admin, is_staff, _ = await server._allowed_categories_for_user_async(
            guild, session.user_id, oauth_guild
        )
        member, _ = await server._resolve_guild_member(guild, session.user_id)
        config = server.bot.config_store.get(guild_id)
        is_manager = is_admin or (
            member is not None and is_staff_mod_manager(member, config, bot=server.bot)
        )
        if not (is_staff or is_manager):
            raise web.HTTPForbidden(text="Staff access is required to view applications.")

        store = get_staff_ops_store(server.bot.db)
        forms = await server.bot.db.run(store.list_forms, guild_id, enabled_only=False)
        submissions = await server.bot.db.run(store.list_submissions, guild_id, limit=50)
        forms_by_id = {int(f["id"]): f for f in forms}

        form_rows: list[str] = []
        for f in forms:
            pill = (
                '<span class="pill pill-open">Open</span>'
                if f["enabled"]
                else '<span class="pill">Closed</span>'
            )
            toggle_btn = (
                f'<button class="btn btn-ghost btn-sm" type="button" '
                f'onclick="toggleAppForm({f["id"]})">{"Close" if f["enabled"] else "Open"}</button>'
                if is_manager
                else ""
            )
            form_rows.append(
                f"""
                <tr>
                  <td><strong>#{f['id']} {html.escape(f['name'])}</strong></td>
                  <td>{pill}</td>
                  <td>{len(f['questions'])}</td>
                  <td><a href="/apply/{guild_id}/{f['id']}">/apply/{guild_id}/{f['id']}</a></td>
                  <td>{toggle_btn}</td>
                </tr>
                """
            )
        forms_table = (
            f"""
            <div class="table-wrap">
              <table>
                <thead><tr><th>Form</th><th>Status</th><th>Questions</th><th>Public Link</th><th></th></tr></thead>
                <tbody>{"".join(form_rows)}</tbody>
              </table>
            </div>
            """
            if form_rows
            else '<div class="empty">No application forms created yet.</div>'
        )

        sub_rows: list[str] = []
        for s in submissions:
            f_obj = forms_by_id.get(int(s["form_id"]))
            f_name = str(f_obj["name"]) if f_obj else f"Form #{s['form_id']}"
            status_val = str(s["status"]).lower()
            badge = APP_STATUS_BADGES.get(status_val, status_val.title())
            note_html = html.escape(s["review_note"]) if s.get("review_note") else "—"
            sub_rows.append(
                f"""
                <tr>
                  <td><strong>#{s['id']}</strong></td>
                  <td>{html.escape(f_name)}</td>
                  <td>{html.escape(s['username'])} <span class="muted">({html.escape(s['user_id'])})</span></td>
                  <td><span class="pill">{html.escape(badge)}</span></td>
                  <td class="muted">{note_html}</td>
                </tr>
                """
            )
        subs_table = (
            f"""
            <div class="table-wrap">
              <table>
                <thead><tr><th>ID</th><th>Department</th><th>Applicant</th><th>Status</th><th>Note</th></tr></thead>
                <tbody>{"".join(sub_rows)}</tbody>
              </table>
            </div>
            """
            if sub_rows
            else '<div class="empty">No applications submitted yet.</div>'
        )

        create_form_html = ""
        if is_manager:
            create_form_html = f"""
            <div class="card" style="margin-top:20px;">
              <h2>Create Application Form</h2>
              <form id="create-app-form" style="display:flex;flex-direction:column;gap:12px;">
                <input type="hidden" name="csrf_token" value="{html.escape(session.csrf_token)}">
                <div class="form-grid">
                  <div class="field">
                    <label>Department Name</label>
                    <input class="input" type="text" name="name" required placeholder="Moderator">
                  </div>
                  <div class="field">
                    <label>Review Channel ID (Optional)</label>
                    <input class="input" type="text" name="review_channel_id" placeholder="123456789012345678">
                  </div>
                  <div class="field">
                    <label>Accepted Role ID (Optional)</label>
                    <input class="input" type="text" name="accepted_role_id" placeholder="123456789012345678">
                  </div>
                </div>
                <div class="field">
                  <label>Description</label>
                  <input class="input" type="text" name="description" placeholder="Short description for applicants">
                </div>
                <div class="field">
                  <label>Questions (one per line or pipe-separated)</label>
                  <textarea class="input" name="questions" rows="4" required placeholder="Why do you want to join?&#10;What is your timezone?"></textarea>
                </div>
                <div>
                  <button class="btn btn-primary" type="submit">Create Form</button>
                </div>
              </form>
            </div>
            <script>
              const _csrf = {json.dumps(session.csrf_token)};
              async function toggleAppForm(formId) {{
                const res = await fetch("/api/dashboard/{guild_id}/applications/forms", {{
                  method: "POST",
                  headers: {{"Content-Type": "application/json", "X-CSRF-Token": _csrf}},
                  body: JSON.stringify({{action: "toggle", form_id: formId, csrf_token: _csrf}})
                }});
                if (res.ok) window.location.reload();
              }}
              const formEl = document.getElementById("create-app-form");
              if (formEl) {{
                formEl.addEventListener("submit", async (e) => {{
                  e.preventDefault();
                  const fd = new FormData(formEl);
                  const res = await fetch("/api/dashboard/{guild_id}/applications/forms", {{
                    method: "POST",
                    headers: {{"Content-Type": "application/json", "X-CSRF-Token": _csrf}},
                    body: JSON.stringify({{
                      action: "create",
                      csrf_token: _csrf,
                      name: fd.get("name"),
                      description: fd.get("description"),
                      review_channel_id: fd.get("review_channel_id"),
                      accepted_role_id: fd.get("accepted_role_id"),
                      questions: fd.get("questions"),
                    }})
                  }});
                  if (res.ok) window.location.reload();
                }});
              }}
            </script>
            """

        body = f"""
        <div style="margin-bottom:14px;display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:8px;">
          <a class="meta-pill" href="/dashboard/{guild_id}">← Back to {html.escape(guild.name)} Dashboard</a>
          <a class="btn btn-ghost btn-sm" href="/apply/{guild_id}" target="_blank" rel="noopener noreferrer">Public Apply Portal ↗</a>
        </div>
        <div class="section-head" style="margin-top:0;">
          <h1>Staff Applications — {html.escape(guild.name)}</h1>
        </div>
        {forms_table}
        {create_form_html}
        <div class="section-head" style="margin-top:26px;">
          <h2>Recent Submissions ({len(submissions)})</h2>
        </div>
        {subs_table}
        """
        return web.Response(
            text=_layout_page(
                title=f"Applications — {guild.name}",
                body_html=body,
                session=session,
                is_owner=server._is_owner_session(session),
            ),
            content_type="text/html",
        )

    async def handle_api_applications_forms(request: web.Request) -> web.StreamResponse:
        guild_id = _parse_int_id(request.match_info.get("guild_id"))
        if guild_id is None:
            raise web.HTTPNotFound(text="Server not found.")

        session = await server._get_session_async(request)
        if session is None:
            return web.json_response({"error": "Authentication required."}, status=401)

        oauth_guild = next(
            (g for g in session.guilds if str(g.get("id")) == str(guild_id)),
            None,
        )
        guild = server.bot.get_guild(guild_id)
        owner_override = is_bot_owner(session.user_id, server.bot)
        if guild is None or (oauth_guild is None and not owner_override):
            return web.json_response({"error": "Server not found."}, status=404)

        is_admin, _, _ = await server._allowed_categories_for_user_async(
            guild, session.user_id, oauth_guild
        )
        member, _ = await server._resolve_guild_member(guild, session.user_id)
        config = server.bot.config_store.get(guild_id)
        is_manager = is_admin or (
            member is not None and is_staff_mod_manager(member, config, bot=server.bot)
        )
        if not is_manager:
            return web.json_response(
                {"error": "Admin or Mod Manager access required."}, status=403
            )

        payload: dict[str, Any]
        if request.content_type == "application/json":
            try:
                raw_json = await request.json()
            except Exception:
                return web.json_response({"error": "Invalid JSON body."}, status=400)
            payload = raw_json if isinstance(raw_json, dict) else {}
        else:
            form_data = await request.post()
            payload = {str(k): v for k, v in form_data.items()}

        submitted_csrf = str(
            request.headers.get("X-CSRF-Token")
            or payload.get("csrf_token")
            or ""
        ).strip()
        if not submitted_csrf or not hmac.compare_digest(
            submitted_csrf, session.csrf_token
        ):
            return web.json_response({"error": "Invalid CSRF token."}, status=403)

        store = get_staff_ops_store(server.bot.db)
        action = str(payload.get("action") or "create").strip().lower()

        if action == "toggle":
            fid = _parse_int_id(payload.get("form_id"))
            if fid is None:
                return web.json_response({"error": "Invalid form_id."}, status=400)
            enabled_arg = (
                bool(payload["enabled"]) if "enabled" in payload and payload["enabled"] is not None else None
            )
            updated = await server.bot.db.run(
                store.toggle_form, guild_id, fid, enabled=enabled_arg
            )
            if updated is None:
                return web.json_response({"error": "Form not found."}, status=404)
            return web.json_response({"ok": True, "form": updated})

        if action == "delete":
            fid = _parse_int_id(payload.get("form_id"))
            if fid is None:
                return web.json_response({"error": "Invalid form_id."}, status=400)
            deleted = await server.bot.db.run(store.delete_form, guild_id, fid)
            if not deleted:
                return web.json_response({"error": "Form not found."}, status=404)
            return web.json_response({"ok": True, "deleted": True})

        # Create form
        name = str(payload.get("name") or "").strip()
        description = str(payload.get("description") or "").strip()
        raw_q = payload.get("questions")
        questions: list[str]
        if isinstance(raw_q, list):
            questions = [str(q).strip() for q in raw_q if str(q).strip()]
        elif isinstance(raw_q, str):
            if "|" in raw_q and "\n" not in raw_q:
                questions = [q.strip() for q in raw_q.split("|") if q.strip()]
            else:
                questions = [q.strip() for q in raw_q.splitlines() if q.strip()]
        else:
            questions = []

        if not name or not questions:
            return web.json_response(
                {"error": "Form name and at least one question are required."},
                status=400,
            )

        rev_ch = _parse_int_id(payload.get("review_channel_id"))
        acc_role = _parse_int_id(payload.get("accepted_role_id"))
        created = await server.bot.db.run(
            store.create_form,
            guild_id,
            name,
            questions,
            description=description,
            review_channel_id=rev_ch,
            accepted_role_id=acc_role,
        )
        return web.json_response({"ok": True, "form": created}, status=201)

    app.router.add_get("/apply/{guild_id}", handle_apply_index)
    app.router.add_get("/apply/{guild_id}/{form_id}", handle_apply_form_get)
    app.router.add_post("/apply/{guild_id}/{form_id}", handle_apply_form_post)
    app.router.add_get(
        "/dashboard/{guild_id}/applications", handle_dashboard_applications
    )
    app.router.add_post(
        "/api/dashboard/{guild_id}/applications/forms", handle_api_applications_forms
    )


# ----------------------------------------------------------------------
# LOA Overlap Helper (used by Staff Profile & Weekly Quota Digest)
# ----------------------------------------------------------------------


def estimate_loa_end_ts(loa: dict[str, Any]) -> float:
    """Estimate the UTC epoch timestamp when an LOA ends from its ``duration_text``."""
    created_at = float(loa.get("created_at") or 0.0)
    reviewed_at = loa.get("reviewed_at")
    anchor = (
        max(created_at, float(reviewed_at))
        if isinstance(reviewed_at, (int, float)) and reviewed_at > 0
        else created_at
    )
    text = str(loa.get("duration_text") or "").strip()

    # Explicit ISO dates (e.g. "2026-12-20 to 2026-12-28")
    iso_dates = _ISO_DATE_RE.findall(text)
    if iso_dates:
        parsed_ends: list[float] = []
        for raw_d in iso_dates:
            try:
                dt = datetime.fromisoformat(raw_d).replace(
                    hour=23, minute=59, second=59, tzinfo=timezone.utc
                )
                parsed_ends.append(dt.timestamp())
            except ValueError:
                pass
        if parsed_ends:
            return max(anchor, max(parsed_ends))

    total_seconds = 0.0
    for match in _DURATION_TOKEN_RE.finditer(text):
        amount = float(match.group(1))
        unit = match.group(2).lower()
        if unit.startswith("mo"):
            total_seconds += amount * 30 * 86400.0
        elif unit.startswith("w"):
            total_seconds += amount * 7 * 86400.0
        elif unit.startswith("d"):
            total_seconds += amount * 86400.0
        elif unit.startswith("h"):
            total_seconds += amount * 3600.0

    if total_seconds <= 0:
        total_seconds = float(DEFAULT_LOA_DURATION_SECONDS)
    return anchor + total_seconds


def is_loa_overlapping_window(
    loa: dict[str, Any], window_start: float, window_end: float
) -> bool:
    """Return True if an approved LOA overlaps ``[window_start, window_end]``."""
    if str(loa.get("status") or "").strip().lower() != "approved":
        return False
    loa_start = float(loa.get("created_at") or 0.0)
    loa_end = estimate_loa_end_ts(loa)
    return loa_start <= window_end and loa_end >= window_start


# ----------------------------------------------------------------------
# 3. Unified Staff Profile (/staff profile [member])
# ----------------------------------------------------------------------


def _query_user_session_stats(
    db: BotDatabase, guild_id: int, user_id: int, *, since_ts: float
) -> dict[str, int]:
    with db._lock:
        try:
            all_hosted = db._conn.execute(
                """
                SELECT COUNT(*) AS cnt FROM session_history
                WHERE guild_id = ? AND event_type = 'start' AND host_id = ?
                """,
                (int(guild_id), int(user_id)),
            ).fetchone()
            recent_hosted = db._conn.execute(
                """
                SELECT COUNT(*) AS cnt FROM session_history
                WHERE guild_id = ? AND event_type = 'start' AND host_id = ? AND created_at >= ?
                """,
                (int(guild_id), int(user_id), float(since_ts)),
            ).fetchone()
            cohosted = db._conn.execute(
                """
                SELECT COUNT(*) AS cnt FROM session_history
                WHERE guild_id = ? AND event_type = 'start' AND cohost_id = ?
                """,
                (int(guild_id), int(user_id)),
            ).fetchone()
        except sqlite3.OperationalError:
            return {"hosted_all": 0, "hosted_7d": 0, "cohosted_all": 0}
    return {
        "hosted_all": int(all_hosted["cnt"]) if all_hosted is not None else 0,
        "hosted_7d": int(recent_hosted["cnt"]) if recent_hosted is not None else 0,
        "cohosted_all": int(cohosted["cnt"]) if cohosted is not None else 0,
    }


async def build_staff_profile_embed(
    bot: Any,
    guild: discord.Guild,
    member: discord.abc.User | Any,
    *,
    now: float | None = None,
) -> discord.Embed:
    """Build a unified staff profile embed combining shifts, LOA, infractions, feedback, and SSU stats."""
    ts = time.time() if now is None else float(now)
    window_start = ts - QUOTA_WINDOW_SECONDS
    config = bot.config_store.get(guild.id) if hasattr(bot, "config_store") else None
    quota_minutes = (
        int(getattr(config, "shift_quota_minutes", DEFAULT_SHIFT_QUOTA_MINUTES))
        if config is not None
        else DEFAULT_SHIFT_QUOTA_MINUTES
    )

    store = get_staff_ops_store(bot.db)
    shift_summary: dict[str, Any] = await bot.db.run(
        bot.db.get_user_shift_summary,
        guild.id,
        member.id,
        quota_since_ts=window_start,
        recent_limit=5,
        now=ts,
    )
    loas: list[dict[str, Any]] = await bot.db.run(
        bot.db.list_loas, guild.id, user_id=member.id, limit=15
    )
    all_infractions: list[dict[str, Any]] = await bot.db.run(
        _list_infractions_with_expiry, bot.db, guild.id, member.id, limit=100
    )
    feedback_summary: dict[str, Any] = await bot.db.run(
        store.get_staff_feedback_summary, guild.id, member.id
    )
    ssu_stats: dict[str, int] = await bot.db.run(
        _query_user_session_stats, bot.db, guild.id, member.id, since_ts=window_start
    )

    # Duty status & shifts
    active_shift = shift_summary.get("active_shift")
    if active_shift is not None and active_shift.break_started_at is not None:
        duty_status = f"☕ On Break (since <t:{int(active_shift.break_started_at)}:R>)"
    elif active_shift is not None:
        duty_status = f"🟢 On Duty (since <t:{int(active_shift.started_at)}:R>)"
    else:
        duty_status = "⚫ Offline"

    period_secs = float(shift_summary.get("period_shift_seconds") or 0.0)
    total_secs = float(shift_summary.get("total_shift_seconds") or 0.0)
    shift_count = int(shift_summary.get("shift_count") or 0)

    # Active / approved LOA
    active_loa = next(
        (loa for loa in loas if is_loa_overlapping_window(loa, ts, ts)),
        None,
    )
    excused_loa = active_loa or next(
        (loa for loa in loas if is_loa_overlapping_window(loa, window_start, ts)),
        None,
    )

    if quota_minutes <= 0:
        quota_text = "No Quota Configured"
    else:
        quota_secs = quota_minutes * 60.0
        pct = round((period_secs / quota_secs) * 100)
        if period_secs >= quota_secs:
            quota_text = f"**{pct}%** — ✅ Met ({format_duration_human(period_secs)} / {format_duration_human(quota_secs)})"
        elif excused_loa is not None:
            quota_text = f"**{pct}%** — 🛡️ Excused (Approved LOA)"
        else:
            quota_text = f"**{pct}%** — ⏳ In Progress ({format_duration_human(period_secs)} / {format_duration_human(quota_secs)})"

    # Infractions breakdown
    active_inf = [r for r in all_infractions if is_infraction_active(r, now=ts)]
    voided_inf = [r for r in all_infractions if _is_voided_record(r)]
    expired_inf = [
        r
        for r in all_infractions
        if not _is_voided_record(r) and not is_infraction_active(r, now=ts)
    ]

    if active_inf:
        latest = active_inf[0]
        exp_ts = latest.get("expires_at")
        exp_part = (
            f" • expires <t:{int(exp_ts)}:R>"
            if isinstance(exp_ts, (int, float)) and exp_ts > 0
            else ""
        )
        latest_summary = (
            f"\nLatest: **Case #{latest['case_number']}** ({latest['action_type']}) — "
            f"{_truncate(str(latest['reason']), 120)}{exp_part}"
        )
    else:
        latest_summary = "\nNo active infractions."

    infraction_value = (
        f"Active: **{len(active_inf)}** • Expired: **{len(expired_inf)}** • Voided: **{len(voided_inf)}**"
        f"{latest_summary}"
    )

    # LOA section
    if active_loa is not None:
        loa_value = (
            f"🛡️ **Approved LOA** (#{active_loa['id']})\n"
            f"Duration: **{active_loa['duration_text']}**\n"
            f"Reason: {_truncate(str(active_loa['reason']), 200)}"
        )
    else:
        pending_loa = next(
            (loa for loa in loas if str(loa.get("status") or "").lower() == "pending"),
            None,
        )
        if pending_loa is not None:
            loa_value = (
                f"⏳ Pending LOA (#{pending_loa['id']}) — {pending_loa['duration_text']}"
            )
        else:
            loa_value = "None"

    # Feedback section
    fb_count = int(feedback_summary.get("count") or 0)
    fb_avg = feedback_summary.get("avg_rating")
    if fb_count > 0 and fb_avg is not None:
        stars = "⭐" * max(1, min(5, int(round(float(fb_avg)))))
        feedback_value = (
            f"{stars} **{float(fb_avg):.2f} / 5.00** "
            f"({fb_count} review{'s' if fb_count != 1 else ''})"
        )
    else:
        feedback_value = "No feedback ratings yet."

    # SSU hosting section
    ssu_parts = [
        f"Hosted: **{ssu_stats['hosted_all']}** all-time (**{ssu_stats['hosted_7d']}** in last 7d)"
    ]
    if ssu_stats["cohosted_all"] > 0:
        ssu_parts.append(f"Co-hosted: **{ssu_stats['cohosted_all']}**")
    ssu_value = " • ".join(ssu_parts)

    display_name = (
        getattr(member, "display_name", None)
        or getattr(member, "name", None)
        or f"User {member.id}"
    )
    mention = getattr(member, "mention", f"<@{member.id}>")
    embed = discord.Embed(
        title=f"Staff Profile — {display_name}",
        description=f"{mention} • **Status:** {duty_status}",
        colour=guild_embed_colour(bot, guild.id, APP_PENDING_COLOUR),
        timestamp=datetime.fromtimestamp(ts, tz=timezone.utc),
    )
    avatar_url = _resolve_avatar_url(member)
    if avatar_url:
        embed.set_thumbnail(url=avatar_url)

    embed.add_field(
        name="Shift Activity (7d)",
        value=format_duration_human(period_secs),
        inline=True,
    )
    embed.add_field(
        name="All-Time Shifts",
        value=f"{format_duration_human(total_secs)} ({shift_count} shift{'s' if shift_count != 1 else ''})",
        inline=True,
    )
    embed.add_field(name="Weekly Quota", value=quota_text, inline=False)
    embed.add_field(name="Leave of Absence (LOA)", value=loa_value[:1024], inline=False)
    embed.add_field(name="Infractions", value=infraction_value[:1024], inline=False)
    embed.add_field(name="Staff Feedback", value=feedback_value, inline=True)
    embed.add_field(name="SSU Hosting", value=ssu_value, inline=True)

    guild_name = getattr(guild, "name", None) or "Staff Operations"
    embed.set_footer(
        text=f"{guild_name} • Staff Profile • ID {member.id}",
        icon_url=_resolve_guild_icon_url(guild),
    )
    return embed


def attach_staff_profile_command(
    staff_group: app_commands.Group, bot: ErlcBot
) -> app_commands.Command[Any, ..., Any]:
    """Attach `/staff profile [member]` onto the existing `/staff` command group."""
    existing = staff_group.get_command("profile")
    if existing is not None:
        return existing  # type: ignore[return-value]

    @staff_group.command(
        name="profile",
        description="View a unified staff profile (shifts, quota, LOA, infractions, feedback, SSU stats)",
    )
    @app_commands.describe(
        member="Staff member to inspect (defaults to yourself)"
    )
    async def staff_profile_cmd(
        interaction: discord.Interaction,
        member: discord.Member | None = None,
    ) -> None:
        if interaction.guild is None:
            await interaction.response.send_message(
                "This command can only be used inside a server.",
                ephemeral=True,
            )
            return

        config = bot.config_store.get(interaction.guild.id)
        if not _is_any_staff(interaction.user, config, bot=bot):
            await interaction.response.send_message(
                f"{em('failure', '❌')} Only authorized staff can view staff profiles.",
                ephemeral=True,
            )
            return

        target: discord.abc.User = member if member is not None else interaction.user
        if getattr(target, "bot", False):
            await interaction.response.send_message(
                f"{em('failure', '❌')} Bots do not have staff profiles.",
                ephemeral=True,
            )
            return

        embed = await build_staff_profile_embed(bot, interaction.guild, target)
        await interaction.response.send_message(embed=embed, ephemeral=True)

    return staff_profile_cmd


# ----------------------------------------------------------------------
# 4. Weekly Automated Quota Digest
# ----------------------------------------------------------------------


def iso_week_key(dt: datetime | None = None) -> str:
    """Return the ISO week identifier ``YYYY-Www`` in UTC."""
    target = (dt or datetime.now(timezone.utc)).astimezone(timezone.utc)
    iso = target.isocalendar()
    return f"{iso.year}-W{iso.week:02d}"


def _query_period_shift_totals_by_user(
    db: BotDatabase, guild_id: int, since_ts: float, now: float
) -> dict[int, tuple[str, float]]:
    """Return ``{user_id: (username, total_seconds_in_window)}`` including live shifts."""
    totals: dict[int, tuple[str, float]] = {}
    with db._lock:
        rows = db._conn.execute(
            """
            SELECT user_id, MAX(username) AS username,
                   COALESCE(SUM(duration_seconds), 0) AS total_seconds
            FROM staff_shifts
            WHERE guild_id = ? AND ended_at IS NOT NULL AND started_at >= ?
            GROUP BY user_id
            """,
            (int(guild_id), float(since_ts)),
        ).fetchall()
        for r in rows:
            totals[int(r["user_id"])] = (str(r["username"]), float(r["total_seconds"]))

        active_rows = db._conn.execute(
            """
            SELECT * FROM staff_shifts
            WHERE guild_id = ? AND ended_at IS NULL AND started_at >= ?
            """,
            (int(guild_id), float(since_ts)),
        ).fetchall()
        for r in active_rows:
            uid = int(r["user_id"])
            uname = str(r["username"])
            brk = float(r["break_seconds"] or 0.0)
            if r["break_started_at"] is not None:
                brk += max(0.0, now - float(r["break_started_at"]))
            elapsed = max(0.0, (now - float(r["started_at"])) - brk)
            prev_name, prev_secs = totals.get(uid, (uname, 0.0))
            totals[uid] = (prev_name or uname, prev_secs + elapsed)
    return totals


def _collect_guild_staff_roster(
    guild: discord.Guild,
    config: GuildConfig | Any | None,
    shift_totals: dict[int, tuple[str, float]],
) -> dict[int, str]:
    """Build ``{user_id: display_name}`` for all configured staff + anyone who logged shifts."""
    roster: dict[int, str] = {}
    staff_role_ids: set[int] = set()
    staff_user_ids: set[int] = set()
    if config is not None:
        staff_role_ids = (
            _extract_id_set(getattr(config, "allowed_role_ids", None))
            | _extract_id_set(getattr(config, "admin_role_ids", None))
            | _extract_id_set(getattr(config, "mod_manager_role_ids", None))
            | _extract_id_set(getattr(config, "mod_role_ids", None))
        )
        staff_user_ids = (
            _extract_id_set(getattr(config, "admin_user_ids", None))
            | _extract_id_set(getattr(config, "mod_manager_user_ids", None))
            | _extract_id_set(getattr(config, "mod_user_ids", None))
        )

    members = getattr(guild, "members", None) or []
    for m in members:
        if getattr(m, "bot", False):
            continue
        uid = getattr(m, "id", None)
        if not isinstance(uid, int) or isinstance(uid, bool):
            continue
        if uid in staff_user_ids or (staff_role_ids & _member_role_ids(m)):
            roster[uid] = (
                getattr(m, "display_name", None)
                or getattr(m, "name", None)
                or str(uid)
            )

    for uid, (uname, _) in shift_totals.items():
        if uid not in roster:
            roster[uid] = uname

    return roster


async def build_weekly_quota_digest_embed(
    bot: Any,
    guild: discord.Guild,
    config: GuildConfig | Any | None = None,
    *,
    now: float | None = None,
) -> discord.Embed:
    """Build the weekly staff quota compliance digest embed for ``guild``."""
    ts = time.time() if now is None else float(now)
    dt = datetime.fromtimestamp(ts, tz=timezone.utc)
    week_key = iso_week_key(dt)
    window_start = ts - QUOTA_WINDOW_SECONDS

    cfg = config if config is not None else (
        bot.config_store.get(guild.id) if hasattr(bot, "config_store") else None
    )
    quota_minutes = (
        int(getattr(cfg, "shift_quota_minutes", DEFAULT_SHIFT_QUOTA_MINUTES))
        if cfg is not None
        else DEFAULT_SHIFT_QUOTA_MINUTES
    )
    quota_seconds = max(0, quota_minutes) * 60.0

    shift_totals = await bot.db.run(
        _query_period_shift_totals_by_user, bot.db, guild.id, window_start, ts
    )
    approved_loas: list[dict[str, Any]] = await bot.db.run(
        bot.db.list_loas, guild.id, status="approved", limit=200
    )
    excused_ids = {
        int(loa["user_id"])
        for loa in approved_loas
        if is_loa_overlapping_window(loa, window_start, ts)
    }

    roster = _collect_guild_staff_roster(guild, cfg, shift_totals)
    met: list[tuple[int, str, float]] = []
    excused: list[tuple[int, str, float]] = []
    missed: list[tuple[int, str, float]] = []

    for uid, name in roster.items():
        secs = shift_totals.get(uid, (name, 0.0))[1]
        if quota_seconds > 0 and secs >= quota_seconds:
            met.append((uid, name, secs))
        elif quota_seconds == 0 and secs > 0:
            met.append((uid, name, secs))
        elif uid in excused_ids:
            excused.append((uid, name, secs))
        else:
            missed.append((uid, name, secs))

    met.sort(key=lambda item: (-item[2], item[1].lower()))
    excused.sort(key=lambda item: (-item[2], item[1].lower()))
    missed.sort(key=lambda item: (-item[2], item[1].lower()))

    # Optional SSU hosts, ticket SLA, and staff feedback summaries (best-effort)
    top_hosts: list[dict[str, Any]] = []
    if hasattr(bot.db, "get_session_host_stats"):
        try:
            top_hosts = await bot.db.run(
                bot.db.get_session_host_stats, guild.id, since_ts=window_start, limit=5
            )
        except Exception:
            top_hosts = []

    sla_stats: dict[str, Any] = {}
    if hasattr(bot.db, "get_ticket_sla_stats"):
        try:
            sla_stats = await bot.db.run(bot.db.get_ticket_sla_stats, guild.id)
        except Exception:
            sla_stats = {}

    store = get_staff_ops_store(bot.db)
    fb_summary = await bot.db.run(
        store.get_guild_feedback_summary, guild.id, since_ts=window_start
    )

    quota_label = (
        format_duration_human(quota_seconds) if quota_seconds > 0 else "Disabled"
    )
    embed = discord.Embed(
        title=f"📊 Weekly Staff Quota Digest — {week_key}",
        description=(
            f"7-day activity summary for **{guild.name}** • Target Quota: **{quota_label}**\n"
            f"✅ Met: **{len(met)}** • 🛡️ Excused (LOA): **{len(excused)}** • ❌ Missed: **{len(missed)}**"
        ),
        colour=resolve_embed_colour(cfg, APP_PENDING_COLOUR),
        timestamp=dt,
    )

    met_lines = [
        f"• <@{uid}> — **{format_duration_human(secs)}**" for uid, _, secs in met
    ]
    excused_lines = [
        f"• <@{uid}> — {format_duration_human(secs)} *(Approved LOA)*"
        for uid, _, secs in excused
    ]
    missed_lines = [
        f"• <@{uid}> — {format_duration_human(secs)}" for uid, _, secs in missed
    ]

    embed.add_field(
        name=f"✅ Met Quota ({len(met)})",
        value=_format_joined_lines(met_lines) if met_lines else "None",
        inline=False,
    )
    embed.add_field(
        name=f"🛡️ Excused — Approved LOA ({len(excused)})",
        value=_format_joined_lines(excused_lines) if excused_lines else "None",
        inline=False,
    )
    embed.add_field(
        name=f"❌ Missed Quota ({len(missed)})",
        value=_format_joined_lines(missed_lines) if missed_lines else "None",
        inline=False,
    )

    if top_hosts:
        host_lines = [
            f"{idx}. <@{h['host_id']}> — **{h['hosted_count']}** SSU{'s' if h['hosted_count'] != 1 else ''}"
            for idx, h in enumerate(top_hosts, start=1)
        ]
        embed.add_field(
            name="🎮 Top SSU Hosts (7d)",
            value=_format_joined_lines(host_lines),
            inline=True,
        )

    ops_lines: list[str] = []
    if sla_stats and int(sla_stats.get("total") or 0) > 0:
        avg_resp = (
            format_duration_human(sla_stats["avg_first_response"])
            if sla_stats.get("avg_first_response") is not None
            else "N/A"
        )
        avg_dur = (
            format_duration_human(sla_stats["avg_duration"])
            if sla_stats.get("avg_duration") is not None
            else "N/A"
        )
        ops_lines.append(
            f"Tickets Archived: **{sla_stats['total']}** (Resp: {avg_resp} • Dur: {avg_dur})"
        )
    if fb_summary.get("count", 0) > 0 and fb_summary.get("avg_rating") is not None:
        ops_lines.append(
            f"Staff Feedback (7d): **{fb_summary['avg_rating']:.2f} ⭐** ({fb_summary['count']} reviews)"
        )
    if ops_lines:
        embed.add_field(
            name="📈 Tickets & Feedback",
            value="\n".join(ops_lines)[:1024],
            inline=True,
        )

    embed.set_footer(
        text=f"{guild.name} • Weekly Quota Digest • {week_key}",
        icon_url=_resolve_guild_icon_url(guild),
    )
    return embed


def _resolve_quota_digest_channel(
    bot: Any, guild: discord.Guild, config: GuildConfig | Any | None
) -> Any | None:
    if config is not None:
        for attr in ("quota_digest_channel_id", "staff_shifts_channel_id"):
            cid = _parse_int_id(getattr(config, attr, None))
            if cid is not None:
                ch = resolve_text_channel(guild, cid, bot=bot)
                if ch is not None:
                    return ch
    return resolve_log_channel(bot, guild, config)


async def run_manual_quota_digest(
    bot: Any,
    guild: discord.Guild,
    *,
    channel: discord.abc.Messageable | None = None,
    now: float | None = None,
    record_run: bool = False,
) -> tuple[discord.Embed, discord.Message | None]:
    """Generate (and optionally send) a weekly quota digest on demand."""
    ts = time.time() if now is None else float(now)
    cfg = bot.config_store.get(guild.id) if hasattr(bot, "config_store") else None
    embed = await build_weekly_quota_digest_embed(bot, guild, cfg, now=ts)

    target_channel: Any = channel
    if target_channel is None and record_run:
        target_channel = _resolve_quota_digest_channel(bot, guild, cfg)

    sent_msg: discord.Message | None = None
    if target_channel is not None and hasattr(target_channel, "send"):
        sent_msg = await target_channel.send(
            embed=embed,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        if record_run:
            store = get_staff_ops_store(bot.db)
            wk = iso_week_key(datetime.fromtimestamp(ts, tz=timezone.utc))
            await bot.db.run(store.record_quota_digest_run, guild.id, wk, sent_at=ts)

    return embed, sent_msg


async def run_weekly_quota_digest_tick(
    bot: Any, *, now_dt: datetime | None = None
) -> list[int]:
    """Periodic tick that dispatches each guild's weekly quota digest once per ISO week.

    Returns the list of guild IDs that had a digest posted during this tick.
    """
    dt = (now_dt or datetime.now(timezone.utc)).astimezone(timezone.utc)
    ts = dt.timestamp()
    week_key = iso_week_key(dt)
    store = get_staff_ops_store(bot.db)
    sent_guilds: list[int] = []

    for guild in list(getattr(bot, "guilds", []) or []):
        cfg = bot.config_store.get(guild.id) if hasattr(bot, "config_store") else None
        if cfg is None or not bool(getattr(cfg, "quota_digest_enabled", False)):
            continue

        try:
            target_weekday = int(getattr(cfg, "quota_digest_weekday", 6))
        except (TypeError, ValueError):
            target_weekday = 6
        try:
            target_hour = int(getattr(cfg, "quota_digest_hour_utc", 18))
        except (TypeError, ValueError):
            target_hour = 18

        target_weekday = max(0, min(6, target_weekday))
        target_hour = max(0, min(23, target_hour))

        if (dt.weekday(), dt.hour) < (target_weekday, target_hour):
            continue

        already_sent = await bot.db.run(store.has_quota_digest_run, guild.id, week_key)
        if already_sent:
            continue

        channel = _resolve_quota_digest_channel(bot, guild, cfg)
        if channel is None:
            continue

        embed = await build_weekly_quota_digest_embed(bot, guild, cfg, now=ts)
        try:
            await channel.send(
                embed=embed,
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except discord.HTTPException as exc:
            logger.warning(
                "Failed to send weekly quota digest for guild %s: %s",
                guild.id,
                exc,
            )
            continue

        await bot.db.run(store.record_quota_digest_run, guild.id, week_key, sent_at=ts)
        sent_guilds.append(guild.id)

    return sent_guilds


def attach_shift_digest_command(
    shift_group: app_commands.Group, bot: ErlcBot
) -> app_commands.Command[Any, ..., Any]:
    """Attach `/shift digest [post_to_channel]` onto the existing `/shift` command group."""
    existing = shift_group.get_command("digest")
    if existing is not None:
        return existing  # type: ignore[return-value]

    @shift_group.command(
        name="digest",
        description="Preview or post the weekly staff quota compliance digest (Mod Managers only)",
    )
    @app_commands.describe(
        post_to_channel="Optional channel to publish the digest to (omit for an ephemeral preview)"
    )
    async def shift_digest_cmd(
        interaction: discord.Interaction,
        post_to_channel: discord.TextChannel | None = None,
    ) -> None:
        if interaction.guild is None:
            await interaction.response.send_message(
                "This command can only be used inside a server.",
                ephemeral=True,
            )
            return

        config = bot.config_store.get(interaction.guild.id)
        if not is_staff_mod_manager(interaction.user, config, bot=bot):
            await interaction.response.send_message(
                f"{em('failure', '❌')} Only Mod Managers or server administrators can run the quota digest.",
                ephemeral=True,
            )
            return

        embed, sent = await run_manual_quota_digest(
            bot,
            interaction.guild,
            channel=post_to_channel,
            record_run=False,
        )
        if post_to_channel is not None and sent is not None:
            await interaction.response.send_message(
                f"{em('checkmark', '✅')} Published weekly quota digest to {post_to_channel.mention}.",
                ephemeral=True,
            )
        else:
            await interaction.response.send_message(embed=embed, ephemeral=True)

    return shift_digest_cmd
