from __future__ import annotations

import asyncio
import re
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
from aiohttp.test_utils import TestClient, TestServer
from discord import app_commands

from erlc_bot.config import GuildConfig
from erlc_bot.dashboard import (
    SESSION_COOKIE_NAME,
    DashboardSession,
    TicketDashboardServer,
)
from erlc_bot.embed_builder import (
    AnnouncementV2View,
    EmbedPresetStore,
    register_embed_builder_routes,
    validate_builder_payload,
)
from erlc_bot.main import ErlcBot
from erlc_bot.suggestions import (
    SUGGESTION_STATUSES,
    SuggestionVoteButton,
    SuggestionVoteView,
    SuggestionsStore,
    register_suggestions_commands,
)
from erlc_bot.tickets import build_ticket_group
from erlc_bot.tickets_extras import (
    TicketExtrasStore,
    TicketRatingButton,
    attach_ticket_snippet_subgroup,
    build_ticket_rating_view,
    get_guild_rating_summary,
    send_ticket_rating_prompt,
)


def _make_member(
    user_id: int,
    name: str,
    *,
    role_ids: list[int] | None = None,
    manage_guild: bool = False,
    administrator: bool = False,
) -> discord.Member:
    member = MagicMock(spec=discord.Member)
    member.id = user_id
    member.name = name
    member.display_name = name
    member.mention = f"<@{user_id}>"
    member.bot = False
    member.display_avatar = SimpleNamespace(
        url=f"https://cdn.discordapp.com/avatars/{user_id}/a.png"
    )
    member.guild_permissions = SimpleNamespace(
        manage_guild=manage_guild,
        administrator=administrator,
    )
    member.roles = [SimpleNamespace(id=rid) for rid in (role_ids or [])]
    member.__str__ = MagicMock(return_value=name)
    member.send = AsyncMock()
    return member


def _make_interaction(
    *,
    client: object,
    guild: object,
    channel: object,
    user: object,
    message: object | None = None,
) -> discord.Interaction:
    ix = MagicMock(spec=discord.Interaction)
    ix.client = client
    ix.guild = guild
    ix.channel = channel
    ix.user = user
    ix.message = message
    ix.response = SimpleNamespace(
        send_message=AsyncMock(),
        edit_message=AsyncMock(),
        defer=AsyncMock(),
        is_done=lambda: False,
    )
    ix.followup = SimpleNamespace(send=AsyncMock())
    return ix


def _get_subcommand(group: app_commands.Group, name: str) -> app_commands.Command:
    cmd = group.get_command(name)
    assert isinstance(cmd, app_commands.Command), f"Subcommand {name!r} not found"
    return cmd


# ======================================================================
# 1. Ticket Snippets (/ticket snippet)
# ======================================================================


def test_ticket_snippets_store_crud_and_normalization(tmp_path: Path) -> None:
    bot = ErlcBot(config_path=tmp_path / "guilds.json", enable_dashboard=False)
    try:
        store = TicketExtrasStore(bot.db)
        saved = store.upsert_snippet(
            42,
            "  Refund-Policy  ",
            "Please include your receipt ID and Roblox username.",
            created_by=1001,
            title="Refund Policy",
        )
        assert saved["name"] == "refund-policy"
        assert saved["title"] == "Refund Policy"

        fetched = store.get_snippet(42, "REFUND-POLICY")
        assert fetched is not None
        assert fetched["content"] == "Please include your receipt ID and Roblox username."

        # Upsert overwrites cleanly
        updated = store.upsert_snippet(
            42,
            "refund-policy",
            "Updated refund instructions.",
            created_by=1002,
            title="Updated Policy",
        )
        assert updated["content"] == "Updated refund instructions."
        assert updated["title"] == "Updated Policy"

        store.upsert_snippet(42, "rules", "Read #rules before appealing.", created_by=1001)
        all_items = store.list_snippets(42)
        assert [s["name"] for s in all_items] == ["refund-policy", "rules"]

        filtered = store.list_snippets(42, query="refund")
        assert [s["name"] for s in filtered] == ["refund-policy"]

        assert store.delete_snippet(42, "REFUND-POLICY") is True
        assert store.delete_snippet(42, "refund-policy") is False
        assert store.get_snippet(42, "refund-policy") is None
    finally:
        asyncio.run(bot.close())


