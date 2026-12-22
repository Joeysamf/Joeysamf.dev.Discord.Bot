from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord

from erlc_bot.config import GuildConfig
from erlc_bot.main import ErlcBot
from erlc_bot.tickets import (
    TICKET_ACCENT_COLOUR,
    TICKET_DYNAMIC_ITEMS,
    TicketCategorySelect,
    TicketClaimButton,
    TicketCloseButton,
    TicketControlsView,
    TicketPanelView,
    build_ticket_channel_name,
    build_ticket_group,
    build_ticket_welcome_embed,
    find_existing_ticket_channel,
    format_ticket_topic,
    parse_ticket_topic,
    sanitize_username,
)


def _make_member(
    user_id: int,
    name: str,
    role_ids: list[int] | None = None,
    *,
    manage_guild: bool = False,
) -> discord.Member:
    member = MagicMock(spec=discord.Member)
    member.id = user_id
    member.name = name
    member.display_name = name
    member.mention = f"<@{user_id}>"
    member.__str__ = MagicMock(return_value=name)
    member.bot = False
    member.guild_permissions = SimpleNamespace(manage_guild=manage_guild)
    member.roles = [SimpleNamespace(id=rid) for rid in (role_ids or [])]
    return member


def _make_interaction(
    *,
    client: object,
    guild: object,
    channel: object,
    user: object,
    data: dict | None = None,
    message: object | None = None,
) -> discord.Interaction:
    interaction = MagicMock(spec=discord.Interaction)
    interaction.client = client
    interaction.guild = guild
    interaction.channel = channel
    interaction.user = user
    interaction.data = data or {}
    interaction.message = message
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


def test_ticket_panel_view_with_banner_logo_and_select() -> None:
    async def _run() -> None:
        cfg = GuildConfig(server_name="Pinal County Roleplay")
        setattr(cfg, "ticket_banner_url", "https://example.com/assistance-banner.png")
        setattr(cfg, "ticket_logo_url", "https://example.com/pcrp-logo.png")
        guild = SimpleNamespace(
            id=42,
            name="Fallback Guild",
            icon=SimpleNamespace(url="https://example.com/server-icon.png"),
        )

        view = TicketPanelView(guild_id=42, config=cfg, guild=guild)  # type: ignore[arg-type]
        assert view.is_persistent()

        containers = [c for c in view.children if isinstance(c, discord.ui.Container)]
        assert len(containers) == 2
        assert all(c.accent_colour == TICKET_ACCENT_COLOUR for c in containers)

        # Top container has the customizable banner
        top_galleries = [
            item
            for item in containers[0].children
            if isinstance(item, discord.ui.MediaGallery)
        ]
        assert len(top_galleries) == 1
        assert top_galleries[0].items[0].media.url == "https://example.com/assistance-banner.png"

        # Main container has server name, categories, thumbnail icon, and bottom logo
        main_texts = [
            item.content
            for item in containers[1].walk_children()
            if isinstance(item, discord.ui.TextDisplay)
        ]
        combined_text = "\n".join(main_texts)
        assert "Pinal County Roleplay" in combined_text
        assert "Need help?" in combined_text
        assert "General Support" in combined_text
        assert "Internal Affairs Support" in combined_text
        assert "Executive Support" in combined_text

        sections = [
            item
            for item in containers[1].children
            if isinstance(item, discord.ui.Section)
        ]
        assert len(sections) == 1
        assert isinstance(sections[0].accessory, discord.ui.Thumbnail)
        assert sections[0].accessory.media.url == "https://example.com/server-icon.png"

        bottom_galleries = [
            item
            for item in containers[1].children
            if isinstance(item, discord.ui.MediaGallery)
        ]
        assert len(bottom_galleries) == 1
        assert bottom_galleries[0].items[0].media.url == "https://example.com/pcrp-logo.png"

        # Select menu underneath with exact placeholder and 3 options
        selects = [
            item
            for item in view.walk_children()
            if isinstance(item, TicketCategorySelect)
        ]
        assert len(selects) == 1
        select_item = selects[0].item
        assert select_item.custom_id == "erlc:ticket:select:42"
        assert select_item.placeholder == "How can we assist you today?"
        assert [opt.value for opt in select_item.options] == [
            "general",
            "internal_affairs",
            "executive",
        ]

        # Serializes cleanly for Discord Components V2 API
        payload = view.to_components()
        assert len(payload) == 3

        # Fallback when banner/logo/icon URLs are invalid or missing
        cfg_plain = GuildConfig()
        setattr(cfg_plain, "ticket_banner_url", "not-a-url")
        setattr(cfg_plain, "ticket_logo_url", "")
        guild_plain = SimpleNamespace(id=42, name="Plain Guild", icon=None)
        plain_view = TicketPanelView(guild_id=42, config=cfg_plain, guild=guild_plain)  # type: ignore[arg-type]
        plain_containers = [
            c for c in plain_view.children if isinstance(c, discord.ui.Container)
        ]
        assert len(plain_containers) == 1
        plain_galleries = [
            item
            for item in plain_view.walk_children()
            if isinstance(item, discord.ui.MediaGallery)
        ]
        assert plain_galleries == []
        plain_text = "\n".join(
            item.content
            for item in plain_view.walk_children()
            if isinstance(item, discord.ui.TextDisplay)
        )
        assert "Plain Guild" in plain_text

    asyncio.run(_run())


