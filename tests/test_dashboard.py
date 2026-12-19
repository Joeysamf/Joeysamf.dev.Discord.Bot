import asyncio
import time
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
from aiohttp.test_utils import TestClient, TestServer

from erlc_bot.config import GuildConfig
from erlc_bot.dashboard import (
    SESSION_COOKIE_NAME,
    DashboardSession,
    TicketDashboardServer,
)
from erlc_bot.main import ErlcBot
from erlc_bot.tickets import TicketCloseButton
from erlc_bot.transcripts import TicketTranscript, render_transcript_html


def _make_member(
    user_id: int,
    name: str,
    *,
    role_ids: list[int] | None = None,
    manage_guild: bool = False,
) -> discord.Member:
    member = MagicMock(spec=discord.Member)
    member.id = user_id
    member.name = name
    member.display_name = name
    member.mention = f"<@{user_id}>"
    member.bot = False
    member.display_avatar = SimpleNamespace(url=f"https://cdn.discordapp.com/avatars/{user_id}/a.png")
    member.guild_permissions = SimpleNamespace(
        manage_guild=manage_guild,
        administrator=False,
    )
    member.roles = [SimpleNamespace(id=rid) for rid in (role_ids or [])]
    member.__str__ = MagicMock(return_value=name)
    member.send = AsyncMock()
    return member


