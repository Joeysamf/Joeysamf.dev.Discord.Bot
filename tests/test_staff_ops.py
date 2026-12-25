from __future__ import annotations

import asyncio
import re
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import discord
from aiohttp.test_utils import TestClient, TestServer

from erlc_bot.config import GuildConfig
from erlc_bot.dashboard import (
    SESSION_COOKIE_NAME,
    DashboardSession,
    TicketDashboardServer,
)
from erlc_bot.database import BotDatabase
from erlc_bot.feedback import build_staff_group
from erlc_bot.main import ErlcBot
from erlc_bot.staff_apps import (
    APP_ACCEPTED_COLOUR,
    APP_DENIED_COLOUR,
    APP_INTERVIEW_COLOUR,
    ESCALATION_ALERT_COLOUR,
    ApplicationDecisionModal,
    ApplicationReviewActionButton,
    ApplicationSubmitModal,
    StaffOpsStore,
    attach_shift_digest_command,
    attach_staff_profile_command,
    build_application_review_view,
    build_apply_command,
    build_applications_group,
    build_staff_profile_embed,
    build_weekly_quota_digest_embed,
    count_active_infractions,
    create_infraction_with_expiry,
    ensure_app_forms_columns,
    ensure_infraction_expiry_column,
    init_staff_ops_tables,
    is_infraction_active,
    iso_week_key,
    list_active_infractions,
    maybe_post_strike_escalation,
    register_staff_apps_commands,
    register_staff_apps_routes,
    run_manual_quota_digest,
    run_weekly_quota_digest_tick,
)
from erlc_bot.staff_shifts import build_shift_group


def _make_member(
    user_id: int,
    name: str,
    *,
    role_ids: list[int] | None = None,
    manage_guild: bool = False,
    administrator: bool = False,
    joined_at: datetime | None = None,
) -> discord.Member:
    member = MagicMock(spec=discord.Member)
    member.id = user_id
    member.name = name
    member.display_name = name
    member.mention = f"<@{user_id}>"
    member.bot = False
    member.joined_at = joined_at
    member.display_avatar = SimpleNamespace(
        url=f"https://cdn.discordapp.com/avatars/{user_id}/avatar.png"
    )
    member.guild_permissions = SimpleNamespace(
        manage_guild=manage_guild,
        administrator=administrator,
    )
    member.roles = [SimpleNamespace(id=rid) for rid in (role_ids or [])]
    member.__str__ = MagicMock(return_value=name)
    member.send = AsyncMock()
    member.add_roles = AsyncMock()
    member.remove_roles = AsyncMock()
    return member


def _make_interaction(
    bot: ErlcBot,
    guild: Any,
    user: Any,
    *,
    message: Any = None,
) -> MagicMock:
    inter = MagicMock(spec=discord.Interaction)
    inter.client = bot
    inter.guild = guild
    inter.user = user
    inter.message = message
    inter.response = SimpleNamespace(
        send_message=AsyncMock(),
        send_modal=AsyncMock(),
        edit_message=AsyncMock(),
        defer=AsyncMock(),
        is_done=lambda: False,
    )
    inter.followup = SimpleNamespace(send=AsyncMock())
    return inter


# ----------------------------------------------------------------------
# 1. Schema Creation & Idempotent Migration
# ----------------------------------------------------------------------


def test_schema_init_and_idempotent_infraction_expiry_migration(
    tmp_path: Path,
) -> None:
    db_file = tmp_path / "legacy.db"
    conn = sqlite3.connect(str(db_file))
    conn.row_factory = sqlite3.Row
    # Legacy staff_infractions WITHOUT expires_at
    conn.execute(
        """
        CREATE TABLE staff_infractions (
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
            voided_at REAL NULL
        )
        """
    )
    conn.commit()

    assert ensure_infraction_expiry_column(conn) is True
    assert ensure_infraction_expiry_column(conn) is False

    init_staff_ops_tables(conn)
    # Re-running init_staff_ops_tables is idempotent
    init_staff_ops_tables(conn)

    tables = {
        str(r["name"])
        for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        ).fetchall()
    }
    assert {
        "app_forms",
        "app_submissions",
        "staff_feedback_records",
        "quota_digest_runs",
    }.issubset(tables)

    cols = {
        str(r["name"])
        for r in conn.execute("PRAGMA table_info(staff_infractions)").fetchall()
    }
    assert "expires_at" in cols
    conn.close()


def test_staff_ops_store_crud_and_digest_dedup(tmp_path: Path) -> None:
    db = BotDatabase(tmp_path / "bot.db")
    store = StaffOpsStore(db)

    form = store.create_form(
        42,
        "Moderator",
        ["Why do you want to join?", "What is your timezone?"],
        description="Apply to join our mod team.",
        review_channel_id=500,
        accepted_role_id=600,
    )
    assert form["name"] == "Moderator"
    assert form["enabled"] is True
    assert len(form["questions"]) == 2

    toggled = store.toggle_form(42, form["id"])
    assert toggled is not None and toggled["enabled"] is False
    assert store.list_forms(42, enabled_only=True) == []
    assert len(store.list_forms(42, enabled_only=False)) == 1

    store.toggle_form(42, form["id"], enabled=True)
    sub = store.create_submission(
        42,
        form["id"],
        3001,
        "ApplicantOne",
        [{"question": "Why?", "answer": "I love helping players."}],
    )
    assert sub["status"] == "pending"

    updated = store.update_submission_status(
        sub["id"], "interview", reviewer_id=4001, review_note="Strong answers"
    )
    assert updated is not None
    assert updated["status"] == "interview"
    assert updated["review_note"] == "Strong answers"

    store.record_staff_feedback(42, 4001, 3001, 5, "Great help!")
    store.record_staff_feedback(42, 4001, 3002, 4, "Fast response")
    fb = store.get_staff_feedback_summary(42, 4001)
    assert fb["count"] == 2
    assert fb["avg_rating"] == 4.5

    assert store.has_quota_digest_run(42, "2026-W52") is False
    assert store.record_quota_digest_run(42, "2026-W52") is True
    assert store.has_quota_digest_run(42, "2026-W52") is True
    assert store.record_quota_digest_run(42, "2026-W52") is False

    assert store.delete_form(42, form["id"]) is True
    assert store.get_form(form["id"]) is None
    db.close()


# ----------------------------------------------------------------------
# 2. Web /apply GET/POST + CSRF + Auth Redirect + Dashboard Applications
# ----------------------------------------------------------------------


