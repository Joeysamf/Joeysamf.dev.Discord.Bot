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
from erlc_bot.tickets import TicketCloseButton, TicketCloseModal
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


def test_close_ticket_saves_transcript_archives_attachments_logs_link_and_dms_owner(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setenv("DASHBOARD_BASE_URL", "https://vector.joeysamf.dev")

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
        fake_png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16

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
                    size=len(fake_png),
                    read=AsyncMock(return_value=fake_png),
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
        inter.response = SimpleNamespace(
            send_message=AsyncMock(),
            send_modal=AsyncMock(),
            is_done=lambda: False,
        )
        inter.followup = SimpleNamespace(send=AsyncMock())

        # Clicking Close opens confirmation modal first
        await TicketCloseButton(guild_id=42).callback(inter)
        inter.response.send_modal.assert_awaited_once()
        modal = inter.response.send_modal.call_args.args[0]
        assert isinstance(modal, TicketCloseModal)
        modal.reason_input._value = "Order fulfilled"

        confirm_ix = MagicMock(spec=discord.Interaction)
        confirm_ix.client = bot
        confirm_ix.guild = guild
        confirm_ix.channel = ticket_channel
        confirm_ix.user = staff
        confirm_ix.response = SimpleNamespace(send_message=AsyncMock(), is_done=lambda: False)
        confirm_ix.followup = SimpleNamespace(send=AsyncMock())
        await modal.on_submit(confirm_ix)

        ticket_channel.delete.assert_awaited_once()
        # 1. Transcript saved to disk & SQLite index with archived attachment
        saved = bot.transcript_store.list_for_guild(42)
        assert len(saved) == 1
        tr = saved[0]
        assert tr.message_count == 2
        assert tr.owner_id == 3001
        assert tr.category_key == "executive"
        assert tr.close_reason == "Order fulfilled"
        expected_url = f"https://vector.joeysamf.dev/transcript/{tr.transcript_id}"

        att_meta = tr.messages[0]["attachments"][0]
        assert "asset_name" in att_meta
        asset_path = bot.transcript_store.get_asset_path(tr.transcript_id, att_meta["asset_name"])
        assert asset_path is not None and asset_path.read_bytes() == fake_png

        # 2. Log channel received closure embed with clickable transcript link + reason
        log_channel.send.assert_awaited_once()
        log_embed = log_channel.send.call_args.kwargs["embed"]
        fields = {f.name: f.value for f in log_embed.fields}
        assert expected_url in fields["Transcript"]
        assert "2 messages" in fields["Transcript"]
        assert fields["Reason"] == "Order fulfilled"

        # 3. Ticket creator received a DM with clickable transcript link + reason (plus rating prompt)
        assert owner.send.await_count == 2
        dm_embeds = [
            call.kwargs["embed"]
            for call in owner.send.call_args_list
            if "embed" in call.kwargs
        ]
        transcript_dm = next(
            e for e in dm_embeds if expected_url in (e.description or "")
        )
        assert any(f.value == "Order fulfilled" for f in transcript_dm.fields)
        assert any("Rate Your Support Experience" in (e.title or "") for e in dm_embeds)

        # 4. Rendered HTML escapes XSS payloads safely and points to local archived asset
        rendered = render_transcript_html(tr)
        assert "<script>alert(1)</script>" not in rendered
        assert "&lt;script&gt;alert(1)&lt;/script&gt;" in rendered
        assert f"/transcript/{tr.transcript_id}/asset/{att_meta['asset_name']}" in rendered
        assert "Order fulfilled" in rendered

        await bot.close()

    asyncio.run(_run())


def test_member_panel_is_simplified_and_has_server_stats_tab(tmp_path: Path) -> None:
    async def _run() -> None:
        bot = ErlcBot(config_path=tmp_path / "guilds.json", enable_dashboard=False)
        server_obj = TicketDashboardServer(
            bot,
            host="127.0.0.1",
            port=0,
            base_url="https://vector.joeysamf.dev",
        )
        member = _make_member(9001, "RegularMember")
        guild = MagicMock(spec=discord.Guild)
        guild.id = 42
        guild.name = "Liberty County RP"
        guild.member_count = 320
        guild.premium_subscription_count = 7
        guild.premium_tier = 2
        guild.channels = [SimpleNamespace(id=1), SimpleNamespace(id=2), SimpleNamespace(id=3)]
        guild.roles = [SimpleNamespace(id=1), SimpleNamespace(id=2), SimpleNamespace(id=3)]
        guild.text_channels = []
        guild.get_member = MagicMock(return_value=member)
        bot.get_guild = MagicMock(return_value=guild)  # type: ignore[method-assign]

        session = DashboardSession(
            session_id="sess-member-stats",
            user_id=9001,
            username="regular",
            global_name="RegularMember",
            avatar_url=None,
            guilds=[{"id": "42", "name": "Liberty County RP", "owner": False, "permissions": 0}],
            expires_at=time.time() + 3600,
        )
        server_obj._sessions[session.session_id] = session
        signed = server_obj._sign_token(session.session_id)

        async with TestClient(TestServer(server_obj.app)) as client:
            resp = await client.get(
                "/dashboard/42",
                cookies={SESSION_COOKIE_NAME: signed},
            )
            assert resp.status == 200
            html_body = await resp.text()
            assert "My Tickets" in html_body
            assert "Server Stats" in html_body
            assert "Discord Server Stats" in html_body
            assert "320" in html_body
            assert 'data-tab-target="overview"' not in html_body
            assert 'data-tab-target="settings"' not in html_body
            # Server Stats tab appears right after Tickets tab
            assert html_body.index('data-tab-target="tickets"') < html_body.index('data-tab-target="stats"')
            assert html_body.index('data-tab-target="stats"') < html_body.index('data-tab-target="transcripts"')

        await bot.close()

    asyncio.run(_run())


def test_dashboard_routes_auth_security_search_settings_and_transcript(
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
                server_key="srv-key",
                authorization="auth-key",
            ),
        )
        bot.erlc.fetch_server_status = AsyncMock(  # type: ignore[method-assign]
            return_value={
                "Name": "Pinal County RP",
                "CurrentPlayers": 18,
                "MaxPlayers": 60,
                "JoinKey": "PCRP99",
                "Queue": [1, 2],
                "Players": [{"Player": "Admin:1", "Permission": "Server Administrator"}],
            }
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
        owner_member = _make_member(9000, "Owner", manage_guild=True)
        demoted_member = _make_member(9001, "DemotedUser", manage_guild=False)
        members = {5001: gen_staff, 3001: regular_alice, 9000: owner_member, 9001: demoted_member}

        async def _fetch_member(uid: int):
            if uid in members:
                return members[uid]
            resp = SimpleNamespace(status=404, reason="Not Found")
            raise discord.NotFound(resp, {"code": 10007, "message": "Unknown Member"})  # type: ignore[arg-type]

        guild42 = SimpleNamespace(
            id=42,
            name="Pinal County RP",
            text_channels=[ch_gen, ch_ia],
            get_member=lambda uid: members.get(uid) if uid != 5001 else None,  # force fetch_member for 5001!
            fetch_member=_fetch_member,
        )
        bot._connection.user = SimpleNamespace(id=999999)  # type: ignore[assignment]
        bot.get_guild = lambda gid: guild42 if gid == 42 else None  # type: ignore[method-assign]

        # Seed two transcripts (general by Alice with archived asset, IA by Bob)
        bot.transcript_store._write_asset_bytes("genTranscript1234", "1_proof.png", b"\x89PNG\r\n\x1a\n1234")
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
            close_reason="Resolved smoothly",
            messages=[
                {
                    "author_name": "Alice",
                    "content": "Thanks for helping with the radar gun!",
                    "created_at": "2026-12-19T11:55:00+00:00",
                    "attachments": [
                        {
                            "filename": "proof.png",
                            "url": "https://cdn.discordapp.com/expired.png",
                            "content_type": "image/png",
                            "asset_name": "1_proof.png",
                        }
                    ],
                }
            ],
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
            base_url="https://vector.joeysamf.dev",
        )
        orig_guilds = type(bot).guilds
        try:
            type(bot).guilds = property(lambda self: [guild42])  # type: ignore[assignment]
            async with TestClient(TestServer(server_obj.app)) as client:
                # 1. Health endpoint + security headers
                resp = await client.get("/health")
                assert resp.status == 200
                assert (await resp.json())["ok"] is True
                assert resp.headers.get("X-Content-Type-Options") == "nosniff"
                assert resp.headers.get("X-Frame-Options") == "DENY"
                assert resp.headers.get("Referrer-Policy") == "no-referrer"
                assert "Content-Security-Policy" in resp.headers

                # 2. Unauthenticated transcript request redirects to login
                unauth_tr = await client.get("/transcript/genTranscript1234", allow_redirects=False)
                assert unauth_tr.status == 302
                assert unauth_tr.headers["Location"] in {
                    "/auth/login?next=%2Ftranscript%2FgenTranscript1234",
                    "/auth/login?next=/transcript/genTranscript1234",
                }

                # Unauthenticated asset request returns 401
                unauth_asset = await client.get("/transcript/genTranscript1234/asset/1_proof.png")
                assert unauth_asset.status == 401

                # Valid HMAC share link works without login
                share_sig = server_obj.sign_transcript_share("genTranscript1234")
                shared_tr = await client.get(f"/transcript/genTranscript1234?share={share_sig}")
                assert shared_tr.status == 200
                assert "noindex" in shared_tr.headers.get("X-Robots-Tag", "")
                assert "ticket-general-closed" in await shared_tr.text()

                shared_asset = await client.get(
                    f"/transcript/genTranscript1234/asset/1_proof.png?share={share_sig}"
                )
                assert shared_asset.status == 200
                assert await shared_asset.read() == b"\x89PNG\r\n\x1a\n1234"

                # Invalid / path-traversal transcript ID returns 404
                bad_tr = await client.get("/transcript/..%2Fguilds")
                assert bad_tr.status == 404

                # 3. Logged-in General staff (fetched via REST fallback) sees ONLY General tickets/transcripts
                sid_staff = "staff-session-token"
                await server_obj._save_session(
                    DashboardSession(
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
                )
                # Clear in-memory cache to prove SQLite session persistence works across restarts
                server_obj._sessions.clear()
                staff_cookie = {SESSION_COOKIE_NAME: server_obj._sign_token(sid_staff)}

                dash = await client.get("/dashboard", cookies=staff_cookie)
                assert dash.status == 200
                dash_html = await dash.text()
                assert "Pinal County RP" in dash_html
                assert "Other Server" in dash_html

                g_resp = await client.get("/dashboard/42", cookies=staff_cookie)
                assert g_resp.status == 200
                g_html = await g_resp.text()
                assert "ticket-general-alice" in g_html
                assert "ticket-general-closed" in g_html
                assert "ticket-ia-bob" not in g_html
                assert "ticket-ia-closed" not in g_html
                assert "18 / 60" in g_html  # Live ER:LC status shown to staff

                # General staff CAN view General transcript, CANNOT view IA transcript (403)
                ok_tr = await client.get("/transcript/genTranscript1234", cookies=staff_cookie)
                assert ok_tr.status == 200
                denied_tr = await client.get("/transcript/iaTranscript5678", cookies=staff_cookie)
                assert denied_tr.status == 403

                # 4. Demoted user whose stale OAuth cookie still claims admin loses staff access via live check
                sid_demoted = "demoted-session-token"
                await server_obj._save_session(
                    DashboardSession(
                        session_id=sid_demoted,
                        user_id=9001,
                        username="demoted",
                        global_name="Demoted",
                        avatar_url=None,
                        guilds=[
                            {"id": "42", "name": "Pinal County RP", "icon": None, "owner": False, "permissions": "32"},
                        ],
                        expires_at=time.time() + 3600,
                    )
                )
                demoted_cookie = {SESSION_COOKIE_NAME: server_obj._sign_token(sid_demoted)}
                demoted_ia = await client.get("/transcript/iaTranscript5678", cookies=demoted_cookie)
                assert demoted_ia.status == 403

                # 5. Server admin sees BOTH General and IA, can search transcripts, and can update settings with CSRF
                sid_admin = "admin-session-token"
                admin_session = DashboardSession(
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
                await server_obj._save_session(admin_session)
                admin_cookie = {SESSION_COOKIE_NAME: server_obj._sign_token(sid_admin)}

                a_resp = await client.get("/dashboard/42", cookies=admin_cookie)
                assert a_resp.status == 200
                a_html = await a_resp.text()
                assert "ticket-general-alice" in a_html
                assert "ticket-ia-bob" in a_html
                assert "ticket-ia-closed" in a_html
                assert "Server Configuration" in a_html

                # Search query finds transcript matching message body
                search_resp = await client.get("/dashboard/42?q=radar+gun", cookies=admin_cookie)
                assert search_resp.status == 200
                search_html = await search_resp.text()
                assert "ticket-general-closed" in search_html
                assert "ticket-ia-closed" not in search_html

                # Bad CSRF rejected (403)
                bad_csrf = await client.post(
                    "/dashboard/42/settings",
                    cookies=admin_cookie,
                    data={"csrf_token": "wrong", "vote_threshold": "20"},
                    allow_redirects=False,
                )
                assert bad_csrf.status == 403

                # Valid CSRF saves settings
                save_resp = await client.post(
                    "/dashboard/42/settings",
                    cookies=admin_cookie,
                    data={
                        "csrf_token": admin_session.csrf_token,
                        "vote_threshold": "25",
                        "schedule_text": "Daily: 5:00 PM",
                        "status_footer_text": "Custom footer",
                        "status_banner_url": "https://example.com/status.png",
                        "ticket_per_category_limit": "1",
                        "ticket_require_modal": "1",
                        "erlc_log_feeds": ["joinlogs", "modcalls"],
                    },
                    allow_redirects=False,
                )
                assert save_resp.status == 302
                assert "saved=1" in save_resp.headers["Location"]
                updated_cfg = bot.config_store.get(42)
                assert updated_cfg is not None
                assert updated_cfg.vote_threshold == 25
                assert updated_cfg.schedule_text == "Daily: 5:00 PM"
                assert updated_cfg.status_banner_url == "https://example.com/status.png"
                assert updated_cfg.ticket_per_category_limit is True
                assert updated_cfg.erlc_log_feeds == ["joinlogs", "modcalls"]
        finally:
            type(bot).guilds = orig_guilds  # type: ignore[assignment]

        await bot.close()

    asyncio.run(_run())


def test_bot_home_page_matches_style_and_links(tmp_path: Path) -> None:
    async def _run() -> None:
        bot = ErlcBot(config_path=tmp_path / "guilds.json", enable_dashboard=False)
        server_obj = TicketDashboardServer(
            bot,
            host="127.0.0.1",
            port=0,
            base_url="https://vector.joeysamf.dev",
        )
        guild_stub = SimpleNamespace(id=42, name="Test RP")
        orig_guilds = type(bot).guilds
        try:
            type(bot).guilds = property(lambda self: [guild_stub])  # type: ignore[assignment]
            async with TestClient(TestServer(server_obj.app)) as client:
                b_resp = await client.get("/")
                assert b_resp.status == 200
                b_html = await b_resp.text()
                assert "Vector" in b_html
                assert "/auth/login" in b_html
                assert "https://joeysamf.dev" in b_html
                assert "https://joeysamf.dev/terms-of-service" in b_html
                assert "https://joeysamf.dev/privacy-policy" in b_html
                assert "1 server" in b_html
                assert "/static/shared/theme.css" in b_html
                assert "/static/shared/fx.js" in b_html

                css_resp = await client.get("/static/shared/theme.css")
                assert css_resp.status == 200
                assert "text/css" in css_resp.headers.get("Content-Type", "")

                js_resp = await client.get("/static/shared/fx.js")
                assert js_resp.status == 200
                assert "javascript" in js_resp.headers.get("Content-Type", "")

                bad_resp = await client.get("/static/shared/..%2Fsetup%2Fsetup.js")
                assert bad_resp.status == 404
        finally:
            type(bot).guilds = orig_guilds  # type: ignore[assignment]

        await bot.close()

    asyncio.run(_run())


def test_logged_in_home_shows_open_dashboard_without_redirect(tmp_path: Path) -> None:
    async def _run() -> None:
        bot = ErlcBot(config_path=tmp_path / "guilds.json", enable_dashboard=False)
        server_obj = TicketDashboardServer(
            bot,
            host="127.0.0.1",
            port=0,
            base_url="https://vector.joeysamf.dev",
        )
        session = DashboardSession(
            session_id="sess-home-1",
            user_id=12345,
            username="joey",
            global_name="Joey",
            avatar_url=None,
            guilds=[],
            expires_at=time.time() + 3600,
        )
        server_obj._sessions[session.session_id] = session
        signed = server_obj._sign_token(session.session_id)
        async with TestClient(TestServer(server_obj.app)) as client:
            resp = await client.get(
                "/",
                cookies={SESSION_COOKIE_NAME: signed},
                allow_redirects=False,
            )
            assert resp.status == 200
            text = await resp.text()
            assert "Open Dashboard" in text
            assert "Joey" in text

        await bot.close()

    asyncio.run(_run())


def test_v5_settings_channel_role_dropdowns_and_persistence(tmp_path: Path) -> None:
    async def _run() -> None:
        bot = ErlcBot(config_path=tmp_path / "guilds.json", enable_dashboard=False)
        bot.config_store.set(
            42,
            GuildConfig(
                allowed_role_ids=[100],
                server_key="srv-key",
                authorization="auth-key",
                server_name="Liberty County RP",
            ),
        )

        ch_announce = SimpleNamespace(
            id=501,
            name="announcements",
            type=discord.ChannelType.news,
            position=0,
        )
        ch_suggest = SimpleNamespace(
            id=502,
            name="suggestions",
            type=discord.ChannelType.text,
            position=1,
        )
        ch_alerts = SimpleNamespace(
            id=503,
            name="staff-alerts",
            type=discord.ChannelType.text,
            position=2,
        )
        ch_voice = SimpleNamespace(
            id=504,
            name="patrol-vc",
            type=discord.ChannelType.voice,
            position=3,
        )

        role_everyone = SimpleNamespace(
            id=42,
            name="@everyone",
            position=0,
            is_default=lambda: True,
        )
        role_mod = SimpleNamespace(
            id=901,
            name="Moderators",
            position=15,
            is_default=lambda: False,
        )
        role_admin = SimpleNamespace(
            id=902,
            name="Administrators",
            position=30,
            is_default=lambda: False,
        )

        owner_member = _make_member(9000, "Owner", manage_guild=True)
        guild42 = SimpleNamespace(
            id=42,
            name="Liberty County RP",
            icon=None,
            text_channels=[ch_suggest, ch_alerts],
            channels=[ch_announce, ch_suggest, ch_alerts, ch_voice],
            roles=[role_everyone, role_mod, role_admin],
            get_member=lambda uid: owner_member if uid == 9000 else None,
        )
        bot.get_guild = lambda gid: guild42 if gid == 42 else None  # type: ignore[method-assign]

        server_obj = TicketDashboardServer(
            bot,
            host="127.0.0.1",
            port=0,
            base_url="https://vector.joeysamf.dev",
        )
        admin_session = DashboardSession(
            session_id="v5-settings-admin",
            user_id=9000,
            username="owner",
            global_name="Owner",
            avatar_url=None,
            guilds=[
                {
                    "id": "42",
                    "name": "Liberty County RP",
                    "icon": None,
                    "owner": True,
                    "permissions": "8",
                }
            ],
            expires_at=time.time() + 3600,
        )
        await server_obj._save_session(admin_session)
        cookie = {SESSION_COOKIE_NAME: server_obj._sign_token(admin_session.session_id)}

        async with TestClient(TestServer(server_obj.app)) as client:
            # 1. GET settings tab renders real #channel and @role dropdowns (no raw ID inputs)
            resp = await client.get("/dashboard/42?tab=settings", cookies=cookie)
            assert resp.status == 200
            html_body = await resp.text()
            assert "v5 Automation, Staff Ops &amp; Community Settings" in html_body
            assert 'name="suggestions_channel_id"' in html_body
            assert 'name="quota_digest_channel_id"' in html_body
            assert 'name="infraction_escalation_channel_id"' in html_body
            assert 'name="staff_ratio_alert_channel_id"' in html_body
            assert 'name="staff_ratio_alert_role_id"' in html_body
            assert "#announcements" in html_body
            assert "#suggestions" in html_body
            assert "#staff-alerts" in html_body
            assert "#patrol-vc" not in html_body
            assert "@Administrators" in html_body
            assert "@Moderators" in html_body
            assert "@everyone" not in html_body
            # Channel ordering by position asc; role ordering by position desc
            assert html_body.index("#announcements") < html_body.index("#suggestions") < html_body.index("#staff-alerts")
            assert html_body.index("@Administrators") < html_body.index("@Moderators")
            # Ensure zero raw channel_id or role_id <input> elements
            assert '<input' not in html_body.split('name="suggestions_channel_id"')[0][-60:]
            assert '<input' not in html_body.split('name="staff_ratio_alert_role_id"')[0][-60:]

            # 2. POST saves all new v5 settings cleanly
            save_resp = await client.post(
                "/dashboard/42/settings",
                cookies=cookie,
                data={
                    "csrf_token": admin_session.csrf_token,
                    "vote_threshold": "12",
                    "suggestions_channel_id": "502",
                    "quota_digest_enabled": "1",
                    "quota_digest_channel_id": "503",
                    "quota_digest_weekday": "2",
                    "quota_digest_hour_utc": "14",
                    "infraction_escalation_threshold": "3",
                    "infraction_escalation_channel_id": "503",
                    "auto_hint_enabled": "1",
                    "auto_hint_mode": "message",
                    "auto_hint_interval_minutes": "20",
                    "auto_hint_messages": "Follow RP rules!\n\nJoin our Discord!  \n",
                    "staff_ratio_alert_enabled": "1",
                    "staff_ratio_alert_channel_id": "503",
                    "staff_ratio_alert_role_id": "902",
                    "staff_ratio_min_players": "15",
                    "staff_ratio_min_staff": "3",
                    "staff_ratio_cooldown_minutes": "45",
                    "ticket_ratings_enabled": "1",
                },
                allow_redirects=False,
            )
            assert save_resp.status == 302
            assert "saved=1" in save_resp.headers["Location"]

            cfg = bot.config_store.get(42)
            assert cfg is not None
            assert cfg.suggestions_channel_id == 502
            assert cfg.quota_digest_enabled is True
            assert cfg.quota_digest_channel_id == 503
            assert cfg.quota_digest_weekday == 2
            assert cfg.quota_digest_hour_utc == 14
            assert cfg.infraction_escalation_threshold == 3
            assert cfg.infraction_escalation_channel_id == 503
            assert cfg.auto_hint_enabled is True
            assert cfg.auto_hint_mode == "message"
            assert cfg.auto_hint_interval_minutes == 20
            assert cfg.auto_hint_messages == ["Follow RP rules!", "Join our Discord!"]
            assert cfg.staff_ratio_alert_enabled is True
            assert cfg.staff_ratio_alert_channel_id == 503
            assert cfg.staff_ratio_alert_role_id == 902
            assert cfg.staff_ratio_min_players == 15
            assert cfg.staff_ratio_min_staff == 3
            assert cfg.staff_ratio_cooldown_minutes == 45
            assert cfg.ticket_ratings_enabled is True

            # 3. Invalid non-numeric channel ID is rejected without mutating saved config
            bad_resp = await client.post(
                "/dashboard/42/settings",
                cookies=cookie,
                data={
                    "csrf_token": admin_session.csrf_token,
                    "vote_threshold": "12",
                    "suggestions_channel_id": "not-a-channel",
                },
                allow_redirects=False,
            )
            assert bad_resp.status == 302
            assert "error=" in bad_resp.headers["Location"]
            assert bot.config_store.get(42).suggestions_channel_id == 502  # type: ignore[union-attr]

            # 4. Blank dropdowns clear channel/role IDs to None & omitted toggles turn off
            clear_resp = await client.post(
                "/dashboard/42/settings",
                cookies=cookie,
                data={
                    "csrf_token": admin_session.csrf_token,
                    "vote_threshold": "12",
                    "suggestions_channel_id": "",
                    "quota_digest_channel_id": "",
                    "infraction_escalation_threshold": "0",
                    "infraction_escalation_channel_id": "",
                    "auto_hint_mode": "hint",
                    "auto_hint_interval_minutes": "15",
                    "auto_hint_messages": "   \n  ",
                    "staff_ratio_alert_channel_id": "",
                    "staff_ratio_alert_role_id": "",
                },
                allow_redirects=False,
            )
            assert clear_resp.status == 302
            assert "saved=1" in clear_resp.headers["Location"]

            cleared = bot.config_store.get(42)
            assert cleared is not None
            assert cleared.suggestions_channel_id is None
            assert cleared.quota_digest_enabled is False
            assert cleared.quota_digest_channel_id is None
            assert cleared.infraction_escalation_threshold == 0
            assert cleared.infraction_escalation_channel_id is None
            assert cleared.auto_hint_enabled is False
            assert cleared.auto_hint_mode == "hint"
            assert cleared.auto_hint_messages == []
            assert cleared.staff_ratio_alert_enabled is False
            assert cleared.staff_ratio_alert_channel_id is None
            assert cleared.staff_ratio_alert_role_id is None
            assert cleared.ticket_ratings_enabled is False

        await bot.close()

    asyncio.run(_run())
