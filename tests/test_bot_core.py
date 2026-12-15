import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord

try:
    from cryptography.fernet import Fernet
except ImportError:  # pragma: no cover
    Fernet = None  # type: ignore[assignment]

from erlc_bot.config import ConfigStore, GuildConfig, SecretCipher
from erlc_bot.erlc_api import ErlcClient
from erlc_bot.main import ErlcBot, normalize_erlc_command
from erlc_bot.views import ServerStatusView, _format_schedule_line


def test_secret_cipher_roundtrip(tmp_path: Path) -> None:
    if Fernet is None:
        return
    key = Fernet.generate_key().decode("utf-8")
    cipher = SecretCipher(key)
    store = ConfigStore(tmp_path / "guilds.json", cipher=cipher)

    cfg = GuildConfig(
        allowed_role_ids=[123],
        server_key="secret-server-key",
        authorization="secret-auth-token",
    )
    store.set(999, cfg)

    raw_disk = (tmp_path / "guilds.json").read_text(encoding="utf-8")
    assert "secret-server-key" not in raw_disk
    assert "secret-auth-token" not in raw_disk
    assert "enc:v1:" in raw_disk

    reloaded = ConfigStore(tmp_path / "guilds.json", cipher=cipher)
    loaded_cfg = reloaded.get(999)
    assert loaded_cfg is not None
    assert loaded_cfg.server_key == "secret-server-key"
    assert loaded_cfg.authorization == "secret-auth-token"


def test_schedule_line_formatting() -> None:
    formatted = _format_schedule_line("Monday - Friday: 3:00 PM ~ 4:00 PM")
    assert formatted == "> **Monday - Friday:** `3:00 PM` ~ `4:00 PM`"


def test_server_status_view_uses_60_player_cap() -> None:
    async def _run() -> None:
        cfg = GuildConfig()
        view_40 = ServerStatusView(
            {"Name": "Test Server", "CurrentPlayers": 0, "MaxPlayers": 40},
            "Owner",
            cfg,
        )
        labels_40 = [
            item.accessory.label
            for item in view_40.walk_children()
            if isinstance(item, discord.ui.Section)
            and isinstance(item.accessory, discord.ui.Button)
        ]
        assert "0 / 60 Players" in labels_40

        view_80 = ServerStatusView(
            {"Name": "Test Server", "CurrentPlayers": 12, "MaxPlayers": 80},
            "Owner",
            cfg,
        )
        labels_80 = [
            item.accessory.label
            for item in view_80.walk_children()
            if isinstance(item, discord.ui.Section)
            and isinstance(item.accessory, discord.ui.Button)
        ]
        assert "12 / 80 Players" in labels_80

    asyncio.run(_run())


def test_rate_limit_cooldown() -> None:
    client = ErlcClient()
    cred = ("auth", "key")
    assert client._check_cooldown(cred) == 0.0


def test_normalize_erlc_command() -> None:
    assert normalize_erlc_command(";h Welcome!") == ":h Welcome!"
    assert normalize_erlc_command(":h Welcome!") == ":h Welcome!"
    assert normalize_erlc_command(";:h Welcome!") == ":h Welcome!"
    assert normalize_erlc_command("; h Welcome!") == ":h Welcome!"
    assert normalize_erlc_command(": h Welcome!") == ":h Welcome!"
    assert normalize_erlc_command("h Welcome!") == ":h Welcome!"
    assert normalize_erlc_command(";kick Player1 Reason: RDM") == ":kick Player1 Reason: RDM"
    assert normalize_erlc_command("") is None
    assert normalize_erlc_command("   ") is None
    assert normalize_erlc_command(";") is None
    assert normalize_erlc_command(":") is None
    assert normalize_erlc_command(";: ") is None


def _make_member(role_ids: list[int], *, manage_guild: bool = False) -> discord.Member:
    member = MagicMock(spec=discord.Member)
    member.id = 12345
    member.mention = "<@12345>"
    member.__str__ = MagicMock(return_value="ModUser")
    member.bot = False
    member.guild_permissions = SimpleNamespace(manage_guild=manage_guild)
    member.roles = [SimpleNamespace(id=rid) for rid in role_ids]
    return member