def test_web_apply_routes_csrf_auth_and_dashboard_management(
    tmp_path: Path,
) -> None:
    async def _run() -> None:
        bot = ErlcBot(config_path=tmp_path / "guilds.json", enable_dashboard=False)
        bot.config_store.set(
            42,
            GuildConfig(
                allowed_role_ids=[100],
                mod_manager_role_ids=[200],
            ),
        )
        store = StaffOpsStore(bot.db)
        form = store.create_form(
            42,
            "Junior Moderator",
            ["Why do you want to join?", "How many hours per week can you moderate?"],
            description="Entry-level moderation team.",
            review_channel_id=777,
            accepted_role_id=888,
        )

        applicant = _make_member(3001, "ApplicantAlice")
        manager = _make_member(9001, "ChiefMod", role_ids=[200], manage_guild=True)
        review_channel = SimpleNamespace(
            id=777,
            send=AsyncMock(return_value=SimpleNamespace(id=55501)),
        )

        async def _fetch_member(uid: int) -> discord.Member:
            if uid == 3001:
                return applicant
            if uid == 9001:
                return manager
            resp = SimpleNamespace(status=404, reason="Not Found")
            raise discord.NotFound(resp, {"code": 10007, "message": "Unknown Member"})  # type: ignore[arg-type]

        guild = SimpleNamespace(
            id=42,
            name="Liberty County RP",
            icon=None,
            get_channel=lambda cid: review_channel if cid == 777 else None,
            get_member=lambda uid: (
                applicant if uid == 3001 else (manager if uid == 9001 else None)
            ),
            fetch_member=_fetch_member,
        )
        bot.get_guild = lambda gid: guild if gid == 42 else None  # type: ignore[method-assign]

        server = TicketDashboardServer(
            bot, host="127.0.0.1", port=0, base_url="https://vector.joeysamf.dev"
        )
        register_staff_apps_routes(server, server.app)

        applicant_sess = DashboardSession(
            session_id="sess-applicant",
            user_id=3001,
            username="alice",
            global_name="ApplicantAlice",
            avatar_url=None,
            guilds=[{"id": "42", "name": "Liberty County RP", "owner": False, "permissions": 0}],
            expires_at=time.time() + 3600,
        )
        outsider_sess = DashboardSession(
            session_id="sess-outsider",
            user_id=7777,
            username="outsider",
            global_name="Outsider",
            avatar_url=None,
            guilds=[],
            expires_at=time.time() + 3600,
        )
        manager_sess = DashboardSession(
            session_id="sess-manager",
            user_id=9001,
            username="chief",
            global_name="ChiefMod",
            avatar_url=None,
            guilds=[{"id": "42", "name": "Liberty County RP", "owner": True, "permissions": 0x20}],
            expires_at=time.time() + 3600,
        )
        for s in (applicant_sess, outsider_sess, manager_sess):
            server._sessions[s.session_id] = s

        applicant_cookie = {SESSION_COOKIE_NAME: server._sign_token(applicant_sess.session_id)}
        outsider_cookie = {SESSION_COOKIE_NAME: server._sign_token(outsider_sess.session_id)}
        manager_cookie = {SESSION_COOKIE_NAME: server._sign_token(manager_sess.session_id)}

        async with TestClient(TestServer(server.app)) as client:
            # 1. Public index lists open forms & prompts Discord login
            idx_resp = await client.get("/apply/42")
            assert idx_resp.status == 200
            idx_html = await idx_resp.text()
            assert "Junior Moderator" in idx_html
            assert "/auth/login?next=/apply/42" in idx_html

            # 2. Unauthenticated GET /apply/42/{form_id} redirects to OAuth login
            unauth_resp = await client.get(
                f"/apply/42/{form['id']}", allow_redirects=False
            )
            assert unauth_resp.status == 302
            assert unauth_resp.headers["Location"] == f"/auth/login?next=/apply/42/{form['id']}"

            # 3. Outsider (confirmed not in guild) receives 403
            outsider_resp = await client.get(
                f"/apply/42/{form['id']}", cookies=outsider_cookie
            )
            assert outsider_resp.status == 403

            # 4. Authenticated guild member sees form with CSRF token
            form_resp = await client.get(
                f"/apply/42/{form['id']}", cookies=applicant_cookie
            )
            assert form_resp.status == 200
            form_html = await form_resp.text()
            assert applicant_sess.csrf_token in form_html
            assert "Why do you want to join?" in form_html

            # 5. POST without valid CSRF fails with 403
            bad_csrf = await client.post(
                f"/apply/42/{form['id']}",
                cookies=applicant_cookie,
                data={"csrf_token": "wrong-token", "q_0": "A", "q_1": "B"},
            )
            assert bad_csrf.status == 403

            # 6. POST with missing answers returns 400
            blank_post = await client.post(
                f"/apply/42/{form['id']}",
                cookies=applicant_cookie,
                data={
                    "csrf_token": applicant_sess.csrf_token,
                    "q_0": "I want to help",
                    "q_1": "   ",
                },
            )
            assert blank_post.status == 400

            # 7. Valid POST saves submission, posts review card + buttons, renders confirmation
            ok_post = await client.post(
                f"/apply/42/{form['id']}",
                cookies=applicant_cookie,
                data={
                    "csrf_token": applicant_sess.csrf_token,
                    "q_0": "I want to keep RP fair.",
                    "q_1": "10 hours per week.",
                },
            )
            assert ok_post.status == 200
            ok_html = await ok_post.text()
            assert "has been submitted" in ok_html

            subs = store.list_submissions(42)
            assert len(subs) == 1
            assert subs[0]["user_id"] == "3001"
            assert subs[0]["message_id"] == "55501"
            assert subs[0]["channel_id"] == "777"
            review_channel.send.assert_awaited_once()
            sent_embed = review_channel.send.call_args.kwargs["embed"]
            sent_view = review_channel.send.call_args.kwargs["view"]
            assert "Junior Moderator" in (sent_embed.title or "")
            assert len(sent_view.children) == 3

            # 8. Regular member cannot access /dashboard/42/applications
            denied_dash = await client.get(
                "/dashboard/42/applications", cookies=applicant_cookie
            )
            assert denied_dash.status == 403

            # 9. Manager views /dashboard/42/applications and creates/toggles form via API
            dash_resp = await client.get(
                "/dashboard/42/applications", cookies=manager_cookie
            )
            assert dash_resp.status == 200
            dash_html = await dash_resp.text()
            assert "Junior Moderator" in dash_html
            assert "ApplicantAlice" in dash_html

            # API rejects missing CSRF
            api_no_csrf = await client.post(
                "/api/dashboard/42/applications/forms",
                cookies=manager_cookie,
                json={"action": "create", "name": "Support", "questions": ["Q1"]},
            )
            assert api_no_csrf.status == 403

            # API creates form with valid CSRF
            api_create = await client.post(
                "/api/dashboard/42/applications/forms",
                cookies=manager_cookie,
                headers={"X-CSRF-Token": manager_sess.csrf_token},
                json={
                    "action": "create",
                    "name": "Support Staff",
                    "questions": ["Why support?", "Availability?"],
                },
            )
            assert api_create.status == 201
            created_data = await api_create.json()
            assert created_data["ok"] is True
            new_form_id = created_data["form"]["id"]

            # API toggles form off
            api_toggle = await client.post(
                "/api/dashboard/42/applications/forms",
                cookies=manager_cookie,
                headers={"X-CSRF-Token": manager_sess.csrf_token},
                json={"action": "toggle", "form_id": new_form_id},
            )
            assert api_toggle.status == 200
            assert (await api_toggle.json())["form"]["enabled"] is False

        await bot.close()

    asyncio.run(_run())


# ----------------------------------------------------------------------
# 3. Persistent Review Card Buttons (Interview -> Accept & Deny) + Commands
# ----------------------------------------------------------------------