def test_ticket_snippet_commands_permissions_autocomplete_and_send(tmp_path: Path) -> None:
    async def _run() -> None:
        bot = ErlcBot(config_path=tmp_path / "guilds.json", enable_dashboard=False)
        try:
            bot.config_store.set(
                42,
                GuildConfig(
                    allowed_role_ids=[100],
                    server_name="Liberty County RP",
                ),
            )
            ticket_group = build_ticket_group(bot)
            snippet_group = attach_ticket_snippet_subgroup(ticket_group, bot)

            add_cmd = _get_subcommand(snippet_group, "add")
            send_cmd = _get_subcommand(snippet_group, "send")
            remove_cmd = _get_subcommand(snippet_group, "remove")
            list_cmd = _get_subcommand(snippet_group, "list")

            guild = SimpleNamespace(id=42, name="Liberty County RP")
            ticket_ch = SimpleNamespace(
                id=9001,
                name="ticket-general-user",
                topic="ticket_owner:3001 | category:general",
            )
            staff = _make_member(2001, "StaffMod", role_ids=[100])
            regular = _make_member(3001, "Citizen")

            # Non-staff cannot add or send
            ix_denied = _make_interaction(client=bot, guild=guild, channel=ticket_ch, user=regular)
            await add_cmd.callback(ix_denied, "hello", "Welcome!", None)
            assert ix_denied.response.send_message.call_args.kwargs.get("ephemeral") is True
            assert "authorized staff" in ix_denied.response.send_message.call_args.args[0].lower()

            # Staff adds two snippets
            ix_add = _make_interaction(client=bot, guild=guild, channel=ticket_ch, user=staff)
            await add_cmd.callback(ix_add, "Welcome", "How can we help you today?", "Support Greeting")
            assert ix_add.response.send_message.call_args.kwargs.get("ephemeral") is True

            ix_add2 = _make_interaction(client=bot, guild=guild, channel=ticket_ch, user=staff)
            await add_cmd.callback(ix_add2, "Ban-Appeal", "Visit our appeal form.", "Ban Appeals")

            # Autocomplete on send & remove filters properly
            send_ac = send_cmd._params["name"].autocomplete
            remove_ac = remove_cmd._params["name"].autocomplete
            assert callable(send_ac) and callable(remove_ac)
            ix_ac = _make_interaction(client=bot, guild=guild, channel=ticket_ch, user=staff)
            choices = await send_ac(ix_ac, "ban")
            assert len(choices) == 1
            assert choices[0].value == "ban-appeal"
            all_choices = await remove_ac(ix_ac, "")
            assert [c.value for c in all_choices] == ["ban-appeal", "welcome"]

            # Staff sends snippet publicly
            ix_send = _make_interaction(client=bot, guild=guild, channel=ticket_ch, user=staff)
            await send_cmd.callback(ix_send, "WELCOME")
            send_kwargs = ix_send.response.send_message.call_args.kwargs
            assert send_kwargs.get("ephemeral") is not True
            sent_embed = send_kwargs["embed"]
            assert sent_embed.title == "Support Greeting"
            assert sent_embed.description == "How can we help you today?"

            # Staff lists snippets
            ix_list = _make_interaction(client=bot, guild=guild, channel=ticket_ch, user=staff)
            await list_cmd.callback(ix_list)
            list_embed = ix_list.response.send_message.call_args.kwargs["embed"]
            assert "welcome" in (list_embed.description or "")
            assert "ban-appeal" in (list_embed.description or "")

            # Staff removes snippet
            ix_rem = _make_interaction(client=bot, guild=guild, channel=ticket_ch, user=staff)
            await remove_cmd.callback(ix_rem, "welcome")
            assert "removed" in ix_rem.response.send_message.call_args.args[0].lower()

            # Missing snippet gives ephemeral error
            ix_missing = _make_interaction(client=bot, guild=guild, channel=ticket_ch, user=staff)
            await send_cmd.callback(ix_missing, "welcome")
            assert ix_missing.response.send_message.call_args.kwargs.get("ephemeral") is True
        finally:
            await bot.close()

    asyncio.run(_run())


