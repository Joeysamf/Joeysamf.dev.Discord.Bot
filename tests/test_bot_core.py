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
from erlc_bot.views import _format_schedule_line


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

        # 3. Verify prefix commands via on_message still work
        for content in (";h Hello prefix", ";:h Hello prefix"):
            bot.erlc.run_command.reset_mock()
            message = MagicMock(spec=discord.Message)
            message.author = _make_member([10])
            message.guild = SimpleNamespace(id=42)
            message.channel = SimpleNamespace(id=555)
            message.content = content
            message.add_reaction = AsyncMock()
            message.reply = AsyncMock()

            await bot.on_message(message)

            bot.erlc.run_command.assert_awaited_once_with(
                "auth-key", "srv-key", ":h Hello prefix"
            )
            message.add_reaction.assert_awaited_once_with("✅")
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
