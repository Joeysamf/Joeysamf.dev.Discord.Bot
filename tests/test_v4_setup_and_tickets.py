"""Unit tests for V4 /setup wizard, /upload, CustomizeBannersModal, SessionView reminder, and custom tickets."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from erlc_bot.config import ALL_SETUP_FEATURES, ConfigStore, GuildConfig
from erlc_bot.main import ErlcBot
from erlc_bot.tickets import (
    TICKET_CATEGORIES,
    TicketCategorySelect,
    TicketPanelView,
    build_ticket_channel_name,
    build_ticket_group,
    create_ticket_for_interaction,
    get_guild_ticket_categories,
)
from erlc_bot.views import (
    CustomizeBannersModal,
    CustomizeHubView,
    DirectPhotoUploadView,
    SessionView,
    V4ReactionRoleMappingModal,
    V4ServerKeyModal,
    V4SetupFlowView,
    V4TicketTypeModal,
    V4TicketTypesEditorView,
    prompt_direct_photo_upload,
)

_PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32


def _make_member(
    user_id: int = 1001,
    name: str = "TestUser",
    role_ids: list[int] | None = None,
    *,
    administrator: bool = False,
    manage_guild: bool = False,
) -> discord.Member:
    member = MagicMock(spec=discord.Member)
    member.id = user_id
    member.name = name
    member.display_name = name
    member.mention = f"<@{user_id}>"
    member.__str__ = MagicMock(return_value=name)
    member.bot = False
    member.guild_permissions = SimpleNamespace(
        administrator=administrator,
        manage_guild=manage_guild,
    )
    member.roles = [SimpleNamespace(id=rid) for rid in (role_ids or [])]
    return member


def _make_interaction(
    *,
    client: object,
    guild: object,
    channel: object,
    user: object,
    data: dict | None = None,
) -> discord.Interaction:
    interaction = MagicMock(spec=discord.Interaction)
    interaction.client = client
    interaction.guild = guild
    interaction.channel = channel
    interaction.user = user
    interaction.data = data or {}
    interaction.message = None
    interaction.response = SimpleNamespace(
        send_message=AsyncMock(),
        defer=AsyncMock(),
        edit_message=AsyncMock(),
        send_modal=AsyncMock(),
        is_done=lambda: False,
    )
    interaction.edit_original_response = AsyncMock()
    interaction.followup = SimpleNamespace(send=AsyncMock())
    return interaction


# ---------------------------------------------------------------------------
# 1. V4 Linear Feature-First /setup Wizard
# ---------------------------------------------------------------------------


def test_v4_setup_feature_checklist_linear_order_and_rbac_save(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("BOT_OWNER_IDS", raising=False)

    async def _run() -> None:
        bot = ErlcBot(config_path=tmp_path / "guilds.json", enable_dashboard=False)
        bot._register_app_commands()
        bot.refresh_guild_embeds = AsyncMock()  # type: ignore[method-assign]

        guild = MagicMock(spec=discord.Guild)
        guild.id = 42
        guild.me = MagicMock(spec=discord.Member)
        guild.me.edit = AsyncMock()
        guild.get_channel = MagicMock(return_value=None)

        # Configure existing guild with Mod Manager role=30 and user=9001
        bot.config_store.set(
            42,
            GuildConfig(
                mod_role_ids=[10],
                admin_role_ids=[20],
                mod_manager_role_ids=[30],
                mod_manager_user_ids=[9001],
            ),
        )

        setup_cmd = bot.tree.get_command("setup")
        assert setup_cmd is not None

        # Tier 1 Mod and Tier 2 Admin cannot run /setup
        for denied_user in (
            _make_member(501, "PlainMod", role_ids=[10]),
            _make_member(502, "PlainAdmin", role_ids=[20]),
        ):
            ix = _make_interaction(
                client=bot, guild=guild, channel=SimpleNamespace(id=1), user=denied_user
            )
            await setup_cmd.callback(ix)  # type: ignore[misc]
            ix.response.send_message.assert_awaited_once()
            assert "Mod Manager" in ix.response.send_message.call_args.args[0]

        # Tier 3 Mod Manager (by user ID) CAN run /setup and receives V4SetupFlowView
        mgr_user = _make_member(9001, "DirectManager", role_ids=[])
        ok_ix = _make_interaction(
            client=bot, guild=guild, channel=SimpleNamespace(id=1), user=mgr_user
        )
        await setup_cmd.callback(ok_ix)  # type: ignore[misc]
        ok_ix.response.send_message.assert_awaited_once()
        wizard = ok_ix.response.send_message.call_args.kwargs["view"]
        assert isinstance(wizard, V4SetupFlowView)
        assert wizard.current_step == "features"

        # Step 0 exposes all 11 ALL_SETUP_FEATURES
        feat_select = next(
            i for i in wizard.children if isinstance(i, discord.ui.Select)
        )
        assert [o.value for o in feat_select.options] == list(ALL_SETUP_FEATURES)

        # Selecting subset out of order keeps canonical fixed order
        wizard.set_selected_features(["welcome", "erlc", "tickets"])
        assert wizard.steps == ["features", "permissions", "erlc", "tickets", "welcome"]
        assert wizard.total_config_steps == 4

        # Step through linear flow: permissions -> erlc -> tickets -> welcome
        assert wizard.go_next() == "permissions"
        assert "Step 1 of 4" in wizard.build_prompt()
        role_selects = [i for i in wizard.children if isinstance(i, discord.ui.RoleSelect)]
        user_selects = [i for i in wizard.children if isinstance(i, discord.ui.UserSelect)]
        assert len(role_selects) == 3
        assert len(user_selects) == 1

        # Update 3-tier roles and users
        wizard.mod_role_ids = [101]
        wizard.admin_role_ids = [201, 202]
        wizard.mod_manager_role_ids = [301]
        wizard.mod_manager_user_ids = [9001, 9002]

        assert wizard.go_next() == "erlc"
        assert "Step 2 of 4" in wizard.build_prompt()
        wizard.status_channel_id = 500
        wizard.log_channel_id = 501
        wizard.erlc_log_channel_id = 502
        wizard.erlc_log_feeds = ["joinlogs", "modcalls"]
        # Verify status channel select allows both text and news channels
        erlc_ch_selects = [
            i for i in wizard.children if isinstance(i, discord.ui.ChannelSelect)
        ]
        assert discord.ChannelType.news in erlc_ch_selects[0].channel_types

        assert wizard.go_next() == "tickets"
        assert "Step 3 of 4" in wizard.build_prompt()
        wizard.ticket_category_id = 600
        wizard.ticket_per_category_limit = True
        wizard.ticket_require_modal = False

        assert wizard.go_next() == "welcome"
        assert "Step 4 of 4" in wizard.build_prompt()
        wizard.welcome_channel_id = 700
        wizard.welcome_message = "Welcome {user} to {server}!"

        # Back navigation returns to tickets
        assert wizard.go_back() == "tickets"
        assert wizard.go_next() == "welcome"

        # Save & Finish persists config and refreshes guild embeds
        save_ix = _make_interaction(
            client=bot, guild=guild, channel=SimpleNamespace(id=1), user=mgr_user
        )
        saved = await wizard.save_and_finish(save_ix)
        assert saved.enabled_features == ["erlc", "tickets", "welcome"]
        assert saved.mod_role_ids == [101]
        assert saved.admin_role_ids == [201, 202]
        assert saved.mod_manager_role_ids == [301]
        assert saved.mod_manager_user_ids == [9001, 9002]
        assert saved.status_channel_id == 500
        assert saved.ticket_category_id == 600
        assert saved.ticket_per_category_limit is True
        assert saved.ticket_require_modal is False
        assert saved.welcome_channel_id == 700
        assert saved.welcome_message == "Welcome {user} to {server}!"
        bot.refresh_guild_embeds.assert_awaited_once_with(42, saved)

        # Reload from disk to verify persistence
        reloaded = ConfigStore(tmp_path / "guilds.json", db=bot.db).get(42)
        assert reloaded is not None
        assert reloaded.enabled_features == ["erlc", "tickets", "welcome"]
        assert reloaded.mod_manager_user_ids == [9001, 9002]

        await bot.close()

    asyncio.run(_run())


def test_v4_server_key_modal_global_auth_and_ticket_types_editor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _run() -> None:
        bot = ErlcBot(config_path=tmp_path / "guilds.json", enable_dashboard=False)
        bot.erlc.validate_credentials = AsyncMock(  # type: ignore[method-assign]
            return_value=(True, {"Name": "Liberty RP", "JoinKey": "LIBRP"})
        )
        guild = MagicMock(spec=discord.Guild)
        guild.id = 77
        guild.me = MagicMock(spec=discord.Member)
        guild.roles = []
        guild.get_channel = MagicMock(return_value=None)

        wizard = V4SetupFlowView(bot, guild, author_id=1, existing=None)

        # 1. Server key modal hides Bot Authorization Key when global env var is set
        monkeypatch.setenv("ERLC_GLOBAL_AUTHORIZATION", "global-auth-key")
        modal_global = V4ServerKeyModal(wizard)
        assert modal_global.authorization_input is None
        assert len(modal_global.children) == 1

        modal_global.server_key_input._value = "srv-key-123"
        ix = _make_interaction(
            client=bot, guild=guild, channel=SimpleNamespace(id=1), user=_make_member(1)
        )
        await modal_global.on_submit(ix)
        assert wizard.server_key == "srv-key-123"
        assert wizard.authorization == ""
        assert wizard.server_name == "Liberty RP"
        assert wizard.session_join_key == "LIBRP"

        monkeypatch.delenv("ERLC_GLOBAL_AUTHORIZATION", raising=False)
        modal_both = V4ServerKeyModal(wizard)
        assert modal_both.authorization_input is not None
        assert len(modal_both.children) == 2

        # 2. Custom ticket types editor adds a custom type and resets cleanly
        editor = V4TicketTypesEditorView(wizard)
        type_modal = V4TicketTypeModal(editor, None)
        type_modal.key_input._value = "appeals"
        type_modal.label_input._value = "Ban Appeals"
        type_modal.emoji_input._value = "⚖️"
        type_modal.description_input._value = "Appeal an in-game ban."
        type_modal.select_desc_input._value = "Appeal a ban"

        ix2 = _make_interaction(
            client=bot, guild=guild, channel=SimpleNamespace(id=1), user=_make_member(1)
        )
        await type_modal.on_submit(ix2)
        keys = [c["key"] for c in wizard.ticket_categories]
        assert "appeals" in keys
        assert "general" in keys

        # 3. Auto-Roles mapping modal adds emoji -> role mapping and posts panel
        rr_channel = SimpleNamespace(
            id=808,
            send=AsyncMock(return_value=SimpleNamespace(id=999, add_reaction=AsyncMock())),
        )
        guild.get_channel = MagicMock(
            side_effect=lambda cid: rr_channel if cid == 808 else None
        )
        wizard.reaction_role_channel_id = 808
        map_modal = V4ReactionRoleMappingModal(wizard)
        map_modal.emoji_input._value = "🚓"
        map_modal.role_input._value = "5555"
        map_modal.label_input._value = "LEO Pings"
        ix3 = _make_interaction(
            client=bot, guild=guild, channel=rr_channel, user=_make_member(1)
        )
        await map_modal.on_submit(ix3)
        assert wizard.reaction_role_mappings == [
            {"emoji": "🚓", "role_id": 5555, "label": "LEO Pings"}
        ]

        ix_post = _make_interaction(
            client=bot, guild=guild, channel=rr_channel, user=_make_member(1)
        )
        await wizard.post_or_refresh_reaction_role_panel(ix_post)
        rr_channel.send.assert_awaited_once()
        assert wizard.reaction_role_message_id == 999

        await bot.close()

    asyncio.run(_run())


def test_views_has_no_shift_log_channel_references() -> None:
    views_source = (
        Path(__file__).resolve().parent.parent / "erlc_bot" / "views.py"
    ).read_text(encoding="utf-8")
    assert "shift_log_channel_id" not in views_source


# ---------------------------------------------------------------------------
# 2. Custom Ticket Types & V4 RBAC in tickets.py
# ---------------------------------------------------------------------------


def test_custom_ticket_categories_fallback_and_end_to_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("BOT_OWNER_IDS", raising=False)

    async def _run() -> None:
        # 1. Fallback to the 3 default categories when ticket_categories is empty
        assert list(get_guild_ticket_categories(None).keys()) == list(
            TICKET_CATEGORIES.keys()
        )
        default_cfg = GuildConfig()
        assert list(get_guild_ticket_categories(default_cfg).keys()) == [
            "general",
            "internal_affairs",
            "executive",
        ]

        # 2. Custom ticket categories in config
        custom_cfg = GuildConfig(
            server_name="Metro RP",
            mod_role_ids=[10],
            admin_role_ids=[20],
            mod_manager_role_ids=[30],
            ticket_require_modal=False,
            ticket_categories=[
                {
                    "key": "appeals",
                    "short_slug": "appeal",
                    "label": "Ban Appeals",
                    "emoji": "⚖️",
                    "description": "Appeal an in-game or Discord ban.",
                    "select_description": "Appeal a punishment",
                    "role_ids": [401],
                },
                {
                    "key": "affiliations",
                    "short_slug": "affil",
                    "label": "Server Affiliations",
                    "emoji": "🤝",
                    "description": "Partner with Metro RP.",
                    "select_description": "Apply for affiliation",
                    "role_ids": [402],
                },
            ],
        )

        cats = get_guild_ticket_categories(custom_cfg)
        assert list(cats.keys()) == ["appeals", "affiliations"]
        assert cats["appeals"].label == "Ban Appeals"
        assert cats["appeals"].short_slug == "appeal"

        user = _make_member(3001, "Citizen_Jane")
        assert (
            build_ticket_channel_name("appeals", user, config=custom_cfg)
            == "ticket-appeal-citizen-jane"
        )

        # TicketPanelView renders custom categories in text AND dropdown
        panel = TicketPanelView(guild_id=42, config=custom_cfg)
        panel_texts = "\n".join(
            item.content
            for item in panel.walk_children()
            if isinstance(item, discord.ui.TextDisplay)
        )
        assert "Ban Appeals" in panel_texts
        assert "Server Affiliations" in panel_texts
        assert "Internal Affairs Support" not in panel_texts

        selects = [
            item
            for item in panel.walk_children()
            if isinstance(item, TicketCategorySelect)
        ]
        assert len(selects) == 1
        assert [o.value for o in selects[0].item.options] == ["appeals", "affiliations"]

        # Opening a custom ticket uses custom slug, custom role overwrites, and custom role pings
        bot = ErlcBot(config_path=tmp_path / "guilds.json", enable_dashboard=False)
        bot.config_store.set(42, custom_cfg)

        default_role = MagicMock(spec=discord.Role)
        appeal_role = MagicMock(spec=discord.Role)
        appeal_role.id = 401
        affil_role = MagicMock(spec=discord.Role)
        affil_role.id = 402
        created_ch = SimpleNamespace(
            id=8001,
            name="ticket-appeal-citizen-jane",
            mention="<#8001>",
            send=AsyncMock(),
        )
        guild = SimpleNamespace(
            id=42,
            name="Metro RP",
            icon=None,
            default_role=default_role,
            me=MagicMock(spec=discord.Member),
            text_channels=[],
            get_channel=lambda cid: None,
            get_role=lambda rid: {401: appeal_role, 402: affil_role}.get(rid),
            create_text_channel=AsyncMock(return_value=created_ch),
        )

        ix_open = _make_interaction(
            client=bot,
            guild=guild,
            channel=SimpleNamespace(id=500, category=None),
            user=user,
            data={"values": ["appeals"]},
        )
        await create_ticket_for_interaction(bot, ix_open, 42, "appeals")
        guild.create_text_channel.assert_awaited_once()
        create_kwargs = guild.create_text_channel.call_args.kwargs
        assert create_kwargs["name"] == "ticket-appeal-citizen-jane"
        assert create_kwargs["topic"] == "ticket_owner:3001 | category:appeals"
        assert appeal_role in create_kwargs["overwrites"]
        assert affil_role not in create_kwargs["overwrites"]
        assert "<@&401>" in created_ch.send.call_args.kwargs["content"]

        # /ticket panel enforces is_mod_manager when mod_manager_role_ids is set
        group = build_ticket_group(bot)
        panel_cmd = group.get_command("panel")
        assert panel_cmd is not None

        target_ch = SimpleNamespace(
            id=505,
            mention="<#505>",
            send=AsyncMock(return_value=SimpleNamespace(jump_url="https://discord.com/1")),
        )
        # Tier 2 Admin denied when Mod Manager role is configured
        ix_admin = _make_interaction(
            client=bot,
            guild=guild,
            channel=target_ch,
            user=_make_member(5001, "AdminOnly", role_ids=[20]),
        )
        await panel_cmd.callback(ix_admin, None)  # type: ignore[misc]
        ix_admin.response.send_message.assert_awaited_once()
        assert "not authorized" in ix_admin.response.send_message.call_args.args[0]
        target_ch.send.assert_not_awaited()

        # Tier 3 Mod Manager allowed
        ix_mgr = _make_interaction(
            client=bot,
            guild=guild,
            channel=target_ch,
            user=_make_member(5002, "ModMgr", role_ids=[30]),
        )
        await panel_cmd.callback(ix_mgr, None)  # type: ignore[misc]
        target_ch.send.assert_awaited_once()

        await bot.close()

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 3. /upload Command & Direct Photo Upload Button
# ---------------------------------------------------------------------------


def test_upload_command_banners_and_bot_avatar(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("BOT_OWNER_IDS", raising=False)
    monkeypatch.setenv("DASHBOARD_PUBLIC_URL", "https://bot.joeysamf.dev")

    from erlc_bot import uploads as uploads_mod

    monkeypatch.setattr(uploads_mod, "DEFAULT_UPLOADS_DIR", tmp_path / "uploads")

    async def _run() -> None:
        bot = ErlcBot(config_path=tmp_path / "guilds.json", enable_dashboard=False)
        bot._register_app_commands()
        bot.refresh_guild_embeds = AsyncMock()  # type: ignore[method-assign]
        bot.config_store.set(42, GuildConfig(mod_manager_role_ids=[30]))

        upload_cmd = bot.tree.get_command("upload")
        assert upload_cmd is not None

        bot_member = MagicMock(spec=discord.Member)
        bot_member.edit = AsyncMock()
        guild = MagicMock(spec=discord.Guild)
        guild.id = 42
        guild.me = bot_member

        attachment = SimpleNamespace(
            filename="banner.png",
            content_type="image/png",
            size=len(_PNG_BYTES),
            url="https://cdn.discordapp.com/attachments/1/2/banner.png",
            read=AsyncMock(return_value=_PNG_BYTES),
        )

        # 1. Unauthorized user rejected
        ix_denied = _make_interaction(
            client=bot,
            guild=guild,
            channel=SimpleNamespace(id=1),
            user=_make_member(101, "Regular", role_ids=[]),
        )
        await upload_cmd.callback(  # type: ignore[misc]
            ix_denied,
            discord.app_commands.Choice(name="SSU Reminder Banner", value="reminder_banner"),
            attachment,
        )
        ix_denied.response.send_message.assert_awaited_once()
        assert "Mod Manager" in ix_denied.response.send_message.call_args.args[0]

        # 2. Mod Manager uploads reminder_banner -> stores URL & refreshes embeds
        mgr = _make_member(202, "Manager", role_ids=[30])
        ix_banner = _make_interaction(
            client=bot, guild=guild, channel=SimpleNamespace(id=1), user=mgr
        )
        await upload_cmd.callback(  # type: ignore[misc]
            ix_banner,
            discord.app_commands.Choice(name="SSU Reminder Banner", value="reminder_banner"),
            attachment,
        )
        cfg = bot.config_store.get(42)
        assert cfg is not None
        assert cfg.reminder_banner_url is not None
        assert cfg.reminder_banner_url.startswith(
            "https://bot.joeysamf.dev/uploads/42/reminder_banner.png?v="
        )
        bot.refresh_guild_embeds.assert_awaited_once_with(42, cfg)

        # 3. Mod Manager uploads bot_avatar -> calls guild.me.edit(avatar=raw_bytes) & saves URL
        ix_avatar = _make_interaction(
            client=bot, guild=guild, channel=SimpleNamespace(id=1), user=mgr
        )
        await upload_cmd.callback(  # type: ignore[misc]
            ix_avatar,
            discord.app_commands.Choice(name="Bot Profile Picture", value="bot_avatar"),
            attachment,
        )
        bot_member.edit.assert_awaited_once()
        assert bot_member.edit.call_args.kwargs["avatar"] == _PNG_BYTES
        cfg_after = bot.config_store.get(42)
        assert cfg_after is not None
        assert cfg_after.bot_avatar_url is not None
        assert "/uploads/42/bot_avatar.png?v=" in cfg_after.bot_avatar_url

        # 4. Direct photo upload chat-drop prompt works end-to-end
        upload_msg = SimpleNamespace(
            author=mgr,
            channel=SimpleNamespace(id=1),
            attachments=[attachment],
            delete=AsyncMock(),
        )
        bot.wait_for = AsyncMock(return_value=upload_msg)  # type: ignore[method-assign]
        ix_direct = _make_interaction(
            client=bot, guild=guild, channel=SimpleNamespace(id=1), user=mgr
        )
        saved_urls: list[str] = []
        result_url = await prompt_direct_photo_upload(
            bot,
            ix_direct,
            guild,
            cfg_after,
            "ticket_banner",
            on_saved=saved_urls.append,
        )
        assert result_url is not None
        assert "/uploads/42/ticket_banner.png?v=" in result_url
        assert saved_urls == [result_url]
        upload_msg.delete.assert_awaited_once()
        assert cfg_after.ticket_banner_url == result_url

        # 5. CustomizeHubView exposes Upload Photo Directly button -> DirectPhotoUploadView
        hub = CustomizeHubView(bot, 42, author_id=202, config=cfg_after)
        ix_hub = _make_interaction(
            client=bot, guild=guild, channel=SimpleNamespace(id=1), user=mgr
        )
        await hub.upload_photo_directly.callback(ix_hub)
        ix_hub.response.edit_message.assert_awaited_once()
        assert isinstance(
            ix_hub.response.edit_message.call_args.kwargs["view"], DirectPhotoUploadView
        )

        await bot.close()

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 4. CustomizeBannersModal (5 slots) & SessionView(state="reminder")
# ---------------------------------------------------------------------------


def test_customize_banners_modal_five_slots_and_session_reminder_view(
    tmp_path: Path,
) -> None:
    async def _run() -> None:
        bot = ErlcBot(config_path=tmp_path / "guilds.json", enable_dashboard=False)
        bot.refresh_guild_embeds = AsyncMock()  # type: ignore[method-assign]

        cfg = GuildConfig(
            server_name="Pinal County RP",
            session_banner_url="https://example.com/startup.png",
            reminder_banner_url="https://example.com/reminder.png",
            session_join_key="PCRP99",
            ping_role_ids=[777],
        )
        bot.config_store.set(55, cfg)

        # CustomizeBannersModal fits all 5 banner inputs including reminder_banner_url
        modal = CustomizeBannersModal(bot, 55, cfg)
        assert len(modal.children) == 5
        assert modal.reminder_banner_url.default == "https://example.com/reminder.png"

        modal.status_banner_url._value = "https://example.com/status-new.png"
        modal.vote_banner_url._value = "https://example.com/vote-new.png"
        modal.session_banner_url._value = "https://example.com/startup-new.png"
        modal.shutdown_banner_url._value = "https://example.com/shutdown-new.png"
        modal.reminder_banner_url._value = "https://example.com/reminder-new.png"

        ix = _make_interaction(
            client=bot,
            guild=SimpleNamespace(id=55),
            channel=SimpleNamespace(id=1),
            user=_make_member(1),
        )
        await modal.on_submit(ix)
        assert cfg.reminder_banner_url == "https://example.com/reminder-new.png"
        bot.refresh_guild_embeds.assert_awaited_once_with(55, cfg)

        def _gallery_urls(view: SessionView) -> list[str]:
            urls: list[str] = []
            for item in view.walk_children():
                if isinstance(item, discord.ui.MediaGallery):
                    urls.extend(m.media.url for m in item.items)
            return urls

        # SessionView(state="reminder") uses reminder_banner_url and Join In-Game link button
        rem_view = SessionView(
            guild_id=55,
            state="reminder",
            server_name="Pinal County RP",
            config=cfg,
            data={"CurrentPlayers": 24, "MaxPlayers": 60, "JoinKey": "PCRP99"},
            actor_id=123,
        )
        assert _gallery_urls(rem_view) == ["https://example.com/reminder-new.png"]
        rem_texts = "\n".join(
            item.content
            for item in rem_view.walk_children()
            if isinstance(item, discord.ui.TextDisplay)
        )
        assert "Session Still Active — Reminder" in rem_texts
        assert "PCRP99" in rem_texts
        assert "<@&777>" in rem_texts

        link_buttons = [
            item
            for item in rem_view.walk_children()
            if isinstance(item, discord.ui.Button)
            and item.style == discord.ButtonStyle.link
        ]
        assert len(link_buttons) == 1
        assert link_buttons[0].label == "Join In-Game"
        assert "PCRP99" in (link_buttons[0].url or "")

        # Falls back to session_banner_url when reminder_banner_url is None
        cfg.reminder_banner_url = None
        fallback_view = SessionView(
            guild_id=55,
            state="reminder",
            server_name="Pinal County RP",
            config=cfg,
        )
        assert _gallery_urls(fallback_view) == ["https://example.com/startup-new.png"]

        await bot.close()

    asyncio.run(_run())