# ======================================================================
# 2. Persistent Post-Close Ticket Ratings
# ======================================================================


def test_ticket_rating_prompt_persistent_button_and_summary(tmp_path: Path) -> None:
    async def _run() -> None:
        bot = ErlcBot(config_path=tmp_path / "guilds.json", enable_dashboard=False)
        try:
            cfg = GuildConfig(server_name="Pinal County RP")
            bot.config_store.set(42, cfg)

            guild = SimpleNamespace(id=42, name="Pinal County RP")
            opener = _make_member(3001, "CitizenOne")
            other = _make_member(9999, "Intruder")

            # Disabled toggle prevents prompt
            setattr(cfg, "ticket_ratings_enabled", False)
            res_disabled = await send_ticket_rating_prompt(
                bot, guild, opener, 4001, "tr-0", "ticket-general-citizen"  # type: ignore[arg-type]
            )
            assert res_disabled is None
            opener.send.assert_not_awaited()

            # Enabled sends DM with 5 persistent rating buttons (<100 char custom_ids)
            setattr(cfg, "ticket_ratings_enabled", True)
            await send_ticket_rating_prompt(
                bot, guild, opener, 4001, "tr-100", "ticket-general-citizen"  # type: ignore[arg-type]
            )
            opener.send.assert_awaited_once()
            dm_view = opener.send.call_args.kwargs["view"]
            dm_embed = opener.send.call_args.kwargs["embed"]
            assert dm_view.is_persistent()
            buttons = [c for c in dm_view.children if isinstance(c, TicketRatingButton)]
            assert len(buttons) == 5

            pattern = re.compile(
                r"vector:trate:(?P<guild_id>[0-9]+):(?P<rating>[1-5]):(?P<token>[A-Za-z0-9_-]+)"
            )
            for b in buttons:
                cid = b.item.custom_id or ""
                assert len(cid) < 100
                assert pattern.fullmatch(cid) is not None

            # Reconstruct 5-star button via from_custom_id (simulating restart)
            five_btn = buttons[4]
            match = pattern.fullmatch(five_btn.item.custom_id or "")
            assert match is not None

            # Non-opener cannot submit rating
            ix_other = _make_interaction(
                client=bot,
                guild=None,
                channel=None,
                user=other,
                message=SimpleNamespace(embeds=[dm_embed]),
            )
            reconstructed_other = await TicketRatingButton.from_custom_id(
                ix_other, five_btn.item, match
            )
            await reconstructed_other.callback(ix_other)
            ix_other.response.send_message.assert_awaited_once()
            assert ix_other.response.send_message.call_args.kwargs.get("ephemeral") is True

            # Opener clicks 5★ button
            ix_rate = _make_interaction(
                client=bot,
                guild=None,
                channel=None,
                user=opener,
                message=SimpleNamespace(embeds=[dm_embed]),
            )
            reconstructed = await TicketRatingButton.from_custom_id(
                ix_rate, five_btn.item, match
            )
            await reconstructed.callback(ix_rate)
            ix_rate.response.edit_message.assert_awaited_once()
            edited_view = ix_rate.response.edit_message.call_args.kwargs["view"]
            edited_embed = ix_rate.response.edit_message.call_args.kwargs["embed"]
            assert "5/5" in (edited_embed.description or "")
            edited_btns = [c for c in edited_view.children if isinstance(c, TicketRatingButton)]
            assert all(b.item.disabled for b in edited_btns)
            assert edited_btns[4].item.style == discord.ButtonStyle.success

            # Record a second rating and verify aggregate summary
            store = TicketExtrasStore(bot.db)
            store.record_rating(42, "tr-101", "ticket-ia-other", 3002, 3, staff_id=4002)
            summary = get_guild_rating_summary(bot.db, 42)
            assert summary["total_ratings"] == 2
            assert summary["avg_rating"] == 4.0
            assert summary["distribution"] == {1: 0, 2: 0, 3: 1, 4: 0, 5: 1}

            # View helper directly
            v = build_ticket_rating_view(42, "tok123", selected_rating=4, disabled=True)
            assert len(v.children) == 5
        finally:
            await bot.close()

    asyncio.run(_run())


