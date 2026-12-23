import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord

from erlc_bot.config import ConfigStore, GuildConfig
from erlc_bot.feedback import (
    FEEDBACK_ACCENT_COLOUR,
    SPAM_ACCENT_COLOUR,
    SpamReportButton,
    StaffReviewView,
    build_staff_feedback_panel_embed,
    build_staff_group,
    build_staff_review_embed,
)


def _make_member(
    *,
    user_id: int = 1001,
    name: str = "staffuser",
    role_ids: list[int] | None = None,
    manage_guild: bool = False,
    bot: bool = False,
    avatar_url: str = "https://cdn.discordapp.com/avatars/1001/staff.png",
) -> discord.Member:
    member = MagicMock(spec=discord.Member)
    member.id = user_id
    member.name = name
    member.mention = f"<@{user_id}>"
    member.bot = bot
    member.display_avatar = SimpleNamespace(url=avatar_url)
    member.guild_permissions = SimpleNamespace(manage_guild=manage_guild)
    member.roles = [SimpleNamespace(id=rid) for rid in (role_ids or [])]
    return member


def _make_guild(
    *,
    guild_id: int = 42,
    icon_url: str | None = "https://cdn.discordapp.com/icons/42/server.png",
    channels: dict[int, object] | None = None,
) -> MagicMock:
    guild = MagicMock(spec=discord.Guild)
    guild.id = guild_id
    guild.icon = SimpleNamespace(url=icon_url) if icon_url else None
    channel_map = channels or {}
    guild.get_channel.side_effect = lambda cid: channel_map.get(cid)
    guild.get_thread.side_effect = lambda cid: None
    return guild


def _make_text_channel(channel_id: int = 777) -> MagicMock:
    channel = MagicMock(spec=discord.TextChannel)
    channel.id = channel_id
    channel.mention = f"<#{channel_id}>"
    channel.send = AsyncMock(
        return_value=SimpleNamespace(
            id=9999,
            jump_url=f"https://discord.com/channels/42/{channel_id}/9999",
        )
    )
    return channel


def _make_interaction(
    *,
    guild: object,
    user: object,
    channel: object | None = None,
    client: object | None = None,
    message: object | None = None,
) -> MagicMock:
    interaction = MagicMock(spec=discord.Interaction)
    interaction.guild = guild
    interaction.user = user
    interaction.channel = channel
    interaction.client = client
    interaction.message = message
    interaction.response = SimpleNamespace(
        send_message=AsyncMock(),
        edit_message=AsyncMock(),
        is_done=MagicMock(return_value=False),
    )
    interaction.followup = SimpleNamespace(send=AsyncMock())
    return interaction


def _make_bot(tmp_path: Path, guild_id: int | None = None, config: GuildConfig | None = None) -> SimpleNamespace:
    store = ConfigStore(tmp_path / "guilds.json")
    if guild_id is not None and config is not None:
        store.guilds[str(guild_id)] = config
    return SimpleNamespace(config_store=store)


def test_build_staff_feedback_panel_embed_uses_guild_icon() -> None:
    guild = _make_guild(icon_url="https://cdn.discordapp.com/icons/42/pcrp.png")
    config = GuildConfig(game_icon_url="https://example.com/fallback.png")

    embed = build_staff_feedback_panel_embed(guild, config)

    assert embed.colour == FEEDBACK_ACCENT_COLOUR
    assert embed.colour.to_rgb() == (235, 88, 22)
    assert embed.title == "Staff Feedback"
    assert (
        embed.description
        == '> To leave a feedback on a staff member feel free to use: "/staff feedback"'
    )
    assert embed.footer.text == "Any troll feedback will be marked as spam"
    assert embed.footer.icon_url == "https://cdn.discordapp.com/icons/42/pcrp.png"


def test_build_staff_feedback_panel_embed_icon_fallbacks() -> None:
    guild_no_icon = _make_guild(icon_url=None)

    cfg_valid = GuildConfig(game_icon_url="https://example.com/game-icon.png")
    embed_with_fallback = build_staff_feedback_panel_embed(guild_no_icon, cfg_valid)
    assert embed_with_fallback.footer.icon_url == "https://example.com/game-icon.png"

    cfg_invalid = GuildConfig(game_icon_url="not-a-valid-url")
    embed_invalid = build_staff_feedback_panel_embed(guild_no_icon, cfg_invalid)
    assert embed_invalid.footer.icon_url is None

    embed_no_cfg = build_staff_feedback_panel_embed(guild_no_icon, None)
    assert embed_no_cfg.footer.icon_url is None


