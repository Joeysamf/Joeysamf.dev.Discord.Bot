from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import discord

from erlc_bot.config import ConfigStore, GuildConfig
from erlc_bot.mod_scenes import ModSceneManager


class FakeVoiceChannel:
    """Lightweight voice channel test double supporting voice_states and members."""

    def __init__(
        self,
        channel_id: int,
        name: str,
        guild: FakeGuild,
        *,
        category: Any = None,
        overwrites: dict[Any, Any] | None = None,
        bitrate: int = 64000,
        user_limit: int = 0,
        members: list[Any] | None = None,
        voice_states: dict[int, Any] | None = None,
    ) -> None:
        self.id = channel_id
        self.name = name
        self.guild = guild
        self.category = category
        self.overwrites = dict(overwrites) if overwrites else {}
        self.bitrate = bitrate
        self.user_limit = user_limit
        self.members: list[Any] = list(members) if members else []
        self.voice_states: dict[int, Any] = dict(voice_states) if voice_states else {}
        self.deleted = False
        self.delete = AsyncMock(side_effect=self._do_delete)

    async def _do_delete(self, *, reason: str | None = None) -> None:
        self.deleted = True
        self.guild.channels.pop(self.id, None)


class FakeGuild:
    """Lightweight guild test double managing cached channels and VC creation."""

    def __init__(self, guild_id: int = 42, *, next_channel_id: int = 2000) -> None:
        self.id = guild_id
        self.bitrate_limit = 96000
        self.channels: dict[int, FakeVoiceChannel] = {}
        self._next_channel_id = next_channel_id
        self.create_calls: list[tuple[str, dict[str, Any]]] = []
        self.create_delay: float = 0.0
        self.create_voice_channel = AsyncMock(side_effect=self._create_voice_channel)

    def add_channel(self, channel: FakeVoiceChannel) -> FakeVoiceChannel:
        self.channels[channel.id] = channel
        return channel

    def get_channel(self, channel_id: int) -> FakeVoiceChannel | None:
        return self.channels.get(channel_id)

    async def _create_voice_channel(
        self, name: str, **kwargs: Any
    ) -> FakeVoiceChannel:
        if self.create_delay > 0:
            await asyncio.sleep(self.create_delay)
        self.create_calls.append((name, kwargs))
        cid = self._next_channel_id
        self._next_channel_id += 1
        vc = FakeVoiceChannel(
            cid,
            name,
            self,
            category=kwargs.get("category"),
            overwrites=kwargs.get("overwrites"),
            bitrate=kwargs.get("bitrate", 64000),
            user_limit=kwargs.get("user_limit", 0),
        )
        self.channels[cid] = vc
        return vc


class FakeMember:
    """Lightweight member test double."""

    def __init__(
        self,
        member_id: int,
        guild: FakeGuild,
        *,
        name: str | None = None,
        bot: bool = False,
        channel: FakeVoiceChannel | None = None,
    ) -> None:
        self.id = member_id
        self.guild = guild
        self.name = name or f"User{member_id}"
        self.bot = bot
        self.voice: Any = SimpleNamespace(channel=channel) if channel is not None else None
        self.move_to = AsyncMock(side_effect=self._do_move_to)

    def __str__(self) -> str:
        return self.name

    async def _do_move_to(
        self, channel: FakeVoiceChannel | None, *, reason: str | None = None
    ) -> None:
        old_channel = self.voice.channel if self.voice is not None else None
        if old_channel is not None:
            if self in old_channel.members:
                old_channel.members.remove(self)
            old_channel.voice_states.pop(self.id, None)
        if channel is None:
            self.voice = None
        else:
            self.voice = SimpleNamespace(channel=channel)
            if self not in channel.members:
                channel.members.append(self)
            channel.voice_states[self.id] = self.voice


class FakeBot:
    """Minimal bot stub exposing config_store and get_guild."""

    def __init__(self, tmp_path: Path, guilds: list[FakeGuild]) -> None:
        self.config_store = ConfigStore(tmp_path / "guilds.json")
        self.config_store.save_async = AsyncMock(  # type: ignore[method-assign]
            wraps=self.config_store.save_async
        )
        self._guilds = {g.id: g for g in guilds}

    def get_guild(self, guild_id: int) -> FakeGuild | None:
        return self._guilds.get(guild_id)


