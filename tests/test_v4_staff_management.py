from __future__ import annotations

import asyncio
import re
import time
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import discord
from discord import app_commands

from erlc_bot.emojis import clear_application_emojis, set_application_emojis
from erlc_bot.staff_management import (
    DEMOTION_COLOUR,
    INFRACTION_COLOURS,
    INFRACTION_TYPES,
    PROMOTION_COLOUR,
    build_demotion_embed,
    build_history_embed,
    build_infraction_embed,
    build_promotion_embed,
    is_staff_mod_manager,
    register_staff_management_commands,
)

_CUSTOM_EMOJI_RE = re.compile(r"<a?:[A-Za-z0-9_]+:\d+>")


class FakeStaffDB:
    """In-memory stub implementing the V4 staff management BotDatabase contract."""

    def __init__(self) -> None:
        self.infractions: list[dict[str, Any]] = []
        self.rank_changes: list[dict[str, Any]] = []
        self._infraction_case_seq: dict[int, int] = {}
        self._rank_case_seq: dict[int, int] = {}

    async def run(self, fn: Any, *args: Any, **kwargs: Any) -> Any:
        return fn(*args, **kwargs)

    def create_infraction(
        self,
        guild_id: int,
        target_user_id: int,
        issuer_user_id: int,
        action_type: str,
        reason: str,
        notes: str | None = None,
    ) -> dict[str, Any]:
        case_num = self._infraction_case_seq.get(guild_id, 0) + 1
        self._infraction_case_seq[guild_id] = case_num
        row: dict[str, Any] = {
            "id": len(self.infractions) + 1,
            "guild_id": guild_id,
            "case_number": case_num,
            "target_user_id": target_user_id,
            "issuer_user_id": issuer_user_id,
            "action_type": action_type,
            "reason": reason,
            "notes": notes,
            "created_at": time.time(),
            "voided": False,
            "voided_by": None,
            "void_reason": None,
            "voided_at": None,
        }
        self.infractions.append(row)
        return dict(row)

    def list_infractions(
        self,
        guild_id: int,
        target_user_id: int | None = None,
        include_voided: bool = True,
        limit: int = 25,
    ) -> list[dict[str, Any]]:
        rows = [
            dict(r)
            for r in reversed(self.infractions)
            if r["guild_id"] == guild_id
            and (target_user_id is None or r["target_user_id"] == target_user_id)
            and (include_voided or not r["voided"])
        ]
        return rows[:limit]

    def void_infraction(
        self,
        guild_id: int,
        case_number: int,
        voided_by: int,
        void_reason: str | None = None,
    ) -> dict[str, Any] | None:
        for row in self.infractions:
            if row["guild_id"] == guild_id and row["case_number"] == case_number:
                if row["voided"]:
                    return None
                row["voided"] = True
                row["voided_by"] = voided_by
                row["void_reason"] = void_reason
                row["voided_at"] = time.time()
                return dict(row)
        return None

    def create_rank_change(
        self,
        guild_id: int,
        target_user_id: int,
        issuer_user_id: int,
        change_type: str,
        old_role_id: int | None,
        new_role_id: int | None,
        reason: str,
    ) -> dict[str, Any]:
        case_num = self._rank_case_seq.get(guild_id, 0) + 1
        self._rank_case_seq[guild_id] = case_num
        row: dict[str, Any] = {
            "id": len(self.rank_changes) + 1,
            "guild_id": guild_id,
            "case_number": case_num,
            "target_user_id": target_user_id,
            "issuer_user_id": issuer_user_id,
            "change_type": change_type,
            "old_role_id": old_role_id,
            "new_role_id": new_role_id,
            "reason": reason,
            "created_at": time.time(),
        }
        self.rank_changes.append(row)
        return dict(row)

    def list_rank_changes(
        self,
        guild_id: int,
        target_user_id: int | None = None,
        limit: int = 25,
    ) -> list[dict[str, Any]]:
        rows = [
            dict(r)
            for r in reversed(self.rank_changes)
            if r["guild_id"] == guild_id
            and (target_user_id is None or r["target_user_id"] == target_user_id)
        ]
        return rows[:limit]