def test_build_staff_review_embed_layout_and_defaults() -> None:
    staff = _make_member(
        user_id=2001,
        name="rhg711",
        avatar_url="https://cdn.discordapp.com/avatars/2001/goat.png",
    )
    reviewer = _make_member(
        user_id=1208121296311812198,
        name="brockie2021",
        avatar_url="https://cdn.discordapp.com/avatars/1208121296311812198/rev.png",
    )

    embed = build_staff_review_embed(staff, reviewer, 5, None)

    assert embed.colour == FEEDBACK_ACCENT_COLOUR
    assert embed.colour.to_rgb() == (235, 88, 22)
    assert embed.title == "Staff Review"
    assert embed.thumbnail.url == "https://cdn.discordapp.com/avatars/2001/goat.png"
    assert embed.description == (
        "**Staff Member:** <@2001>\n"
        "**Rating:** ⭐⭐⭐⭐⭐\n"
        "**Review:** N/A"
    )
    assert embed.footer.text == "Reviewer: @brockie2021 (1208121296311812198)"
    assert (
        embed.footer.icon_url
        == "https://cdn.discordapp.com/avatars/1208121296311812198/rev.png"
    )


def test_build_staff_review_embed_custom_review_and_truncation() -> None:
    staff = _make_member(user_id=3001, name="mod1")
    reviewer = _make_member(user_id=3002, name="player1")

    embed_blank = build_staff_review_embed(staff, reviewer, 3, "   ")
    assert "**Rating:** ⭐⭐⭐\n**Review:** N/A" in (embed_blank.description or "")

    embed_text = build_staff_review_embed(staff, reviewer, 4, "  Super helpful!  ")
    assert "**Rating:** ⭐⭐⭐⭐\n**Review:** Super helpful!" in (
        embed_text.description or ""
    )

    long_review = "A" * 5000
    embed_long = build_staff_review_embed(staff, reviewer, 2, long_review)
    assert embed_long.description is not None
    assert len(embed_long.description) <= 4096
    assert embed_long.description.endswith("...")


def test_staff_review_view_and_dynamic_button_parsing() -> None:
    async def _run() -> None:
        view = StaffReviewView(guild_id=42)
        assert view.timeout is None
        assert view.is_persistent()
        assert len(view.children) == 1

        dyn = view.children[0]
        assert isinstance(dyn, SpamReportButton)
        assert dyn.guild_id == 42
        assert dyn.custom_id == "erlc:feedback:spam:42"
        assert dyn.item.label == "Report as Spam"
        assert str(dyn.item.emoji) == "⚠️"
        assert dyn.item.style == discord.ButtonStyle.danger
        assert dyn.item.disabled is False

        match = SpamReportButton.__discord_ui_compiled_template__.fullmatch(
            "erlc:feedback:spam:987654"
        )
        assert match is not None
        parsed = await SpamReportButton.from_custom_id(
            MagicMock(spec=discord.Interaction),
            discord.ui.Button(label="Report as Spam", custom_id="erlc:feedback:spam:987654"),
            match,
        )
        assert parsed.guild_id == 987654
        assert parsed.custom_id == "erlc:feedback:spam:987654"

    asyncio.run(_run())