def _http_exception(status: int = 400, message: str = "Bad Request") -> discord.HTTPException:
    resp = SimpleNamespace(status=status, reason=message)
    return discord.HTTPException(resp, {"code": 40032, "message": message})  # type: ignore[arg-type]


def _forbidden() -> discord.Forbidden:
    resp = SimpleNamespace(status=403, reason="Forbidden")
    return discord.Forbidden(resp, {"code": 50013, "message": "Missing Permissions"})  # type: ignore[arg-type]


def _not_found() -> discord.NotFound:
    resp = SimpleNamespace(status=404, reason="Not Found")
    return discord.NotFound(resp, {"code": 10003, "message": "Unknown Channel"})  # type: ignore[arg-type]


def _make_setup(
    tmp_path: Path,
    *,
    lobby_id: int = 1000,
    active_ids: list[int] | None = None,
) -> tuple[FakeBot, FakeGuild, FakeVoiceChannel, GuildConfig, ModSceneManager]:
    guild = FakeGuild(guild_id=42)
    category = SimpleNamespace(id=500, name="Moderation")
    overwrites = {discord.Object(id=1): discord.PermissionOverwrite(connect=True)}
    lobby = guild.add_channel(
        FakeVoiceChannel(
            lobby_id,
            "Create Mod Scene",
            guild,
            category=category,
            overwrites=overwrites,
            bitrate=96000,
            user_limit=6,
        )
    )
    bot = FakeBot(tmp_path, [guild])
    cfg = GuildConfig()
    setattr(cfg, "mod_scene_lobby_vc_id", lobby_id)
    setattr(cfg, "active_mod_scene_vc_ids", list(active_ids) if active_ids else [])
    bot.config_store.set(guild.id, cfg)
    manager = ModSceneManager(bot)  # type: ignore[arg-type]
    return bot, guild, lobby, cfg, manager


def test_first_join_creates_mod_scene_1_and_moves_user(tmp_path: Path) -> None:
    async def _run() -> None:
        bot, guild, lobby, cfg, manager = _make_setup(tmp_path)
        member = FakeMember(101, guild, channel=lobby)
        lobby.members.append(member)
        lobby.voice_states[member.id] = member.voice

        await manager.handle_voice_state_update(
            member,  # type: ignore[arg-type]
            SimpleNamespace(channel=None),  # type: ignore[arg-type]
            SimpleNamespace(channel=lobby),  # type: ignore[arg-type]
        )

        guild.create_voice_channel.assert_awaited_once()
        created_name, created_kwargs = guild.create_calls[0]
        assert created_name == "Mod Scene 1"
        assert created_kwargs["category"] is lobby.category
        assert created_kwargs["overwrites"] == lobby.overwrites
        assert created_kwargs["bitrate"] == 96000
        assert created_kwargs["user_limit"] == 6

        active_ids = getattr(cfg, "active_mod_scene_vc_ids")
        assert len(active_ids) == 1
        scene_1 = guild.get_channel(active_ids[0])
        assert scene_1 is not None
        assert scene_1.name == "Mod Scene 1"

        member.move_to.assert_awaited_once_with(
            scene_1, reason="Created temporary Mod Scene voice channel"
        )
        assert member.voice.channel is scene_1
        bot.config_store.save_async.assert_awaited()  # type: ignore[attr-defined]

    asyncio.run(_run())


