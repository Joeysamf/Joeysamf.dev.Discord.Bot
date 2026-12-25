"""Community suggestions system (/suggest, /suggestion) with persistent live voting."""

from __future__ import annotations

import logging
import re
import sqlite3
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

import discord
from discord import app_commands, ui

from erlc_bot.config import GuildConfig, guild_embed_colour
from erlc_bot.emojis import em
from erlc_bot.permissions import is_erlc_mod, is_mod_manager
from erlc_bot.utils import resolve_text_channel

if TYPE_CHECKING:
    from erlc_bot.database import BotDatabase
    from erlc_bot.main import ErlcBot

logger = logging.getLogger(__name__)

MAX_SUGGESTION_CONTENT_LEN = 2000
MAX_STAFF_NOTE_LEN = 1000


@dataclass(frozen=True)
class SuggestionStatusMeta:
    key: str
    label: str
    emoji: str
    colour: discord.Colour


SUGGESTION_STATUSES: dict[str, SuggestionStatusMeta] = {
    "open": SuggestionStatusMeta(
        key="open",
        label="Open",
        emoji="💡",
        colour=discord.Colour.from_rgb(88, 101, 242),
    ),
    "under_review": SuggestionStatusMeta(
        key="under_review",
        label="Under Review",
        emoji="🔍",
        colour=discord.Colour.from_rgb(240, 178, 50),
    ),
    "approved": SuggestionStatusMeta(
        key="approved",
        label="Approved",
        emoji="✅",
        colour=discord.Colour.from_rgb(35, 165, 90),
    ),
    "implemented": SuggestionStatusMeta(
        key="implemented",
        label="Implemented",
        emoji="🚀",
        colour=discord.Colour.from_rgb(26, 188, 156),
    ),
    "denied": SuggestionStatusMeta(
        key="denied",
        label="Denied",
        emoji="❌",
        colour=discord.Colour.from_rgb(242, 63, 67),
    ),
}

VALID_SUGGESTION_STATUSES: tuple[str, ...] = tuple(SUGGESTION_STATUSES.keys())