# ======================================================================
# 3. Community Suggestions (/suggest, /suggestion)
# ======================================================================


def test_suggestions_flow_voting_threads_and_status(tmp_path: Path) -> None:
    async def _run() -> None:
        bot = ErlcBot(config_path=tmp_path / "guilds.json", enable_dashboard=False)
        try:
            bot.config_store.set(
                42,
                GuildConfig(
                    allowed_role_ids=[100],
                    mod_manager_role_ids=[200],
                    server_name="Liberty County RP",
                ),
            )
            register_suggestions_commands(bot)

            suggest_cmd = bot.tree.get_command("suggest")
            suggestion_group = bot.tree.get_command("suggestion")
            assert isinstance(suggest_cmd, app_commands.Command)
            assert isinstance(suggestion_group, app_commands.Group)

            channel_cmd = _get_subcommand(suggestion_group, "channel")
            status_cmd = _get_subcommand(suggestion_group, "status")
            top_cmd = _get_subcommand(suggestion_group, "top")

            author = _make_member(3001, "CitizenOne")
            voter2 = _make_member(3002, "CitizenTwo")
            staff = _make_member(4001, "StaffMod", role_ids=[100])
            admin = _make_member(5001, "AdminUser", manage_guild=True)

            posted_messages: dict[int, SimpleNamespace] = {}

            async def _fake_send(*, embed: discord.Embed, view: discord.ui.View):
                mid = 7000 + len(posted_messages) + 1
                msg = SimpleNamespace(
                    id=mid,
                    jump_url=f"https://discord.com/channels/42/888/{mid}",
                    embeds=[embed],
                    create_thread=AsyncMock(return_value=SimpleNamespace(id=9900 + mid)),
                    edit=AsyncMock(),
                )
                posted_messages[mid] = msg
                return msg

            sugg_channel = SimpleNamespace(
                id=888,
                name="suggestions",
                mention="<#888>",
                send=AsyncMock(side_effect=_fake_send),
                fetch_message=AsyncMock(side_effect=lambda mid: posted_messages[mid]),
            )
            guild = SimpleNamespace(
                id=42,
                name="Liberty County RP",
                get_channel=lambda cid: sugg_channel if cid == 888 else None,
                get_member=lambda uid: {
                    3001: author,
                    3002: voter2,
                    4001: staff,
                    5001: admin,
                }.get(uid),
            )

            # Non-admin cannot set suggestions channel
            ix_ch_denied = _make_interaction(client=bot, guild=guild, channel=sugg_channel, user=author)
            await channel_cmd.callback(ix_ch_denied, sugg_channel)
            assert "administrators" in ix_ch_denied.response.send_message.call_args.args[0].lower()

            # Admin configures suggestions channel
            ix_ch_ok = _make_interaction(client=bot, guild=guild, channel=sugg_channel, user=admin)
            await channel_cmd.callback(ix_ch_ok, sugg_channel)
            assert getattr(bot.config_store.get(42), "suggestions_channel_id", None) == 888

            # Member submits /suggest
            ix_suggest = _make_interaction(client=bot, guild=guild, channel=sugg_channel, user=author)
            await suggest_cmd.callback(ix_suggest, "Add custom dispatch callouts for EMS")
            sugg_channel.send.assert_awaited_once()
            posted_msg = posted_messages[7001]
            posted_msg.create_thread.assert_awaited_once()
            ephemeral_reply = ix_suggest.response.send_message.call_args.args[0]
            assert posted_msg.jump_url in ephemeral_reply
            assert ix_suggest.response.send_message.call_args.kwargs.get("ephemeral") is True

            store = SuggestionsStore(bot.db)
            row = store.get_suggestion(1, guild_id=42)
            assert row is not None
            assert row["message_id"] == "7001"
            assert row["thread_id"] == str(9900 + 7001)

            # Persistent voting: upvote -> switch to downvote -> toggle off
            pattern = re.compile(r"vector:sugg:(?P<dir>up|down):(?P<sugg_id>[0-9]+)")
            vote_view = SuggestionVoteView(1, upvotes=0, downvotes=0)
            up_item = [c for c in vote_view.children if isinstance(c, SuggestionVoteButton)][0]
            down_item = [c for c in vote_view.children if isinstance(c, SuggestionVoteButton)][1]

            # 1) Author upvotes -> 1 up, 0 down
            ix_v1 = _make_interaction(client=bot, guild=guild, channel=sugg_channel, user=author)
            btn_up = await SuggestionVoteButton.from_custom_id(
                ix_v1, up_item.item, pattern.fullmatch("vector:sugg:up:1")  # type: ignore[arg-type]
            )
            await btn_up.callback(ix_v1)
            edit_v1 = ix_v1.response.edit_message.call_args.kwargs["view"]
            labels_v1 = [c.item.label for c in edit_v1.children if isinstance(c, SuggestionVoteButton)]
            assert labels_v1 == ["1", "0"]

            # 2) Author switches to downvote -> 0 up, 1 down
            ix_v2 = _make_interaction(client=bot, guild=guild, channel=sugg_channel, user=author)
            btn_down = await SuggestionVoteButton.from_custom_id(
                ix_v2, down_item.item, pattern.fullmatch("vector:sugg:down:1")  # type: ignore[arg-type]
            )
            await btn_down.callback(ix_v2)
            edit_v2 = ix_v2.response.edit_message.call_args.kwargs["view"]
            labels_v2 = [c.item.label for c in edit_v2.children if isinstance(c, SuggestionVoteButton)]
            assert labels_v2 == ["0", "1"]

            # 3) Author clicks downvote again -> toggles off -> 0 up, 0 down
            ix_v3 = _make_interaction(client=bot, guild=guild, channel=sugg_channel, user=author)
            await btn_down.callback(ix_v3)
            edit_v3 = ix_v3.response.edit_message.call_args.kwargs["view"]
            labels_v3 = [c.item.label for c in edit_v3.children if isinstance(c, SuggestionVoteButton)]
            assert labels_v3 == ["0", "0"]

            # 4) Two upvotes for leaderboard check
            store.toggle_vote(1, author.id, 1)
            store.toggle_vote(1, voter2.id, 1)

            # Non-staff cannot change status
            ix_st_denied = _make_interaction(client=bot, guild=guild, channel=sugg_channel, user=author)
            approved_choice = app_commands.Choice(name="Approved", value="approved")
            await status_cmd.callback(ix_st_denied, 1, approved_choice, "Nice idea")
            assert "authorized staff" in ix_st_denied.response.send_message.call_args.args[0].lower()

            # Staff updates status -> edits original embed & DMs author
            ix_st_ok = _make_interaction(client=bot, guild=guild, channel=sugg_channel, user=staff)
            await status_cmd.callback(ix_st_ok, 1, approved_choice, "Planned for next patch!")
            posted_msg.edit.assert_awaited_once()
            updated_embed = posted_msg.edit.call_args.kwargs["embed"]
            assert updated_embed.colour == SUGGESTION_STATUSES["approved"].colour
            fields = {f.name: f.value for f in updated_embed.fields}
            assert "Approved" in fields["Status"]
            assert fields["Staff Note"] == "Planned for next patch!"
            author.send.assert_awaited_once()
            dm_embed = author.send.call_args.kwargs["embed"]
            assert "Approved" in (dm_embed.description or "")
            assert "Planned for next patch!" in (dm_embed.description or "")

            # /suggestion top lists approved suggestion
            ix_top = _make_interaction(client=bot, guild=guild, channel=sugg_channel, user=author)
            await top_cmd.callback(ix_top, approved_choice)
            top_embed = ix_top.response.send_message.call_args.kwargs["embed"]
            assert "#1" in (top_embed.description or "")
            assert "+2" in (top_embed.description or "")
        finally:
            await bot.close()

    asyncio.run(_run())