class FakeConfigStore:
    def __init__(self, configs: dict[int, Any] | None = None) -> None:
        self._configs = dict(configs or {})

    def get(self, guild_id: int) -> Any | None:
        return self._configs.get(guild_id)


class FakeCommandTree:
    """Minimal app_commands.CommandTree double storing registered commands & groups."""

    def __init__(self) -> None:
        self.commands: dict[str, Any] = {}

    def command(self, *, name: str, description: str) -> Any:
        def decorator(func: Any) -> app_commands.Command[Any, Any, Any]:
            cmd: app_commands.Command[Any, Any, Any] = app_commands.Command(
                name=name,
                description=description,
                callback=func,
            )
            self.commands[name] = cmd
            return cmd

        return decorator

    def add_command(self, cmd: Any) -> None:
        self.commands[cmd.name] = cmd

    def get_command(self, name: str) -> Any:
        return self.commands.get(name)


def _forbidden() -> discord.Forbidden:
    resp = SimpleNamespace(status=403, reason="Forbidden")
    return discord.Forbidden(resp, {"code": 50013, "message": "Missing Permissions"})  # type: ignore[arg-type]


def _make_role(role_id: int, name: str) -> MagicMock:
    role = MagicMock(spec=discord.Role)
    role.id = role_id
    role.name = name
    role.mention = f"<@&{role_id}>"
    return role


def _make_member(
    *,
    user_id: int = 1001,
    name: str = "staff_member",
    role_ids: list[int] | None = None,
    manage_guild: bool = False,
    administrator: bool = False,
    bot: bool = False,
    avatar_url: str = "https://cdn.discordapp.com/avatars/1001/avatar.png",
) -> MagicMock:
    member = MagicMock(spec=discord.Member)
    member.id = user_id
    member.name = name
    member.display_name = name
    member.mention = f"<@{user_id}>"
    member.bot = bot
    member.display_avatar = SimpleNamespace(url=avatar_url)
    member.guild_permissions = SimpleNamespace(
        manage_guild=manage_guild,
        administrator=administrator,
    )
    member.roles = [SimpleNamespace(id=rid) for rid in (role_ids or [])]
    member.add_roles = AsyncMock()
    member.remove_roles = AsyncMock()
    member.send = AsyncMock()
    member.__str__.return_value = name
    return member


def _make_channel(channel_id: int = 500, *, guild_id: int = 42) -> MagicMock:
    channel = MagicMock(spec=discord.TextChannel)
    channel.id = channel_id
    channel.mention = f"<#{channel_id}>"
    channel.send = AsyncMock(
        return_value=SimpleNamespace(
            id=9001,
            jump_url=f"https://discord.com/channels/{guild_id}/{channel_id}/9001",
        )
    )
    return channel


def _make_guild(
    *,
    guild_id: int = 42,
    name: str = "Liberty County RP",
    icon_url: str | None = "https://cdn.discordapp.com/icons/42/server.png",
    channels: dict[int, Any] | None = None,
) -> MagicMock:
    guild = MagicMock(spec=discord.Guild)
    guild.id = guild_id
    guild.name = name
    guild.icon = SimpleNamespace(url=icon_url) if icon_url else None
    channel_map = dict(channels or {})
    guild.get_channel.side_effect = lambda cid: channel_map.get(cid)
    guild.get_thread.side_effect = lambda cid: None
    return guild


def _make_interaction(
    *,
    guild: Any,
    user: Any,
    channel: Any | None = None,
) -> MagicMock:
    interaction = MagicMock(spec=discord.Interaction)
    interaction.guild = guild
    interaction.user = user
    interaction.channel = channel
    interaction.response = SimpleNamespace(
        send_message=AsyncMock(),
        defer=AsyncMock(),
        is_done=MagicMock(return_value=False),
    )
    interaction.followup = SimpleNamespace(send=AsyncMock())
    return interaction


def _make_bot(
    *,
    guild_id: int = 42,
    config: Any | None = None,
    owner_id: int | None = None,
) -> tuple[SimpleNamespace, FakeStaffDB, FakeCommandTree]:
    db = FakeStaffDB()
    tree = FakeCommandTree()
    configs = {guild_id: config} if config is not None else {}
    bot = SimpleNamespace(
        db=db,
        tree=tree,
        config_store=FakeConfigStore(configs),
        owner_id=owner_id,
        get_channel=lambda cid: None,
    )
    register_staff_management_commands(bot)  # type: ignore[arg-type]
    return bot, db, tree