def test_close_ticket_saves_transcript_logs_link_and_dms_owner(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setenv("DASHBOARD_BASE_URL", "https://bot.joeysamf.dev")

    async def _run() -> None:
        bot = ErlcBot(config_path=tmp_path / "guilds.json", enable_dashboard=False)
        bot.config_store.set(
            42,
            GuildConfig(
                allowed_role_ids=[100],
                log_channel_id=777,
                server_name="Pinal County RP",
            ),
        )

        owner = _make_member(3001, "CitizenOne")
        staff = _make_member(4001, "ModOne", role_ids=[100])

        fake_msg1 = SimpleNamespace(
            id=1,
            author=owner,
            created_at=datetime(2026, 12, 19, 12, 0, tzinfo=timezone.utc),
            content="Hello, <script>alert(1)</script> I need help with **orders**!",
            attachments=[
                SimpleNamespace(
                    filename="proof.png",
                    url="https://cdn.discordapp.com/attachments/1/2/proof.png",
                    content_type="image/png",
                )
            ],
            embeds=[],
        )
        fake_msg2 = SimpleNamespace(
            id=2,
            author=staff,
            created_at=datetime(2026, 12, 19, 12, 5, tzinfo=timezone.utc),
            content="Sure thing, taking care of it now.",
            attachments=[],
            embeds=[],
        )

        async def _fake_history(*, limit: int = 500, oldest_first: bool = True):
            for m in (fake_msg1, fake_msg2):
                yield m

        log_channel = SimpleNamespace(id=777, send=AsyncMock())
        ticket_channel = SimpleNamespace(
            id=9001,
            name="ticket-exec-citizenone",
            topic="ticket_owner:3001 | category:executive",
            created_at=datetime(2026, 12, 19, 11, 59, tzinfo=timezone.utc),
            history=_fake_history,
            delete=AsyncMock(),
        )
        guild = SimpleNamespace(
            id=42,
            name="Pinal County RP",
            icon=SimpleNamespace(url="https://cdn.discordapp.com/icons/42/icon.png"),
            get_channel=lambda cid: log_channel if cid == 777 else None,
            get_member=lambda uid: owner if uid == 3001 else (staff if uid == 4001 else None),
        )

        inter = MagicMock(spec=discord.Interaction)
        inter.client = bot
        inter.guild = guild
        inter.channel = ticket_channel
        inter.user = staff
        inter.response = SimpleNamespace(send_message=AsyncMock())
        inter.followup = SimpleNamespace(send=AsyncMock())

        await TicketCloseButton(guild_id=42).callback(inter)

        ticket_channel.delete.assert_awaited_once()
        # 1. Transcript saved to disk
        saved = bot.transcript_store.list_for_guild(42)
        assert len(saved) == 1
        tr = saved[0]
        assert tr.message_count == 2
        assert tr.owner_id == 3001
        assert tr.category_key == "executive"
        expected_url = f"https://bot.joeysamf.dev/transcript/{tr.transcript_id}"

        # 2. Log channel received closure embed with clickable transcript link
        log_channel.send.assert_awaited_once()
        log_embed = log_channel.send.call_args.kwargs["embed"]
        fields = {f.name: f.value for f in log_embed.fields}
        assert expected_url in fields["Transcript"]
        assert "2 messages" in fields["Transcript"]

        # 3. Ticket creator received a DM with the clickable transcript link
        owner.send.assert_awaited_once()
        dm_embed = owner.send.call_args.kwargs["embed"]
        assert expected_url in (dm_embed.description or "")

        # 4. Rendered HTML escapes XSS payloads safely
        rendered = render_transcript_html(tr)
        assert "<script>alert(1)</script>" not in rendered
        assert "&lt;script&gt;alert(1)&lt;/script&gt;" in rendered
        assert "proof.png" in rendered

        await bot.close()

    asyncio.run(_run())


def test_dashboard_routes_auth_server_list_guild_view_and_transcript(
    tmp_path: Path,
) -> None:
    async def _run() -> None:
        bot = ErlcBot(config_path=tmp_path / "guilds.json", enable_dashboard=False)
        bot.config_store.set(
            42,
            GuildConfig(
                allowed_role_ids=[100],
                ticket_general_role_ids=[201],
                ticket_ia_role_ids=[202],
                ticket_executive_role_ids=[203],
            ),
        )

        # Create open ticket channels in guild 42
        ch_gen = SimpleNamespace(
            id=9101,
            name="ticket-general-alice",
            topic="ticket_owner:3001 | category:general",
            created_at=datetime(2026, 12, 19, 10, 0, tzinfo=timezone.utc),
        )
        ch_ia = SimpleNamespace(
            id=9102,
            name="ticket-ia-bob",
            topic="ticket_owner:3002 | category:internal_affairs",
            created_at=datetime(2026, 12, 19, 11, 0, tzinfo=timezone.utc),
        )
        gen_staff = _make_member(5001, "GeneralMod", role_ids=[201])
        regular_alice = _make_member(3001, "Alice")
        members = {5001: gen_staff, 3001: regular_alice}

        guild42 = SimpleNamespace(
            id=42,
            name="Pinal County RP",
            text_channels=[ch_gen, ch_ia],
            get_member=lambda uid: members.get(uid),
        )
        bot._connection.user = SimpleNamespace(id=999999)  # type: ignore[assignment]
        bot.get_guild = lambda gid: guild42 if gid == 42 else None  # type: ignore[method-assign]

        # Seed two transcripts (general by Alice, IA by Bob)
        tr_gen = TicketTranscript(
            transcript_id="genTranscript1234",
            guild_id=42,
            guild_name="Pinal County RP",
            channel_id=8001,
            channel_name="ticket-general-closed",
            category_key="general",
            category_label="General Support",
            category_emoji="🏠",
            owner_id=3001,
            owner_name="Alice",
            closed_by_id=5001,
            closed_by_name="GeneralMod",
            closed_at="2026-12-19T12:00:00+00:00",
            messages=[{"author_name": "Alice", "content": "Thanks!", "created_at": "2026-12-19T11:55:00+00:00"}],
        )
        tr_ia = TicketTranscript(
            transcript_id="iaTranscript5678",
            guild_id=42,
            guild_name="Pinal County RP",
            channel_id=8002,
            channel_name="ticket-ia-closed",
            category_key="internal_affairs",
            category_label="Internal Affairs Support",
            category_emoji="🔨",
            owner_id=3002,
            owner_name="Bob",
            closed_by_id=9000,
            closed_by_name="Admin",
            closed_at="2026-12-19T13:00:00+00:00",
            messages=[],
        )
        await bot.transcript_store.save_async(tr_gen)
        await bot.transcript_store.save_async(tr_ia)

        server_obj = TicketDashboardServer(
            bot,
            host="127.0.0.1",
            port=0,
            base_url="https://bot.joeysamf.dev",
        )
        # Monkeypatch bot.guilds property via a thin wrapper on server_obj.bot
        orig_guilds = type(bot).guilds
        try:
            type(bot).guilds = property(lambda self: [guild42])  # type: ignore[assignment]
            async with TestClient(TestServer(server_obj.app)) as client:
                # 1. Health endpoint
                resp = await client.get("/health")
                assert resp.status == 200
                assert (await resp.json())["ok"] is True

                # 2. Home page when logged out shows Discord login button
                home = await client.get("/")
                assert home.status == 200
                home_text = await home.text()
                assert "Log in with Discord" in home_text

                # 3. Secret transcript URL works without login and sets noindex
                tr_resp = await client.get("/transcript/genTranscript1234")
                assert tr_resp.status == 200
                assert "noindex" in tr_resp.headers.get("X-Robots-Tag", "")
                tr_text = await tr_resp.text()
                assert "ticket-general-closed" in tr_text
                assert "Thanks!" in tr_text

                # Invalid / path-traversal transcript ID returns 404
                bad_tr = await client.get("/transcript/..%2Fguilds")
                assert bad_tr.status == 404

                # 4. Logged-in General staff sees server list & only General tickets (not IA!)
                sid_staff = "staff-session-token"
                server_obj._sessions[sid_staff] = DashboardSession(
                    session_id=sid_staff,
                    user_id=5001,
                    username="generalmod",
                    global_name="GeneralMod",
                    avatar_url=None,
                    guilds=[
                        {"id": "42", "name": "Pinal County RP", "icon": None, "owner": False, "permissions": "0"},
                        {"id": "99", "name": "Other Server", "icon": None, "owner": True, "permissions": "8"},
                    ],
                    expires_at=time.time() + 3600,
                )
                staff_cookie = {SESSION_COOKIE_NAME: server_obj._sign_token(sid_staff)}

                dash = await client.get("/dashboard", cookies=staff_cookie)
                assert dash.status == 200
                dash_html = await dash.text()
                assert "Pinal County RP" in dash_html
                assert "Other Server" in dash_html
                assert "/dashboard/42" in dash_html

                g_resp = await client.get("/dashboard/42", cookies=staff_cookie)
                assert g_resp.status == 200
                g_html = await g_resp.text()
                assert "ticket-general-alice" in g_html
                assert "ticket-general-closed" in g_html
                assert "ticket-ia-bob" not in g_html
                assert "ticket-ia-closed" not in g_html

                # 5. Server owner / Manage Server admin sees BOTH General and IA tickets
                sid_admin = "admin-session-token"
                server_obj._sessions[sid_admin] = DashboardSession(
                    session_id=sid_admin,
                    user_id=9000,
                    username="owner",
                    global_name="Owner",
                    avatar_url=None,
                    guilds=[
                        {"id": "42", "name": "Pinal County RP", "icon": None, "owner": True, "permissions": "8"},
                    ],
                    expires_at=time.time() + 3600,
                )
                admin_cookie = {SESSION_COOKIE_NAME: server_obj._sign_token(sid_admin)}
                a_resp = await client.get("/dashboard/42", cookies=admin_cookie)
                assert a_resp.status == 200
                a_html = await a_resp.text()
                assert "ticket-general-alice" in a_html
                assert "ticket-ia-bob" in a_html
                assert "ticket-ia-closed" in a_html
        finally:
            type(bot).guilds = orig_guilds  # type: ignore[assignment]

        await bot.close()

    asyncio.run(_run())