def test_ticket_topic_and_channel_name_helpers() -> None:
    assert sanitize_username("Officer_Joe #123!") == "officer-joe-123"
    assert sanitize_username("!!!", fallback="999") == "999"

    user = SimpleNamespace(id=555, name="Cool_Player.99", display_name="Cool")
    assert build_ticket_channel_name("general", user) == "ticket-general-cool-player-99"  # type: ignore[arg-type]
    assert build_ticket_channel_name("internal_affairs", user) == "ticket-ia-cool-player-99"  # type: ignore[arg-type]
    assert build_ticket_channel_name("executive", user) == "ticket-exec-cool-player-99"  # type: ignore[arg-type]

    topic = format_ticket_topic(12345, "executive")
    assert topic == "ticket_owner:12345 | category:executive"
    assert parse_ticket_topic(topic) == (12345, "executive")
    assert parse_ticket_topic("unrelated topic") is None
    assert parse_ticket_topic(None) is None

    # Exact owner ID match (12 must not match 123)
    ch_other = SimpleNamespace(id=1, topic="ticket_owner:123 | category:general")
    ch_target = SimpleNamespace(id=2, topic="ticket_owner:12 | category:executive")
    guild = SimpleNamespace(text_channels=[ch_other, ch_target])
    assert find_existing_ticket_channel(guild, 12) is ch_target  # type: ignore[arg-type]
    assert find_existing_ticket_channel(guild, 999) is None  # type: ignore[arg-type]


def test_dynamic_items_from_custom_id_and_registration(tmp_path: Path) -> None:
    async def _run() -> None:
        assert TICKET_DYNAMIC_ITEMS == (
            TicketCategorySelect,
            TicketClaimButton,
            TicketCloseButton,
        )

        bot = ErlcBot(config_path=tmp_path / "guilds.json")
        bot.add_dynamic_items(*TICKET_DYNAMIC_ITEMS)

        dummy_interaction = MagicMock(spec=discord.Interaction)

        m_select = TicketCategorySelect.__discord_ui_compiled_template__.fullmatch(
            "erlc:ticket:select:42"
        )
        assert m_select is not None
        rebuilt_select = await TicketCategorySelect.from_custom_id(
            dummy_interaction, MagicMock(spec=discord.ui.Select), m_select
        )
        assert rebuilt_select.guild_id == 42

        m_claim = TicketClaimButton.__discord_ui_compiled_template__.fullmatch(
            "erlc:ticket:claim:42"
        )
        assert m_claim is not None
        btn_disabled = MagicMock(spec=discord.ui.Button)
        btn_disabled.disabled = True
        rebuilt_claim = await TicketClaimButton.from_custom_id(
            dummy_interaction, btn_disabled, m_claim
        )
        assert rebuilt_claim.guild_id == 42
        assert rebuilt_claim.item.disabled is True

        m_close = TicketCloseButton.__discord_ui_compiled_template__.fullmatch(
            "erlc:ticket:close:42"
        )
        assert m_close is not None
        rebuilt_close = await TicketCloseButton.from_custom_id(
            dummy_interaction, MagicMock(spec=discord.ui.Button), m_close
        )
        assert rebuilt_close.guild_id == 42

        await bot.close()

    asyncio.run(_run())