def _field_map(embed: discord.Embed) -> dict[str, str]:
    return {str(f.name): str(f.value) for f in embed.fields}


# ----------------------------------------------------------------------
# Embed Builder Tests
# ----------------------------------------------------------------------


def test_embed_builders_have_no_custom_emojis_in_titles_or_footers() -> None:
    set_application_emojis(
        [
            SimpleNamespace(name="thumbsup", id=111111, animated=False),
            SimpleNamespace(name="failure", id=222222, animated=False),
            SimpleNamespace(name="shield", id=333333, animated=False),
        ]
    )
    try:
        guild = _make_guild()
        target = _make_member(user_id=2001, name="mod_alex")
        issuer = _make_member(user_id=1001, name="mm_sam", manage_guild=True)
        old_role = _make_role(301, "Junior Mod")
        new_role = _make_role(302, "Senior Mod")

        embeds = [
            build_promotion_embed(
                guild,
                target,
                issuer,
                old_role=old_role,
                new_role=new_role,
                reason="Outstanding patrol leadership",
                case_number=7,
            ),
            build_demotion_embed(
                guild,
                target,
                issuer,
                old_role=new_role,
                new_role=old_role,
                reason="Inactivity",
                case_number=8,
            ),
            build_infraction_embed(
                guild,
                target,
                issuer,
                action_type="Strike",
                reason="Abuse of mod commands",
                notes="Logged in audit trail",
                case_number=9,
            ),
            build_history_embed(guild, target, infractions=[], rank_changes=[]),
        ]

        for embed in embeds:
            assert not _CUSTOM_EMOJI_RE.search(embed.title or "")
            assert not _CUSTOM_EMOJI_RE.search(embed.footer.text or "")
    finally:
        clear_application_emojis()


def test_build_promotion_embed_with_and_without_old_role() -> None:
    guild = _make_guild(name="Palm Coast RP")
    target = _make_member(
        user_id=2001,
        name="alex",
        avatar_url="https://cdn.discordapp.com/avatars/2001/alex.png",
    )
    issuer = _make_member(user_id=1001, name="director")
    old_role = _make_role(301, "Trial Mod")
    new_role = _make_role(302, "Moderator")

    embed_with_old = build_promotion_embed(
        guild,
        target,
        issuer,
        old_role=old_role,
        new_role=new_role,
        reason="Passed trial period",
        case_number=4,
    )
    fields = _field_map(embed_with_old)
    assert embed_with_old.colour == PROMOTION_COLOUR
    assert embed_with_old.thumbnail.url == "https://cdn.discordapp.com/avatars/2001/alex.png"
    assert "<@2001>" in fields["Staff Member"]
    assert fields["New Rank"] == "<@&302>"
    assert fields["Previous Rank"] == "<@&301>"
    assert fields["Reason"] == "Passed trial period"
    assert "<@1001>" in fields["Issued By"]
    assert "Case #4" in (embed_with_old.footer.text or "")
    assert "Palm Coast RP" in (embed_with_old.footer.text or "")

    embed_no_old = build_promotion_embed(
        guild,
        target,
        issuer,
        old_role=None,
        new_role=new_role,
        reason="Direct hire",
        case_number=5,
    )
    fields_no_old = _field_map(embed_no_old)
    assert "Previous Rank" not in fields_no_old
    assert fields_no_old["New Rank"] == "<@&302>"
    assert "Case #5" in (embed_no_old.footer.text or "")