def test_slash_and_prefix_commands_both_work(tmp_path: Path) -> None:
    async def _run() -> None:
        bot = ErlcBot(config_path=tmp_path / "guilds.json")
        bot._register_app_commands()
        bot.config_store.set(
            42,
            GuildConfig(
                allowed_role_ids=[10],
                server_key="srv-key",
                authorization="auth-key",
                command_channel_ids=[555],
            ),
        )
        bot.erlc.run_command = AsyncMock(return_value=(True, ""))  # type: ignore[method-assign]

        # 1. Verify /command is registered and runs commands with ;, :, or no prefix
        cmd = bot.tree.get_command("command")
        assert cmd is not None

        for raw_input in (";h Hello world", ":h Hello world", ";:h Hello world", "h Hello world"):
            bot.erlc.run_command.reset_mock()
            interaction = MagicMock(spec=discord.Interaction)
            interaction.guild = SimpleNamespace(id=42)
            interaction.channel = SimpleNamespace(id=555)
            interaction.user = _make_member([10])
            interaction.response = SimpleNamespace(
                send_message=AsyncMock(),
                defer=AsyncMock(),
            )
            interaction.edit_original_response = AsyncMock()

            await cmd.callback(interaction, raw_input)

            bot.erlc.run_command.assert_awaited_once_with("auth-key", "srv-key", ":h Hello world")
            interaction.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
            interaction.edit_original_response.assert_awaited_once_with(
                content="✅ Ran command: `:h Hello world`"
            )

        # 2. Verify /command enforces channel restriction, auth, and empty input
        wrong_channel = MagicMock(spec=discord.Interaction)
        wrong_channel.guild = SimpleNamespace(id=42)
        wrong_channel.channel = SimpleNamespace(id=999)
        wrong_channel.user = _make_member([10])
        wrong_channel.response = SimpleNamespace(send_message=AsyncMock(), defer=AsyncMock())
        await cmd.callback(wrong_channel, ";h Hi")
        wrong_channel.response.send_message.assert_awaited_once()
        assert "configured command channels" in wrong_channel.response.send_message.call_args.args[0]

        unauthorized = MagicMock(spec=discord.Interaction)
        unauthorized.guild = SimpleNamespace(id=42)
        unauthorized.channel = SimpleNamespace(id=555)
        unauthorized.user = _make_member([99])
        unauthorized.response = SimpleNamespace(send_message=AsyncMock(), defer=AsyncMock())
        await cmd.callback(unauthorized, ";h Hi")
        unauthorized.response.send_message.assert_awaited_once()
        assert "not authorized" in unauthorized.response.send_message.call_args.args[0]

        empty_cmd = MagicMock(spec=discord.Interaction)
        empty_cmd.guild = SimpleNamespace(id=42)
        empty_cmd.channel = SimpleNamespace(id=555)
        empty_cmd.user = _make_member([10])
        empty_cmd.response = SimpleNamespace(send_message=AsyncMock(), defer=AsyncMock())
        await cmd.callback(empty_cmd, ";:")
        empty_cmd.response.send_message.assert_awaited_once()
        assert "valid command" in empty_cmd.response.send_message.call_args.args[0]

        # 3. Verify prefix commands via on_message react with 👍 and auto-delete
        bot.command_delete_delay = 0
        for content in (";h Hello prefix", ";:h Hello prefix"):
            bot.erlc.run_command.reset_mock()
            message = MagicMock(spec=discord.Message)
            message.author = _make_member([10])
            message.guild = SimpleNamespace(id=42)
            message.channel = SimpleNamespace(id=555)
            message.content = content
            message.add_reaction = AsyncMock()
            message.delete = AsyncMock()
            message.reply = AsyncMock()

            await bot.on_message(message)
            if bot._background_tasks:
                await asyncio.gather(*list(bot._background_tasks))

            bot.erlc.run_command.assert_awaited_once_with(
                "auth-key", "srv-key", ":h Hello prefix"
            )
            message.add_reaction.assert_awaited_once_with("👍")
            message.delete.assert_awaited_once()
            message.reply.assert_not_awaited()

        await bot.close()

    asyncio.run(_run())


def test_on_message_handles_missing_reply_permissions(tmp_path: Path) -> None:
    def _forbidden() -> discord.Forbidden:
        resp = SimpleNamespace(status=403, reason="Forbidden")
        return discord.Forbidden(resp, {"code": 50013, "message": "Missing Permissions"})  # type: ignore[arg-type]

    async def _run() -> None:
        bot = ErlcBot(config_path=tmp_path / "guilds.json")
        bot.config_store.set(
            42,
            GuildConfig(
                allowed_role_ids=[10],
                server_key="srv-key",
                authorization="auth-key",
            ),
        )
        bot.erlc.run_command = AsyncMock(return_value=(False, "ER:LC server is offline."))  # type: ignore[method-assign]

        # 1. Reply fails with Forbidden -> falls back to channel.send
        msg = MagicMock(spec=discord.Message)
        msg.author = _make_member([10])
        msg.guild = SimpleNamespace(id=42)
        msg.channel = SimpleNamespace(id=555, send=AsyncMock())
        msg.content = ";h Test"
        msg.reply = AsyncMock(side_effect=_forbidden())

        await bot.on_message(msg)
        msg.reply.assert_awaited_once_with("ER:LC server is offline.", delete_after=10)
        msg.channel.send.assert_awaited_once_with("ER:LC server is offline.", delete_after=10)

        # 2. Both reply and channel.send fail with Forbidden -> swallowed cleanly without raising
        msg2 = MagicMock(spec=discord.Message)
        msg2.author = _make_member([10])
        msg2.guild = SimpleNamespace(id=42)
        msg2.channel = SimpleNamespace(id=555, send=AsyncMock(side_effect=_forbidden()))
        msg2.content = ";h Test"
        msg2.reply = AsyncMock(side_effect=_forbidden())

        await bot.on_message(msg2)
        msg2.reply.assert_awaited_once()
        msg2.channel.send.assert_awaited_once()

        await bot.close()

    asyncio.run(_run())