def test_select_creates_ticket_channel_with_permissions_and_welcome(tmp_path: Path) -> None:
    from erlc_bot.tickets import TicketOpenModal

    async def _run() -> None:
        bot = ErlcBot(config_path=tmp_path / "guilds.json", enable_dashboard=False)
        cfg = GuildConfig(
            allowed_role_ids=[100, 200],
            server_name="Pinal County Roleplay",
        )
        setattr(cfg, "ticket_category_id", 700)
        bot.config_store.set(42, cfg)

        default_role = MagicMock(spec=discord.Role)
        staff_role_1 = MagicMock(spec=discord.Role)
        staff_role_2 = MagicMock(spec=discord.Role)
        bot_member = MagicMock(spec=discord.Member)
        configured_category = MagicMock(spec=discord.CategoryChannel)
        configured_category.id = 700
        panel_category = MagicMock(spec=discord.CategoryChannel)
        panel_category.id = 701

        created_channel = SimpleNamespace(
            id=9001,
            name="ticket-exec-alex-rp",
            mention="<#9001>",
            send=AsyncMock(),
        )

        guild = SimpleNamespace(
            id=42,
            name="PCRP",
            icon=SimpleNamespace(url="https://example.com/icon.png"),
            default_role=default_role,
            me=bot_member,
            text_channels=[],
            get_channel=lambda cid: configured_category if cid == 700 else None,
            get_role=lambda rid: {100: staff_role_1, 200: staff_role_2}.get(rid),
            create_text_channel=AsyncMock(return_value=created_channel),
        )
        panel_channel = SimpleNamespace(id=500, category=panel_category)
        user = _make_member(3001, "Alex_RP")

        # 1. Selecting a category opens TicketOpenModal by default
        interaction = _make_interaction(
            client=bot,
            guild=guild,
            channel=panel_channel,
            user=user,
            data={"values": ["executive"]},
        )
        select = TicketCategorySelect(guild_id=42)
        await select.callback(interaction)
        interaction.response.send_modal.assert_awaited_once()
        modal = interaction.response.send_modal.call_args.args[0]
        assert isinstance(modal, TicketOpenModal)

        modal.roblox_username._value = "AlexRP_RBLX"
        modal.subject._value = "Missing store perk"
        modal.details._value = "Order #12345 attached"

        modal_ix = _make_interaction(
            client=bot,
            guild=guild,
            channel=panel_channel,
            user=user,
        )
        await modal.on_submit(modal_ix)

        modal_ix.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
        guild.create_text_channel.assert_awaited_once()
        create_kwargs = guild.create_text_channel.call_args.kwargs
        assert create_kwargs["name"] == "ticket-exec-alex-rp"
        assert create_kwargs["category"] is configured_category
        assert create_kwargs["topic"] == "ticket_owner:3001 | category:executive"

        overwrites = create_kwargs["overwrites"]
        assert overwrites[default_role].view_channel is False
        assert overwrites[user].view_channel is True
        assert overwrites[user].send_messages is True
        assert overwrites[user].read_message_history is True
        assert overwrites[user].attach_files is True
        assert overwrites[bot_member].manage_channels is True
        assert overwrites[bot_member].manage_messages is True
        assert overwrites[staff_role_1].view_channel is True
        assert overwrites[staff_role_1].send_messages is True
        assert overwrites[staff_role_2].read_message_history is True

        created_channel.send.assert_awaited_once()
        send_kwargs = created_channel.send.call_args.kwargs
        assert "<@3001>" in send_kwargs["content"]
        assert "Executive Support" in send_kwargs["content"]
        assert isinstance(send_kwargs["embed"], discord.Embed)
        field_map = {f.name: f.value for f in send_kwargs["embed"].fields}
        assert field_map["Roblox Username"] == "`AlexRP_RBLX`"
        assert field_map["Subject"] == "Missing store perk"
        assert field_map["Details"] == "Order #12345 attached"
        assert isinstance(send_kwargs["view"], TicketControlsView)
        assert send_kwargs["view"].is_persistent()

        modal_ix.edit_original_response.assert_awaited_once()
        assert "<#9001>" in modal_ix.edit_original_response.call_args.kwargs["content"]

        # 2. When ticket_require_modal=False, fallback to panel category works directly
        setattr(cfg, "ticket_category_id", None)
        cfg.ticket_require_modal = False
        guild.create_text_channel.reset_mock()
        interaction2 = _make_interaction(
            client=bot,
            guild=guild,
            channel=panel_channel,
            user=_make_member(3002, "SecondUser"),
            data={"values": ["general"]},
        )
        await TicketCategorySelect(guild_id=42).callback(interaction2)
        assert guild.create_text_channel.call_args.kwargs["category"] is panel_category

        await bot.close()

    asyncio.run(_run())


def test_select_prevents_duplicate_tickets(tmp_path: Path) -> None:
    from erlc_bot.tickets import TicketOpenModal

    async def _run() -> None:
        bot = ErlcBot(config_path=tmp_path / "guilds.json", enable_dashboard=False)
        cfg = GuildConfig(allowed_role_ids=[100])
        bot.config_store.set(42, cfg)

        existing_ticket = SimpleNamespace(
            id=8888,
            mention="<#8888>",
            topic="ticket_owner:3001 | category:general",
        )
        guild = SimpleNamespace(
            id=42,
            name="PCRP",
            icon=None,
            default_role=MagicMock(spec=discord.Role),
            me=MagicMock(spec=discord.Member),
            text_channels=[existing_ticket],
            get_channel=lambda cid: None,
            get_role=lambda rid: None,
            create_text_channel=AsyncMock(),
        )
        user = _make_member(3001, "Alex_RP")
        interaction = _make_interaction(
            client=bot,
            guild=guild,
            channel=SimpleNamespace(id=500, category=None),
            user=user,
            data={"values": ["internal_affairs"]},
        )

        # Default (1 total): blocks opening a second ticket in another category
        await TicketCategorySelect(guild_id=42).callback(interaction)
        guild.create_text_channel.assert_not_awaited()
        interaction.response.send_message.assert_awaited_once()
        reply = interaction.response.send_message.call_args.args[0]
        assert "already have an open ticket" in reply
        assert "<#8888>" in reply

        # With ticket_per_category_limit=True: allows different category, blocks same category
        cfg.ticket_per_category_limit = True
        interaction_same = _make_interaction(
            client=bot,
            guild=guild,
            channel=SimpleNamespace(id=500, category=None),
            user=user,
            data={"values": ["general"]},
        )
        await TicketCategorySelect(guild_id=42).callback(interaction_same)
        interaction_same.response.send_message.assert_awaited_once()
        assert "General Support" in interaction_same.response.send_message.call_args.args[0]

        interaction_other = _make_interaction(
            client=bot,
            guild=guild,
            channel=SimpleNamespace(id=500, category=None),
            user=user,
            data={"values": ["internal_affairs"]},
        )
        await TicketCategorySelect(guild_id=42).callback(interaction_other)
        interaction_other.response.send_modal.assert_awaited_once()
        assert isinstance(interaction_other.response.send_modal.call_args.args[0], TicketOpenModal)

        await bot.close()

    asyncio.run(_run())