def test_build_demotion_embed_fields_and_defaults() -> None:
    guild = _make_guild()
    target = _make_member(user_id=2002, name="jordan")
    issuer = _make_member(user_id=1001, name="director")
    old_role = _make_role(303, "Administrator")
    new_role = _make_role(302, "Moderator")

    embed = build_demotion_embed(
        guild,
        target,
        issuer,
        old_role=old_role,
        new_role=new_role,
        reason="Failed to meet leadership standards",
        case_number=12,
    )
    fields = _field_map(embed)
    assert embed.colour == DEMOTION_COLOUR
    assert embed.thumbnail.url == target.display_avatar.url
    assert "<@2002>" in fields["Staff Member"]
    assert fields["Previous Rank"] == "<@&303>"
    assert fields["New Rank"] == "<@&302>"
    assert fields["Reason"] == "Failed to meet leadership standards"
    assert "<@1001>" in fields["Issued By"]
    assert "Case #12" in (embed.footer.text or "")

    embed_minimal = build_demotion_embed(
        guild,
        target,
        issuer,
        old_role=None,
        new_role=None,
        reason="Removed from team",
        case_number=13,
    )
    fields_min = _field_map(embed_minimal)
    assert fields_min["Previous Rank"] == "Not specified"
    assert fields_min["New Rank"] == "None"


def test_build_infraction_embed_severity_colours_and_notes() -> None:
    guild = _make_guild()
    target = _make_member(user_id=2003, name="casey")
    issuer = _make_member(user_id=1001, name="mm")

    assert INFRACTION_TYPES == ("Notice", "Warning", "Strike", "Suspension", "Termination")
    seen_colours = set()
    for idx, kind in enumerate(INFRACTION_TYPES, start=1):
        embed = build_infraction_embed(
            guild,
            target,
            issuer,
            action_type=kind,
            reason=f"Reason for {kind}",
            notes="Extra context" if idx % 2 == 1 else None,
            case_number=idx,
        )
        assert embed.colour == INFRACTION_COLOURS[kind]
        seen_colours.add(embed.colour.value)
        fields = _field_map(embed)
        assert fields["Infraction Type"] == kind
        assert fields["Reason"] == f"Reason for {kind}"
        assert "<@2003>" in fields["Staff Member"]
        assert "<@1001>" in fields["Issued By"]
        assert f"Case #{idx}" in (embed.footer.text or "")
        if idx % 2 == 1:
            assert fields["Notes"] == "Extra context"
        else:
            assert "Notes" not in fields

    assert len(seen_colours) == len(INFRACTION_TYPES)


# ----------------------------------------------------------------------
# Permission Helper Tests
# ----------------------------------------------------------------------


def test_is_staff_mod_manager_permission_matrix() -> None:
    cfg = SimpleNamespace(
        mod_manager_role_ids=[900],
        mod_manager_user_ids=[777],
        admin_role_ids=[800],
        mod_role_ids=[700],
        allowed_role_ids=[600],
    )
    bot = SimpleNamespace(owner_id=555)

    assert is_staff_mod_manager(_make_member(user_id=555), cfg, bot=bot) is True
    assert is_staff_mod_manager(_make_member(user_id=1, manage_guild=True), cfg, bot=bot) is True
    assert is_staff_mod_manager(_make_member(user_id=2, administrator=True), cfg, bot=bot) is True
    assert is_staff_mod_manager(_make_member(user_id=777), cfg, bot=bot) is True
    assert is_staff_mod_manager(_make_member(user_id=3, role_ids=[900]), cfg, bot=bot) is True

    # Non-Mod-Managers (including ER:LC admins/mods/regular users) are denied
    assert is_staff_mod_manager(_make_member(user_id=4, role_ids=[800]), cfg, bot=bot) is False
    assert is_staff_mod_manager(_make_member(user_id=5, role_ids=[700]), cfg, bot=bot) is False
    assert is_staff_mod_manager(_make_member(user_id=6, role_ids=[600]), cfg, bot=bot) is False
    assert is_staff_mod_manager(_make_member(user_id=7), cfg, bot=bot) is False


# ----------------------------------------------------------------------
# /promote Command Tests
# ----------------------------------------------------------------------