def test_second_join_creates_mod_scene_2_and_reuses_1_after_delete(tmp_path: Path) -> None:
    async def _run() -> None:
        _, guild, lobby, cfg, manager = _make_setup(tmp_path)

        user1 = FakeMember(101, guild, channel=lobby)
        await manager.handle_voice_state_update(
            user1,  # type: ignore[arg-type]
            SimpleNamespace(channel=None),  # type: ignore[arg-type]
            SimpleNamespace(channel=lobby),  # type: ignore[arg-type]
        )

        user2 = FakeMember(102, guild, channel=lobby)
        await manager.handle_voice_state_update(
            user2,  # type: ignore[arg-type]
            SimpleNamespace(channel=None),  # type: ignore[arg-type]
            SimpleNamespace(channel=lobby),  # type: ignore[arg-type]
        )

        active_ids = getattr(cfg, "active_mod_scene_vc_ids")
        assert len(active_ids) == 2
        scene_1 = guild.get_channel(active_ids[0])
        scene_2 = guild.get_channel(active_ids[1])
        assert scene_1 is not None and scene_1.name == "Mod Scene 1"
        assert scene_2 is not None and scene_2.name == "Mod Scene 2"

        # User 1 leaves Mod Scene 1 -> channel is empty -> deleted, freeing number 1
        scene_1.members.clear()
        scene_1.voice_states.clear()
        user1.voice = None
        await manager.handle_voice_state_update(
            user1,  # type: ignore[arg-type]
            SimpleNamespace(channel=scene_1),  # type: ignore[arg-type]
            SimpleNamespace(channel=None),  # type: ignore[arg-type]
        )

        scene_1.delete.assert_awaited_once_with(
            reason="Temporary Mod Scene voice channel is empty"
        )
        assert active_ids == [scene_2.id]
        assert guild.get_channel(scene_1.id) is None

        # User 3 joins lobby while Mod Scene 2 is still active -> reuses Mod Scene 1
        user3 = FakeMember(103, guild, channel=lobby)
        await manager.handle_voice_state_update(
            user3,  # type: ignore[arg-type]
            SimpleNamespace(channel=None),  # type: ignore[arg-type]
            SimpleNamespace(channel=lobby),  # type: ignore[arg-type]
        )

        assert len(active_ids) == 2
        reused_scene_1 = guild.get_channel(active_ids[1])
        assert reused_scene_1 is not None
        assert reused_scene_1.name == "Mod Scene 1"
        assert user3.voice.channel is reused_scene_1

    asyncio.run(_run())


def test_concurrent_joins_do_not_race_on_scene_number(tmp_path: Path) -> None:
    async def _run() -> None:
        _, guild, lobby, cfg, manager = _make_setup(tmp_path)
        guild.create_delay = 0.02

        user1 = FakeMember(101, guild, channel=lobby)
        user2 = FakeMember(102, guild, channel=lobby)

        await asyncio.gather(
            manager.handle_voice_state_update(
                user1,  # type: ignore[arg-type]
                SimpleNamespace(channel=None),  # type: ignore[arg-type]
                SimpleNamespace(channel=lobby),  # type: ignore[arg-type]
            ),
            manager.handle_voice_state_update(
                user2,  # type: ignore[arg-type]
                SimpleNamespace(channel=None),  # type: ignore[arg-type]
                SimpleNamespace(channel=lobby),  # type: ignore[arg-type]
            ),
        )

        active_ids = getattr(cfg, "active_mod_scene_vc_ids")
        assert len(active_ids) == 2
        names = {guild.get_channel(cid).name for cid in active_ids}  # type: ignore[union-attr]
        assert names == {"Mod Scene 1", "Mod Scene 2"}

    asyncio.run(_run())


def test_non_empty_channel_not_deleted_when_one_of_two_users_leaves(tmp_path: Path) -> None:
    async def _run() -> None:
        _, guild, _, cfg, manager = _make_setup(tmp_path)
        user1 = FakeMember(101, guild)
        user2 = FakeMember(102, guild)
        scene_1 = guild.add_channel(
            FakeVoiceChannel(
                2001,
                "Mod Scene 1",
                guild,
                members=[user1],
                voice_states={user1.id: SimpleNamespace(channel=None)},
            )
        )
        setattr(cfg, "active_mod_scene_vc_ids", [scene_1.id])

        # User 2 leaves while User 1 is still present
        await manager.handle_voice_state_update(
            user2,  # type: ignore[arg-type]
            SimpleNamespace(channel=scene_1),  # type: ignore[arg-type]
            SimpleNamespace(channel=None),  # type: ignore[arg-type]
        )

        scene_1.delete.assert_not_awaited()
        assert getattr(cfg, "active_mod_scene_vc_ids") == [scene_1.id]

        # Even if members cache is empty (no Members intent), voice_states keeps it alive
        scene_1.members.clear()
        await manager.handle_voice_state_update(
            user2,  # type: ignore[arg-type]
            SimpleNamespace(channel=scene_1),  # type: ignore[arg-type]
            SimpleNamespace(channel=None),  # type: ignore[arg-type]
        )
        scene_1.delete.assert_not_awaited()

        # Once voice_states is also empty, leaving deletes the VC
        scene_1.voice_states.clear()
        await manager.handle_voice_state_update(
            user1,  # type: ignore[arg-type]
            SimpleNamespace(channel=scene_1),  # type: ignore[arg-type]
            SimpleNamespace(channel=None),  # type: ignore[arg-type]
        )
        scene_1.delete.assert_awaited_once()
        assert getattr(cfg, "active_mod_scene_vc_ids") == []

    asyncio.run(_run())