def test_claim_button_staff_only_and_disables_button(tmp_path: Path) -> None:
    async def _run() -> None:
        bot = ErlcBot(config_path=tmp_path / "guilds.json")
        bot.config_store.set(42, GuildConfig(allowed_role_ids=[100]))
        guild = SimpleNamespace(id=42)

        owner = _make_member(3001, "Citizen")
        staff = _make_member(4001, "OfficerMod", role_ids=[100])
        welcome_embed = build_ticket_welcome_embed(
            user=owner,
            category=next(iter([
                SimpleNamespace(
                    key="general",
                    label="General Support",
                    emoji="🏠",
                )
            ])),  # type: ignore[arg-type]
            server_name="PCRP",
        )
        ticket_msg = SimpleNamespace(embeds=[welcome_embed])

        # 1. Non-staff cannot claim
        unauth_inter = _make_interaction(
            client=bot,
            guild=guild,
            channel=SimpleNamespace(id=9001),
            user=owner,
            message=ticket_msg,
        )
        await TicketClaimButton(guild_id=42).callback(unauth_inter)
        unauth_inter.response.send_message.assert_awaited_once()
        assert "Only authorized staff" in unauth_inter.response.send_message.call_args.args[0]
        unauth_inter.response.edit_message.assert_not_awaited()

        # 2. Authorized staff claims -> embed updated, Claim button disabled, followup posted
        staff_inter = _make_interaction(
            client=bot,
            guild=guild,
            channel=SimpleNamespace(id=9001),
            user=staff,
            message=ticket_msg,
        )
        await TicketClaimButton(guild_id=42).callback(staff_inter)
        staff_inter.response.edit_message.assert_awaited_once()
        edit_kwargs = staff_inter.response.edit_message.call_args.kwargs
        updated_embed = edit_kwargs["embed"]
        status_field = next(f for f in updated_embed.fields if f.name == "Status")
        assert "<@4001>" in status_field.value

        updated_view = edit_kwargs["view"]
        assert isinstance(updated_view, TicketControlsView)
        claim_btn = next(
            i for i in updated_view.children if isinstance(i, TicketClaimButton)
        )
        close_btn = next(
            i for i in updated_view.children if isinstance(i, TicketCloseButton)
        )
        assert claim_btn.item.disabled is True
        assert close_btn.item.disabled is False
        staff_inter.followup.send.assert_awaited_once()
        assert "<@4001>" in staff_inter.followup.send.call_args.args[0]

        # 3. Clicking an already-disabled claim button rejects gracefully
        already_inter = _make_interaction(
            client=bot,
            guild=guild,
            channel=SimpleNamespace(id=9001),
            user=staff,
            message=ticket_msg,
        )
        await TicketClaimButton(guild_id=42, claimed=True).callback(already_inter)
        already_inter.response.send_message.assert_awaited_once()
        assert "already been claimed" in already_inter.response.send_message.call_args.args[0]

        await bot.close()

    asyncio.run(_run())