def init_suggestions_tables(conn: sqlite3.Connection) -> None:
    """Create tables for community suggestions and per-user votes."""
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS suggestions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            guild_id TEXT NOT NULL,
            author_id TEXT NOT NULL,
            content TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'open',
            staff_note TEXT NOT NULL DEFAULT '',
            message_id TEXT,
            channel_id TEXT,
            thread_id TEXT,
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_suggestions_guild_status
            ON suggestions(guild_id, status, created_at DESC);

        CREATE TABLE IF NOT EXISTS suggestion_votes (
            suggestion_id INTEGER NOT NULL,
            user_id TEXT NOT NULL,
            vote INTEGER NOT NULL,
            PRIMARY KEY (suggestion_id, user_id)
        );
        CREATE INDEX IF NOT EXISTS idx_suggestion_votes_sugg
            ON suggestion_votes(suggestion_id, vote);
        """
    )
    conn.commit()


class SuggestionsStore:
    """SQLite persistence for guild suggestions and upvote/downvote tallies."""

    def __init__(self, db: BotDatabase) -> None:
        self.db = db
        with self.db._lock:
            init_suggestions_tables(self.db._conn)

    def create_suggestion(
        self,
        guild_id: int | str,
        author_id: int | str,
        content: str,
        *,
        channel_id: int | str | None = None,
        message_id: int | str | None = None,
        thread_id: int | str | None = None,
    ) -> dict[str, Any]:
        cleaned = content.strip()[:MAX_SUGGESTION_CONTENT_LEN]
        if not cleaned:
            raise ValueError("Suggestion content cannot be empty.")
        now = time.time()
        with self.db._lock:
            cur = self.db._conn.execute(
                """
                INSERT INTO suggestions (
                    guild_id, author_id, content, status, staff_note,
                    message_id, channel_id, thread_id, created_at, updated_at
                ) VALUES (?, ?, ?, 'open', '', ?, ?, ?, ?, ?)
                """,
                (
                    str(guild_id),
                    str(author_id),
                    cleaned,
                    str(message_id) if message_id is not None else None,
                    str(channel_id) if channel_id is not None else None,
                    str(thread_id) if thread_id is not None else None,
                    now,
                    now,
                ),
            )
            self.db._conn.commit()
            sugg_id = int(cur.lastrowid or 0)
        created = self.get_suggestion(sugg_id)
        assert created is not None
        return created

    def set_message_refs(
        self,
        suggestion_id: int,
        *,
        message_id: int | str | None = None,
        channel_id: int | str | None = None,
        thread_id: int | str | None = None,
    ) -> None:
        now = time.time()
        with self.db._lock:
            self.db._conn.execute(
                """
                UPDATE suggestions
                SET message_id = COALESCE(?, message_id),
                    channel_id = COALESCE(?, channel_id),
                    thread_id = COALESCE(?, thread_id),
                    updated_at = ?
                WHERE id = ?
                """,
                (
                    str(message_id) if message_id is not None else None,
                    str(channel_id) if channel_id is not None else None,
                    str(thread_id) if thread_id is not None else None,
                    now,
                    int(suggestion_id),
                ),
            )
            self.db._conn.commit()

    def get_vote_counts(self, suggestion_id: int) -> tuple[int, int]:
        with self.db._lock:
            row = self.db._conn.execute(
                """
                SELECT
                    COALESCE(SUM(CASE WHEN vote = 1 THEN 1 ELSE 0 END), 0) AS upvotes,
                    COALESCE(SUM(CASE WHEN vote = -1 THEN 1 ELSE 0 END), 0) AS downvotes
                FROM suggestion_votes
                WHERE suggestion_id = ?
                """,
                (int(suggestion_id),),
            ).fetchone()
        if row is None:
            return (0, 0)
        return (int(row["upvotes"]), int(row["downvotes"]))

    def get_suggestion(
        self,
        suggestion_id: int,
        *,
        guild_id: int | str | None = None,
    ) -> dict[str, Any] | None:
        with self.db._lock:
            if guild_id is not None:
                row = self.db._conn.execute(
                    "SELECT * FROM suggestions WHERE id = ? AND guild_id = ?",
                    (int(suggestion_id), str(guild_id)),
                ).fetchone()
            else:
                row = self.db._conn.execute(
                    "SELECT * FROM suggestions WHERE id = ?",
                    (int(suggestion_id),),
                ).fetchone()
        if row is None:
            return None
        up, down = self.get_vote_counts(int(row["id"]))
        return self._row_to_dict(row, upvotes=up, downvotes=down)

    def toggle_vote(
        self,
        suggestion_id: int,
        user_id: int | str,
        vote: int,
    ) -> dict[str, Any]:
        val = int(vote)
        if val not in (1, -1):
            raise ValueError("Vote must be +1 or -1.")
        sid = int(suggestion_id)
        uid = str(user_id)

        with self.db._lock:
            existing = self.db._conn.execute(
                "SELECT vote FROM suggestion_votes WHERE suggestion_id = ? AND user_id = ?",
                (sid, uid),
            ).fetchone()
            if existing is not None:
                prev = int(existing["vote"])
                if prev == val:
                    self.db._conn.execute(
                        "DELETE FROM suggestion_votes WHERE suggestion_id = ? AND user_id = ?",
                        (sid, uid),
                    )
                    action = "removed"
                    user_vote = 0
                else:
                    self.db._conn.execute(
                        "UPDATE suggestion_votes SET vote = ? WHERE suggestion_id = ? AND user_id = ?",
                        (val, sid, uid),
                    )
                    action = "switched"
                    user_vote = val
            else:
                self.db._conn.execute(
                    "INSERT INTO suggestion_votes (suggestion_id, user_id, vote) VALUES (?, ?, ?)",
                    (sid, uid, val),
                )
                action = "added"
                user_vote = val
            self.db._conn.commit()

        up, down = self.get_vote_counts(sid)
        return {
            "action": action,
            "user_vote": user_vote,
            "upvotes": up,
            "downvotes": down,
            "score": up - down,
        }

    def update_status(
        self,
        suggestion_id: int,
        guild_id: int | str,
        status: str,
        *,
        staff_note: str = "",
    ) -> dict[str, Any] | None:
        norm_status = status.strip().lower()
        if norm_status not in SUGGESTION_STATUSES:
            raise ValueError(
                f"Invalid status {status!r}. Valid statuses: {', '.join(VALID_SUGGESTION_STATUSES)}."
            )
        cleaned_note = staff_note.strip()[:MAX_STAFF_NOTE_LEN]
        now = time.time()
        with self.db._lock:
            cur = self.db._conn.execute(
                """
                UPDATE suggestions
                SET status = ?, staff_note = ?, updated_at = ?
                WHERE id = ? AND guild_id = ?
                """,
                (norm_status, cleaned_note, now, int(suggestion_id), str(guild_id)),
            )
            self.db._conn.commit()
            if int(cur.rowcount) == 0:
                return None
        return self.get_suggestion(int(suggestion_id), guild_id=guild_id)

    def list_top_suggestions(
        self,
        guild_id: int | str,
        *,
        status: str | None = None,
        limit: int = 10,
    ) -> list[dict[str, Any]]:
        gid = str(guild_id)
        lim = max(1, min(int(limit), 50))
        params: list[Any] = [gid]
        where_extra = ""
        if status is not None and status.strip():
            norm_status = status.strip().lower()
            if norm_status not in SUGGESTION_STATUSES:
                raise ValueError(f"Invalid status filter: {status!r}")
            where_extra = " AND s.status = ?"
            params.append(norm_status)
        params.append(lim)

        with self.db._lock:
            rows = self.db._conn.execute(
                f"""
                SELECT
                    s.*,
                    COALESCE(SUM(CASE WHEN v.vote = 1 THEN 1 ELSE 0 END), 0) AS upvotes,
                    COALESCE(SUM(CASE WHEN v.vote = -1 THEN 1 ELSE 0 END), 0) AS downvotes
                FROM suggestions s
                LEFT JOIN suggestion_votes v ON v.suggestion_id = s.id
                WHERE s.guild_id = ?{where_extra}
                GROUP BY s.id
                ORDER BY (upvotes - downvotes) DESC, upvotes DESC, s.created_at DESC
                LIMIT ?
                """,
                tuple(params),
            ).fetchall()

        return [
            self._row_to_dict(r, upvotes=int(r["upvotes"]), downvotes=int(r["downvotes"]))
            for r in rows
        ]

    @staticmethod
    def _row_to_dict(
        row: sqlite3.Row,
        *,
        upvotes: int,
        downvotes: int,
    ) -> dict[str, Any]:
        return {
            "id": int(row["id"]),
            "guild_id": str(row["guild_id"]),
            "author_id": str(row["author_id"]),
            "content": str(row["content"]),
            "status": str(row["status"]),
            "staff_note": str(row["staff_note"]),
            "message_id": str(row["message_id"]) if row["message_id"] is not None else None,
            "channel_id": str(row["channel_id"]) if row["channel_id"] is not None else None,
            "thread_id": str(row["thread_id"]) if row["thread_id"] is not None else None,
            "created_at": float(row["created_at"]),
            "updated_at": float(row["updated_at"]),
            "upvotes": upvotes,
            "downvotes": downvotes,
            "score": upvotes - downvotes,
        }


def _get_store(bot: Any) -> SuggestionsStore:
    existing = getattr(bot, "_suggestions_store", None)
    if isinstance(existing, SuggestionsStore) and existing.db is bot.db:
        return existing
    store = SuggestionsStore(bot.db)
    setattr(bot, "_suggestions_store", store)
    return store


def _is_suggestion_staff(member: object, config: GuildConfig | None, bot: Any) -> bool:
    if is_mod_manager(member, config, bot=bot) or is_erlc_mod(member, config, bot=bot):
        return True
    if config is not None and isinstance(member, discord.Member):
        return config.is_authorized(member)
    return False


def _resolve_suggestions_channel_id(bot: Any, guild_id: int) -> int | None:
    cfg = bot.config_store.get(guild_id) if getattr(bot, "config_store", None) else None
    if cfg is not None and hasattr(cfg, "suggestions_channel_id"):
        val = getattr(cfg, "suggestions_channel_id", None)
        if isinstance(val, int) and not isinstance(val, bool):
            return val
        return None
    db = getattr(bot, "db", None)
    if db is not None and hasattr(db, "get_meta"):
        raw = db.get_meta(f"suggestions_channel:{guild_id}")
        if raw and raw.isdigit():
            return int(raw)
    return None


def build_suggestion_embed(
    suggestion: dict[str, Any],
    *,
    author: discord.abc.User | Any | None = None,
) -> discord.Embed:
    """Render a suggestion card embed reflecting live status, vote tally, and staff note."""
    status_meta = SUGGESTION_STATUSES.get(
        str(suggestion.get("status", "open")).lower(),
        SUGGESTION_STATUSES["open"],
    )
    sugg_id = int(suggestion["id"])
    upvotes = int(suggestion.get("upvotes", 0))
    downvotes = int(suggestion.get("downvotes", 0))
    score = upvotes - downvotes
    created_ts = float(suggestion.get("created_at") or time.time())

    embed = discord.Embed(
        title=f"Suggestion #{sugg_id}",
        description=str(suggestion["content"])[:4000],
        colour=status_meta.colour,
        timestamp=datetime.fromtimestamp(created_ts, tz=timezone.utc),
    )

    if author is not None:
        author_name = str(getattr(author, "display_name", None) or str(author))
        avatar = getattr(author, "display_avatar", None)
        avatar_url = getattr(avatar, "url", None) if avatar is not None else None
        if isinstance(avatar_url, str) and avatar_url:
            embed.set_author(name=author_name, icon_url=avatar_url)
        else:
            embed.set_author(name=author_name)

    embed.add_field(
        name="Status",
        value=f"{status_meta.emoji} **{status_meta.label}**",
        inline=True,
    )
    embed.add_field(
        name="Votes",
        value=f"👍 {upvotes}  •  👎 {downvotes}  (`{score:+d}`)",
        inline=True,
    )
    embed.add_field(
        name="Submitted By",
        value=f"<@{suggestion['author_id']}>",
        inline=True,
    )

    staff_note = str(suggestion.get("staff_note") or "").strip()
    if staff_note:
        embed.add_field(
            name="Staff Note",
            value=staff_note[:1024],
            inline=False,
        )

    embed.set_footer(text=f"Suggestion #{sugg_id} • Use the buttons below to vote")
    return embed


class SuggestionVoteButton(
    ui.DynamicItem[ui.Button],
    template=r"vector:sugg:(?P<dir>up|down):(?P<sugg_id>[0-9]+)",
):
    """Persistent toggleable/switchable upvote & downvote button for suggestions."""

    def __init__(self, direction: str, suggestion_id: int, count: int = 0) -> None:
        if direction not in ("up", "down"):
            raise ValueError(f"Unsupported vote direction: {direction!r}")
        is_up = direction == "up"
        super().__init__(
            ui.Button(
                label=str(max(0, int(count))),
                emoji="👍" if is_up else "👎",
                style=discord.ButtonStyle.success if is_up else discord.ButtonStyle.danger,
                custom_id=f"vector:sugg:{direction}:{suggestion_id}",
            )
        )
        self.direction = direction
        self.suggestion_id = suggestion_id

    @classmethod
    async def from_custom_id(  # type: ignore[override]
        cls,
        interaction: discord.Interaction,
        item: ui.Button[Any],
        match: re.Match[str],
    ) -> SuggestionVoteButton:
        raw_label = (item.label or "").strip()
        count = int(raw_label) if raw_label.isdigit() else 0
        return cls(
            direction=match["dir"],
            suggestion_id=int(match["sugg_id"]),
            count=count,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        bot: Any = interaction.client
        if getattr(bot, "db", None) is None:
            await interaction.response.send_message(
                "Suggestions storage is currently unavailable.",
                ephemeral=True,
            )
            return

        store = _get_store(bot)
        suggestion = await bot.db.run(store.get_suggestion, self.suggestion_id)
        if suggestion is None:
            await interaction.response.send_message(
                "This suggestion could not be found.",
                ephemeral=True,
            )
            return

        vote_val = 1 if self.direction == "up" else -1
        result = await bot.db.run(
            store.toggle_vote,
            self.suggestion_id,
            interaction.user.id,
            vote_val,
        )
        suggestion["upvotes"] = result["upvotes"]
        suggestion["downvotes"] = result["downvotes"]
        suggestion["score"] = result["score"]

        author: Any = None
        if interaction.guild is not None and hasattr(interaction.guild, "get_member"):
            try:
                author = interaction.guild.get_member(int(suggestion["author_id"]))
            except (TypeError, ValueError):
                author = None

        updated_embed = build_suggestion_embed(suggestion, author=author)
        updated_view = SuggestionVoteView(
            self.suggestion_id,
            upvotes=result["upvotes"],
            downvotes=result["downvotes"],
        )
        await interaction.response.edit_message(embed=updated_embed, view=updated_view)


SUGGESTIONS_DYNAMIC_ITEMS = (SuggestionVoteButton,)


class SuggestionVoteView(ui.View):
    """Persistent Upvote + Downvote controls attached to a suggestion message."""

    def __init__(
        self,
        suggestion_id: int,
        *,
        upvotes: int = 0,
        downvotes: int = 0,
    ) -> None:
        super().__init__(timeout=None)
        self.add_item(SuggestionVoteButton("up", suggestion_id, count=upvotes))
        self.add_item(SuggestionVoteButton("down", suggestion_id, count=downvotes))


_STATUS_CHOICES = [
    app_commands.Choice(name=f"{meta.emoji} {meta.label}", value=meta.key)
    for meta in SUGGESTION_STATUSES.values()
]


def register_suggestions_commands(bot: ErlcBot) -> None:
    """Register `/suggest` and `/suggestion` commands on ``bot.tree``."""

    @app_commands.command(
        name="suggest",
        description="Submit a community suggestion for this server",
    )
    @app_commands.describe(idea="Describe your suggestion clearly")
    @app_commands.guild_only()
    async def suggest_cmd(
        interaction: discord.Interaction,
        idea: str,
    ) -> None:
        if interaction.guild is None:
            await interaction.response.send_message(
                "This command can only be used inside a server.",
                ephemeral=True,
            )
            return

        guild = interaction.guild
        cleaned_idea = idea.strip()
        if not cleaned_idea:
            await interaction.response.send_message(
                f"{em('failure', '❌')} Please enter a non-empty suggestion.",
                ephemeral=True,
            )
            return

        channel_id = _resolve_suggestions_channel_id(bot, guild.id)
        target_channel = resolve_text_channel(guild, channel_id, bot=bot)
        if target_channel is None:
            await interaction.response.send_message(
                f"{em('failure', '❌')} Suggestions are not configured yet. "
                "Ask an administrator to run `/suggestion channel`.",
                ephemeral=True,
            )
            return

        store = _get_store(bot)
        suggestion = await bot.db.run(
            store.create_suggestion,
            guild.id,
            interaction.user.id,
            cleaned_idea,
            channel_id=target_channel.id,
        )
        sugg_id = int(suggestion["id"])
        embed = build_suggestion_embed(suggestion, author=interaction.user)
        view = SuggestionVoteView(sugg_id, upvotes=0, downvotes=0)

        try:
            posted = await target_channel.send(embed=embed, view=view)
        except discord.Forbidden:
            await interaction.response.send_message(
                f"{em('failure', '❌')} I don't have permission to post in {target_channel.mention}.",
                ephemeral=True,
            )
            return
        except discord.HTTPException as exc:
            logger.warning(
                "Failed posting suggestion #%s in guild %s: %s",
                sugg_id,
                guild.id,
                exc,
            )
            await interaction.response.send_message(
                f"{em('failure', '❌')} Could not post your suggestion right now. Please try again shortly.",
                ephemeral=True,
            )
            return

        thread_id: int | None = None
        create_thread = getattr(posted, "create_thread", None)
        if callable(create_thread):
            try:
                thread = await create_thread(
                    name=f"Suggestion #{sugg_id} Discussion"[:100]
                )
                raw_tid = getattr(thread, "id", None)
                if isinstance(raw_tid, int):
                    thread_id = raw_tid
            except (discord.Forbidden, discord.HTTPException):
                logger.debug(
                    "Could not auto-create discussion thread for suggestion #%s in guild %s",
                    sugg_id,
                    guild.id,
                )

        await bot.db.run(
            store.set_message_refs,
            sugg_id,
            message_id=posted.id,
            channel_id=target_channel.id,
            thread_id=thread_id,
        )

        jump_url = getattr(
            posted,
            "jump_url",
            f"https://discord.com/channels/{guild.id}/{target_channel.id}/{posted.id}",
        )
        await interaction.response.send_message(
            f"{em('checkmark', '✅')} Your suggestion **#{sugg_id}** has been posted in "
            f"{target_channel.mention}! [Jump to suggestion]({jump_url})",
            ephemeral=True,
        )

    suggestion_group = app_commands.Group(
        name="suggestion",
        description="Manage and browse community suggestions",
        guild_only=True,
    )

    @suggestion_group.command(
        name="status",
        description="Update a suggestion's review status and optional staff note (staff only)",
    )
    @app_commands.describe(
        suggestion_id="Numeric ID of the suggestion",
        status="New status for this suggestion",
        note="Optional staff note explaining the decision",
    )
    @app_commands.choices(status=_STATUS_CHOICES)
    async def suggestion_status_cmd(
        interaction: discord.Interaction,
        suggestion_id: int,
        status: app_commands.Choice[str],
        note: str | None = None,
    ) -> None:
        if interaction.guild is None:
            await interaction.response.send_message(
                "Use this command inside a server.",
                ephemeral=True,
            )
            return

        guild = interaction.guild
        config = bot.config_store.get(guild.id)
        if not _is_suggestion_staff(interaction.user, config, bot):
            await interaction.response.send_message(
                "Only authorized staff can update suggestion statuses.",
                ephemeral=True,
            )
            return

        store = _get_store(bot)
        updated = await bot.db.run(
            store.update_status,
            suggestion_id,
            guild.id,
            status.value,
            staff_note=note or "",
        )
        if updated is None:
            await interaction.response.send_message(
                f"{em('failure', '❌')} Suggestion **#{suggestion_id}** was not found in this server.",
                ephemeral=True,
            )
            return

        author: Any = None
        try:
            author_int = int(updated["author_id"])
        except (TypeError, ValueError):
            author_int = 0
        if author_int:
            if hasattr(guild, "get_member"):
                author = guild.get_member(author_int)
            if author is None and hasattr(bot, "get_user"):
                author = bot.get_user(author_int)
            if author is None and hasattr(bot, "fetch_user"):
                try:
                    author = await bot.fetch_user(author_int)
                except Exception:
                    author = None

        jump_url: str | None = None
        raw_ch = updated.get("channel_id")
        raw_msg = updated.get("message_id")
        if raw_ch and raw_msg and str(raw_ch).isdigit() and str(raw_msg).isdigit():
            ch_id = int(raw_ch)
            msg_id = int(raw_msg)
            jump_url = f"https://discord.com/channels/{guild.id}/{ch_id}/{msg_id}"
            ch = resolve_text_channel(guild, ch_id, bot=bot)
            if ch is not None and hasattr(ch, "fetch_message"):
                try:
                    original_msg = await ch.fetch_message(msg_id)
                    new_embed = build_suggestion_embed(updated, author=author)
                    new_view = SuggestionVoteView(
                        int(updated["id"]),
                        upvotes=int(updated["upvotes"]),
                        downvotes=int(updated["downvotes"]),
                    )
                    await original_msg.edit(embed=new_embed, view=new_view)
                except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                    logger.debug(
                        "Could not edit suggestion #%s message %s in guild %s",
                        suggestion_id,
                        msg_id,
                        guild.id,
                    )

        # Best-effort DM to the suggestion author
        status_meta = SUGGESTION_STATUSES[status.value]
        if author is not None and hasattr(author, "send") and not getattr(author, "bot", False):
            dm_desc = (
                f"Your suggestion **#{updated['id']}** in **{guild.name}** has been updated to "
                f"{status_meta.emoji} **{status_meta.label}**."
            )
            if updated["staff_note"]:
                dm_desc += f"\n\n**Staff Note:** {updated['staff_note']}"
            if jump_url:
                dm_desc += f"\n\n[Jump to suggestion]({jump_url})"
            dm_embed = discord.Embed(
                title=f"Suggestion #{updated['id']} Status Updated",
                description=dm_desc[:4000],
                colour=status_meta.colour,
                timestamp=datetime.now(timezone.utc),
            )
            try:
                await author.send(embed=dm_embed)
            except (discord.Forbidden, discord.HTTPException):
                logger.debug(
                    "Could not DM suggestion status update to user %s",
                    updated["author_id"],
                )

        await interaction.response.send_message(
            f"{em('checkmark', '✅')} Updated suggestion **#{updated['id']}** to "
            f"{status_meta.emoji} **{status_meta.label}**.",
            ephemeral=True,
        )

    @suggestion_group.command(
        name="channel",
        description="Configure the channel where community suggestions are posted (admin only)",
    )
    @app_commands.describe(channel="Text or announcement channel for suggestions")
    async def suggestion_channel_cmd(
        interaction: discord.Interaction,
        channel: discord.TextChannel,
    ) -> None:
        if interaction.guild is None:
            await interaction.response.send_message(
                "Use this command inside a server.",
                ephemeral=True,
            )
            return

        guild = interaction.guild
        config = bot.config_store.get(guild.id)
        if not is_mod_manager(interaction.user, config, bot=bot):
            await interaction.response.send_message(
                "Only server administrators or Mod Managers can configure the suggestions channel.",
                ephemeral=True,
            )
            return

        if config is None:
            config = GuildConfig()
        setattr(config, "suggestions_channel_id", channel.id)
        await bot.config_store.set_async(guild.id, config)
        if getattr(bot, "db", None) is not None and hasattr(bot.db, "set_meta"):
            await bot.db.run(bot.db.set_meta, f"suggestions_channel:{guild.id}", str(channel.id))

        await interaction.response.send_message(
            f"{em('checkmark', '✅')} Community suggestions will now be posted in {channel.mention}.",
            ephemeral=True,
        )

    @suggestion_group.command(
        name="top",
        description="Show the highest-voted community suggestions in this server",
    )
    @app_commands.describe(status="Optional status filter")
    @app_commands.choices(status=_STATUS_CHOICES)
    async def suggestion_top_cmd(
        interaction: discord.Interaction,
        status: app_commands.Choice[str] | None = None,
    ) -> None:
        if interaction.guild is None:
            await interaction.response.send_message(
                "Use this command inside a server.",
                ephemeral=True,
            )
            return

        guild = interaction.guild
        store = _get_store(bot)
        status_val = status.value if status is not None else None
        items = await bot.db.run(
            store.list_top_suggestions,
            guild.id,
            status=status_val,
            limit=10,
        )
        if not items:
            filter_note = f" with status **{status.name}**" if status is not None else ""
            await interaction.response.send_message(
                f"No suggestions found{filter_note} yet. Submit one with `/suggest`!",
                ephemeral=True,
            )
            return

        lines: list[str] = []
        for idx, item in enumerate(items, start=1):
            meta = SUGGESTION_STATUSES.get(item["status"], SUGGESTION_STATUSES["open"])
            preview = item["content"].replace("\n", " ")[:95]
            if len(item["content"]) > 95:
                preview += "…"
            link = ""
            if item.get("channel_id") and item.get("message_id"):
                url = f"https://discord.com/channels/{guild.id}/{item['channel_id']}/{item['message_id']}"
                link = f" • [Jump]({url})"
            lines.append(
                f"**{idx}.** `#{item['id']}` {meta.emoji} **{meta.label}** "
                f"(👍 {item['upvotes']} / 👎 {item['downvotes']} • `{item['score']:+d}`){link}\n"
                f"> {preview}"
            )

        title_suffix = f" — {status.name}" if status is not None else ""
        embed = discord.Embed(
            title=f"🏆 Top Suggestions{title_suffix}",
            description="\n\n".join(lines)[:4000],
            colour=guild_embed_colour(bot, guild.id),
            timestamp=datetime.now(timezone.utc),
        )
        embed.set_footer(text=f"{guild.name} • Submit ideas with /suggest")
        await interaction.response.send_message(embed=embed)

    bot.tree.add_command(suggest_cmd)
    bot.tree.add_command(suggestion_group)


__all__ = [
    "SUGGESTIONS_DYNAMIC_ITEMS",
    "SUGGESTION_STATUSES",
    "SuggestionStatusMeta",
    "SuggestionVoteButton",
    "SuggestionVoteView",
    "SuggestionsStore",
    "VALID_SUGGESTION_STATUSES",
    "build_suggestion_embed",
    "init_suggestions_tables",
    "register_suggestions_commands",
]