def test_review_card_buttons_interview_accept_role_dm_and_deny(
    tmp_path: Path,
) -> None:
    async def _run() -> None:
        bot = ErlcBot(config_path=tmp_path / "guilds.json", enable_dashboard=False)
        bot.config_store.set(
            42,
            GuildConfig(mod_manager_role_ids=[200]),
        )
        store = StaffOpsStore(bot.db)
        form = store.create_form(
            42,
            "Moderator",
            ["Why join?"],
            review_channel_id=777,
            accepted_role_id=888,
        )
        sub1 = store.create_submission(
            42, form["id"], 3001, "ApplicantOne", [{"question": "Why join?", "answer": "To help!"}]
        )
        sub2 = store.create_submission(
            42, form["id"], 3002, "ApplicantTwo", [{"question": "Why join?", "answer": "Just bored"}]
        )

        applicant1 = _make_member(3001, "ApplicantOne")
        applicant2 = _make_member(3002, "ApplicantTwo")
        reviewer = _make_member(4001, "ModManager", role_ids=[200])
        regular = _make_member(5001, "Citizen")
        accepted_role = SimpleNamespace(id=888, name="Trial Mod", mention="<@&888>")

        guild = SimpleNamespace(
            id=42,
            name="Pinal County RP",
            icon=None,
            get_role=lambda rid: accepted_role if rid == 888 else None,
            get_member=lambda uid: {3001: applicant1, 3002: applicant2, 4001: reviewer}.get(uid),
            get_channel=lambda cid: None,
        )

        # Verify DynamicItem custom_id parsing survives restart
        pattern = re.compile(r"vector:app:(?P<action>accept|interview|deny):(?P<sub_id>[0-9]+)")
        m = pattern.fullmatch(f"vector:app:interview:{sub1['id']}")
        assert m is not None
        dummy_item = MagicMock()
        dummy_item.disabled = False
        interview_btn = await ApplicationReviewActionButton.from_custom_id(
            MagicMock(), dummy_item, m
        )
        assert interview_btn.action == "interview"
        assert interview_btn.sub_id == sub1["id"]

        # Non-staff cannot click review buttons
        unauth_ix = _make_interaction(bot, guild, regular)
        await interview_btn.callback(unauth_ix)
        unauth_ix.response.send_modal.assert_not_awaited()
        unauth_ix.response.send_message.assert_awaited_once()

        # Staff clicks Interview -> opens modal -> submits note -> keeps Accept/Deny enabled!
        card_msg1 = SimpleNamespace(edit=AsyncMock())
        int_ix = _make_interaction(bot, guild, reviewer, message=card_msg1)
        await interview_btn.callback(int_ix)
        int_ix.response.send_modal.assert_awaited_once()
        modal = int_ix.response.send_modal.call_args.args[0]
        assert isinstance(modal, ApplicationDecisionModal)
        modal.note_input._value = "Join interview VC at 5pm"

        submit_ix = _make_interaction(bot, guild, reviewer, message=card_msg1)
        await modal.on_submit(submit_ix)

        sub1_after_int = store.get_submission(sub1["id"])
        assert sub1_after_int is not None
        assert sub1_after_int["status"] == "interview"
        assert sub1_after_int["review_note"] == "Join interview VC at 5pm"

        card_msg1.edit.assert_awaited_once()
        edited_embed = card_msg1.edit.call_args.kwargs["embed"]
        edited_view = card_msg1.edit.call_args.kwargs["view"]
        assert edited_embed.colour == APP_INTERVIEW_COLOUR
        btn_states = {b.action: b.item.disabled for b in edited_view.children}
        assert btn_states == {"accept": False, "interview": True, "deny": False}
        applicant1.send.assert_awaited_once()
        applicant1.add_roles.assert_not_awaited()

        # Staff clicks Accept after Interview -> assigns role + DMs + disables all buttons
        accept_btn = ApplicationReviewActionButton("accept", sub1["id"])
        acc_ix = _make_interaction(bot, guild, reviewer, message=card_msg1)
        await accept_btn.callback(acc_ix)
        acc_modal = acc_ix.response.send_modal.call_args.args[0]
        acc_modal.note_input._value = "Welcome aboard!"

        acc_submit_ix = _make_interaction(bot, guild, reviewer, message=card_msg1)
        await acc_modal.on_submit(acc_submit_ix)

        sub1_final = store.get_submission(sub1["id"])
        assert sub1_final is not None and sub1_final["status"] == "accepted"
        applicant1.add_roles.assert_awaited_once()
        assert applicant1.add_roles.call_args.args[0] is accepted_role
        assert applicant1.send.await_count == 2

        final_embed = card_msg1.edit.call_args.kwargs["embed"]
        final_view = card_msg1.edit.call_args.kwargs["view"]
        assert final_embed.colour == APP_ACCEPTED_COLOUR
        assert all(b.item.disabled for b in final_view.children)

        # Clicking Deny on already-accepted application is blocked
        already_ix = _make_interaction(bot, guild, reviewer, message=card_msg1)
        await ApplicationReviewActionButton("deny", sub1["id"]).callback(already_ix)
        already_ix.response.send_modal.assert_not_awaited()

        # Deny sub2 -> red embed, disables all buttons, DMs applicant, no role assigned
        card_msg2 = SimpleNamespace(edit=AsyncMock())
        deny_btn = ApplicationReviewActionButton("deny", sub2["id"])
        deny_ix = _make_interaction(bot, guild, reviewer, message=card_msg2)
        await deny_btn.callback(deny_ix)
        deny_modal = deny_ix.response.send_modal.call_args.args[0]
        deny_modal.note_input._value = "Insufficient detail"
        await deny_modal.on_submit(_make_interaction(bot, guild, reviewer, message=card_msg2))

        sub2_final = store.get_submission(sub2["id"])
        assert sub2_final is not None and sub2_final["status"] == "denied"
        deny_embed = card_msg2.edit.call_args.kwargs["embed"]
        assert deny_embed.colour == APP_DENIED_COLOUR
        assert all(b.item.disabled for b in card_msg2.edit.call_args.kwargs["view"].children)
        applicant2.add_roles.assert_not_awaited()
        applicant2.send.assert_awaited_once()

        # Verify helper build_application_review_view directly
        pending_view = build_application_review_view(99, status="pending")
        assert all(not b.item.disabled for b in pending_view.children)

        await bot.close()

    asyncio.run(_run())