def test_promote_updates_roles_persists_posts_and_dms() -> None:
    async def _run() -> None:
        promo_channel = _make_channel(501)
        current_channel = _make_channel(502)
        guild = _make_guild(channels={501: promo_channel, 502: current_channel})
        cfg = SimpleNamespace(
            mod_manager_role_ids=[900],
            mod_manager_user_ids=[],
            staff_promotions_channel_id=501,
            staff_infractions_channel_id=503,
        )
        _, db, tree = _make_bot(guild_id=42, config=cfg)

        issuer = _make_member(user_id=1001, name="mod_mgr", role_ids=[900])
        target = _make_member(user_id=2001, name="junior_mod")
        old_role = _make_role(301, "Junior Mod")
        new_role = _make_role(302, "Senior Mod")
        interaction = _make_interaction(guild=guild, user=issuer, channel=current_channel)

        promote_cmd = tree.get_command("promote")
        assert promote_cmd is not None
        await promote_cmd.callback(
            interaction,
            member=target,
            new_role=new_role,
            reason="Consistent excellence",
            old_role=old_role,
        )

        interaction.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
        target.add_roles.assert_awaited_once()
        assert target.add_roles.call_args.args[0] == new_role
        target.remove_roles.assert_awaited_once()
        assert target.remove_roles.call_args.args[0] == old_role

        assert len(db.rank_changes) == 1
        rec = db.rank_changes[0]
        assert rec["change_type"] == "promotion"
        assert rec["target_user_id"] == 2001
        assert rec["issuer_user_id"] == 1001
        assert rec["old_role_id"] == 301
        assert rec["new_role_id"] == 302
        assert rec["reason"] == "Consistent excellence"
        assert rec["case_number"] == 1

        promo_channel.send.assert_awaited_once()
        current_channel.send.assert_not_awaited()
        sent_embed = promo_channel.send.call_args.kwargs["embed"]
        assert sent_embed.colour == PROMOTION_COLOUR
        assert "Case #1" in (sent_embed.footer.text or "")

        target.send.assert_awaited_once()
        assert "Senior Mod" in target.send.call_args.kwargs["content"]

        interaction.followup.send.assert_awaited_once()
        reply = interaction.followup.send.call_args.args[0]
        assert interaction.followup.send.call_args.kwargs["ephemeral"] is True
        assert "Case #1" in reply
        assert "https://discord.com/channels/42/501/9001" in reply

    asyncio.run(_run())


def test_promote_handles_forbidden_role_edit_and_falls_back_to_current_channel() -> None:
    async def _run() -> None:
        current_channel = _make_channel(502)
        guild = _make_guild(channels={502: current_channel})
        cfg = SimpleNamespace(
            mod_manager_role_ids=[],
            mod_manager_user_ids=[1001],
            staff_promotions_channel_id=None,
        )
        _, db, tree = _make_bot(guild_id=42, config=cfg)

        issuer = _make_member(user_id=1001, name="mm_user")
        target = _make_member(user_id=2001, name="staff_bob")
        target.add_roles.side_effect = _forbidden()
        target.send.side_effect = _forbidden()
        new_role = _make_role(302, "Head Mod")
        interaction = _make_interaction(guild=guild, user=issuer, channel=current_channel)

        await tree.get_command("promote").callback(
            interaction,
            member=target,
            new_role=new_role,
            reason="Leadership promotion",
            old_role=None,
        )

        # Persists and logs cleanly even though role assignment & DM returned Forbidden
        assert len(db.rank_changes) == 1
        current_channel.send.assert_awaited_once()
        reply = interaction.followup.send.call_args.args[0]
        assert "Could not add <@&302>" in reply
        assert "Could not DM" in reply

    asyncio.run(_run())


def test_promote_blocks_bots_and_non_mod_managers() -> None:
    async def _run() -> None:
        channel = _make_channel(502)
        guild = _make_guild(channels={502: channel})
        cfg = SimpleNamespace(mod_manager_role_ids=[900], mod_manager_user_ids=[])
        _, db, tree = _make_bot(guild_id=42, config=cfg)
        promote_cmd = tree.get_command("promote")
        role = _make_role(302, "Mod")

        # 1. Non-Mod-Manager rejected
        regular = _make_member(user_id=3001, name="normal_user")
        target = _make_member(user_id=2001, name="staff_member")
        unauth_ix = _make_interaction(guild=guild, user=regular, channel=channel)
        await promote_cmd.callback(unauth_ix, member=target, new_role=role, reason="Test")
        unauth_ix.response.send_message.assert_awaited_once()
        assert unauth_ix.response.send_message.call_args.kwargs["ephemeral"] is True
        assert "mod manager" in unauth_ix.response.send_message.call_args.args[0].lower()
        assert db.rank_changes == []

        # 2. Bot target rejected
        mm = _make_member(user_id=1001, name="mm", role_ids=[900])
        bot_target = _make_member(user_id=9999, name="SomeBot", bot=True)
        bot_ix = _make_interaction(guild=guild, user=mm, channel=channel)
        await promote_cmd.callback(bot_ix, member=bot_target, new_role=role, reason="Test")
        bot_ix.response.send_message.assert_awaited_once()
        assert "bot" in bot_ix.response.send_message.call_args.args[0].lower()
        assert db.rank_changes == []

    asyncio.run(_run())


