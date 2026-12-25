"""Ticket canned responses (/ticket snippet) and persistent post-close ratings."""

from __future__ import annotations

import logging
import re
import secrets
import sqlite3
import time
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

import discord
from discord import app_commands, ui

from erlc_bot.config import resolve_embed_colour
from erlc_bot.emojis import em
from erlc_bot.tickets import (
    TICKET_ACCENT_COLOUR,
    _is_staff_authorized,
    _resolve_server_name,
    parse_ticket_topic,
)

if TYPE_CHECKING:
    from erlc_bot.database import BotDatabase
    from erlc_bot.main import ErlcBot

logger = logging.getLogger(__name__)

MAX_SNIPPET_NAME_LEN = 64
MAX_SNIPPET_TITLE_LEN = 200
MAX_SNIPPET_CONTENT_LEN = 3800


def normalize_snippet_name(name: str) -> str:
    """Normalize a snippet trigger name to lowercase stripped form."""
    return name.strip().lower()[:MAX_SNIPPET_NAME_LEN]


def init_ticket_extras_tables(conn: sqlite3.Connection) -> None:
    """Create tables for ticket canned responses and post-close satisfaction ratings."""
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS ticket_snippets (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            guild_id TEXT NOT NULL,
            name TEXT NOT NULL,
            title TEXT NOT NULL DEFAULT '',
            content TEXT NOT NULL,
            created_by TEXT NOT NULL,
            created_at REAL NOT NULL,
            UNIQUE(guild_id, name)
        );
        CREATE INDEX IF NOT EXISTS idx_ticket_snippets_guild
            ON ticket_snippets(guild_id, name);

        CREATE TABLE IF NOT EXISTS ticket_ratings (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            guild_id TEXT NOT NULL,
            transcript_id TEXT NOT NULL DEFAULT '',
            ticket_channel_name TEXT NOT NULL DEFAULT '',
            user_id TEXT NOT NULL,
            staff_id TEXT,
            rating INTEGER NOT NULL,
            created_at REAL NOT NULL,
            UNIQUE(guild_id, transcript_id, user_id)
        );
        CREATE INDEX IF NOT EXISTS idx_ticket_ratings_guild
            ON ticket_ratings(guild_id, created_at DESC);

        CREATE TABLE IF NOT EXISTS ticket_rating_prompts (
            token TEXT PRIMARY KEY,
            guild_id TEXT NOT NULL,
            transcript_id TEXT NOT NULL,
            ticket_channel_name TEXT NOT NULL,
            user_id TEXT NOT NULL,
            staff_id TEXT,
            created_at REAL NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_ticket_rating_prompts_guild
            ON ticket_rating_prompts(guild_id, created_at DESC);
        """
    )
    conn.commit()


class TicketExtrasStore:
    """SQLite persistence for ticket snippets, rating prompts, and ratings."""

    def __init__(self, db: BotDatabase) -> None:
        self.db = db
        with self.db._lock:
            init_ticket_extras_tables(self.db._conn)

    # ------------------------------------------------------------------
    # Snippets (canned responses)
    # ------------------------------------------------------------------

    def upsert_snippet(
        self,
        guild_id: int | str,
        name: str,
        content: str,
        created_by: int | str,
        *,
        title: str = "",
    ) -> dict[str, Any]:
        norm_name = normalize_snippet_name(name)
        if not norm_name:
            raise ValueError("Snippet name cannot be empty.")
        cleaned_content = content.strip()[:MAX_SNIPPET_CONTENT_LEN]
        if not cleaned_content:
            raise ValueError("Snippet content cannot be empty.")
        cleaned_title = title.strip()[:MAX_SNIPPET_TITLE_LEN]
        now = time.time()
        gid = str(guild_id)
        creator = str(created_by)

        with self.db._lock:
            self.db._conn.execute(
                """
                INSERT INTO ticket_snippets (
                    guild_id, name, title, content, created_by, created_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(guild_id, name) DO UPDATE SET
                    title = excluded.title,
                    content = excluded.content,
                    created_by = excluded.created_by,
                    created_at = excluded.created_at
                """,
                (gid, norm_name, cleaned_title, cleaned_content, creator, now),
            )
            self.db._conn.commit()
            row = self.db._conn.execute(
                "SELECT * FROM ticket_snippets WHERE guild_id = ? AND name = ?",
                (gid, norm_name),
            ).fetchone()
        assert row is not None
        return self._row_to_snippet(row)

    def get_snippet(self, guild_id: int | str, name: str) -> dict[str, Any] | None:
        norm_name = normalize_snippet_name(name)
        if not norm_name:
            return None
        with self.db._lock:
            row = self.db._conn.execute(
                "SELECT * FROM ticket_snippets WHERE guild_id = ? AND name = ?",
                (str(guild_id), norm_name),
            ).fetchone()
        return self._row_to_snippet(row) if row is not None else None

    def list_snippets(
        self,
        guild_id: int | str,
        *,
        query: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        gid = str(guild_id)
        lim = max(1, min(int(limit), 500))
        with self.db._lock:
            rows = self.db._conn.execute(
                "SELECT * FROM ticket_snippets WHERE guild_id = ? ORDER BY name ASC LIMIT ?",
                (gid, lim),
            ).fetchall()
        snippets = [self._row_to_snippet(r) for r in rows]
        if query:
            needle = query.strip().lower()
            if needle:
                snippets = [
                    s
                    for s in snippets
                    if needle in s["name"] or needle in s["title"].lower()
                ]
        return snippets

    def delete_snippet(self, guild_id: int | str, name: str) -> bool:
        norm_name = normalize_snippet_name(name)
        if not norm_name:
            return False
        with self.db._lock:
            cur = self.db._conn.execute(
                "DELETE FROM ticket_snippets WHERE guild_id = ? AND name = ?",
                (str(guild_id), norm_name),
            )
            self.db._conn.commit()
            return int(cur.rowcount) > 0

    @staticmethod
    def _row_to_snippet(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": int(row["id"]),
            "guild_id": str(row["guild_id"]),
            "name": str(row["name"]),
            "title": str(row["title"]),
            "content": str(row["content"]),
            "created_by": str(row["created_by"]),
            "created_at": float(row["created_at"]),
        }

    # ------------------------------------------------------------------
    # Rating prompts & ratings
    # ------------------------------------------------------------------

    def create_rating_prompt(
        self,
        guild_id: int | str,
        transcript_id: str,
        ticket_channel_name: str,
        user_id: int | str,
        *,
        staff_id: int | str | None = None,
    ) -> str:
        token = secrets.token_urlsafe(12)
        now = time.time()
        with self.db._lock:
            self.db._conn.execute(
                """
                INSERT INTO ticket_rating_prompts (
                    token, guild_id, transcript_id, ticket_channel_name,
                    user_id, staff_id, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    token,
                    str(guild_id),
                    str(transcript_id or ""),
                    str(ticket_channel_name or ""),
                    str(user_id),
                    str(staff_id) if staff_id is not None else None,
                    now,
                ),
            )
            self.db._conn.commit()
        return token

    def get_rating_prompt(self, token: str) -> dict[str, Any] | None:
        cleaned = token.strip()
        if not cleaned:
            return None
        with self.db._lock:
            row = self.db._conn.execute(
                "SELECT * FROM ticket_rating_prompts WHERE token = ?",
                (cleaned,),
            ).fetchone()
        if row is None:
            return None
        return {
            "token": str(row["token"]),
            "guild_id": str(row["guild_id"]),
            "transcript_id": str(row["transcript_id"]),
            "ticket_channel_name": str(row["ticket_channel_name"]),
            "user_id": str(row["user_id"]),
            "staff_id": str(row["staff_id"]) if row["staff_id"] is not None else None,
            "created_at": float(row["created_at"]),
        }

    def record_rating(
        self,
        guild_id: int | str,
        transcript_id: str,
        ticket_channel_name: str,
        user_id: int | str,
        rating: int,
        *,
        staff_id: int | str | None = None,
    ) -> dict[str, Any]:
        score = int(rating)
        if not 1 <= score <= 5:
            raise ValueError("Rating must be between 1 and 5.")
        now = time.time()
        gid = str(guild_id)
        tid = str(transcript_id or "")
        uid = str(user_id)
        sid = str(staff_id) if staff_id is not None else None

        with self.db._lock:
            self.db._conn.execute(
                """
                INSERT INTO ticket_ratings (
                    guild_id, transcript_id, ticket_channel_name,
                    user_id, staff_id, rating, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(guild_id, transcript_id, user_id) DO UPDATE SET
                    ticket_channel_name = excluded.ticket_channel_name,
                    staff_id = COALESCE(excluded.staff_id, ticket_ratings.staff_id),
                    rating = excluded.rating,
                    created_at = excluded.created_at
                """,
                (gid, tid, str(ticket_channel_name or ""), uid, sid, score, now),
            )
            self.db._conn.commit()
            row = self.db._conn.execute(
                """
                SELECT * FROM ticket_ratings
                WHERE guild_id = ? AND transcript_id = ? AND user_id = ?
                """,
                (gid, tid, uid),
            ).fetchone()
        assert row is not None
        return {
            "id": int(row["id"]),
            "guild_id": str(row["guild_id"]),
            "transcript_id": str(row["transcript_id"]),
            "ticket_channel_name": str(row["ticket_channel_name"]),
            "user_id": str(row["user_id"]),
            "staff_id": str(row["staff_id"]) if row["staff_id"] is not None else None,
            "rating": int(row["rating"]),
            "created_at": float(row["created_at"]),
        }

    def get_rating_summary(self, guild_id: int | str) -> dict[str, Any]:
        gid = str(guild_id)
        distribution: dict[int, int] = {1: 0, 2: 0, 3: 0, 4: 0, 5: 0}
        with self.db._lock:
            rows = self.db._conn.execute(
                """
                SELECT rating, COUNT(*) AS cnt
                FROM ticket_ratings
                WHERE guild_id = ?
                GROUP BY rating
                """,
                (gid,),
            ).fetchall()
        total = 0
        weighted_sum = 0
        for r in rows:
            star = int(r["rating"])
            cnt = int(r["cnt"])
            if 1 <= star <= 5:
                distribution[star] = cnt
                total += cnt
                weighted_sum += star * cnt
        avg_rating = round(weighted_sum / total, 2) if total > 0 else None
        return {
            "avg_rating": avg_rating,
            "total_ratings": total,
            "distribution": distribution,
        }


def get_guild_rating_summary(db: BotDatabase, guild_id: int | str) -> dict[str, Any]:
    """Return aggregate ticket satisfaction metrics for a guild."""
    return TicketExtrasStore(db).get_rating_summary(guild_id)


def _get_store(bot: Any) -> TicketExtrasStore:
    existing = getattr(bot, "_ticket_extras_store", None)
    if isinstance(existing, TicketExtrasStore) and existing.db is bot.db:
        return existing
    store = TicketExtrasStore(bot.db)
    setattr(bot, "_ticket_extras_store", store)
    return store


def _format_stars(rating: int) -> str:
    clamped = max(1, min(5, int(rating)))
    return "★" * clamped + "☆" * (5 - clamped)


class TicketRatingButton(
    ui.DynamicItem[ui.Button],
    template=r"vector:trate:(?P<guild_id>[0-9]+):(?P<rating>[1-5]):(?P<token>[A-Za-z0-9_-]+)",
):
    """Persistent 1★–5★ post-close ticket rating button."""

    def __init__(
        self,
        guild_id: int,
        rating: int,
        token: str,
        *,
        selected: bool = False,
        disabled: bool = False,
    ) -> None:
        style = (
            discord.ButtonStyle.success
            if selected
            else discord.ButtonStyle.secondary
        )
        super().__init__(
            ui.Button(
                label=f"{rating}★",
                style=style,
                disabled=disabled,
                custom_id=f"vector:trate:{guild_id}:{rating}:{token}",
            )
        )
        self.guild_id = guild_id
        self.rating = rating
        self.token = token

    @classmethod
    async def from_custom_id(  # type: ignore[override]
        cls,
        interaction: discord.Interaction,
        item: ui.Button[Any],
        match: re.Match[str],
    ) -> TicketRatingButton:
        return cls(
            guild_id=int(match["guild_id"]),
            rating=int(match["rating"]),
            token=match["token"],
            selected=item.style == discord.ButtonStyle.success,
            disabled=item.disabled,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        bot: Any = interaction.client
        if getattr(bot, "db", None) is None:
            await interaction.response.send_message(
                "Rating storage is currently unavailable.",
                ephemeral=True,
            )
            return

        store = _get_store(bot)
        prompt = await bot.db.run(store.get_rating_prompt, self.token)
        if prompt is None or prompt["guild_id"] != str(self.guild_id):
            await interaction.response.send_message(
                "This rating prompt has expired or is no longer valid.",
                ephemeral=True,
            )
            return

        if str(interaction.user.id) != str(prompt["user_id"]):
            await interaction.response.send_message(
                "Only the member who opened this ticket can submit a rating.",
                ephemeral=True,
            )
            return

        await bot.db.run(
            store.record_rating,
            self.guild_id,
            prompt["transcript_id"],
            prompt["ticket_channel_name"],
            interaction.user.id,
            self.rating,
            staff_id=prompt["staff_id"],
        )

        config = (
            bot.config_store.get(self.guild_id)
            if getattr(bot, "config_store", None) is not None
            else None
        )
        completed_view = build_ticket_rating_view(
            self.guild_id,
            self.token,
            selected_rating=self.rating,
            disabled=True,
        )

        message = interaction.message
        if message is not None and getattr(message, "embeds", None):
            updated_embed = message.embeds[0].copy()
            updated_embed.description = (
                f"{em('checkmark', '✅')} Thank you for rating your support experience!\n\n"
                f"**Your Rating:** `{_format_stars(self.rating)}` (**{self.rating}/5**)"
            )
        else:
            updated_embed = discord.Embed(
                title="⭐ Support Rating Recorded",
                description=(
                    f"{em('checkmark', '✅')} Thank you for rating your support experience!\n\n"
                    f"**Your Rating:** `{_format_stars(self.rating)}` (**{self.rating}/5**)"
                ),
                colour=resolve_embed_colour(config, TICKET_ACCENT_COLOUR),
                timestamp=datetime.now(timezone.utc),
            )

        await interaction.response.edit_message(embed=updated_embed, view=completed_view)


TICKET_EXTRAS_DYNAMIC_ITEMS = (TicketRatingButton,)


def build_ticket_rating_view(
    guild_id: int,
    token: str,
    *,
    selected_rating: int | None = None,
    disabled: bool = False,
) -> ui.View:
    """Build a persistent 1★–5★ rating button view for a closed ticket."""
    view = ui.View(timeout=None)
    for star in range(1, 6):
        view.add_item(
            TicketRatingButton(
                guild_id=guild_id,
                rating=star,
                token=token,
                selected=(selected_rating == star),
                disabled=disabled,
            )
        )
    return view


async def send_ticket_rating_prompt(
    bot: ErlcBot,
    guild: discord.Guild,
    opener: discord.abc.User | Any,
    staff_id: int | None,
    transcript_id: str,
    ticket_channel_name: str,
) -> discord.Message | None:
    """Best-effort DM asking the ticket opener to rate their closed support ticket."""
    config = (
        bot.config_store.get(guild.id)
        if getattr(bot, "config_store", None) is not None
        else None
    )
    if not getattr(config, "ticket_ratings_enabled", True):
        return None
    if opener is None or getattr(opener, "bot", False) or not hasattr(opener, "send"):
        return None
    if getattr(bot, "db", None) is None:
        return None

    store = _get_store(bot)
    token = await bot.db.run(
        store.create_rating_prompt,
        guild.id,
        transcript_id,
        ticket_channel_name,
        opener.id,
        staff_id=staff_id,
    )

    server_name = _resolve_server_name(config, guild)
    embed = discord.Embed(
        title="⭐ Rate Your Support Experience",
        description=(
            f"Your ticket **`#{ticket_channel_name}`** in **{server_name}** was recently closed.\n"
            "How satisfied were you with the support you received? Click a star below to rate!"
        ),
        colour=resolve_embed_colour(config, TICKET_ACCENT_COLOUR),
        timestamp=datetime.now(timezone.utc),
    )
    embed.set_footer(text=f"{server_name} Support")
    view = build_ticket_rating_view(guild.id, token)

    try:
        return await opener.send(embed=embed, view=view)
    except (discord.Forbidden, discord.HTTPException):
        logger.debug(
            "Could not DM ticket rating prompt to user %s (guild %s); DMs may be disabled.",
            getattr(opener, "id", None),
            guild.id,
        )
        return None


def attach_ticket_snippet_subgroup(
    ticket_group: app_commands.Group,
    bot: ErlcBot,
) -> app_commands.Group:
    """Attach the `/ticket snippet` subgroup (`send`, `add`, `remove`, `list`) to `/ticket`."""
    existing = ticket_group.get_command("snippet")
    if isinstance(existing, app_commands.Group):
        return existing

    snippet_group = app_commands.Group(
        name="snippet",
        description="Manage and send reusable ticket canned responses (staff only)",
        guild_only=True,
    )

    def _check_staff(interaction: discord.Interaction) -> tuple[bool, Any]:
        if interaction.guild is None:
            return False, None
        config = bot.config_store.get(interaction.guild.id)
        parsed = parse_ticket_topic(getattr(interaction.channel, "topic", None))
        category_key = parsed[1] if parsed is not None else None
        allowed = _is_staff_authorized(
            interaction.user,
            config,
            category_key=category_key,
            bot=bot,
        )
        return allowed, config

    async def _snippet_name_autocomplete(
        interaction: discord.Interaction,
        current: str,
    ) -> list[app_commands.Choice[str]]:
        if interaction.guild is None or getattr(bot, "db", None) is None:
            return []
        store = _get_store(bot)
        snippets = await bot.db.run(
            store.list_snippets,
            interaction.guild.id,
            query=current,
            limit=25,
        )
        choices: list[app_commands.Choice[str]] = []
        for s in snippets[:25]:
            label = f"{s['name']} — {s['title']}" if s["title"] else s["name"]
            choices.append(app_commands.Choice(name=label[:100], value=s["name"]))
        return choices

    @snippet_group.command(
        name="send",
        description="Send a saved canned response into the current channel (staff only)",
    )
    @app_commands.describe(name="Name of the saved ticket snippet")
    @app_commands.autocomplete(name=_snippet_name_autocomplete)
    async def snippet_send_cmd(
        interaction: discord.Interaction,
        name: str,
    ) -> None:
        allowed, config = _check_staff(interaction)
        if interaction.guild is None:
            await interaction.response.send_message(
                "Use this command inside a server.",
                ephemeral=True,
            )
            return
        if not allowed:
            await interaction.response.send_message(
                "Only authorized staff can send ticket snippets.",
                ephemeral=True,
            )
            return

        store = _get_store(bot)
        snippet = await bot.db.run(store.get_snippet, interaction.guild.id, name)
        if snippet is None:
            await interaction.response.send_message(
                f"{em('failure', '❌')} No snippet named `{normalize_snippet_name(name) or name}` exists in this server.",
                ephemeral=True,
            )
            return

        embed = discord.Embed(
            title=snippet["title"] or None,
            description=snippet["content"],
            colour=resolve_embed_colour(config, TICKET_ACCENT_COLOUR),
            timestamp=datetime.now(timezone.utc),
        )
        server_name = _resolve_server_name(config, interaction.guild)
        embed.set_footer(
            text=f"{server_name} Support • Sent by {getattr(interaction.user, 'display_name', str(interaction.user))}"
        )
        await interaction.response.send_message(embed=embed)

    @snippet_group.command(
        name="add",
        description="Create or update a reusable ticket canned response (staff only)",
    )
    @app_commands.describe(
        name="Short trigger name for the snippet (e.g. refund-policy)",
        content="Body text sent when this snippet is used",
        title="Optional embed title shown above the response",
    )
    async def snippet_add_cmd(
        interaction: discord.Interaction,
        name: str,
        content: str,
        title: str | None = None,
    ) -> None:
        allowed, _ = _check_staff(interaction)
        if interaction.guild is None:
            await interaction.response.send_message(
                "Use this command inside a server.",
                ephemeral=True,
            )
            return
        if not allowed:
            await interaction.response.send_message(
                "Only authorized staff can create or edit ticket snippets.",
                ephemeral=True,
            )
            return

        store = _get_store(bot)
        try:
            saved = await bot.db.run(
                store.upsert_snippet,
                interaction.guild.id,
                name,
                content,
                interaction.user.id,
                title=title or "",
            )
        except ValueError as exc:
            await interaction.response.send_message(
                f"{em('failure', '❌')} {exc}",
                ephemeral=True,
            )
            return

        title_note = f" (**{saved['title']}**)" if saved["title"] else ""
        await interaction.response.send_message(
            f"{em('checkmark', '✅')} Saved ticket snippet **`{saved['name']}`**{title_note}. "
            f"Use `/ticket snippet send {saved['name']}` to send it.",
            ephemeral=True,
        )

    @snippet_group.command(
        name="remove",
        description="Delete a saved ticket canned response (staff only)",
    )
    @app_commands.describe(name="Name of the snippet to delete")
    @app_commands.autocomplete(name=_snippet_name_autocomplete)
    async def snippet_remove_cmd(
        interaction: discord.Interaction,
        name: str,
    ) -> None:
        allowed, _ = _check_staff(interaction)
        if interaction.guild is None:
            await interaction.response.send_message(
                "Use this command inside a server.",
                ephemeral=True,
            )
            return
        if not allowed:
            await interaction.response.send_message(
                "Only authorized staff can remove ticket snippets.",
                ephemeral=True,
            )
            return

        store = _get_store(bot)
        deleted = await bot.db.run(store.delete_snippet, interaction.guild.id, name)
        norm = normalize_snippet_name(name) or name
        if not deleted:
            await interaction.response.send_message(
                f"{em('failure', '❌')} No snippet named `{norm}` was found.",
                ephemeral=True,
            )
            return

        await interaction.response.send_message(
            f"{em('checkmark', '✅')} Removed ticket snippet **`{norm}`**.",
            ephemeral=True,
        )

    @snippet_group.command(
        name="list",
        description="List all saved ticket canned responses for this server (staff only)",
    )
    async def snippet_list_cmd(interaction: discord.Interaction) -> None:
        allowed, config = _check_staff(interaction)
        if interaction.guild is None:
            await interaction.response.send_message(
                "Use this command inside a server.",
                ephemeral=True,
            )
            return
        if not allowed:
            await interaction.response.send_message(
                "Only authorized staff can view ticket snippets.",
                ephemeral=True,
            )
            return

        store = _get_store(bot)
        snippets = await bot.db.run(store.list_snippets, interaction.guild.id, limit=50)
        if not snippets:
            await interaction.response.send_message(
                "No ticket snippets have been created yet. Use `/ticket snippet add` to create one.",
                ephemeral=True,
            )
            return

        lines: list[str] = []
        for s in snippets[:30]:
            preview = s["content"].replace("\n", " ")[:90]
            if len(s["content"]) > 90:
                preview += "…"
            header = f"**`{s['name']}`**" + (f" — *{s['title']}*" if s["title"] else "")
            lines.append(f"• {header}\n  {preview}")

        embed = discord.Embed(
            title=f"📋 Ticket Snippets ({len(snippets)})",
            description="\n".join(lines)[:4000],
            colour=resolve_embed_colour(config, TICKET_ACCENT_COLOUR),
            timestamp=datetime.now(timezone.utc),
        )
        embed.set_footer(text="Use /ticket snippet send <name> to post a canned response")
        await interaction.response.send_message(embed=embed, ephemeral=True)

    ticket_group.add_command(snippet_group)
    return snippet_group


__all__ = [
    "TICKET_EXTRAS_DYNAMIC_ITEMS",
    "TicketExtrasStore",
    "TicketRatingButton",
    "attach_ticket_snippet_subgroup",
    "build_ticket_rating_view",
    "get_guild_rating_summary",
    "init_ticket_extras_tables",
    "normalize_snippet_name",
    "send_ticket_rating_prompt",
]