def test_close_button_and_slash_close_permissions_and_logging(tmp_path: Path) -> None:
    async def _run() -> None:
        bot = ErlcBot(config_path=tmp_path / "guilds.json")
        bot.config_store.set(
            42,
            GuildConfig(allowed_role_ids=[100], log_channel_id=777),
        )
        group = build_ticket_group(bot)
        close_cmd = group.get_command("close")
        assert close_cmd is not None

        log_channel = SimpleNamespace(id=777, send=AsyncMock())
        guild = SimpleNamespace(
            id=42,
            get_channel=lambda cid: log_channel if cid == 777 else None,
        )

        owner = _make_member(3001, "TicketOwner")
        stranger = _make_member(3002, "RandomUser")
        staff = _make_member(4001, "StaffMod", role_ids=[100])

        # 1. Non-ticket channel rejected
        non_ticket_channel = SimpleNamespace(
            id=500, name="general", topic="Just chatting", delete=AsyncMock()
        )
        inter_non_ticket = _make_interaction(
            client=bot, guild=guild, channel=non_ticket_channel, user=staff
        )
        await close_cmd.callback(inter_non_ticket)  # type: ignore[misc]
        inter_non_ticket.response.send_message.assert_awaited_once()
        assert "open ticket channel" in inter_non_ticket.response.send_message.call_args.args[0]
        non_ticket_channel.delete.assert_not_awaited()

        # 2. Unrelated non-staff user rejected
        ticket_channel = SimpleNamespace(
            id=9001,
            name="ticket-general-ticketowner",
            topic="ticket_owner:3001 | category:general",
            delete=AsyncMock(),
        )
        inter_stranger = _make_interaction(
            client=bot, guild=guild, channel=ticket_channel, user=stranger
        )
        await TicketCloseButton(guild_id=42).callback(inter_stranger)
        inter_stranger.response.send_message.assert_awaited_once()
        assert "Only authorized staff or the ticket owner" in inter_stranger.response.send_message.call_args.args[0]
        ticket_channel.delete.assert_not_awaited()

        # 3. Ticket owner clicks Close button -> opens TicketCloseModal -> logs reason & deletes channel
        from erlc_bot.tickets import TicketCloseModal

        inter_owner = _make_interaction(
            client=bot, guild=guild, channel=ticket_channel, user=owner
        )
        await TicketCloseButton(guild_id=42).callback(inter_owner)
        inter_owner.response.send_modal.assert_awaited_once()
        close_modal = inter_owner.response.send_modal.call_args.args[0]
        assert isinstance(close_modal, TicketCloseModal)
        ticket_channel.delete.assert_not_awaited()

        close_modal.reason_input._value = "Issue resolved quickly"
        inter_confirm = _make_interaction(
            client=bot, guild=guild, channel=ticket_channel, user=owner
        )
        await close_modal.on_submit(inter_confirm)
        inter_confirm.response.send_message.assert_awaited_once()
        ticket_channel.delete.assert_awaited_once()
        log_channel.send.assert_awaited_once()
        log_embed = log_channel.send.call_args.kwargs["embed"]
        assert isinstance(log_embed, discord.Embed)
        fields = {f.name: f.value for f in log_embed.fields}
        assert fields["Channel"] == "`#ticket-general-ticketowner`"
        assert fields["Ticket Owner"] == "<@3001>"
        assert "<@3001>" in fields["Closed By"]
        assert fields["Reason"] == "Issue resolved quickly"

        # 4. Authorized staff closes via /ticket close with optional reason
        ticket_channel.delete.reset_mock()
        log_channel.send.reset_mock()
        inter_staff = _make_interaction(
            client=bot, guild=guild, channel=ticket_channel, user=staff
        )
        await close_cmd.callback(inter_staff, "Duplicate ticket")  # type: ignore[misc]
        ticket_channel.delete.assert_awaited_once()
        log_channel.send.assert_awaited_once()
        staff_fields = {f.name: f.value for f in log_channel.send.call_args.kwargs["embed"].fields}
        assert "<@4001>" in staff_fields["Closed By"]
        assert staff_fields["Reason"] == "Duplicate ticket"

        await bot.close()

    asyncio.run(_run())


def test_ticket_panel_slash_command(tmp_path: Path) -> None:
    async def _run() -> None:
        bot = ErlcBot(config_path=tmp_path / "guilds.json")
        cfg = GuildConfig(allowed_role_ids=[100], server_name="Pinal County Roleplay")
        bot.config_store.set(42, cfg)

        group = build_ticket_group(bot)
        assert group.name == "ticket"
        assert group.guild_only is True
        panel_cmd = group.get_command("panel")
        assert panel_cmd is not None

        guild = SimpleNamespace(id=42, name="PCRP", icon=None)
        current_channel = SimpleNamespace(
            id=500,
            mention="<#500>",
            send=AsyncMock(return_value=SimpleNamespace(jump_url="https://discord.com/channels/42/500/1")),
        )
        other_channel = SimpleNamespace(
            id=501,
            mention="<#501>",
            send=AsyncMock(return_value=SimpleNamespace(jump_url="https://discord.com/channels/42/501/2")),
        )

        # 1. Unauthorized user rejected
        unauth_inter = _make_interaction(
            client=bot,
            guild=guild,
            channel=current_channel,
            user=_make_member(3001, "RegularUser"),
        )
        await panel_cmd.callback(unauth_inter, None)  # type: ignore[misc]
        unauth_inter.response.send_message.assert_awaited_once()
        assert "not authorized" in unauth_inter.response.send_message.call_args.args[0]
        current_channel.send.assert_not_awaited()

        # 2. Authorized staff posts to current channel by default
        staff_inter = _make_interaction(
            client=bot,
            guild=guild,
            channel=current_channel,
            user=_make_member(4001, "StaffUser", role_ids=[100]),
        )
        await panel_cmd.callback(staff_inter, None)  # type: ignore[misc]
        staff_inter.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
        current_channel.send.assert_awaited_once()
        assert isinstance(current_channel.send.call_args.kwargs["view"], TicketPanelView)
        staff_inter.edit_original_response.assert_awaited_once()
        assert "<#500>" in staff_inter.edit_original_response.call_args.kwargs["content"]

        # 3. Admin with manage_guild posts to explicit target channel even if guild not in config_store
        unconfigured_guild = SimpleNamespace(id=99, name="Fresh Server", icon=None)
        admin_inter = _make_interaction(
            client=bot,
            guild=unconfigured_guild,
            channel=current_channel,
            user=_make_member(5001, "AdminUser", manage_guild=True),
        )
        await panel_cmd.callback(admin_inter, other_channel)  # type: ignore[misc]
        other_channel.send.assert_awaited_once()
        assert isinstance(other_channel.send.call_args.kwargs["view"], TicketPanelView)
        assert "<#501>" in admin_inter.edit_original_response.call_args.kwargs["content"]

        await bot.close()

    asyncio.run(_run())