def test_spam_report_button_authorization_and_marking(tmp_path: Path) -> None:
    async def _run() -> None:
        cfg = GuildConfig(allowed_role_ids=[50])
        bot = _make_bot(tmp_path, guild_id=42, config=cfg)
        guild = _make_guild(guild_id=42)
        staff = _make_member(user_id=2001, name="target_staff")
        reviewer = _make_member(user_id=2002, name="troll_user")
        original_embed = build_staff_review_embed(staff, reviewer, 1, "asdf troll")
        message = SimpleNamespace(id=5555, embeds=[original_embed])

        # 1. Unauthorized regular member is blocked
        regular_member = _make_member(user_id=3001, name="civilian", role_ids=[99])
        unauth_interaction = _make_interaction(
            guild=guild,
            user=regular_member,
            client=bot,
            message=message,
        )
        btn = SpamReportButton(guild_id=42)
        await btn.callback(unauth_interaction)

        unauth_interaction.response.send_message.assert_awaited_once()
        assert unauth_interaction.response.send_message.call_args.kwargs["ephemeral"] is True
        assert "staff" in unauth_interaction.response.send_message.call_args.args[0].lower()
        unauth_interaction.response.edit_message.assert_not_awaited()

        # 2. Authorized staff member marks feedback as spam
        mod_member = _make_member(user_id=3002, name="mod_jane", role_ids=[50])
        auth_interaction = _make_interaction(
            guild=guild,
            user=mod_member,
            client=bot,
            message=message,
        )
        await btn.callback(auth_interaction)

        auth_interaction.response.edit_message.assert_awaited_once()
        edit_kwargs = auth_interaction.response.edit_message.call_args.kwargs
        edited_embed: discord.Embed = edit_kwargs["embed"]
        edited_view: StaffReviewView = edit_kwargs["view"]

        assert edited_embed.colour == SPAM_ACCENT_COLOUR
        assert "Marked as Spam" in (edited_embed.description or "")
        assert "@mod_jane" in (edited_embed.description or "")
        assert "Reviewer: @troll_user (2002)" in (edited_embed.footer.text or "")
        assert "Marked as Spam by @mod_jane" in (edited_embed.footer.text or "")
        assert isinstance(edited_view, StaffReviewView)
        disabled_btn = edited_view.children[0]
        assert isinstance(disabled_btn, SpamReportButton)
        assert disabled_btn.item.disabled is True
        assert disabled_btn.item.label == "Marked as Spam"

        auth_interaction.followup.send.assert_awaited_once()
        assert auth_interaction.followup.send.call_args.kwargs["ephemeral"] is True

        # 3. Clicking again on an already-marked embed notifies without editing again
        already_msg = SimpleNamespace(id=5555, embeds=[edited_embed])
        repeat_interaction = _make_interaction(
            guild=guild,
            user=mod_member,
            client=bot,
            message=already_msg,
        )
        await btn.callback(repeat_interaction)
        repeat_interaction.response.edit_message.assert_not_awaited()
        repeat_interaction.response.send_message.assert_awaited_once()
        assert "already been marked as spam" in repeat_interaction.response.send_message.call_args.args[0]

    asyncio.run(_run())


def test_spam_report_button_allows_manage_guild_without_config(tmp_path: Path) -> None:
    async def _run() -> None:
        bot = _make_bot(tmp_path)  # No config stored for guild 42
        guild = _make_guild(guild_id=42)
        admin = _make_member(user_id=4001, name="admin_user", manage_guild=True)
        review_embed = build_staff_review_embed(
            _make_member(user_id=2001, name="staff1"),
            _make_member(user_id=2002, name="user1"),
            1,
            "spam",
        )
        interaction = _make_interaction(
            guild=guild,
            user=admin,
            client=bot,
            message=SimpleNamespace(id=888, embeds=[review_embed]),
        )

        btn = SpamReportButton(guild_id=42)
        await btn.callback(interaction)

        interaction.response.edit_message.assert_awaited_once()
        interaction.followup.send.assert_awaited_once()

    asyncio.run(_run())