# ======================================================================
# 4. Visual Announcement / Components V2 Embed Builder
# ======================================================================


def test_embed_builder_validation_rejects_bad_urls_and_excess_buttons() -> None:
    for bad_url in (
        "javascript:alert(1)",
        "data:image/png;base64,AAAA",
        "file:///etc/passwd",
        "http://localhost/admin",
        "http://127.0.0.1:8080/internal",
        "http://169.254.169.254/latest/meta-data/",
        "http://192.168.1.5/banner.png",
        "ftp://example.com/a.png",
    ):
        try:
            validate_builder_payload({"title": "Hi", "banner_url": bad_url})
            raise AssertionError(f"Expected ValueError for {bad_url!r}")
        except ValueError:
            pass

    # Path traversal in /uploads rejected
    try:
        validate_builder_payload({"title": "Hi", "banner_url": "/uploads/42/../99/a.png"}, guild_id=42)
        raise AssertionError("Expected ValueError for traversal upload path")
    except ValueError:
        pass

    # > 3 link buttons rejected
    try:
        validate_builder_payload(
            {
                "title": "Hi",
                "buttons": [
                    {"label": f"B{i}", "url": f"https://example.com/{i}"}
                    for i in range(4)
                ],
            }
        )
        raise AssertionError("Expected ValueError for 4 link buttons")
    except ValueError:
        pass

    # Local /uploads path for same guild resolves against base_url
    valid = validate_builder_payload(
        {
            "style": "v2",
            "title": "Announcement",
            "body": "Hello **world**",
            "banner_url": "/uploads/42/status_banner.png?v=123",
            "buttons": [{"label": "Rules", "url": "https://example.com/rules"}],
        },
        guild_id=42,
        base_url="https://vector.joeysamf.dev",
    )
    assert valid["banner_url"] == "https://vector.joeysamf.dev/uploads/42/status_banner.png?v=123"