def test_category_ticket_roles_visibility_pings_claim_and_setup(tmp_path: Path) -> None:
    from erlc_bot.config import ConfigStore
    from erlc_bot.views import SetupTicketRolesView, SetupWizardView

    async def _run() -> None:
        bot = ErlcBot(config_path=tmp_path / "guilds.json")
        cfg = GuildConfig(
            allowed_role_ids=[100],
            server_key="srv-key",
            authorization="auth-key",
            ticket_general_role_ids=[201],
            ticket_ia_role_ids=[202],
            ticket_executive_role_ids=[203],
        )
        bot.config_store.set(42, cfg)

        # Verify round-trip persistence in guilds.json
        reloaded = ConfigStore(tmp_path / "guilds.json").get(42)
        assert reloaded is not None
        assert reloaded.ticket_general_role_ids == [201]
        assert reloaded.ticket_ia_role_ids == [202]
        assert reloaded.ticket_executive_role_ids == [203]

        default_role = MagicMock(spec=discord.Role)
        general_staff = MagicMock(spec=discord.Role)
        general_staff.id = 100
        gen_ticket_role = MagicMock(spec=discord.Role)
        gen_ticket_role.id = 201
        ia_role = MagicMock(spec=discord.Role)
        ia_role.id = 202
        exec_role = MagicMock(spec=discord.Role)
        exec_role.id = 203
        roles_by_id = {100: general_staff, 201: gen_ticket_role, 202: ia_role, 203: exec_role}

        bot_member = MagicMock(spec=discord.Member)
        created_channel = SimpleNamespace(
            id=9100,
            name="ticket-ia-citizen",
            mention="<#9100>",
            topic="ticket_owner:3001 | category:internal_affairs",
            send=AsyncMock(),
        )
        guild = SimpleNamespace(
            id=42,
            name="PCRP",
            icon=None,
            default_role=default_role,
            me=bot_member,
            text_channels=[],
            get_channel=lambda cid: None,
            get_role=lambda rid: roles_by_id.get(rid),
            create_text_channel=AsyncMock(return_value=created_channel),
        )

        # 1. Opening an Internal Affairs ticket grants access ONLY to IA role (not general staff) and pings it
        opener = _make_member(3001, "Citizen")
        ia_inter = _make_interaction(
            client=bot,
            guild=guild,
            channel=SimpleNamespace(id=500, category=None),
            user=opener,
            data={"values": ["internal_affairs"]},
        )
        await TicketCategorySelect(guild_id=42).callback(ia_inter)
        ia_modal = ia_inter.response.send_modal.call_args.args[0]
        ia_modal.subject._value = "Staff misconduct inquiry"
        ia_submit_ix = _make_interaction(
            client=bot,
            guild=guild,
            channel=SimpleNamespace(id=500, category=None),
            user=opener,
        )
        await ia_modal.on_submit(ia_submit_ix)

        overwrites = guild.create_text_channel.call_args.kwargs["overwrites"]
        assert ia_role in overwrites and overwrites[ia_role].view_channel is True
        assert general_staff not in overwrites
        assert gen_ticket_role not in overwrites
        assert exec_role not in overwrites

        send_kwargs = created_channel.send.call_args.kwargs
        assert "<@&202>" in send_kwargs["content"]
        assert any(r.id == 202 for r in send_kwargs["allowed_mentions"].roles)

        # 2. Only IA role (or manage_guild) can claim an IA ticket; general staff cannot
        gen_member = _make_member(4001, "GenStaff", role_ids=[100, 201])
        ia_member = _make_member(4002, "IAStaff", role_ids=[202])
        welcome_embed = send_kwargs["embed"]
        msg = SimpleNamespace(embeds=[welcome_embed])

        denied_claim = _make_interaction(
            client=bot,
            guild=guild,
            channel=created_channel,
            user=gen_member,
            message=msg,
        )
        await TicketClaimButton(guild_id=42).callback(denied_claim)
        denied_claim.response.send_message.assert_awaited_once()
        assert "Only authorized staff" in denied_claim.response.send_message.call_args.args[0]

        allowed_claim = _make_interaction(
            client=bot,
            guild=guild,
            channel=created_channel,
            user=ia_member,
            message=msg,
        )
        await TicketClaimButton(guild_id=42).callback(allowed_claim)
        allowed_claim.response.edit_message.assert_awaited_once()

        # 3. /setup SetupTicketRolesView saves new category roles immediately for existing guild
        wizard = SetupWizardView(bot, guild, author_id=7, existing=cfg)
        roles_view = SetupTicketRolesView(wizard)
        wizard.selected_ticket_general_role_ids = [301, 302]
        wizard.selected_ticket_ia_role_ids = [303]
        wizard.selected_ticket_executive_role_ids = [304]

        save_ix = MagicMock(spec=discord.Interaction)
        save_ix.response = SimpleNamespace(edit_message=AsyncMock())
        await roles_view.save_ticket_roles.callback(save_ix)

        reloaded2 = ConfigStore(tmp_path / "guilds.json").get(42)
        assert reloaded2 is not None
        assert reloaded2.ticket_general_role_ids == [301, 302]
        assert reloaded2.ticket_ia_role_ids == [303]
        assert reloaded2.ticket_executive_role_ids == [304]

        await bot.close()

    asyncio.run(_run())


