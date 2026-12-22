"""Unit tests for V4 community & live-stats modules (autoroles, welcome, stats_channels)."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import discord

from erlc_bot import autoroles, stats_channels, welcome


def _http_exc(status: int = 400, message: str = "Bad Request") -> discord.HTTPException:
    resp = SimpleNamespace(status=status, reason=message)
    return discord.HTTPException(resp, {"code": 50001, "message": message})  # type: ignore[arg-type]


def _not_found() -> discord.NotFound:
    resp = SimpleNamespace(status=404, reason="Not Found")
    return discord.NotFound(resp, {"code": 10008, "message": "Unknown Message"})  # type: ignore[arg-type]


def _make_role(
    role_id: int,
    name: str,
    *,
    position: int = 5,
    managed: bool = False,
    default: bool = False,
) -> Any:
    return SimpleNamespace(
        id=role_id,
        name=name,
        mention=f"<@&{role_id}>",
        position=position,
        managed=managed,
        is_default=lambda: default,
    )


def _make_member(
    member_id: int = 101,
    *,
    name: str = "officer_sam",
    display_name: str = "Officer Sam",
    guild: Any = None,
    bot: bool = False,
    roles: list[Any] | None = None,
    avatar_url: str = "https://cdn.discordapp.com/avatars/101/abc.png",
    manage_guild: bool = False,
    administrator: bool = False,
) -> Any:
    member_roles = list(roles or [])
    member = SimpleNamespace(
        id=member_id,
        name=name,
        display_name=display_name,
        mention=f"<@{member_id}>",
        guild=guild,
        bot=bot,
        roles=member_roles,
        display_avatar=SimpleNamespace(url=avatar_url) if avatar_url else None,
        guild_permissions=SimpleNamespace(
            manage_guild=manage_guild,
            administrator=administrator,
        ),
    )

    async def _add_roles(*added: Any, reason: str | None = None) -> None:
        for r in added:
            if r not in member.roles:
                member.roles.append(r)

    async def _remove_roles(*removed: Any, reason: str | None = None) -> None:
        for r in removed:
            if r in member.roles:
                member.roles.remove(r)

    member.add_roles = AsyncMock(side_effect=_add_roles)
    member.remove_roles = AsyncMock(side_effect=_remove_roles)
    return member


def _make_channel(
    channel_id: int = 500,
    name: str = "general",
    *,
    guild: Any = None,
) -> Any:
    messages: dict[int, Any] = {}
    next_msg_id = [9000]

    def _build_message(msg_id: int, embed: discord.Embed | None = None) -> Any:
        msg = SimpleNamespace(
            id=msg_id,
            channel_id=channel_id,
            embeds=[embed] if embed is not None else [],
            reactions=[],
            jump_url=f"https://discord.com/channels/{getattr(guild, 'id', 1)}/{channel_id}/{msg_id}",
        )

        async def _edit(*, embed: discord.Embed | None = None, **kwargs: Any) -> Any:
            if embed is not None:
                msg.embeds = [embed]
            return msg

        async def _add_reaction(emoji: Any) -> None:
            msg.reactions.append(emoji)

        msg.edit = AsyncMock(side_effect=_edit)
        msg.add_reaction = AsyncMock(side_effect=_add_reaction)
        return msg

    async def _send(*args: Any, embed: discord.Embed | None = None, **kwargs: Any) -> Any:
        msg_id = next_msg_id[0]
        next_msg_id[0] += 1
        msg = _build_message(msg_id, embed=embed)
        messages[msg_id] = msg
        return msg

    async def _fetch_message(msg_id: int) -> Any:
        if msg_id not in messages:
            raise _not_found()
        return messages[msg_id]

    channel = SimpleNamespace(
        id=channel_id,
        name=name,
        mention=f"<#{channel_id}>",
        guild=guild,
        messages=messages,
    )

    async def _edit(*, name: str | None = None, reason: str | None = None) -> None:
        if name is not None:
            channel.name = name

    channel.send = AsyncMock(side_effect=_send)
    channel.fetch_message = AsyncMock(side_effect=_fetch_message)
    channel.edit = AsyncMock(side_effect=_edit)
    channel.add_existing_message = lambda mid: messages.setdefault(mid, _build_message(mid))
    return channel


def _make_guild(
    guild_id: int = 42,
    *,
    name: str = "Liberty County RP",
    member_count: int | None = 250,
    members: list[Any] | None = None,
    roles: list[Any] | None = None,
    channels: list[Any] | None = None,
    bot_top_position: int = 50,
    icon_url: str | None = "https://cdn.discordapp.com/icons/42/guild.png",
) -> Any:
    role_map = {r.id: r for r in (roles or [])}
    channel_map = {c.id: c for c in (channels or [])}
    member_map = {m.id: m for m in (members or [])}

    async def _fetch_member(uid: int) -> Any:
        if uid not in member_map:
            raise _not_found()
        return member_map[uid]

    guild = SimpleNamespace(
        id=guild_id,
        name=name,
        member_count=member_count,
        members=list(members or []),
        icon=SimpleNamespace(url=icon_url) if icon_url else None,
        me=SimpleNamespace(top_role=SimpleNamespace(position=bot_top_position)),
        get_role=lambda rid: role_map.get(rid),
        get_channel=lambda cid: channel_map.get(cid),
        get_thread=lambda cid: None,
        get_member=lambda uid: member_map.get(uid),
        fetch_member=AsyncMock(side_effect=_fetch_member),
    )
    guild._roles = role_map
    guild._channels = channel_map
    guild._members = member_map
    return guild


def _make_bot(guild: Any, config: Any, *, bot_user_id: int = 99999) -> Any:
    configs: dict[int, Any] = {}
    if config is not None:
        configs[guild.id] = config

    store = SimpleNamespace(
        get=lambda gid: configs.get(gid),
        set_async=AsyncMock(side_effect=lambda gid, cfg: configs.__setitem__(gid, cfg)),
        save_async=AsyncMock(),
    )
    return SimpleNamespace(
        user=SimpleNamespace(id=bot_user_id),
        config_store=store,
        get_guild=lambda gid: guild if gid == guild.id else None,
        get_channel=lambda cid: guild.get_channel(cid),
        owner_id=None,
        owner_ids=set(),
        license=None,
    )


def _make_interaction(guild: Any, user: Any, *, channel: Any = None) -> Any:
    response = SimpleNamespace(
        send_message=AsyncMock(),
        is_done=lambda: False,
    )
    return SimpleNamespace(
        guild=guild,
        user=user,
        channel=channel,
        response=response,
    )


# ---------------------------------------------------------------------------
# Autoroles: Embed & Panel
# ---------------------------------------------------------------------------


def test_build_reaction_roles_embed_lists_mappings_and_custom_text() -> None:
    r_ann = _make_role(10, "Announcements")
    r_leo = _make_role(20, "Law Enforcement")
    guild = _make_guild(roles=[r_ann, r_leo])
    config = SimpleNamespace(
        reaction_role_title="Choose Your Roles",
        reaction_role_description="Tap an emoji below to toggle notifications.",
        reaction_role_mappings=[
            {"emoji": "🔔", "role_id": 10, "label": "Server News"},
            {"emoji": "<:leo:123456>", "role_id": 20, "label": ""},
            {"emoji": "🔥", "role_id": 999, "label": "Events"},
        ],
    )

    embed = autoroles.build_reaction_roles_embed(guild, config)  # type: ignore[arg-type]

    assert embed.title == "Choose Your Roles"
    assert embed.description is not None
    assert "Tap an emoji below to toggle notifications." in embed.description
    assert "🔔 — **Server News** (<@&10>)" in embed.description
    assert "<:leo:123456> — **Law Enforcement** (<@&20>)" in embed.description
    assert "🔥 — **Events** (<@&999>)" in embed.description
    assert embed.footer.text is not None
    assert "Liberty County RP" in embed.footer.text


def test_build_reaction_roles_embed_empty_mappings_defaults() -> None:
    guild = _make_guild()
    config = SimpleNamespace(reaction_role_mappings=[])

    embed = autoroles.build_reaction_roles_embed(guild, config)  # type: ignore[arg-type]

    assert embed.title == autoroles.DEFAULT_PANEL_TITLE
    assert embed.description is not None
    assert "No reaction roles are configured yet" in embed.description


def test_post_or_update_reaction_role_panel_posts_and_edits_existing() -> None:
    async def _run() -> None:
        role1 = _make_role(10, "Announcements")
        role2 = _make_role(20, "Events")
        channel = _make_channel(555, "roles")
        guild = _make_guild(roles=[role1, role2], channels=[channel])
        config = SimpleNamespace(
            reaction_role_channel_id=None,
            reaction_role_message_id=None,
            reaction_role_mappings=[
                {"emoji": "🔔", "role_id": 10, "label": "News"},
                {"emoji": "🎉", "role_id": 20, "label": "Events"},
            ],
        )

        msg = await autoroles.post_or_update_reaction_role_panel(guild, config, channel)  # type: ignore[arg-type]

        assert channel.send.await_count == 1
        assert msg.reactions == ["🔔", "🎉"]
        assert config.reaction_role_channel_id == 555
        assert config.reaction_role_message_id == msg.id

        # Calling again on the same channel edits the existing message instead of sending a new one
        config.reaction_role_mappings.append({"emoji": "🚓", "role_id": 20, "label": "Patrol"})
        msg2 = await autoroles.post_or_update_reaction_role_panel(guild, config, channel)  # type: ignore[arg-type]

        assert msg2.id == msg.id
        assert channel.send.await_count == 1
        assert msg.edit.await_count == 1
        assert "🚓" in msg.reactions

    asyncio.run(_run())


def test_post_or_update_reaction_role_panel_recreates_on_not_found_and_tolerates_bad_emoji() -> None:
    async def _run() -> None:
        role1 = _make_role(10, "Announcements")
        channel = _make_channel(555, "roles")
        guild = _make_guild(roles=[role1], channels=[channel])
        config = SimpleNamespace(
            reaction_role_channel_id=555,
            reaction_role_message_id=777777,  # Does not exist in channel
            reaction_role_mappings=[
                {"emoji": ":invalid_emoji:", "role_id": 10, "label": "Bad"},
                {"emoji": "✅", "role_id": 10, "label": "Good"},
            ],
        )

        orig_send = channel.send.side_effect

        async def _send_with_flaky_reaction(*args: Any, **kwargs: Any) -> Any:
            msg = await orig_send(*args, **kwargs)

            async def _flaky_add(emoji: Any) -> None:
                if emoji == ":invalid_emoji:":
                    raise _http_exc(400, "Unknown Emoji")
                msg.reactions.append(emoji)

            msg.add_reaction = AsyncMock(side_effect=_flaky_add)
            return msg

        channel.send = AsyncMock(side_effect=_send_with_flaky_reaction)

        msg = await autoroles.post_or_update_reaction_role_panel(guild, config, channel)  # type: ignore[arg-type]

        assert config.reaction_role_message_id == msg.id
        assert msg.reactions == ["✅"]

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# Autoroles: Join Auto-Roles
# ---------------------------------------------------------------------------


def test_handle_member_join_autoroles_assigns_valid_and_skips_invalid() -> None:
    async def _run() -> None:
        r_citizen = _make_role(10, "Citizen", position=5)
        r_member = _make_role(11, "Member", position=6)
        r_everyone = _make_role(42, "@everyone", position=0, default=True)
        r_managed = _make_role(12, "Bot Role", position=4, managed=True)
        r_too_high = _make_role(13, "Owner", position=60)
        r_existing = _make_role(14, "Already Owned", position=3)

        guild = _make_guild(
            guild_id=42,
            roles=[r_citizen, r_member, r_everyone, r_managed, r_too_high, r_existing],
            bot_top_position=50,
        )
        member = _make_member(101, guild=guild, roles=[r_existing])
        config = SimpleNamespace(join_role_ids=[10, 999, 42, 12, 13, 14, 11])

        assigned = await autoroles.handle_member_join_autoroles(member, config)  # type: ignore[arg-type]

        assert assigned == [10, 11]
        assert {r.id for r in member.roles} == {10, 11, 14}

    asyncio.run(_run())


def test_handle_member_join_autoroles_skips_bots_and_handles_http_error() -> None:
    async def _run() -> None:
        r1 = _make_role(10, "Role1")
        r2 = _make_role(11, "Role2")
        guild = _make_guild(roles=[r1, r2])
        config = SimpleNamespace(join_role_ids=[10, 11])

        bot_member = _make_member(202, guild=guild, bot=True)
        assert await autoroles.handle_member_join_autoroles(bot_member, config) == []  # type: ignore[arg-type]
        assert bot_member.add_roles.await_count == 0

        human = _make_member(203, guild=guild)

        async def _partial_fail(*roles: Any, reason: str | None = None) -> None:
            if roles[0].id == 10:
                raise _http_exc(403, "Missing Permissions")
            human.roles.extend(roles)

        human.add_roles = AsyncMock(side_effect=_partial_fail)
        assigned = await autoroles.handle_member_join_autoroles(human, config)  # type: ignore[arg-type]
        assert assigned == [11]

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# Autoroles: Raw Reaction Handler
# ---------------------------------------------------------------------------


def test_handle_raw_reaction_role_add_and_remove_unicode_and_custom() -> None:
    async def _run() -> None:
        r_news = _make_role(10, "News")
        r_leo = _make_role(20, "LEO")
        member = _make_member(301)
        guild = _make_guild(roles=[r_news, r_leo], members=[member])
        member.guild = guild

        config = SimpleNamespace(
            reaction_role_message_id=9001,
            reaction_role_mappings=[
                {"emoji": "❤️", "role_id": 10, "label": "News"},
                {"emoji": "<:leo:555666777>", "role_id": 20, "label": "LEO"},
            ],
        )
        bot = _make_bot(guild, config, bot_user_id=99999)

        # Unicode add (without variation selector U+FE0F — still matches ❤️)
        add_payload = SimpleNamespace(
            guild_id=guild.id,
            message_id=9001,
            user_id=301,
            member=member,
            emoji=discord.PartialEmoji(name="❤"),
        )
        assert await autoroles.handle_raw_reaction_role(bot, add_payload, add=True) is True  # type: ignore[arg-type]
        assert r_news in member.roles

        # Custom emoji add
        custom_add = SimpleNamespace(
            guild_id=guild.id,
            message_id=9001,
            user_id=301,
            member=member,
            emoji=discord.PartialEmoji(name="leo", id=555666777),
        )
        assert await autoroles.handle_raw_reaction_role(bot, custom_add, add=True) is True  # type: ignore[arg-type]
        assert r_leo in member.roles

        # Remove (raw reaction remove payloads have member=None; resolves via guild.get_member)
        remove_payload = SimpleNamespace(
            guild_id=guild.id,
            message_id=9001,
            user_id=301,
            member=None,
            emoji=discord.PartialEmoji(name="leo", id=555666777),
        )
        assert await autoroles.handle_raw_reaction_role(bot, remove_payload, add=False) is True  # type: ignore[arg-type]
        assert r_leo not in member.roles

    asyncio.run(_run())


def test_handle_raw_reaction_role_fetches_uncached_member_and_matches_by_id() -> None:
    async def _run() -> None:
        r_ems = _make_role(30, "EMS")
        member = _make_member(404)
        guild = _make_guild(roles=[r_ems], members=[member])
        guild.get_member = lambda _uid: None  # Force fetch_member fallback
        config = SimpleNamespace(
            reaction_role_message_id=9002,
            reaction_role_mappings=[{"emoji": "888999000", "role_id": 30, "label": "EMS"}],
        )
        bot = _make_bot(guild, config)

        payload = SimpleNamespace(
            guild_id=guild.id,
            message_id=9002,
            user_id=404,
            member=None,
            emoji=discord.PartialEmoji(name="ems", id=888999000),
        )
        assert await autoroles.handle_raw_reaction_role(bot, payload, add=True) is True  # type: ignore[arg-type]
        assert r_ems in member.roles
        assert guild.fetch_member.await_count == 1

    asyncio.run(_run())


def test_handle_raw_reaction_role_ignores_bot_self_wrong_message_and_errors() -> None:
    async def _run() -> None:
        r_news = _make_role(10, "News")
        member = _make_member(301)
        guild = _make_guild(roles=[r_news], members=[member])
        config = SimpleNamespace(
            reaction_role_message_id=9001,
            reaction_role_mappings=[{"emoji": "🔔", "role_id": 10, "label": "News"}],
        )
        bot = _make_bot(guild, config, bot_user_id=99999)

        # Bot self reaction ignored
        self_payload = SimpleNamespace(
            guild_id=guild.id,
            message_id=9001,
            user_id=99999,
            member=None,
            emoji=discord.PartialEmoji(name="🔔"),
        )
        assert await autoroles.handle_raw_reaction_role(bot, self_payload, add=True) is False  # type: ignore[arg-type]

        # Wrong message ID ignored
        wrong_msg = SimpleNamespace(
            guild_id=guild.id,
            message_id=12345,
            user_id=301,
            member=member,
            emoji=discord.PartialEmoji(name="🔔"),
        )
        assert await autoroles.handle_raw_reaction_role(bot, wrong_msg, add=True) is False  # type: ignore[arg-type]

        # Unmapped emoji ignored
        unmapped = SimpleNamespace(
            guild_id=guild.id,
            message_id=9001,
            user_id=301,
            member=member,
            emoji=discord.PartialEmoji(name="🚀"),
        )
        assert await autoroles.handle_raw_reaction_role(bot, unmapped, add=True) is False  # type: ignore[arg-type]

        # HTTPException returns False cleanly
        member.add_roles = AsyncMock(side_effect=_http_exc(403, "Missing Permissions"))
        valid = SimpleNamespace(
            guild_id=guild.id,
            message_id=9001,
            user_id=301,
            member=member,
            emoji=discord.PartialEmoji(name="🔔"),
        )
        assert await autoroles.handle_raw_reaction_role(bot, valid, add=True) is False  # type: ignore[arg-type]

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# Autoroles: /autorole Slash Command Group
# ---------------------------------------------------------------------------


def test_autorole_command_group_full_lifecycle_and_permissions() -> None:
    async def _run() -> None:
        r_news = _make_role(10, "Announcements")
        r_events = _make_role(20, "Events")
        r_modmgr = _make_role(30, "Mod Manager")
        r_managed = _make_role(31, "Managed Bot Role", managed=True)
        channel = _make_channel(500, "roles")
        guild = _make_guild(roles=[r_news, r_events, r_modmgr, r_managed], channels=[channel])
        channel.guild = guild

        config = SimpleNamespace(
            mod_manager_role_ids=[30],
            mod_manager_user_ids=[],
            join_role_ids=[],
            reaction_role_channel_id=None,
            reaction_role_message_id=None,
            reaction_role_mappings=[],
        )
        bot = _make_bot(guild, config)
        group = autoroles.build_autorole_group(bot)  # type: ignore[arg-type]

        cmds = {cmd.name: cmd for cmd in group.commands}
        assert set(cmds) == {"add", "remove", "list", "panel", "joinrole"}

        # Regular member is denied
        regular_user = _make_member(100, guild=guild, roles=[])
        ix_denied = _make_interaction(guild, regular_user, channel=channel)
        await cmds["list"].callback(ix_denied)  # type: ignore[attr-defined]
        assert "Only Mod Managers" in ix_denied.response.send_message.call_args.args[0]

        # Mod Manager is allowed
        manager = _make_member(200, guild=guild, roles=[r_modmgr])

        # Managed role rejected on /autorole add
        ix_bad = _make_interaction(guild, manager, channel=channel)
        await cmds["add"].callback(ix_bad, "🔔", r_managed, "Bad")  # type: ignore[attr-defined]
        assert "cannot be assigned" in ix_bad.response.send_message.call_args.args[0]
        assert config.reaction_role_mappings == []

        # /autorole add
        ix_add = _make_interaction(guild, manager, channel=channel)
        await cmds["add"].callback(ix_add, "🔔", r_news, "News Alerts")  # type: ignore[attr-defined]
        assert config.reaction_role_mappings == [
            {"emoji": "🔔", "role_id": 10, "label": "News Alerts"}
        ]

        # /autorole add with same emoji updates instead of duplicating
        ix_update = _make_interaction(guild, manager, channel=channel)
        await cmds["add"].callback(ix_update, "🔔", r_events, "Event Pings")  # type: ignore[attr-defined]
        assert config.reaction_role_mappings == [
            {"emoji": "🔔", "role_id": 20, "label": "Event Pings"}
        ]

        # /autorole joinrole toggles on then off
        ix_jr1 = _make_interaction(guild, manager, channel=channel)
        await cmds["joinrole"].callback(ix_jr1, r_news)  # type: ignore[attr-defined]
        assert config.join_role_ids == [10]

        ix_jr2 = _make_interaction(guild, manager, channel=channel)
        await cmds["joinrole"].callback(ix_jr2, r_news)  # type: ignore[attr-defined]
        assert config.join_role_ids == []

        # /autorole panel posts panel and updates config
        ix_panel = _make_interaction(guild, manager, channel=channel)
        await cmds["panel"].callback(ix_panel, channel)  # type: ignore[attr-defined]
        assert config.reaction_role_channel_id == 500
        assert isinstance(config.reaction_role_message_id, int)
        assert ix_panel.response.send_message.call_args.kwargs.get("view") is not None

        # /autorole list shows embed
        ix_list = _make_interaction(guild, manager, channel=channel)
        await cmds["list"].callback(ix_list)  # type: ignore[attr-defined]
        list_embed = ix_list.response.send_message.call_args.kwargs["embed"]
        assert list_embed.title == "Auto-Roles Configuration"

        # /autorole remove removes mapping, and second removal reports not found
        ix_rem = _make_interaction(guild, manager, channel=channel)
        await cmds["remove"].callback(ix_rem, "🔔")  # type: ignore[attr-defined]
        assert config.reaction_role_mappings == []

        ix_rem_missing = _make_interaction(guild, manager, channel=channel)
        await cmds["remove"].callback(ix_rem_missing, "🔔")  # type: ignore[attr-defined]
        assert "No reaction-role mapping found" in ix_rem_missing.response.send_message.call_args.args[0]

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# Welcome System
# ---------------------------------------------------------------------------


def test_build_welcome_message_default_plain_text_and_disabled_button() -> None:
    async def _run() -> None:
        guild = _make_guild(name="Salt Lake City Roleplay", member_count=32)
        member = _make_member(
            501,
            name="joeysamf",
            display_name="JoeySamF",
            guild=guild,
            avatar_url="https://cdn.discordapp.com/avatars/501/pfp.png",
        )

        content, view = welcome.build_welcome_message(member)  # type: ignore[arg-type]

        assert content == "Welcome to Salt Lake City Roleplay, <@501>! You're member **#32**."
        assert view is not None
        assert len(view.children) == 1
        btn = view.children[0]
        assert isinstance(btn, discord.ui.Button)
        assert btn.label == "Members: 32"
        assert btn.disabled is True
        assert btn.style == discord.ButtonStyle.secondary

    asyncio.run(_run())


def test_build_welcome_message_custom_placeholders_and_safe_braces() -> None:
    async def _run() -> None:
        guild = _make_guild(name="Metro County", member_count=42)
        member = _make_member(
            77,
            name="alex_rp",
            display_name="Alex",
            guild=guild,
            avatar_url="https://cdn.discordapp.com/avatars/77/a.png",
        )
        config = SimpleNamespace(
            welcome_message="Hey {user} ({username})! Welcome to {server} — member #{member_count}. {unknown} {broken"
        )

        content, view = welcome.build_welcome_message(member, config)  # type: ignore[arg-type]

        assert content == (
            "Hey <@77> (Alex)! Welcome to Metro County — member #42. {unknown} {broken"
        )
        assert view is not None
        btn = view.children[0]
        assert isinstance(btn, discord.ui.Button)
        assert btn.label == "Members: 42"
        assert btn.disabled is True

    asyncio.run(_run())


def test_handle_member_join_welcome_sends_skips_bots_and_handles_errors() -> None:
    async def _run() -> None:
        ch = _make_channel(800, "welcome")
        guild = _make_guild(name="Metro County", member_count=50, channels=[ch])
        member = _make_member(77, guild=guild)
        config = SimpleNamespace(welcome_channel_id=800, welcome_message=None)

        msg = await welcome.handle_member_join_welcome(member, config)  # type: ignore[arg-type]
        assert msg is not None
        assert ch.send.await_count == 1
        send_kwargs = ch.send.call_args.kwargs
        assert "embed" not in send_kwargs
        assert send_kwargs["content"] == "Welcome to Metro County, <@77>! You're member **#50**."
        sent_view = send_kwargs["view"]
        assert isinstance(sent_view, welcome.WelcomeMemberCountView)
        assert sent_view.children[0].label == "Members: 50"  # type: ignore[attr-defined]
        assert sent_view.children[0].disabled is True  # type: ignore[attr-defined]

        # Skips bots
        bot_member = _make_member(78, guild=guild, bot=True)
        assert await welcome.handle_member_join_welcome(bot_member, config) is None  # type: ignore[arg-type]
        assert ch.send.await_count == 1

        # Missing channel returns None
        no_ch_config = SimpleNamespace(welcome_channel_id=999999)
        assert await welcome.handle_member_join_welcome(member, no_ch_config) is None  # type: ignore[arg-type]

        # Catches HTTPException cleanly
        ch.send = AsyncMock(side_effect=_http_exc(403, "Missing Access"))
        assert await welcome.handle_member_join_welcome(member, config) is None  # type: ignore[arg-type]

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# Live Stats Channels
# ---------------------------------------------------------------------------


def test_format_member_count_name_defaults_templates_and_clamping() -> None:
    guild = _make_guild(name="Liberty RP", member_count=345)
    assert stats_channels.format_member_count_name(guild) == "Members: 345"  # type: ignore[arg-type]
    assert (
        stats_channels.format_member_count_name(guild, "👥 {server}: {count:,}")  # type: ignore[arg-type]
        == "👥 Liberty RP: 345"
    )

    # Falls back to len(guild.members) when member_count is None
    guild_no_count = _make_guild(member_count=None, members=[_make_member(1), _make_member(2)])
    assert stats_channels.format_member_count_name(guild_no_count) == "Members: 2"  # type: ignore[arg-type]

    # Clamps to 100 chars
    long_template = "X" * 120 + " {count}"
    result = stats_channels.format_member_count_name(guild, long_template)  # type: ignore[arg-type]
    assert len(result) == 100


def test_format_join_code_name_defaults_offline_and_clamping() -> None:
    assert stats_channels.format_join_code_name("LCRP2026") == "Join Code: LCRP2026"
    assert stats_channels.format_join_code_name(None) == "Join Code: Offline"
    assert stats_channels.format_join_code_name("   ") == "Join Code: Offline"
    assert stats_channels.format_join_code_name("Unavailable") == "Join Code: Offline"
    assert stats_channels.format_join_code_name("unavailable") == "Join Code: Offline"
    assert (
        stats_channels.format_join_code_name("ABC123", "🎮 Code: {code}")
        == "🎮 Code: ABC123"
    )
    assert len(stats_channels.format_join_code_name("A" * 150)) == 100


def test_update_member_count_channel_renames_skips_unchanged_and_enforces_cooldown() -> None:
    async def _run() -> None:
        stats_channels.clear_stats_channel_cooldowns()
        ch = _make_channel(601, "Members: 100")
        guild = _make_guild(member_count=100, channels=[ch])
        config = SimpleNamespace(member_count_channel_id=601, member_count_format=None)

        # Already matches -> no edit called
        assert await stats_channels.update_member_count_channel(guild, config) is False  # type: ignore[arg-type]
        assert ch.edit.await_count == 0

        # Member count changes -> renames channel
        guild.member_count = 101
        assert await stats_channels.update_member_count_channel(guild, config) is True  # type: ignore[arg-type]
        assert ch.name == "Members: 101"
        assert ch.edit.await_count == 1

        # Immediate second change blocked by 310s cooldown
        guild.member_count = 102
        assert await stats_channels.update_member_count_channel(guild, config) is False  # type: ignore[arg-type]
        assert ch.name == "Members: 101"
        assert ch.edit.await_count == 1

        # force=True bypasses cooldown
        assert (
            await stats_channels.update_member_count_channel(guild, config, force=True) is True  # type: ignore[arg-type]
        )
        assert ch.name == "Members: 102"
        assert ch.edit.await_count == 2

        # Clearing cooldowns allows subsequent rename
        stats_channels.clear_stats_channel_cooldowns()
        guild.member_count = 103
        assert await stats_channels.update_member_count_channel(guild, config) is True  # type: ignore[arg-type]
        assert ch.name == "Members: 103"

    asyncio.run(_run())


def test_update_join_code_channel_renames_cooldown_and_http_error() -> None:
    async def _run() -> None:
        stats_channels.clear_stats_channel_cooldowns()
        ch = _make_channel(602, "Join Code: Offline")
        guild = _make_guild(channels=[ch])
        config = SimpleNamespace(join_code_channel_id=602, join_code_format=None)

        # Unchanged ("Offline" -> "Offline") skips edit
        assert await stats_channels.update_join_code_channel(guild, config, None) is False  # type: ignore[arg-type]
        assert ch.edit.await_count == 0

        # Code becomes live -> renames
        assert (
            await stats_channels.update_join_code_channel(guild, config, "ERLC99") is True  # type: ignore[arg-type]
        )
        assert ch.name == "Join Code: ERLC99"

        # Second change within cooldown is skipped
        assert (
            await stats_channels.update_join_code_channel(guild, config, "Unavailable") is False  # type: ignore[arg-type]
        )
        assert ch.name == "Join Code: ERLC99"

        # Simulate cooldown expiry by backdating _LAST_RENAME_AT
        stats_channels._LAST_RENAME_AT[602] -= stats_channels.STATS_CHANNEL_RENAME_COOLDOWN_SECONDS + 1
        assert (
            await stats_channels.update_join_code_channel(guild, config, "Unavailable") is True  # type: ignore[arg-type]
        )
        assert ch.name == "Join Code: Offline"

        # HTTP 429 error returns False cleanly and records cooldown
        stats_channels.clear_stats_channel_cooldowns()
        ch.edit = AsyncMock(side_effect=_http_exc(429, "Rate limited"))
        assert (
            await stats_channels.update_join_code_channel(guild, config, "NEWCODE") is False  # type: ignore[arg-type]
        )
        assert 602 in stats_channels._LAST_RENAME_AT

    asyncio.run(_run())