def test_failed_move_to_cleans_up_newly_created_vc(tmp_path: Path) -> None:
    async def _run() -> None:
        _, guild, lobby, cfg, manager = _make_setup(tmp_path)
        member = FakeMember(101, guild, channel=lobby)
        member.move_to = AsyncMock(side_effect=_http_exception(400, "Target user not in voice"))

        await manager.handle_voice_state_update(
            member,  # type: ignore[arg-type]
            SimpleNamespace(channel=None),  # type: ignore[arg-type]
            SimpleNamespace(channel=lobby),  # type: ignore[arg-type]
        )

        guild.create_voice_channel.assert_awaited_once()
        member.move_to.assert_awaited_once()
        assert getattr(cfg, "active_mod_scene_vc_ids") == []
        # Only the lobby remains in the guild
        assert list(guild.channels.keys()) == [lobby.id]

    asyncio.run(_run())


def test_disconnect_during_move_cleans_up_empty_new_vc(tmp_path: Path) -> None:
    async def _run() -> None:
        _, guild, lobby, cfg, manager = _make_setup(tmp_path)
        member = FakeMember(101, guild, channel=lobby)

        async def _disconnect_on_move(
            channel: FakeVoiceChannel | None, *, reason: str | None = None
        ) -> None:
            member.voice = None

        member.move_to = AsyncMock(side_effect=_disconnect_on_move)

        await manager.handle_voice_state_update(
            member,  # type: ignore[arg-type]
            SimpleNamespace(channel=None),  # type: ignore[arg-type]
            SimpleNamespace(channel=lobby),  # type: ignore[arg-type]
        )

        assert getattr(cfg, "active_mod_scene_vc_ids") == []
        assert list(guild.channels.keys()) == [lobby.id]

    asyncio.run(_run())


def test_move_from_tracked_scene_directly_to_lobby_cleans_old_and_creates_new(
    tmp_path: Path,
) -> None:
    async def _run() -> None:
        _, guild, lobby, cfg, manager = _make_setup(tmp_path)
        old_scene = guild.add_channel(FakeVoiceChannel(2001, "Mod Scene 1", guild))
        setattr(cfg, "active_mod_scene_vc_ids", [old_scene.id])

        member = FakeMember(101, guild, channel=lobby)
        await manager.handle_voice_state_update(
            member,  # type: ignore[arg-type]
            SimpleNamespace(channel=old_scene),  # type: ignore[arg-type]
            SimpleNamespace(channel=lobby),  # type: ignore[arg-type]
        )

        old_scene.delete.assert_awaited_once_with(
            reason="Temporary Mod Scene voice channel is empty"
        )
        active_ids = getattr(cfg, "active_mod_scene_vc_ids")
        assert len(active_ids) == 1
        assert active_ids[0] != old_scene.id
        new_scene = guild.get_channel(active_ids[0])
        assert new_scene is not None
        assert new_scene.name == "Mod Scene 1"
        assert member.voice.channel is new_scene

    asyncio.run(_run())


def test_bots_ignored_on_lobby_join_but_empty_cleanup_still_runs(tmp_path: Path) -> None:
    async def _run() -> None:
        _, guild, lobby, cfg, manager = _make_setup(tmp_path)
        old_scene = guild.add_channel(FakeVoiceChannel(2001, "Mod Scene 1", guild))
        setattr(cfg, "active_mod_scene_vc_ids", [old_scene.id])

        bot_member = FakeMember(999, guild, name="MusicBot", bot=True, channel=lobby)
        await manager.handle_voice_state_update(
            bot_member,  # type: ignore[arg-type]
            SimpleNamespace(channel=old_scene),  # type: ignore[arg-type]
            SimpleNamespace(channel=lobby),  # type: ignore[arg-type]
        )

        # Old empty scene is deleted, but no new scene is created for the bot
        old_scene.delete.assert_awaited_once()
        guild.create_voice_channel.assert_not_awaited()
        assert getattr(cfg, "active_mod_scene_vc_ids") == []

    asyncio.run(_run())


