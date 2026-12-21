"""CLI and helper for queuing pending major update notice drafts into data/bot.db."""

from __future__ import annotations

import argparse
import sys
import uuid
from pathlib import Path
from typing import Any

from erlc_bot.database import BotDatabase

DEFAULT_DB_PATH = Path(__file__).resolve().parent.parent / "data" / "bot.db"


def queue_update_draft(
    *,
    title: str,
    preview: str,
    action_required: str = "",
    changelog_url: str = "",
    default_scope: str = "licensed",
    created_by: str = "agent",
    db_path: Path = DEFAULT_DB_PATH,
) -> dict[str, Any]:
    """Insert a pending update notice draft that the owner can approve in /admin/updates."""
    db = BotDatabase(db_path)
    try:
        draft_id = uuid.uuid4().hex[:12]
        return db.create_update_draft(
            draft_id=draft_id,
            title=title,
            preview=preview,
            action_required=action_required,
            changelog_url=changelog_url,
            default_scope=default_scope,
            created_by=created_by,
        )
    finally:
        db.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Queue a pending server-owner update notice draft for approval in /admin/updates."
    )
    parser.add_argument("--title", required=True, help="Update title / version")
    parser.add_argument("--preview", required=True, help="Quick preview / what's new")
    parser.add_argument(
        "--action",
        default="",
        help="Optional action required in /setup, /customize, or Discord permissions",
    )
    parser.add_argument(
        "--url",
        default="",
        help="Optional changelog / release URL",
    )
    parser.add_argument(
        "--scope",
        choices=("licensed", "all"),
        default="licensed",
        help="Default audience when approving (default: licensed)",
    )
    parser.add_argument(
        "--db",
        type=Path,
        default=DEFAULT_DB_PATH,
        help="Path to SQLite bot.db (default: data/bot.db)",
    )
    args = parser.parse_args(argv)
    draft = queue_update_draft(
        title=args.title,
        preview=args.preview,
        action_required=args.action,
        changelog_url=args.url,
        default_scope=args.scope,
        db_path=args.db,
    )
    print(f"Queued pending update draft {draft['id']}: {draft['title']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