def test_staff_feedback_command_flow_and_validations(tmp_path: Path) -> None:
    async def _run() -> None:
        feedback_channel = _make_text_channel(channel_id=777)
        cfg = GuildConfig(allowed_role_ids=[10])
        setattr(cfg, "feedback_channel_id", 777)
        bot = _make_bot(tmp_path, guild_id=42, config=cfg)

        group = build_staff_group(bot)  # type: ignore[arg-type]
        assert group.name == "staff"
        assert group.guild_only is True
        feedback_cmd = group.get_command("feedback")
        assert feedback_cmd is not None

        guild = _make_guild(guild_id=42, channels={777: feedback_channel})
        reviewer = _make_member(user_id=100, name="brockie2021")
        staff_member = _make_member(user_id=200, name="rhg711")
        bot_member = _make_member(user_id=300, name="helperbot", bot=True)

        # 1. Self-review is rejected
        self_inter = _make_interaction(guild=guild, user=reviewer)
        await feedback_cmd.callback(self_inter, reviewer, 5, "Great job me")
        self_inter.response.send_message.assert_awaited_once()
        assert "yourself" in self_inter.response.send_message.call_args.args[0].lower()
        assert self_inter.response.send_message.call_args.kwargs["ephemeral"] is True
        feedback_channel.send.assert_not_awaited()

        # 2. Bot review is rejected
        bot_inter = _make_interaction(guild=guild, user=reviewer)
        await feedback_cmd.callback(bot_inter, bot_member, 5, "Good bot")
        bot_inter.response.send_message.assert_awaited_once()
        assert "bot" in bot_inter.response.send_message.call_args.args[0].lower()
        feedback_channel.send.assert_not_awaited()

        # 3. Happy path posts embed + StaffReviewView and replies with jump link
        ok_inter = _make_interaction(guild=guild, user=reviewer)
        await feedback_cmd.callback(ok_inter, staff_member, 5, None)

        feedback_channel.send.assert_awaited_once()
        send_kwargs = feedback_channel.send.call_args.kwargs
        sent_embed: discord.Embed = send_kwargs["embed"]
        sent_view: StaffReviewView = send_kwargs["view"]
        allowed_mentions: discord.AllowedMentions = send_kwargs["allowed_mentions"]

        assert sent_embed.title == "Staff Review"
        assert "**Staff Member:** <@200>" in (sent_embed.description or "")
        assert "**Rating:** ⭐⭐⭐⭐⭐" in (sent_embed.description or "")
        assert "**Review:** N/A" in (sent_embed.description or "")
        assert isinstance(sent_view, StaffReviewView)
        assert allowed_mentions.everyone is False
        assert allowed_mentions.roles is False

        ok_inter.response.send_message.assert_awaited_once()
        reply_text = ok_inter.response.send_message.call_args.args[0]
        assert "https://discord.com/channels/42/777/9999" in reply_text
        assert ok_inter.response.send_message.call_args.kwargs["ephemeral"] is True

        # 4. Missing feedback_channel_id in config is rejected
        setattr(cfg, "feedback_channel_id", None)
        unconf_inter = _make_interaction(guild=guild, user=reviewer)
        await feedback_cmd.callback(unconf_inter, staff_member, 4, "Nice")
        unconf_inter.response.send_message.assert_awaited_once()
        assert "not configured" in unconf_inter.response.send_message.call_args.args[0].lower()

        # 5. Configured feedback_channel_id missing from guild is rejected
        setattr(cfg, "feedback_channel_id", 999999)
        missing_inter = _make_interaction(guild=guild, user=reviewer)
        await feedback_cmd.callback(missing_inter, staff_member, 4, "Nice")
        missing_inter.response.send_message.assert_awaited_once()
        assert "missing or invalid" in missing_inter.response.send_message.call_args.args[0].lower()

    asyncio.run(_run())


def test_staff_panel_command_removed_and_auto_update_helper(tmp_path: Path) -> None:
    from erlc_bot.feedback import post_or_update_feedback_panel

    async def _run() -> None:
        panel_channel = _make_text_channel(channel_id=777)
        partial_msg = SimpleNamespace(id=9999, edit=AsyncMock(return_value=SimpleNamespace(id=9999)))
        panel_channel.get_partial_message = MagicMock(return_value=partial_msg)

        cfg = GuildConfig(allowed_role_ids=[10], feedback_panel_channel_id=777)
        bot = _make_bot(tmp_path, guild_id=42, config=cfg)

        # /staff panel command has been removed
        group = build_staff_group(bot)  # type: ignore[arg-type]
        assert group.get_command("panel") is None

        guild = _make_guild(guild_id=42, channels={777: panel_channel})

        # 1. First call posts the embed and stores feedback_panel_message_id
        sent = await post_or_update_feedback_panel(guild, cfg)
        assert sent is not None
        panel_channel.send.assert_awaited_once()
        posted_embed: discord.Embed = panel_channel.send.call_args.kwargs["embed"]
        assert posted_embed.title == "Staff Feedback"
        assert (
            posted_embed.description
            == '> To leave a feedback on a staff member feel free to use: "/staff feedback"'
        )
        assert posted_embed.footer.text == "Any troll feedback will be marked as spam"
        assert cfg.feedback_panel_message_id == 9999

        # 2. Subsequent call edits existing message in place instead of sending a duplicate
        await post_or_update_feedback_panel(guild, cfg)
        partial_msg.edit.assert_awaited_once()
        assert panel_channel.send.await_count == 1

        # 3. If message was deleted (NotFound), recreates it and updates stored message ID
        panel_channel.send.return_value = SimpleNamespace(id=10001)
        partial_msg.edit.side_effect = discord.NotFound(
            SimpleNamespace(status=404, reason="Not Found"), "Unknown Message"
        )
        reposted = await post_or_update_feedback_panel(guild, cfg)
        assert reposted is not None
        assert panel_channel.send.await_count == 2
        assert cfg.feedback_panel_message_id == 10001

    asyncio.run(_run())