# ----------------------------------------------------------------------
# /demote Command Tests
# ----------------------------------------------------------------------


def test_demote_updates_roles_persists_and_uses_infractions_channel() -> None:
    async def _run() -> None:
        promo_channel = _make_channel(501)
        infraction_channel = _make_channel(503)
        current_channel = _make_channel(502)
        guild = _make_guild(
            channels={501: promo_channel, 503: infraction_channel, 502: current_channel}
        )
        # Even when both channels are set, /demote logs to staff_infractions_channel_id
        cfg = SimpleNamespace(
            mod_manager_role_ids=[900],
            mod_manager_user_ids=[],
            staff_promotions_channel_id=501,
            staff_infractions_channel_id=503,
        )
        _, db, tree = _make_bot(guild_id=42, config=cfg)

        issuer = _make_member(user_id=1001, name="mm", role_ids=[900])
        target = _make_member(user_id=2002, name="senior_mod")
        old_role = _make_role(302, "Senior Mod")
        new_role = _make_role(301, "Junior Mod")
        interaction = _make_interaction(guild=guild, user=issuer, channel=current_channel)

        await tree.get_command("demote").callback(
            interaction,
            member=target,
            reason="Repeated guideline violations",
            old_role=old_role,
            new_role=new_role,
        )

        target.remove_roles.assert_awaited_once()
        assert target.remove_roles.call_args.args[0] == old_role
        target.add_roles.assert_awaited_once()
        assert target.add_roles.call_args.args[0] == new_role

        assert len(db.rank_changes) == 1
        rec = db.rank_changes[0]
        assert rec["change_type"] == "demotion"
        assert rec["old_role_id"] == 302
        assert rec["new_role_id"] == 301

        infraction_channel.send.assert_awaited_once()
        promo_channel.send.assert_not_awaited()
        current_channel.send.assert_not_awaited()
        sent_embed = infraction_channel.send.call_args.kwargs["embed"]
        assert sent_embed.colour == DEMOTION_COLOUR
        target.send.assert_awaited_once()

        reply = interaction.followup.send.call_args.args[0]
        assert "Case #1" in reply
        assert "https://discord.com/channels/42/503/9001" in reply

    asyncio.run(_run())


def test_demote_rejects_non_mod_manager() -> None:
    async def _run() -> None:
        channel = _make_channel(502)
        guild = _make_guild(channels={502: channel})
        cfg = SimpleNamespace(mod_manager_role_ids=[900], mod_manager_user_ids=[])
        _, db, tree = _make_bot(guild_id=42, config=cfg)

        regular = _make_member(user_id=3001, name="mod_only", role_ids=[700])
        target = _make_member(user_id=2002, name="staff_member")
        ix = _make_interaction(guild=guild, user=regular, channel=channel)

        await tree.get_command("demote").callback(ix, member=target, reason="Not allowed")

        ix.response.send_message.assert_awaited_once()
        assert ix.response.send_message.call_args.kwargs["ephemeral"] is True
        assert db.rank_changes == []

    asyncio.run(_run())


# ----------------------------------------------------------------------
# /infraction Group Tests (issue, history, void)
# ----------------------------------------------------------------------