def test_command_log_channel_and_purge(tmp_path: Path) -> None:
    async def _run() -> None:
        bot = ErlcBot(config_path=tmp_path / "guilds.json")
        bot._register_app_commands()
        bot.command_delete_delay = 0

        cfg = GuildConfig(
            allowed_role_ids=[10],
            server_key="srv-key",
            authorization="auth-key",
            log_channel_id=777,
        )
        bot.config_store.set(42, cfg)

        # Verify log_channel_id persists on disk
        reloaded = ConfigStore(tmp_path / "guilds.json").get(42)
        assert reloaded is not None
        assert reloaded.log_channel_id == 777

        bot.erlc.run_command = AsyncMock(return_value=(True, ""))  # type: ignore[method-assign]
        log_channel = SimpleNamespace(id=777, send=AsyncMock())
        guild = SimpleNamespace(
            id=42,
            me=None,
            get_channel=lambda cid: log_channel if cid == 777 else None,
        )

        # 1. Prefix command logs embed to designated log channel
        msg = MagicMock(spec=discord.Message)
        msg.author = _make_member([10])
        msg.guild = guild
        msg.channel = SimpleNamespace(id=555)
        msg.content = ";h Welcome everyone"
        msg.add_reaction = AsyncMock()
        msg.delete = AsyncMock()
        msg.reply = AsyncMock()

        await bot.on_message(msg)
        if bot._background_tasks:
            await asyncio.gather(*list(bot._background_tasks))

        msg.add_reaction.assert_awaited_once_with("👍")
        msg.delete.assert_awaited_once()
        log_channel.send.assert_awaited_once()
        sent_embed = log_channel.send.call_args.kwargs["embed"]
        assert isinstance(sent_embed, discord.Embed)
        field_map = {f.name: f.value for f in sent_embed.fields}
        assert "<@12345>" in field_map["User"]
        assert field_map["Command"] == "`:h Welcome everyone`"
        assert "<t:" in field_map["Timestamp"]

        # 2. /command also posts to the designated log channel
        log_channel.send.reset_mock()
        cmd = bot.tree.get_command("command")
        assert cmd is not None
        cmd_interaction = MagicMock(spec=discord.Interaction)
        cmd_interaction.guild = guild
        cmd_interaction.channel = SimpleNamespace(id=555)
        cmd_interaction.user = _make_member([10])
        cmd_interaction.response = SimpleNamespace(send_message=AsyncMock(), defer=AsyncMock())
        cmd_interaction.edit_original_response = AsyncMock()

        await cmd.callback(cmd_interaction, ";m Server event starting!")
        log_channel.send.assert_awaited_once()
        slash_embed = log_channel.send.call_args.kwargs["embed"]
        assert any(f.value == "`:m Server event starting!`" for f in slash_embed.fields)

        # 3. /purge allows mods and blocks unauthorized users
        purge_cmd = bot.tree.get_command("purge")
        assert purge_cmd is not None

        unauth_purge = MagicMock(spec=discord.Interaction)
        unauth_purge.guild = guild
        unauth_purge.channel = SimpleNamespace(id=555, purge=AsyncMock())
        unauth_purge.user = _make_member([99])
        unauth_purge.response = SimpleNamespace(send_message=AsyncMock(), defer=AsyncMock())
        await purge_cmd.callback(unauth_purge, 10)
        unauth_purge.response.send_message.assert_awaited_once()
        assert "not authorized" in unauth_purge.response.send_message.call_args.args[0]
        unauth_purge.channel.purge.assert_not_awaited()

        fake_deleted = [object()] * 10
        mod_channel = SimpleNamespace(id=555, purge=AsyncMock(return_value=fake_deleted))
        mod_purge = MagicMock(spec=discord.Interaction)
        mod_purge.guild = guild
        mod_purge.channel = mod_channel
        mod_purge.user = _make_member([10])
        mod_purge.response = SimpleNamespace(send_message=AsyncMock(), defer=AsyncMock())
        mod_purge.edit_original_response = AsyncMock()

        await purge_cmd.callback(mod_purge, 10)
        mod_purge.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
        mod_channel.purge.assert_awaited_once_with(limit=10)
        mod_purge.edit_original_response.assert_awaited_once_with(
            content="🗑️ Purged **10** messages."
        )

        await bot.close()

    asyncio.run(_run())