def test_ticket_lifecycle_commands(tmp_path: Path) -> None:
    async def _run() -> None:
        bot = ErlcBot(config_path=tmp_path / "guilds.json", enable_dashboard=False)
        bot.config_store.set(42, GuildConfig(allowed_role_ids=[100]))
        bot._connection.user = SimpleNamespace(id=99999)  # type: ignore[assignment]

        group = build_ticket_group(bot)
        add_cmd = group.get_command("add")
        remove_cmd = group.get_command("remove")
        rename_cmd = group.get_command("rename")
        unclaim_cmd = group.get_command("unclaim")
        transfer_cmd = group.get_command("transfer")
        assert all(c is not None for c in (add_cmd, remove_cmd, rename_cmd, unclaim_cmd, transfer_cmd))

        owner = _make_member(3001, "Citizen")
        guest = _make_member(3002, "Witness")
        staff1 = _make_member(4001, "ModOne", role_ids=[100])
        staff2 = _make_member(4002, "ModTwo", role_ids=[100])

        welcome_embed = build_ticket_welcome_embed(
            user=owner,
            category=SimpleNamespace(key="general", label="General Support", emoji="🏠"),  # type: ignore[arg-type]
            server_name="PCRP",
        )
        welcome_msg = SimpleNamespace(
            author=SimpleNamespace(id=99999),
            embeds=[welcome_embed],
            edit=AsyncMock(),
        )

        async def _fake_history(*, limit: int = 15, oldest_first: bool = True):
            yield welcome_msg

        ticket_channel = SimpleNamespace(
            id=9001,
            name="ticket-general-citizen",
            topic="ticket_owner:3001 | category:general",
            set_permissions=AsyncMock(),
            edit=AsyncMock(),
            history=_fake_history,
        )
        guild = SimpleNamespace(id=42)

        # 1. /ticket add
        ix_add = _make_interaction(client=bot, guild=guild, channel=ticket_channel, user=staff1)
        await add_cmd.callback(ix_add, guest)  # type: ignore[misc,union-attr]
        ticket_channel.set_permissions.assert_awaited_once()
        ix_add.response.send_message.assert_awaited_once()
        assert "<@3002>" in ix_add.response.send_message.call_args.args[0]

        # 2. /ticket remove refuses removing owner, allows removing guest
        ix_rem_owner = _make_interaction(client=bot, guild=guild, channel=ticket_channel, user=staff1)
        await remove_cmd.callback(ix_rem_owner, owner)  # type: ignore[misc,union-attr]
        assert "cannot remove the ticket owner" in ix_rem_owner.response.send_message.call_args.args[0]

        ticket_channel.set_permissions.reset_mock()
        ix_rem_guest = _make_interaction(client=bot, guild=guild, channel=ticket_channel, user=staff1)
        await remove_cmd.callback(ix_rem_guest, guest)  # type: ignore[misc,union-attr]
        ticket_channel.set_permissions.assert_awaited_once()
        assert ticket_channel.set_permissions.call_args.kwargs["overwrite"] is None

        # 3. /ticket rename prefixes with ticket-
        ix_ren = _make_interaction(client=bot, guild=guild, channel=ticket_channel, user=staff1)
        await rename_cmd.callback(ix_ren, "Order Refund #55")  # type: ignore[misc,union-attr]
        ticket_channel.edit.assert_awaited_once()
        assert ticket_channel.edit.call_args.kwargs["name"] == "ticket-order-refund-55"

        # 4. /ticket transfer updates welcome embed & permissions
        welcome_msg.edit.reset_mock()
        ix_tx = _make_interaction(client=bot, guild=guild, channel=ticket_channel, user=staff1)
        await transfer_cmd.callback(ix_tx, staff2)  # type: ignore[misc,union-attr]
        welcome_msg.edit.assert_awaited_once()
        tx_embed = welcome_msg.edit.call_args.kwargs["embed"]
        assert any("<@4002>" in f.value for f in tx_embed.fields if f.name == "Status")

        # 5. /ticket unclaim resets status to Open (Unclaimed)
        welcome_msg.edit.reset_mock()
        ix_unc = _make_interaction(client=bot, guild=guild, channel=ticket_channel, user=staff2)
        await unclaim_cmd.callback(ix_unc)  # type: ignore[misc,union-attr]
        welcome_msg.edit.assert_awaited_once()
        unc_embed = welcome_msg.edit.call_args.kwargs["embed"]
        assert any(f.value == "Open (Unclaimed)" for f in unc_embed.fields if f.name == "Status")

        await bot.close()

    asyncio.run(_run())