def test_infraction_issue_persists_posts_dms_and_has_choices() -> None:
    async def _run() -> None:
        inf_channel = _make_channel(503)
        current_channel = _make_channel(502)
        guild = _make_guild(channels={503: inf_channel, 502: current_channel})
        cfg = SimpleNamespace(
            mod_manager_role_ids=[900],
            mod_manager_user_ids=[],
            staff_infractions_channel_id=503,
        )
        _, db, tree = _make_bot(guild_id=42, config=cfg)

        group: app_commands.Group = tree.get_command("infraction")
        assert group is not None
        assert group.guild_only is True

        issue_cmd = group.get_command("issue")
        assert issue_cmd is not None
        param = issue_cmd._params["infraction_type"]
        assert tuple(c.value for c in param.choices) == INFRACTION_TYPES

        issuer = _make_member(user_id=1001, name="mm", role_ids=[900])
        target = _make_member(user_id=2005, name="patrol_mod")
        interaction = _make_interaction(guild=guild, user=issuer, channel=current_channel)

        await issue_cmd.callback(
            interaction,
            member=target,
            infraction_type="Strike",
            reason="Failed to log moderation actions",
            notes="2nd occurrence this week",
        )

        assert len(db.infractions) == 1
        rec = db.infractions[0]
        assert rec["case_number"] == 1
        assert rec["action_type"] == "Strike"
        assert rec["reason"] == "Failed to log moderation actions"
        assert rec["notes"] == "2nd occurrence this week"

        inf_channel.send.assert_awaited_once()
        sent_embed = inf_channel.send.call_args.kwargs["embed"]
        assert sent_embed.colour == INFRACTION_COLOURS["Strike"]
        assert _field_map(sent_embed)["Notes"] == "2nd occurrence this week"

        target.send.assert_awaited_once()
        reply = interaction.followup.send.call_args.args[0]
        assert "Case #1" in reply
        assert "https://discord.com/channels/42/503/9001" in reply

    asyncio.run(_run())


def test_infraction_issue_rejects_non_mod_manager_and_bots() -> None:
    async def _run() -> None:
        channel = _make_channel(502)
        guild = _make_guild(channels={502: channel})
        cfg = SimpleNamespace(mod_manager_role_ids=[900], mod_manager_user_ids=[])
        _, db, tree = _make_bot(guild_id=42, config=cfg)
        issue_cmd = tree.get_command("infraction").get_command("issue")

        # Non-Mod-Manager
        regular = _make_member(user_id=3001, name="civilian")
        target = _make_member(user_id=2005, name="staff_member")
        ix1 = _make_interaction(guild=guild, user=regular, channel=channel)
        await issue_cmd.callback(ix1, member=target, infraction_type="Warning", reason="Test")
        ix1.response.send_message.assert_awaited_once()
        assert ix1.response.send_message.call_args.kwargs["ephemeral"] is True
        assert db.infractions == []

        # Bot target
        mm = _make_member(user_id=1001, name="mm", role_ids=[900])
        bot_user = _make_member(user_id=9999, name="BotUser", bot=True)
        ix2 = _make_interaction(guild=guild, user=mm, channel=channel)
        await issue_cmd.callback(ix2, member=bot_user, infraction_type="Notice", reason="Test")
        ix2.response.send_message.assert_awaited_once()
        assert "bot" in ix2.response.send_message.call_args.args[0].lower()
        assert db.infractions == []

    asyncio.run(_run())