def test_create_voice_channel_forbidden_handled_gracefully(tmp_path: Path) -> None:
    async def _run() -> None:
        _, guild, lobby, cfg, manager = _make_setup(tmp_path)
        guild.create_voice_channel = AsyncMock(side_effect=_forbidden())
        member = FakeMember(101, guild, channel=lobby)

        await manager.handle_voice_state_update(
            member,  # type: ignore[arg-type]
            SimpleNamespace(channel=None),  # type: ignore[arg-type]
            SimpleNamespace(channel=lobby),  # type: ignore[arg-type]
        )

        member.move_to.assert_not_awaited()
        assert getattr(cfg, "active_mod_scene_vc_ids") == []

    asyncio.run(_run())


def test_startup_cleanup_empty_scenes_deletes_orphans_and_prunes_missing(
    tmp_path: Path,
) -> None:
    async def _run() -> None:
        bot, guild, _, cfg, manager = _make_setup(tmp_path)
        empty_orphan = guild.add_channel(FakeVoiceChannel(2001, "Mod Scene 1", guild))
        occupied = guild.add_channel(
            FakeVoiceChannel(
                2002,
                "Mod Scene 2",
                guild,
                members=[FakeMember(101, guild)],
            )
        )
        already_gone = guild.add_channel(FakeVoiceChannel(2003, "Mod Scene 3", guild))
        already_gone.delete = AsyncMock(side_effect=_not_found())
        missing_id = 9999

        setattr(
            cfg,
            "active_mod_scene_vc_ids",
            [empty_orphan.id, occupied.id, already_gone.id, missing_id],
        )

        await manager.cleanup_empty_scenes()

        empty_orphan.delete.assert_awaited_once_with(
            reason="Temporary Mod Scene voice channel is empty"
        )
        occupied.delete.assert_not_awaited()
        already_gone.delete.assert_awaited_once()
        assert getattr(cfg, "active_mod_scene_vc_ids") == [occupied.id]
        bot.config_store.save_async.assert_awaited()  # type: ignore[attr-defined]

    asyncio.run(_run())


def test_stale_ids_pruned_on_join_and_number_reused(tmp_path: Path) -> None:
    async def _run() -> None:
        _, guild, lobby, cfg, manager = _make_setup(tmp_path)
        scene_2 = guild.add_channel(FakeVoiceChannel(2002, "Mod Scene 2", guild))
        # 9999 was manually deleted in Discord (not in guild.channels)
        setattr(cfg, "active_mod_scene_vc_ids", [9999, scene_2.id])

        member = FakeMember(101, guild, channel=lobby)
        await manager.handle_voice_state_update(
            member,  # type: ignore[arg-type]
            SimpleNamespace(channel=None),  # type: ignore[arg-type]
            SimpleNamespace(channel=lobby),  # type: ignore[arg-type]
        )

        active_ids = getattr(cfg, "active_mod_scene_vc_ids")
        assert 9999 not in active_ids
        assert len(active_ids) == 2
        assert active_ids[0] == scene_2.id
        created = guild.get_channel(active_ids[1])
        assert created is not None
        assert created.name == "Mod Scene 1"

    asyncio.run(_run())


def test_defensive_when_config_lacks_mod_scene_attributes(tmp_path: Path) -> None:
    async def _run() -> None:
        guild = FakeGuild(guild_id=42)
        lobby = guild.add_channel(FakeVoiceChannel(1000, "Create Mod Scene", guild))
        bot = FakeBot(tmp_path, [guild])
        cfg = GuildConfig()
        bot.config_store.set(guild.id, cfg)
        manager = ModSceneManager(bot)  # type: ignore[arg-type]

        member = FakeMember(101, guild, channel=lobby)
        await manager.handle_voice_state_update(
            member,  # type: ignore[arg-type]
            SimpleNamespace(channel=None),  # type: ignore[arg-type]
            SimpleNamespace(channel=lobby),  # type: ignore[arg-type]
        )
        await manager.cleanup_empty_scenes()

        guild.create_voice_channel.assert_not_awaited()

    asyncio.run(_run())