def test_escalate_command_changes_type_category_overwrites_and_pings(
    tmp_path: Path,
) -> None:
    async def _run() -> None:
        bot = ErlcBot(config_path=tmp_path / "guilds.json", enable_dashboard=False)
        bot._register_app_commands()
        escalate_cmd = bot.tree.get_command("escalate")
        assert escalate_cmd is not None

        default_role = MagicMock(spec=discord.Role)
        default_role.id = 42
        gen_role = MagicMock(spec=discord.Role)
        gen_role.id = 101
        ia_role = MagicMock(spec=discord.Role)
        ia_role.id = 102
        roles_by_id = {42: default_role, 101: gen_role, 102: ia_role}

        gen_cat = SimpleNamespace(id=501, name="General Tickets", type=discord.ChannelType.category)
        ia_cat = SimpleNamespace(id=502, name="IA Tickets", type=discord.ChannelType.category)
        cats_by_id = {501: gen_cat, 502: ia_cat}

        bot.config_store.set(
            42,
            GuildConfig(
                ticket_category_id=501,
                ticket_ia_category_id=502,
                ticket_general_role_ids=[101],
                ticket_ia_role_ids=[102],
            ),
        )

        owner = _make_member(3001, "Citizen")
        guest = _make_member(3002, "AddedGuest")
        staff = _make_member(4001, "GenStaff", role_ids=[101])

        welcome_embed = build_ticket_welcome_embed(
            user=owner,
            category=SimpleNamespace(key="general", label="General Support", emoji="🏠"),  # type: ignore[arg-type]
            server_name="PCRP",
        )
        welcome_msg = SimpleNamespace(
            author=SimpleNamespace(id=999),
            embeds=[welcome_embed],
            edit=AsyncMock(),
        )

        async def _fake_history(limit: int = 15, oldest_first: bool = True):
            yield welcome_msg

        ticket_channel = SimpleNamespace(
            id=9001,
            name="ticket-general-citizen",
            topic="ticket_owner:3001 | category:general",
            category=gen_cat,
            overwrites={guest: discord.PermissionOverwrite(view_channel=True)},
            edit=AsyncMock(),
            history=_fake_history,
        )
        guild = SimpleNamespace(
            id=42,
            default_role=default_role,
            me=MagicMock(spec=discord.Member),
            get_role=MagicMock(side_effect=lambda rid: roles_by_id.get(rid)),
            get_channel=MagicMock(side_effect=lambda cid: cats_by_id.get(cid)),
            get_member=MagicMock(side_effect=lambda uid: owner if uid == 3001 else None),
        )

        # 1. Non-staff cannot escalate
        ix_unauth = _make_interaction(
            client=bot, guild=guild, channel=ticket_channel, user=owner
        )
        await escalate_cmd.callback(ix_unauth, "internal_affairs", None)  # type: ignore[misc,union-attr]
        assert "Only authorized staff" in ix_unauth.response.send_message.call_args.args[0]

        # 2. Same type rejected
        ix_same = _make_interaction(
            client=bot, guild=guild, channel=ticket_channel, user=staff
        )
        await escalate_cmd.callback(ix_same, "general", None)  # type: ignore[misc,union-attr]
        assert "already" in ix_same.response.send_message.call_args.args[0].lower()

        # 3. Escalate general -> internal_affairs moves category, updates topic/name/overwrites, pings IA role
        ix_ok = _make_interaction(
            client=bot, guild=guild, channel=ticket_channel, user=staff
        )
        await escalate_cmd.callback(ix_ok, "internal_affairs", "Needs IA review")  # type: ignore[misc,union-attr]
        ticket_channel.edit.assert_awaited_once()
        edit_kw = ticket_channel.edit.call_args.kwargs
        assert edit_kw["topic"] == "ticket_owner:3001 | category:internal_affairs"
        assert edit_kw["name"] == "ticket-ia-citizen"
        assert edit_kw["category"] is ia_cat
        assert ia_role in edit_kw["overwrites"]
        assert guest in edit_kw["overwrites"]  # preserved added member

        welcome_msg.edit.assert_awaited_once()
        updated_w = welcome_msg.edit.call_args.kwargs["embed"]
        assert "Internal Affairs" in (updated_w.title or "")

        resp_kw = ix_ok.edit_original_response.call_args.kwargs
        assert "<@&102>" in (resp_kw["content"] or "")
        assert "Needs IA review" in (resp_kw["embed"].description or "")
        assert "Internal Affairs Support" in (resp_kw["embed"].description or "")

        await bot.close()

    asyncio.run(_run())