def test_apply_command_modal_vs_web_link_and_applications_commands(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setenv("DASHBOARD_BASE_URL", "https://vector.joeysamf.dev")

    async def _run() -> None:
        bot = ErlcBot(config_path=tmp_path / "guilds.json", enable_dashboard=False)
        bot.config_store.set(42, GuildConfig(mod_manager_role_ids=[200]))
        register_staff_apps_commands(bot)
        cmd_names = {c.name for c in bot.tree.get_commands()}
        assert "apply" in cmd_names
        assert "applications" in cmd_names

        store = StaffOpsStore(bot.db)
        short_form = store.create_form(42, "Moderator", ["Q1", "Q2", "Q3"], review_channel_id=777)
        long_form = store.create_form(
            42,
            "Internal Affairs",
            ["Q1", "Q2", "Q3", "Q4", "Q5", "Q6"],
            description="Long form for IA",
            review_channel_id=777,
        )

        applicant = _make_member(3001, "Applicant")
        manager = _make_member(4001, "Manager", role_ids=[200])
        review_channel = SimpleNamespace(
            id=777, send=AsyncMock(return_value=SimpleNamespace(id=9901))
        )
        guild = SimpleNamespace(
            id=42,
            name="Pinal County RP",
            icon=None,
            get_channel=lambda cid: review_channel if cid == 777 else None,
        )

        apply_cmd = build_apply_command(bot)

        # <=5 questions opens Discord Modal directly
        ix_short = _make_interaction(bot, guild, applicant)
        await apply_cmd.callback(ix_short, department="Moderator")
        ix_short.response.send_modal.assert_awaited_once()
        modal = ix_short.response.send_modal.call_args.args[0]
        assert isinstance(modal, ApplicationSubmitModal)
        for idx, inp in enumerate(modal.inputs):
            inp._value = f"Answer {idx + 1}"
        await modal.on_submit(_make_interaction(bot, guild, applicant))
        assert len(store.list_submissions(42, form_id=short_form["id"])) == 1
        review_channel.send.assert_awaited_once()

        # >5 questions sends web form link embed
        ix_long = _make_interaction(bot, guild, applicant)
        await apply_cmd.callback(ix_long, department="Internal Affairs")
        ix_long.response.send_modal.assert_not_awaited()
        ix_long.response.send_message.assert_awaited_once()
        long_embed = ix_long.response.send_message.call_args.kwargs["embed"]
        assert f"https://vector.joeysamf.dev/apply/42/{long_form['id']}" in (
            long_embed.description or ""
        )

        # /applications create & toggle via group
        apps_group = build_applications_group(bot)
        create_cmd = apps_group.get_command("create")
        assert create_cmd is not None
        ix_create = _make_interaction(bot, guild, manager)
        await create_cmd.callback(  # type: ignore[union-attr]
            ix_create,
            name="Event Team",
            review_channel=review_channel,
            questions="Idea 1? | Idea 2?",
            accepted_role=None,
            description="Host community events",
        )
        ix_create.response.send_message.assert_awaited_once()
        assert any(f["name"] == "Event Team" for f in store.list_forms(42))

        await bot.close()

    asyncio.run(_run())


# ----------------------------------------------------------------------
# 4. Unified Staff Profile (/staff profile)
# ----------------------------------------------------------------------


def test_staff_profile_combines_shifts_loa_infractions_feedback_and_sessions(
    tmp_path: Path,
) -> None:
    async def _run() -> None:
        bot = ErlcBot(config_path=tmp_path / "guilds.json", enable_dashboard=False)
        bot.config_store.set(
            42,
            GuildConfig(
                allowed_role_ids=[100],
                shift_quota_minutes=240,  # 4 hours
            ),
        )

        now = 1_766_700_000.0
        guild_id = 42
        staff_id = 4001

        # 1. Completed shift (2h) + currently active on-duty shift (1h) -> 3h total (75%)
        bot.db.start_shift(guild_id, staff_id, "OfficerOne", now=now - 2 * 86400)
        bot.db.end_shift(guild_id, staff_id, now=now - 2 * 86400 + 7200)
        bot.db.start_shift(guild_id, staff_id, "OfficerOne", now=now - 3600)

        # 2. Approved active LOA (created 1 day ago, duration "5 days") -> Excused!
        loa = bot.db.create_loa(
            guild_id, staff_id, "OfficerOne", "5 days", "Family trip"
        )
        # Backdate created_at/reviewed_at cleanly around `now`
        with bot.db._lock:
            bot.db._conn.execute(
                "UPDATE staff_loas SET status = 'approved', created_at = ?, reviewed_at = ? WHERE id = ?",
                (now - 86400, now - 86000, loa["id"]),
            )
            bot.db._conn.commit()

        # 3. Infractions: 1 active, 1 expired, 1 voided
        create_infraction_with_expiry(
            bot.db,
            guild_id,
            staff_id,
            9000,
            "Strike",
            "Late to briefing",
            expires_at=now + 10 * 86400,
            now=now - 3600,
        )
        create_infraction_with_expiry(
            bot.db,
            guild_id,
            staff_id,
            9000,
            "Warning",
            "Old expired warning",
            expires_at=now - 3600,
            now=now - 20 * 86400,
        )
        voided_rec = create_infraction_with_expiry(
            bot.db,
            guild_id,
            staff_id,
            9000,
            "Notice",
            "Mistaken notice",
            now=now - 7200,
        )
        bot.db.void_infraction(guild_id, voided_rec["case_number"], 9000, "Error")

        # 4. Staff feedback records (avg 4.50 over 2 reviews)
        store = StaffOpsStore(bot.db)
        store.record_staff_feedback(guild_id, staff_id, 3001, 5, "Awesome", now=now - 1000)
        store.record_staff_feedback(guild_id, staff_id, 3002, 4, "Helpful", now=now - 500)

        # 5. Session hosting history (2 hosted in last 7d, 1 older, 1 co-hosted)
        with bot.db._lock:
            bot.db._conn.execute(
                "INSERT INTO session_history (guild_id, event_type, host_id, cohost_id, created_at) VALUES (?, 'start', ?, NULL, ?)",
                (guild_id, staff_id, now - 3600),
            )
            bot.db._conn.execute(
                "INSERT INTO session_history (guild_id, event_type, host_id, cohost_id, created_at) VALUES (?, 'start', ?, NULL, ?)",
                (guild_id, staff_id, now - 2 * 86400),
            )
            bot.db._conn.execute(
                "INSERT INTO session_history (guild_id, event_type, host_id, cohost_id, created_at) VALUES (?, 'start', ?, NULL, ?)",
                (guild_id, staff_id, now - 15 * 86400),
            )
            bot.db._conn.execute(
                "INSERT INTO session_history (guild_id, event_type, host_id, cohost_id, created_at) VALUES (?, 'start', ?, ?, ?)",
                (guild_id, 9999, staff_id, now - 3600),
            )
            bot.db._conn.commit()

        staff_member = _make_member(staff_id, "OfficerOne", role_ids=[100])
        guild = SimpleNamespace(id=guild_id, name="Liberty County RP", icon=None)

        embed = await build_staff_profile_embed(bot, guild, staff_member, now=now)
        fields = {f.name: f.value for f in embed.fields}

        assert "On Duty" in (embed.description or "")
        assert "3 hours" in fields["Shift Activity (7d)"]
        assert "Excused (Approved LOA)" in fields["Weekly Quota"]
        assert "Family trip" in fields["Leave of Absence (LOA)"]
        assert "Active: **1**" in fields["Infractions"]
        assert "Expired: **1**" in fields["Infractions"]
        assert "Voided: **1**" in fields["Infractions"]
        assert "Late to briefing" in fields["Infractions"]
        assert "4.50 / 5.00" in fields["Staff Feedback"]
        assert "2 reviews" in fields["Staff Feedback"]
        assert "Hosted: **3** all-time (**2** in last 7d)" in fields["SSU Hosting"]
        assert "Co-hosted: **1**" in fields["SSU Hosting"]

        # Verify attach_staff_profile_command attaches cleanly onto /staff group
        staff_group = build_staff_group(bot)
        profile_cmd = attach_staff_profile_command(staff_group, bot)
        assert staff_group.get_command("profile") is profile_cmd
        # Calling again is idempotent
        assert attach_staff_profile_command(staff_group, bot) is profile_cmd

        ix = _make_interaction(bot, guild, staff_member)
        await profile_cmd.callback(ix, member=staff_member)
        ix.response.send_message.assert_awaited_once()
        assert "Staff Profile" in (ix.response.send_message.call_args.kwargs["embed"].title or "")

        await bot.close()

    asyncio.run(_run())


# ----------------------------------------------------------------------
# 5. Weekly Automated Quota Digest (LOA Excusal + Week Deduplication)
# ----------------------------------------------------------------------


def test_weekly_quota_digest_excuses_approved_loas_and_deduplicates_by_week(
    tmp_path: Path,
) -> None:
    async def _run() -> None:
        bot = ErlcBot(config_path=tmp_path / "guilds.json", enable_dashboard=False)
        cfg = GuildConfig(
            allowed_role_ids=[100],
            shift_quota_minutes=120,  # 2 hours
        )
        # Attach weekly quota digest attributes dynamically (before config.py merge)
        cfg.quota_digest_enabled = True  # type: ignore[attr-defined]
        cfg.quota_digest_channel_id = 900  # type: ignore[attr-defined]
        cfg.quota_digest_weekday = 6  # type: ignore[attr-defined]  # Sunday
        cfg.quota_digest_hour_utc = 18  # type: ignore[attr-defined]
        bot.config_store.set(42, cfg)

        # Sunday 2026-12-27 18:30 UTC (weekday == 6)
        sunday_due = datetime(2026, 12, 27, 18, 30, tzinfo=timezone.utc)
        sunday_early = datetime(2026, 12, 27, 17, 30, tzinfo=timezone.utc)
        saturday = datetime(2026, 12, 26, 20, 0, tzinfo=timezone.utc)
        next_sunday = datetime(2027, 1, 3, 18, 30, tzinfo=timezone.utc)
        now_ts = sunday_due.timestamp()

        staff_met = _make_member(101, "AliceMet", role_ids=[100])
        staff_loa = _make_member(102, "BobOnLOA", role_ids=[100])
        staff_missed = _make_member(103, "CharlieMissed", role_ids=[100])

        # AliceMet: 3 hours shift -> Met
        bot.db.start_shift(42, 101, "AliceMet", now=now_ts - 2 * 86400)
        bot.db.end_shift(42, 101, now=now_ts - 2 * 86400 + 3 * 3600)

        # BobOnLOA: 0 hours, but approved LOA overlapping past 7 days -> Excused
        loa = bot.db.create_loa(42, 102, "BobOnLOA", "5 days", "Out of town")
        with bot.db._lock:
            bot.db._conn.execute(
                "UPDATE staff_loas SET status = 'approved', created_at = ?, reviewed_at = ? WHERE id = ?",
                (now_ts - 3 * 86400, now_ts - 3 * 86400 + 60, loa["id"]),
            )
            bot.db._conn.commit()

        # CharlieMissed: 30 minutes + pending (unapproved) LOA -> Missed
        bot.db.start_shift(42, 103, "CharlieMissed", now=now_ts - 86400)
        bot.db.end_shift(42, 103, now=now_ts - 86400 + 1800)
        bot.db.create_loa(42, 103, "CharlieMissed", "3 days", "Pending only")

        # Seed 1 SSU host & 1 staff feedback record for digest extras
        with bot.db._lock:
            bot.db._conn.execute(
                "INSERT INTO session_history (guild_id, event_type, host_id, cohost_id, created_at) VALUES (42, 'start', 101, NULL, ?)",
                (now_ts - 86400,),
            )
            bot.db._conn.commit()
        StaffOpsStore(bot.db).record_staff_feedback(42, 101, 500, 5, "Great!", now=now_ts - 3600)

        digest_channel = SimpleNamespace(id=900, send=AsyncMock(return_value=SimpleNamespace(id=1)))
        guild = SimpleNamespace(
            id=42,
            name="Liberty County RP",
            icon=None,
            members=[staff_met, staff_loa, staff_missed],
            get_channel=lambda cid: digest_channel if cid == 900 else None,
        )

        orig_guilds = type(bot).guilds
        try:
            type(bot).guilds = property(lambda self: [guild])  # type: ignore[assignment]

            # Before weekday/hour: nothing sent
            assert await run_weekly_quota_digest_tick(bot, now_dt=saturday) == []
            assert await run_weekly_quota_digest_tick(bot, now_dt=sunday_early) == []
            digest_channel.send.assert_not_awaited()

            # At scheduled Sunday 18:30 UTC: sends once
            sent_ids = await run_weekly_quota_digest_tick(bot, now_dt=sunday_due)
            assert sent_ids == [42]
            digest_channel.send.assert_awaited_once()

            digest_embed = digest_channel.send.call_args.kwargs["embed"]
            assert iso_week_key(sunday_due) in (digest_embed.title or "")
            fields = {f.name: f.value for f in digest_embed.fields}
            assert "<@101>" in fields["✅ Met Quota (1)"]
            assert "<@102>" in fields["🛡️ Excused — Approved LOA (1)"]
            assert "<@103>" in fields["❌ Missed Quota (1)"]
            assert "<@101>" in fields["🎮 Top SSU Hosts (7d)"]

            # Second tick same week -> deduplicated (not sent again!)
            assert await run_weekly_quota_digest_tick(bot, now_dt=sunday_due) == []
            assert digest_channel.send.await_count == 1

            # Next ISO week -> sends again!
            sent_next = await run_weekly_quota_digest_tick(bot, now_dt=next_sunday)
            assert sent_next == [42]
            assert digest_channel.send.await_count == 2

            # Manual helper + /shift digest attachment
            preview_embed, msg = await run_manual_quota_digest(bot, guild, now=now_ts)
            assert msg is None
            assert isinstance(preview_embed, discord.Embed)

            direct_embed = await build_weekly_quota_digest_embed(bot, guild, cfg, now=now_ts)
            assert "Weekly Staff Quota Digest" in (direct_embed.title or "")

            shift_group = build_shift_group(bot)
            digest_cmd = attach_shift_digest_command(shift_group, bot)
            assert shift_group.get_command("digest") is digest_cmd
            mgr = _make_member(9000, "Admin", manage_guild=True)
            ix = _make_interaction(bot, guild, mgr)
            await digest_cmd.callback(ix, post_to_channel=None)
            ix.response.send_message.assert_awaited_once()
        finally:
            type(bot).guilds = orig_guilds  # type: ignore[assignment]

        await bot.close()

    asyncio.run(_run())


# ----------------------------------------------------------------------
# 6. Infraction Expiry & Strike Escalation Threshold
# ----------------------------------------------------------------------


def test_infraction_expiry_and_strike_escalation(tmp_path: Path) -> None:
    async def _run() -> None:
        bot = ErlcBot(config_path=tmp_path / "guilds.json", enable_dashboard=False)
        now = 1_766_700_000.0

        # Active (no expiry)
        inf1 = create_infraction_with_expiry(
            bot.db, 42, 3001, 9000, "Warning", "First issue", now=now - 1000
        )
        # Active (future expiry)
        inf2 = create_infraction_with_expiry(
            bot.db,
            42,
            3001,
            9000,
            "Strike",
            "Second issue",
            expires_at=now + 7 * 86400,
            now=now - 500,
        )
        # Expired (past expiry)
        inf_expired = create_infraction_with_expiry(
            bot.db,
            42,
            3001,
            9000,
            "Strike",
            "Expired strike",
            expires_at=now - 60,
            now=now - 30 * 86400,
        )
        # Voided
        inf_voided = create_infraction_with_expiry(
            bot.db, 42, 3001, 9000, "Strike", "Voided strike", now=now - 200
        )
        bot.db.void_infraction(42, inf_voided["case_number"], 9000, "Appealed")
        inf_voided["voided"] = True

        assert is_infraction_active(inf1, now=now) is True
        assert is_infraction_active(inf2, now=now) is True
        assert is_infraction_active(inf_expired, now=now) is False
        assert is_infraction_active(inf_voided, now=now) is False

        active_list = list_active_infractions(bot.db, 42, 3001, now=now)
        assert len(active_list) == 2
        assert count_active_infractions(bot.db, 42, 3001, now=now) == 2

        # After inf2 expires, only inf1 remains active
        future = now + 8 * 86400
        assert count_active_infractions(bot.db, 42, 3001, now=future) == 1

        # Strike escalation tests
        target = _make_member(3001, "StaffTarget")
        esc_channel = SimpleNamespace(id=701, send=AsyncMock(return_value=SimpleNamespace(id=1)))
        fallback_channel = SimpleNamespace(
            id=702, send=AsyncMock(return_value=SimpleNamespace(id=2))
        )
        guild = SimpleNamespace(
            id=42,
            name="Pinal County RP",
            icon=None,
            get_channel=lambda cid: (
                esc_channel if cid == 701 else (fallback_channel if cid == 702 else None)
            ),
        )

        # Threshold disabled (0) -> no alert
        cfg_disabled = GuildConfig(staff_infractions_channel_id=702)
        assert (
            await maybe_post_strike_escalation(bot, guild, cfg_disabled, target, 5, inf2)
            is None
        )

        # Below threshold (2 < 3) -> no alert
        cfg_enabled = GuildConfig(staff_infractions_channel_id=702)
        cfg_enabled.infraction_escalation_threshold = 3  # type: ignore[attr-defined]
        cfg_enabled.infraction_escalation_channel_id = 701  # type: ignore[attr-defined]
        assert (
            await maybe_post_strike_escalation(bot, guild, cfg_enabled, target, 2, inf2)
            is None
        )
        esc_channel.send.assert_not_awaited()

        # Reaches threshold (3 >= 3) -> posts red alert embed to escalation channel
        inf3 = create_infraction_with_expiry(
            bot.db, 42, 3001, 9000, "Strike", "Third strike", now=now
        )
        active_now = count_active_infractions(bot.db, 42, 3001, now=now)
        assert active_now == 3
        sent = await maybe_post_strike_escalation(
            bot, guild, cfg_enabled, target, active_now, inf3
        )
        assert sent is not None
        esc_channel.send.assert_awaited_once()
        alert_embed = esc_channel.send.call_args.kwargs["embed"]
        assert alert_embed.colour == ESCALATION_ALERT_COLOUR
        assert "Escalation Alert" in (alert_embed.title or "")
        assert "Third strike" in str([f.value for f in alert_embed.fields])

        # Fallback to staff_infractions_channel_id when escalation channel is unset
        cfg_fallback = GuildConfig(staff_infractions_channel_id=702)
        cfg_fallback.infraction_escalation_threshold = 3  # type: ignore[attr-defined]
        sent_fb = await maybe_post_strike_escalation(
            bot, guild, cfg_fallback, target, 3, inf3
        )
        assert sent_fb is not None
        fallback_channel.send.assert_awaited_once()

        await bot.close()

    asyncio.run(_run())


# ----------------------------------------------------------------------
# 7. Form Studio Schema Upgrade, Pickers, 9 Question Types & Web Review
# ----------------------------------------------------------------------


def test_app_forms_idempotent_column_migration_and_legacy_questions(
    tmp_path: Path,
) -> None:
    db_file = tmp_path / "legacy_forms.db"
    conn = sqlite3.connect(str(db_file))
    conn.row_factory = sqlite3.Row
    # Legacy app_forms table without form_type, submission_message, settings_json
    conn.execute(
        """
        CREATE TABLE app_forms (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            guild_id TEXT NOT NULL,
            name TEXT NOT NULL,
            description TEXT NOT NULL DEFAULT '',
            questions_json TEXT NOT NULL,
            review_channel_id TEXT,
            accepted_role_id TEXT,
            enabled INTEGER NOT NULL DEFAULT 1,
            created_at REAL NOT NULL
        )
        """
    )
    conn.execute(
        """
        INSERT INTO app_forms (
            guild_id, name, description, questions_json,
            review_channel_id, accepted_role_id, enabled, created_at
        ) VALUES ('42', 'Legacy Mod', 'Old form', '["Why join?", "Timezone?"]', '777', '888', 1, 1700000000.0)
        """
    )
    conn.commit()

    added = ensure_app_forms_columns(conn)
    assert set(added) == {"form_type", "submission_message", "settings_json"}
    assert ensure_app_forms_columns(conn) == []
    init_staff_ops_tables(conn)
    conn.close()

    db = BotDatabase(db_file)
    store = StaffOpsStore(db)
    form = store.get_form(1)
    assert form is not None
    assert form["form_type"] == "application"
    assert form["questions"] == ["Why join?", "Timezone?"]
    assert len(form["question_items"]) == 2
    assert form["question_items"][0]["title"] == "Why join?"
    assert form["settings"]["give_roles_approve"] == ["888"]
    db.close()


def test_form_studio_pickers_nine_question_types_share_and_web_decisions(
    tmp_path: Path,
) -> None:
    async def _run() -> None:
        bot = ErlcBot(config_path=tmp_path / "guilds.json", enable_dashboard=False)
        bot.config_store.set(
            42,
            GuildConfig(
                allowed_role_ids=[100],
                mod_manager_role_ids=[200],
            ),
        )
        store = StaffOpsStore(bot.db)

        manager = _make_member(9001, "StudioAdmin", role_ids=[200], manage_guild=True)
        shared_reviewer = _make_member(9002, "SharedReviewer", role_ids=[555])
        applicant_ok = _make_member(
            3001,
            "QualifiedAlice",
            role_ids=[601, 603],
            joined_at=datetime.now(timezone.utc) - timedelta(days=30),
        )
        applicant_new = _make_member(
            3002,
            "BrandNewBob",
            role_ids=[601],
            joined_at=datetime.now(timezone.utc) - timedelta(days=1),
        )
        applicant_blacklisted = _make_member(
            3003,
            "BlockedCharlie",
            role_ids=[601, 605],
            joined_at=datetime.now(timezone.utc) - timedelta(days=30),
        )
        applicant_no_req = _make_member(
            3004,
            "NoRoleDana",
            role_ids=[],
            joined_at=datetime.now(timezone.utc) - timedelta(days=30),
        )
        applicant_deny = _make_member(
            3005,
            "DeniedEve",
            role_ids=[601, 603],
            joined_at=datetime.now(timezone.utc) - timedelta(days=20),
        )

        members_map = {
            9001: manager,
            9002: shared_reviewer,
            3001: applicant_ok,
            3002: applicant_new,
            3003: applicant_blacklisted,
            3004: applicant_no_req,
            3005: applicant_deny,
        }

        role_everyone = SimpleNamespace(
            id=42, name="@everyone", position=0, colour=SimpleNamespace(value=0), is_default=lambda: True
        )
        role_trial = SimpleNamespace(
            id=888, name="Trial Mod", position=5, colour=SimpleNamespace(value=0x10B981), is_default=lambda: False
        )
        role_applicant = SimpleNamespace(
            id=603, name="Applicant Pending", position=3, colour=SimpleNamespace(value=0xF59E0B), is_default=lambda: False
        )
        role_verified = SimpleNamespace(
            id=601, name="Verified Citizen", position=2, colour=SimpleNamespace(value=0x3B82F6), is_default=lambda: False
        )
        role_denied_tag = SimpleNamespace(
            id=604, name="Application Cooldown", position=2, colour=SimpleNamespace(value=0xEF4444), is_default=lambda: False
        )
        role_blacklisted = SimpleNamespace(
            id=605, name="App Blacklisted", position=1, colour=SimpleNamespace(value=0x991B1B), is_default=lambda: False
        )
        role_reviewer = SimpleNamespace(
            id=555, name="App Reviewers", position=4, colour=SimpleNamespace(value=0x8B5CF6), is_default=lambda: False
        )
        roles_list = [
            role_everyone,
            role_trial,
            role_applicant,
            role_verified,
            role_denied_tag,
            role_blacklisted,
            role_reviewer,
        ]
        roles_by_id = {r.id: r for r in roles_list}

        review_msg_mock = SimpleNamespace(edit=AsyncMock())
        review_channel = SimpleNamespace(
            id=777,
            name="app-reviews",
            position=1,
            type=discord.ChannelType.text,
            category=SimpleNamespace(name="Staff", position=0),
            send=AsyncMock(return_value=SimpleNamespace(id=55501)),
            get_partial_message=lambda mid: review_msg_mock,
        )
        results_channel = SimpleNamespace(
            id=778,
            name="app-results",
            position=2,
            type=discord.ChannelType.text,
            category=SimpleNamespace(name="Staff", position=0),
            send=AsyncMock(return_value=SimpleNamespace(id=55502)),
        )
        news_channel = SimpleNamespace(
            id=779,
            name="announcements",
            position=0,
            type=discord.ChannelType.news,
            category=SimpleNamespace(name="Info", position=0),
            send=AsyncMock(),
        )
        channels_by_id = {777: review_channel, 778: results_channel, 779: news_channel}

        guild = SimpleNamespace(
            id=42,
            name="Liberty County RP",
            icon=None,
            text_channels=[review_channel, results_channel],
            channels=[review_channel, results_channel, news_channel],
            roles=roles_list,
            get_channel=lambda cid: channels_by_id.get(cid),
            get_role=lambda rid: roles_by_id.get(rid),
            get_member=lambda uid: members_map.get(uid),
        )
        bot.get_guild = lambda gid: guild if gid == 42 else None  # type: ignore[method-assign]

        server = TicketDashboardServer(
            bot, host="127.0.0.1", port=0, base_url="https://vector.joeysamf.dev"
        )

        def _make_sess(uid: int, uname: str, *, owner: bool = False, perms: int = 0) -> tuple[DashboardSession, dict[str, str]]:
            s = DashboardSession(
                session_id=f"sess-{uid}",
                user_id=uid,
                username=uname.lower(),
                global_name=uname,
                avatar_url=None,
                guilds=[{"id": "42", "name": "Liberty County RP", "owner": owner, "permissions": perms}],
                expires_at=time.time() + 3600,
            )
            server._sessions[s.session_id] = s
            return s, {SESSION_COOKIE_NAME: server._sign_token(s.session_id)}

        mgr_sess, mgr_cookie = _make_sess(9001, "StudioAdmin", owner=True, perms=0x20)
        rev_sess, rev_cookie = _make_sess(9002, "SharedReviewer")
        ok_sess, ok_cookie = _make_sess(3001, "QualifiedAlice")
        _new_sess, new_cookie = _make_sess(3002, "BrandNewBob")
        _blk_sess, blk_cookie = _make_sess(3003, "BlockedCharlie")
        _noreq_sess, noreq_cookie = _make_sess(3004, "NoRoleDana")
        deny_sess, deny_cookie = _make_sess(3005, "DeniedEve")

        async with TestClient(TestServer(server.app)) as client:
            # 1. Overview page renders Create Application modal with zero Melonly branding & zero raw ID inputs
            ov_resp = await client.get("/dashboard/42/applications", cookies=mgr_cookie)
            assert ov_resp.status == 200
            ov_html = await ov_resp.text()
            assert "Create Application" in ov_html
            assert "ER:LC Ban Appeal" in ov_html
            assert "melonly" not in ov_html.lower()
            assert "Channel ID" not in ov_html
            assert "Role ID" not in ov_html

            # 2. Create form from Studio modal (empty initial questions + form_type)
            create_res = await client.post(
                "/api/dashboard/42/applications/forms",
                cookies=mgr_cookie,
                headers={"X-CSRF-Token": mgr_sess.csrf_token},
                json={
                    "action": "create",
                    "name": "Staff Application",
                    "form_type": "application",
                    "allow_empty_questions": True,
                },
            )
            assert create_res.status == 201
            fid = (await create_res.json())["form"]["id"]

            # 3. Form Studio page shows real Discord #channels and @roles (no @everyone, no raw ID inputs, no Melonly)
            studio_resp = await client.get(
                f"/dashboard/42/applications/{fid}", cookies=mgr_cookie
            )
            assert studio_resp.status == 200
            studio_html = await studio_resp.text()
            assert "Up to date" in studio_html
            assert "Open form submission page" in studio_html
            assert "Submission Message" in studio_html
            assert "Manage Application Access" in studio_html
            assert "#app-reviews" in studio_html
            assert "#app-results" in studio_html
            assert "📢 #announcements" in studio_html
            assert "@Trial Mod" in studio_html
            assert "@App Reviewers" in studio_html
            assert "@everyone" not in studio_html
            assert "Channel ID" not in studio_html
            assert "Role ID" not in studio_html
            assert "123456789012345678" not in studio_html
            assert "melonly" not in studio_html.lower()

            # 4. PUT /api/dashboard/42/applications/forms/{fid} saves all 9 question types + Discord settings + Share access
            nine_questions = [
                {"id": "q1", "title": "Discord Handle", "type": "short_text", "required": True},
                {"id": "q2", "title": "Why join?", "type": "paragraph", "required": True},
                {"id": "q3", "title": "Age", "type": "number", "required": True},
                {
                    "id": "q4",
                    "title": "Primary Shift",
                    "type": "multiple_choice",
                    "required": True,
                    "options": ["Morning", "Evening"],
                },
                {
                    "id": "q5",
                    "title": "Departments",
                    "type": "checkbox",
                    "required": True,
                    "options": ["PD", "FD", "DOT"],
                },
                {
                    "id": "q6",
                    "title": "Timezone",
                    "type": "dropdown",
                    "required": True,
                    "options": ["EST", "PST", "UTC"],
                },
                {
                    "id": "q7",
                    "title": "Activity Rating",
                    "type": "linear_scale",
                    "required": True,
                    "scale_min": 1,
                    "scale_max": 5,
                    "scale_min_label": "Low",
                    "scale_max_label": "High",
                },
                {"id": "q8", "title": "Available Start Date", "type": "date", "required": True},
                {"id": "q9", "title": "Preferred Interview Time", "type": "time", "required": False},
            ]

            put_no_csrf = await client.put(
                f"/api/dashboard/42/applications/forms/{fid}",
                cookies=mgr_cookie,
                json={"name": "Blocked"},
            )
            assert put_no_csrf.status == 403

            put_res = await client.put(
                f"/api/dashboard/42/applications/forms/{fid}",
                cookies=mgr_cookie,
                headers={"X-CSRF-Token": mgr_sess.csrf_token},
                json={
                    "name": "Senior Mod Application",
                    "description": "Full 9-type form",
                    "form_type": "application",
                    "enabled": True,
                    "submission_message": "Thanks! Reviewers will respond within 48h.",
                    "review_channel_id": "777",
                    "questions": nine_questions,
                    "settings": {
                        "send_copy_dm": True,
                        "stage_responses": True,
                        "cooldown_days": 7,
                        "allow_multiple": False,
                        "accent_color": "#3b82f6",
                        "require_discord_member": True,
                        "min_member_age_days": 7,
                        "give_roles_approve": ["888"],
                        "remove_roles_approve": ["603"],
                        "give_roles_deny": ["604"],
                        "remove_roles_deny": ["603"],
                        "required_roles": ["601"],
                        "blacklisted_roles": ["605"],
                        "results_channel_id": "778",
                        "approved_dm": "Welcome {user} to {form} on {server}! Note: {note}",
                        "denied_dm": "Sorry {user}, your {form} was denied. Reason: {note}",
                        "access": {
                            "general": "restricted",
                            "general_role": "reviewer",
                            "shared_roles": [{"role_id": "555", "access": "reviewer"}],
                        },
                    },
                },
            )
            assert put_res.status == 200
            put_data = await put_res.json()
            assert put_data["ok"] is True
            saved_form = put_data["form"]
            assert saved_form["accepted_role_id"] == "888"
            assert len(saved_form["question_items"]) == 9
            assert saved_form["settings"]["access"]["shared_roles"] == [
                {"role_id": "555", "access": "reviewer"}
            ]

            # 5. Shared Reviewer can view Form Studio, cannot PUT edits
            rev_view = await client.get(
                f"/dashboard/42/applications/{fid}", cookies=rev_cookie
            )
            assert rev_view.status == 200
            rev_put = await client.put(
                f"/api/dashboard/42/applications/forms/{fid}",
                cookies=rev_cookie,
                headers={"X-CSRF-Token": rev_sess.csrf_token},
                json={"name": "Unauthorized Edit"},
            )
            assert rev_put.status == 403

            # 6. Public /apply eligibility checks: blacklisted, required_roles, min_member_age_days
            assert (await client.get(f"/apply/42/{fid}", cookies=blk_cookie)).status == 403
            assert (await client.get(f"/apply/42/{fid}", cookies=noreq_cookie)).status == 403
            assert (await client.get(f"/apply/42/{fid}", cookies=new_cookie)).status == 403

            # 7. Qualified applicant sees all 9 question input types on GET /apply/42/{fid}
            pub_get = await client.get(f"/apply/42/{fid}", cookies=ok_cookie)
            assert pub_get.status == 200
            pub_html = await pub_get.text()
            for expected in (
                'type="text"',
                "<textarea",
                'type="number"',
                'type="radio"',
                'type="checkbox"',
                "<select",
                'type="date"',
                'type="time"',
                "Low",
                "High",
            ):
                assert expected in pub_html

            # 8. Submit all 9 question types (multi-checkbox + optional blank q_8)
            from aiohttp import FormData

            fd = FormData()
            fd.add_field("csrf_token", ok_sess.csrf_token)
            fd.add_field("q_0", "alice#0001")
            fd.add_field("q_1", "I have 2 years of ER:LC moderation experience.")
            fd.add_field("q_2", "19")
            fd.add_field("q_3", "Evening")
            fd.add_field("q_4", "PD")
            fd.add_field("q_4", "DOT")
            fd.add_field("q_5", "EST")
            fd.add_field("q_6", "5")
            fd.add_field("q_7", "2026-12-30")
            fd.add_field("q_8", "")

            pub_post = await client.post(f"/apply/42/{fid}", cookies=ok_cookie, data=fd)
            assert pub_post.status == 200
            post_html = await pub_post.text()
            assert "Thanks! Reviewers will respond within 48h." in post_html
            # send_copy_dm sent a DM copy to applicant_ok!
            applicant_ok.send.assert_awaited_once()

            subs = store.list_submissions(42, form_id=fid)
            assert len(subs) == 1
            sub1 = subs[0]
            assert sub1["answers"][4]["answer"] == "PD, DOT"

            # allow_multiple=False blocks second submission while pending
            dup_get = await client.get(f"/apply/42/{fid}", cookies=ok_cookie)
            assert dup_get.status == 409

            # 9. Web Approve via shared reviewer -> roles added/removed, results channel posted, custom DM sent, review msg edited!
            decide_ok = await client.post(
                f"/api/dashboard/42/applications/submissions/{sub1['id']}/decide",
                cookies=rev_cookie,
                headers={"X-CSRF-Token": rev_sess.csrf_token},
                json={"action": "accept", "note": "Great answers!"},
            )
            assert decide_ok.status == 200
            dec_data = await decide_ok.json()
            assert dec_data["ok"] is True
            assert dec_data["submission"]["status"] == "accepted"
            assert dec_data["results_posted"] is True
            assert dec_data["dm_sent"] is True

            applicant_ok.add_roles.assert_awaited_once()
            assert applicant_ok.add_roles.call_args.args[0] is role_trial
            applicant_ok.remove_roles.assert_awaited_once()
            assert applicant_ok.remove_roles.call_args.args[0] is role_applicant
            results_channel.send.assert_awaited_once()
            review_msg_mock.edit.assert_awaited_once()
            assert applicant_ok.send.await_count == 2
            dm_embed = applicant_ok.send.call_args.kwargs["embed"]
            assert "Welcome <@3001> to Senior Mod Application on Liberty County RP! Note: Great answers!" in (
                dm_embed.description or ""
            )

            # cooldown_days=7 blocks applicant_ok from immediately re-applying after review
            cool_get = await client.get(f"/apply/42/{fid}", cookies=ok_cookie)
            assert cool_get.status == 429

            # 10. Second applicant submits and is Denied via web endpoint -> deny roles + custom denied_dm!
            fd2 = FormData()
            fd2.add_field("csrf_token", deny_sess.csrf_token)
            fd2.add_field("q_0", "eve#0002")
            fd2.add_field("q_1", "Short answer")
            fd2.add_field("q_2", "18")
            fd2.add_field("q_3", "Morning")
            fd2.add_field("q_4", "FD")
            fd2.add_field("q_5", "UTC")
            fd2.add_field("q_6", "3")
            fd2.add_field("q_7", "2026-12-31")
            fd2.add_field("q_8", "14:00")
            post2 = await client.post(f"/apply/42/{fid}", cookies=deny_cookie, data=fd2)
            assert post2.status == 200
            sub2 = store.list_submissions(42, form_id=fid, user_id=3005)[0]

            decide_deny = await client.post(
                f"/api/dashboard/42/applications/submissions/{sub2['id']}/decide",
                cookies=mgr_cookie,
                headers={"X-CSRF-Token": mgr_sess.csrf_token},
                json={"action": "deny", "note": "Needs more experience"},
            )
            assert decide_deny.status == 200
            assert (await decide_deny.json())["submission"]["status"] == "denied"
            applicant_deny.add_roles.assert_awaited_once()
            assert applicant_deny.add_roles.call_args.args[0] is role_denied_tag
            applicant_deny.remove_roles.assert_awaited_once()
            assert applicant_deny.remove_roles.call_args.args[0] is role_applicant
            deny_dm_embed = applicant_deny.send.call_args.kwargs["embed"]
            assert "Sorry <@3005>, your Senior Mod Application was denied. Reason: Needs more experience" in (
                deny_dm_embed.description or ""
            )

            # 11. DELETE /api/dashboard/42/applications/forms/{fid}
            del_res = await client.delete(
                f"/api/dashboard/42/applications/forms/{fid}",
                cookies=mgr_cookie,
                headers={"X-CSRF-Token": mgr_sess.csrf_token},
            )
            assert del_res.status == 200
            assert store.get_form(fid) is None

        await bot.close()

    asyncio.run(_run())