def test_embed_builder_routes_send_edit_presets_and_security(tmp_path: Path) -> None:
    async def _run() -> None:
        bot = ErlcBot(config_path=tmp_path / "guilds.json", enable_dashboard=False)
        bot.config_store.set(
            42,
            GuildConfig(
                allowed_role_ids=[100],
                embed_accent_color="#5865F2",
                server_name="Liberty County RP",
            ),
        )
        bot._connection.user = SimpleNamespace(id=777777, name="Vector")  # type: ignore[assignment]

        server_obj = TicketDashboardServer(
            bot,
            host="127.0.0.1",
            port=0,
            base_url="https://vector.joeysamf.dev",
        )
        register_embed_builder_routes(server_obj, server_obj.app)

        staff_member = _make_member(1001, "StaffUser", role_ids=[100])
        regular_member = _make_member(2002, "RegularUser")

        sent_records: list[dict] = []
        bot_message = SimpleNamespace(
            id=55501,
            author=SimpleNamespace(id=777777),
            jump_url="https://discord.com/channels/42/101/55501",
            edit=AsyncMock(),
        )
        bot_message.edit.return_value = bot_message

        other_user_message = SimpleNamespace(
            id=55502,
            author=SimpleNamespace(id=999999),
            jump_url="https://discord.com/channels/42/101/55502",
            edit=AsyncMock(),
        )

        async def _fake_send(**kwargs):
            sent_records.append(kwargs)
            return SimpleNamespace(
                id=55500 + len(sent_records),
                jump_url=f"https://discord.com/channels/42/101/{55500 + len(sent_records)}",
            )

        async def _fake_fetch(mid: int):
            if mid == 55501:
                return bot_message
            if mid == 55502:
                return other_user_message
            raise discord.NotFound(SimpleNamespace(status=404, reason="Not Found"), "Not Found")

        ann_ch = MagicMock(spec=discord.TextChannel)
        ann_ch.id = 101
        ann_ch.name = "announcements"
        ann_ch.type = discord.ChannelType.news
        ann_ch.position = 0
        ann_ch.category = SimpleNamespace(name="Info", position=0)
        ann_ch.send = AsyncMock(side_effect=_fake_send)
        ann_ch.fetch_message = AsyncMock(side_effect=_fake_fetch)

        guild = MagicMock(spec=discord.Guild)
        guild.id = 42
        guild.name = "Liberty County RP"
        guild.text_channels = [ann_ch]
        guild.channels = [ann_ch]
        guild.get_channel = lambda cid: ann_ch if cid == 101 else None
        guild.get_member = lambda uid: {1001: staff_member, 2002: regular_member}.get(uid)
        bot.get_guild = lambda gid: guild if gid == 42 else None  # type: ignore[method-assign]

        staff_session = DashboardSession(
            session_id="sess-staff",
            user_id=1001,
            username="staffuser",
            global_name="StaffUser",
            avatar_url=None,
            guilds=[{"id": "42", "name": "Liberty County RP", "permissions": "0"}],
            expires_at=time.time() + 3600,
            csrf_token="csrf-staff-secret",
        )
        member_session = DashboardSession(
            session_id="sess-member",
            user_id=2002,
            username="regularuser",
            global_name="RegularUser",
            avatar_url=None,
            guilds=[{"id": "42", "name": "Liberty County RP", "permissions": "0"}],
            expires_at=time.time() + 3600,
            csrf_token="csrf-member-secret",
        )
        await server_obj._save_session(staff_session)
        await server_obj._save_session(member_session)

        staff_cookie = {SESSION_COOKIE_NAME: server_obj._sign_token(staff_session.session_id)}
        member_cookie = {SESSION_COOKIE_NAME: server_obj._sign_token(member_session.session_id)}
        csrf_headers = {"X-CSRF-Token": staff_session.csrf_token}

        async with TestClient(TestServer(server_obj.app)) as client:
            # 1. Unauthenticated GET redirects to login
            resp_anon = await client.get("/dashboard/42/builder", allow_redirects=False)
            assert resp_anon.status == 302
            assert "/auth/login" in resp_anon.headers["Location"]

            # 2. Regular non-staff member gets 403
            resp_nonstaff = await client.get("/dashboard/42/builder", cookies=member_cookie)
            assert resp_nonstaff.status == 403

            # 3. Staff gets builder HTML page with live preview & guild accent default
            resp_page = await client.get("/dashboard/42/builder", cookies=staff_cookie)
            assert resp_page.status == 200
            page_html = await resp_page.text()
            assert "Visual Announcement" in page_html
            assert "#5865F2" in page_html
            assert "announcements" in page_html

            # 4. Channels API
            resp_ch = await client.get("/api/dashboard/42/builder/channels", cookies=staff_cookie)
            assert resp_ch.status == 200
            ch_data = await resp_ch.json()
            assert len(ch_data["channels"]) == 1
            assert ch_data["channels"][0]["id"] == "101"

            # 5. Send rejected without CSRF
            resp_no_csrf = await client.post(
                "/api/dashboard/42/builder/send",
                cookies=staff_cookie,
                json={"channel_id": "101", "title": "Hello", "body": "World"},
            )
            assert resp_no_csrf.status == 403

            # 6. Send rejected with invalid javascript: URL
            resp_bad_url = await client.post(
                "/api/dashboard/42/builder/send",
                cookies=staff_cookie,
                headers=csrf_headers,
                json={
                    "channel_id": "101",
                    "style": "v2",
                    "title": "Test",
                    "buttons": [{"label": "Click", "url": "javascript:alert(1)"}],
                },
            )
            assert resp_bad_url.status == 400

            # 7. Send Components V2 panel succeeds
            resp_v2 = await client.post(
                "/api/dashboard/42/builder/send",
                cookies=staff_cookie,
                headers=csrf_headers,
                json={
                    "channel_id": "101",
                    "style": "v2",
                    "accent_color": "#23A55A",
                    "banner_url": "https://cdn.example.com/banner.png",
                    "title": "Season 4 Launch",
                    "body": "Welcome to **Season 4**!",
                    "footer": "Liberty County RP",
                    "buttons": [{"label": "Join Rules", "url": "https://example.com/rules"}],
                },
            )
            assert resp_v2.status == 200
            v2_json = await resp_v2.json()
            assert v2_json["ok"] is True
            assert v2_json["message_id"] == "55501"
            assert isinstance(sent_records[0]["view"], AnnouncementV2View)

            # 8. Send Classic Embed succeeds
            resp_emb = await client.post(
                "/api/dashboard/42/builder/send",
                cookies=staff_cookie,
                headers=csrf_headers,
                json={
                    "channel_id": "101",
                    "style": "embed",
                    "accent_color": "#F0B232",
                    "title": "Classic Notice",
                    "body": "Details here.",
                    "footer": "Footer text",
                    "buttons": [{"label": "Docs", "url": "https://example.com/docs"}],
                },
            )
            assert resp_emb.status == 200
            assert isinstance(sent_records[1]["embed"], discord.Embed)
            assert sent_records[1]["embed"].title == "Classic Notice"
            assert isinstance(sent_records[1]["view"], discord.ui.View)

            # 9. Edit non-bot message is refused (403)
            resp_edit_other = await client.post(
                "/api/dashboard/42/builder/edit",
                cookies=staff_cookie,
                headers=csrf_headers,
                json={
                    "channel_id": "101",
                    "message_id": "55502",
                    "style": "embed",
                    "title": "Hijack attempt",
                    "body": "Nope",
                },
            )
            assert resp_edit_other.status == 403
            other_user_message.edit.assert_not_awaited()

            # 10. Edit bot-authored message succeeds (200)
            resp_edit_bot = await client.post(
                "/api/dashboard/42/builder/edit",
                cookies=staff_cookie,
                headers=csrf_headers,
                json={
                    "channel_id": "101",
                    "message_id": "55501",
                    "style": "v2",
                    "title": "Updated Announcement",
                    "body": "Revised text",
                },
            )
            assert resp_edit_bot.status == 200
            bot_message.edit.assert_awaited_once()
            assert isinstance(bot_message.edit.call_args.kwargs["view"], AnnouncementV2View)

            # 11. Presets CRUD (POST without CSRF fails, POST/GET/DELETE with CSRF succeed)
            resp_preset_nocsrf = await client.post(
                "/api/dashboard/42/builder/presets",
                cookies=staff_cookie,
                json={"name": "SSU Template", "payload": {"title": "SSU", "body": "Join now"}},
            )
            assert resp_preset_nocsrf.status == 403

            resp_preset_save = await client.post(
                "/api/dashboard/42/builder/presets",
                cookies=staff_cookie,
                headers=csrf_headers,
                json={
                    "name": "SSU Template",
                    "payload": {
                        "style": "v2",
                        "title": "SSU Live",
                        "body": "Server is online!",
                    },
                },
            )
            assert resp_preset_save.status == 200

            resp_preset_list = await client.get(
                "/api/dashboard/42/builder/presets",
                cookies=staff_cookie,
            )
            assert resp_preset_list.status == 200
            plist = (await resp_preset_list.json())["presets"]
            assert len(plist) == 1
            assert plist[0]["name"] == "SSU Template"
            assert plist[0]["payload"]["title"] == "SSU Live"

            resp_preset_del_nocsrf = await client.delete(
                "/api/dashboard/42/builder/presets?name=SSU+Template",
                cookies=staff_cookie,
            )
            assert resp_preset_del_nocsrf.status == 403

            resp_preset_del = await client.delete(
                "/api/dashboard/42/builder/presets?name=SSU+Template",
                cookies=staff_cookie,
                headers=csrf_headers,
            )
            assert resp_preset_del.status == 200
            assert EmbedPresetStore(bot.db).list_presets(42) == []

        await bot.close()

    asyncio.run(_run())