def test_tree_and_dynamic_item_registration_and_http_error(tmp_path: Path) -> None:
    async def _run() -> None:
        from erlc_bot.main import ErlcBot

        bot = ErlcBot(config_path=tmp_path / "guilds.json")
        bot.add_dynamic_items(SpamReportButton)
        group = build_staff_group(bot)
        bot.tree.add_command(group)

        registered = bot.tree.get_command("staff")
        assert registered is not None
        assert registered.name == "staff"

        # Verify HTTPException on channel.send is handled cleanly
        failing_channel = _make_text_channel(channel_id=777)
        resp = MagicMock()
        resp.status = 403
        resp.reason = "Forbidden"
        failing_channel.send = AsyncMock(
            side_effect=discord.Forbidden(resp, "Missing Permissions")
        )
        cfg = GuildConfig(allowed_role_ids=[10])
        setattr(cfg, "feedback_channel_id", 777)
        bot.config_store.guilds["42"] = cfg

        guild = _make_guild(guild_id=42, channels={777: failing_channel})
        reviewer = _make_member(user_id=100, name="user1")
        staff_member = _make_member(user_id=200, name="staff1")
        inter = _make_interaction(guild=guild, user=reviewer)

        feedback_cmd = group.get_command("feedback")
        assert feedback_cmd is not None
        await feedback_cmd.callback(inter, staff_member, 5, "Great")
        inter.response.send_message.assert_awaited_once()
        assert "permissions" in inter.response.send_message.call_args.args[0].lower()
        assert inter.response.send_message.call_args.kwargs["ephemeral"] is True

    asyncio.run(_run())


def test_sticky_feedback_embed_reposts_on_new_messages(tmp_path: Path) -> None:
    from erlc_bot.feedback import PANEL_TITLE, sticky_repost_feedback_panel
    from erlc_bot.main import ErlcBot

    async def _run() -> None:
        panel_channel = _make_text_channel(channel_id=777)
        deleted_ids: list[int] = []

        def _get_partial(mid: int) -> SimpleNamespace:
            async def _del() -> None:
                deleted_ids.append(mid)

            return SimpleNamespace(id=mid, delete=AsyncMock(side_effect=_del))

        panel_channel.get_partial_message = MagicMock(side_effect=_get_partial)
        next_ids = iter([1001, 1002, 1003])
        panel_channel.send = AsyncMock(
            side_effect=lambda **kwargs: SimpleNamespace(id=next(next_ids))
        )

        bot = ErlcBot(config_path=tmp_path / "guilds.json", enable_dashboard=False)
        cfg = GuildConfig(
            allowed_role_ids=[10],
            feedback_panel_channel_id=777,
            feedback_panel_message_id=900,
        )
        bot.config_store.set(42, cfg)
        guild = _make_guild(guild_id=42, channels={777: panel_channel})
        bot.get_guild = lambda gid: guild if gid == 42 else None  # type: ignore[method-assign]

        # 1. Direct sticky repost deletes old message (900) and posts fresh one (1001)
        sent = await sticky_repost_feedback_panel(guild, cfg, channel=panel_channel)
        assert sent is not None and sent.id == 1001
        assert deleted_ids == [900]
        assert cfg.feedback_panel_message_id == 1001

        # 2. Regular user message in the feedback panel channel triggers sticky repost (deletes 1001, posts 1002)
        user_msg = SimpleNamespace(
            id=50001,
            guild=guild,
            channel=panel_channel,
            author=SimpleNamespace(id=300, bot=False),
            content="Great staff team!",
            embeds=[],
        )
        await bot.on_message(user_msg)  # type: ignore[arg-type]
        assert deleted_ids == [900, 1001]
        assert cfg.feedback_panel_message_id == 1002

        # 3. Message with the current sticky message ID does NOT re-trigger (no infinite loop)
        self_msg = SimpleNamespace(
            id=1002,
            guild=guild,
            channel=panel_channel,
            author=SimpleNamespace(id=999, bot=True),
            content="",
            embeds=[discord.Embed(title=PANEL_TITLE)],
        )
        await bot.on_message(self_msg)  # type: ignore[arg-type]
        assert cfg.feedback_panel_message_id == 1002
        assert panel_channel.send.await_count == 2

        # 4. Message in a different channel does NOT trigger sticky repost
        other_channel = _make_text_channel(channel_id=888)
        other_msg = SimpleNamespace(
            id=50002,
            guild=guild,
            channel=other_channel,
            author=SimpleNamespace(id=300, bot=False),
            content="Hello in general",
            embeds=[],
        )
        await bot.on_message(other_msg)  # type: ignore[arg-type]
        assert cfg.feedback_panel_message_id == 1002
        assert panel_channel.send.await_count == 2

        await bot.close()

    asyncio.run(_run())