def test_infraction_void_and_history_permissions_and_voided_badges() -> None:
    async def _run() -> None:
        channel = _make_channel(502)
        guild = _make_guild(channels={502: channel})
        cfg = SimpleNamespace(
            mod_manager_role_ids=[900],
            mod_manager_user_ids=[],
            mod_role_ids=[700],
            allowed_role_ids=[],
        )
        _, db, tree = _make_bot(guild_id=42, config=cfg)
        group = tree.get_command("infraction")
        void_cmd = group.get_command("void")
        history_cmd = group.get_command("history")

        # Seed infractions + rank changes in fake DB
        db.create_infraction(42, 2005, 1001, "Warning", "Late to briefing")
        db.create_infraction(42, 2005, 1001, "Strike", "Mistaken case")
        db.create_rank_change(42, 2005, 1001, "promotion", 301, 302, "Great work")
        db.create_rank_change(42, 2005, 1001, "demotion", 302, 301, "Step down")

        mm = _make_member(user_id=1001, name="mm", role_ids=[900])
        staff_mod = _make_member(user_id=1002, name="mod", role_ids=[700])
        target = _make_member(user_id=2005, name="patrol_mod")
        stranger = _make_member(user_id=4004, name="random_user")

        # 1. Non-Mod-Manager cannot void
        unauth_void_ix = _make_interaction(guild=guild, user=staff_mod, channel=channel)
        await void_cmd.callback(unauth_void_ix, case_number=2, reason="Nope")
        unauth_void_ix.response.send_message.assert_awaited_once()
        assert "mod manager" in unauth_void_ix.response.send_message.call_args.args[0].lower()
        assert db.infractions[1]["voided"] is False

        # 2. Mod Manager voids Case #2
        void_ix = _make_interaction(guild=guild, user=mm, channel=channel)
        await void_cmd.callback(void_ix, case_number=2, reason="Issued in error")
        void_ix.response.send_message.assert_awaited_once()
        void_msg = void_ix.response.send_message.call_args.args[0]
        assert "Case #2" in void_msg
        assert "Issued in error" in void_msg
        assert db.infractions[1]["voided"] is True

        # 3. Voiding already-voided or missing case returns clean error
        missing_ix = _make_interaction(guild=guild, user=mm, channel=channel)
        await void_cmd.callback(missing_ix, case_number=999)
        assert "not found" in missing_ix.response.send_message.call_args.args[0].lower()

        # 4. Stranger cannot view another member's history
        stranger_ix = _make_interaction(guild=guild, user=stranger, channel=channel)
        await history_cmd.callback(stranger_ix, member=target, include_voided=True)
        stranger_ix.response.send_message.assert_awaited_once()
        assert "embed" not in stranger_ix.response.send_message.call_args.kwargs
        assert "own staff record" in stranger_ix.response.send_message.call_args.args[0].lower()

        # 5. Target user CAN view their own history (with [VOIDED] badge + rank changes)
        self_ix = _make_interaction(guild=guild, user=target, channel=channel)
        await history_cmd.callback(self_ix, member=target, include_voided=True)
        self_embed: discord.Embed = self_ix.response.send_message.call_args.kwargs["embed"]
        fields = _field_map(self_embed)
        assert "[VOIDED]" in fields["Infractions (2)"]
        assert "Case #1" in fields["Infractions (2)"]
        assert "Case #2" in fields["Infractions (2)"]
        assert "Late to briefing" in fields["Infractions (2)"]
        assert "Promotion" in fields["Rank Changes (2)"]
        assert "Demotion" in fields["Rank Changes (2)"]
        assert "<@&301> → <@&302>" in fields["Rank Changes (2)"]

        # 6. Staff member CAN view target's history with include_voided=False
        staff_ix = _make_interaction(guild=guild, user=staff_mod, channel=channel)
        await history_cmd.callback(staff_ix, member=target, include_voided=False)
        staff_embed: discord.Embed = staff_ix.response.send_message.call_args.kwargs["embed"]
        staff_fields = _field_map(staff_embed)
        assert "Infractions (1)" in staff_fields
        assert "[VOIDED]" not in staff_fields["Infractions (1)"]
        assert "Case #1" in staff_fields["Infractions (1)"]

    asyncio.run(_run())


def test_real_discord_command_tree_registration_and_serialization() -> None:
    """Ensure /promote, /demote, and /infraction register and serialize cleanly on a real CommandTree."""
    client = discord.Client(intents=discord.Intents.none())
    tree = app_commands.CommandTree(client)
    bot = SimpleNamespace(
        db=FakeStaffDB(),
        tree=tree,
        config_store=FakeConfigStore(),
    )

    register_staff_management_commands(bot)  # type: ignore[arg-type]

    registered = {cmd.name: cmd for cmd in tree.get_commands()}
    assert set(registered.keys()) == {"promote", "demote", "infraction"}

    for cmd in registered.values():
        payload = cmd.to_dict(tree)
        assert payload["name"] == cmd.name

    infraction_payload = registered["infraction"].to_dict(tree)
    sub_names = {opt["name"] for opt in infraction_payload["options"]}
    assert sub_names == {"issue", "history", "void"}

