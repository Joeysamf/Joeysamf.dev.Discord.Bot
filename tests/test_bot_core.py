import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

try:
    from cryptography.fernet import Fernet
except ImportError:  # pragma: no cover
    Fernet = None  # type: ignore[assignment]

from erlc_bot.config import ConfigStore, GuildConfig, SecretCipher
from erlc_bot.erlc_api import ErlcClient
from erlc_bot.feedback import SpamReportButton
from erlc_bot.main import ErlcBot, normalize_erlc_command
from erlc_bot.mod_scenes import ModSceneManager
from erlc_bot.tickets import TICKET_DYNAMIC_ITEMS
from erlc_bot.views import (
    CustomizeHubView,
    CustomizeTicketsModal,
    ServerStatusView,
    SetupExtraChannelsView,
    SetupWizardView,
    VoteButton,
    _format_schedule_line,
)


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


def test_guild_config_new_fields_roundtrip_and_backward_compat(tmp_path: Path) -> None:
    # 1. Backward compatibility with legacy guilds.json lacking new fields
    legacy_data = {
        "allowed_role_ids": [10],
        "server_key": "k",
        "authorization": "a",
        "status_channel_id": 100,
    }
    legacy_cfg = GuildConfig.from_dict(legacy_data)
    assert legacy_cfg.feedback_channel_id is None
    assert legacy_cfg.ticket_category_id is None
    assert legacy_cfg.ticket_banner_url is None
    assert legacy_cfg.ticket_logo_url is None
    assert legacy_cfg.mod_scene_lobby_vc_id is None
    assert legacy_cfg.active_mod_scene_vc_ids == []
    serialized_legacy = legacy_cfg.to_dict()
    assert "feedback_channel_id" not in serialized_legacy
    assert "active_mod_scene_vc_ids" not in serialized_legacy

    # 2. Full round-trip via ConfigStore with all new fields populated
    store = ConfigStore(tmp_path / "guilds.json")
    cfg = GuildConfig(
        allowed_role_ids=[10, 20],
        server_key="srv-key",
        authorization="auth-key",
        feedback_channel_id=101,
        ticket_category_id=202,
        ticket_banner_url="https://example.com/banner.png",
        ticket_logo_url="https://example.com/logo.png",
        mod_scene_lobby_vc_id=303,
        active_mod_scene_vc_ids=[401, 402],
    )
    store.set(42, cfg)

    reloaded = ConfigStore(tmp_path / "guilds.json").get(42)
    assert reloaded is not None
    assert reloaded.feedback_channel_id == 101
    assert reloaded.ticket_category_id == 202
    assert reloaded.ticket_banner_url == "https://example.com/banner.png"
    assert reloaded.ticket_logo_url == "https://example.com/logo.png"
    assert reloaded.mod_scene_lobby_vc_id == 303
    assert reloaded.active_mod_scene_vc_ids == [401, 402]


def test_setup_extra_channels_and_customize_tickets(tmp_path: Path) -> None:
    async def _run() -> None:
        bot = ErlcBot(config_path=tmp_path / "guilds.json")
        bot.erlc.validate_credentials = AsyncMock(  # type: ignore[method-assign]
            return_value=(True, {"Name": "Test RP", "JoinKey": "TEST1"})
        )
        bot.update_guild_status = AsyncMock()  # type: ignore[method-assign]

        status_ch = MagicMock(spec=discord.TextChannel)
        status_ch.id = 100
        status_ch.mention = "<#100>"
        status_ch.permissions_for = MagicMock(
            return_value=SimpleNamespace(
                view_channel=True, send_messages=True, embed_links=True
            )
        )
        cat_ch = SimpleNamespace(id=202, name="Support Tickets")
        channels = {100: status_ch, 202: cat_ch}

        guild = MagicMock(spec=discord.Guild)
        guild.id = 42
        guild.me = MagicMock(spec=discord.Member)
        guild.get_channel = MagicMock(side_effect=lambda cid: channels.get(cid))

        # 1. First-time setup: open extra channels, select values, save to wizard, finish_setup
        wizard = SetupWizardView(bot, guild, author_id=7, existing=None)
        wizard.selected_role_ids = [10]
        wizard.selected_channel_id = 100

        open_extra_ix = MagicMock(spec=discord.Interaction)
        open_extra_ix.response = SimpleNamespace(edit_message=AsyncMock())
        await wizard.open_extra_channels.callback(open_extra_ix)
        open_extra_ix.response.edit_message.assert_awaited_once()
        extra_view = open_extra_ix.response.edit_message.call_args.kwargs["view"]
        assert isinstance(extra_view, SetupExtraChannelsView)

        # Simulate selecting feedback channel, mod scene lobby VC, and ticket category
        wizard.selected_feedback_channel_id = 101
        wizard.selected_mod_scene_lobby_vc_id = 303
        wizard.selected_ticket_category_id = 202

        save_extra_ix = MagicMock(spec=discord.Interaction)
        save_extra_ix.response = SimpleNamespace(edit_message=AsyncMock())
        await extra_view.save_extra_channels.callback(save_extra_ix)
        save_extra_ix.response.edit_message.assert_awaited_once()
        assert save_extra_ix.response.edit_message.call_args.kwargs["view"] is wizard

        finish_ix = MagicMock(spec=discord.Interaction)
        finish_ix.response = SimpleNamespace(defer=AsyncMock(), send_message=AsyncMock())
        finish_ix.followup = SimpleNamespace(send=AsyncMock())
        await wizard.finish_setup(finish_ix, "srv-key", "auth-key")

        saved_cfg = bot.config_store.get(42)
        assert saved_cfg is not None
        assert saved_cfg.feedback_channel_id == 101
        assert saved_cfg.mod_scene_lobby_vc_id == 303
        assert saved_cfg.ticket_category_id == 202
        confirm_msg = finish_ix.followup.send.call_args.args[0]
        assert "<#101>" in confirm_msg
        assert "<#303>" in confirm_msg
        assert "<#202>" in confirm_msg

        # 2. Existing config: Save Extra Channels persists immediately without finish_setup
        wizard2 = SetupWizardView(bot, guild, author_id=7, existing=saved_cfg)
        extra_view2 = SetupExtraChannelsView(wizard2)
        wizard2.selected_feedback_channel_id = 555
        wizard2.selected_mod_scene_lobby_vc_id = 666
        wizard2.selected_ticket_category_id = 777

        save_existing_ix = MagicMock(spec=discord.Interaction)
        save_existing_ix.response = SimpleNamespace(edit_message=AsyncMock())
        await extra_view2.save_extra_channels.callback(save_existing_ix)
        reloaded = ConfigStore(tmp_path / "guilds.json").get(42)
        assert reloaded is not None
        assert reloaded.feedback_channel_id == 555
        assert reloaded.mod_scene_lobby_vc_id == 666
        assert reloaded.ticket_category_id == 777

        # 3. CustomizeHubView has Ticket Banner & Bottom Logo button opening CustomizeTicketsModal
        hub = CustomizeHubView(bot, 42, author_id=7, config=saved_cfg)
        btn_ix = MagicMock(spec=discord.Interaction)
        btn_ix.response = SimpleNamespace(send_modal=AsyncMock())
        await hub.edit_tickets.callback(btn_ix)
        btn_ix.response.send_modal.assert_awaited_once()
        modal = btn_ix.response.send_modal.call_args.args[0]
        assert isinstance(modal, CustomizeTicketsModal)

        # Invalid URL rejected
        modal.ticket_banner_url._value = "ftp://not-http.example/img.png"
        modal.ticket_logo_url._value = "https://example.com/logo.png"
        bad_ix = MagicMock(spec=discord.Interaction)
        bad_ix.response = SimpleNamespace(send_message=AsyncMock())
        await modal.on_submit(bad_ix)
        bad_ix.response.send_message.assert_awaited_once()
        assert "valid `http://` or `https://` URL" in bad_ix.response.send_message.call_args.args[0]

        # Valid URLs saved to config and disk and trigger embed refresh
        bot.refresh_guild_embeds = AsyncMock()  # type: ignore[method-assign]
        modal.ticket_banner_url._value = "https://example.com/ticket-banner.png"
        modal.ticket_logo_url._value = "https://example.com/ticket-logo.png"
        ok_ix = MagicMock(spec=discord.Interaction)
        ok_ix.response = SimpleNamespace(send_message=AsyncMock())
        await modal.on_submit(ok_ix)
        ok_ix.response.send_message.assert_awaited_once()
        assert "automatically" in ok_ix.response.send_message.call_args.args[0].lower()
        bot.refresh_guild_embeds.assert_awaited_once_with(42, saved_cfg)
        reloaded2 = ConfigStore(tmp_path / "guilds.json").get(42)
        assert reloaded2 is not None
        assert reloaded2.ticket_banner_url == "https://example.com/ticket-banner.png"
        assert reloaded2.ticket_logo_url == "https://example.com/ticket-logo.png"

        await bot.close()

    asyncio.run(_run())


def test_bot_registers_staff_ticket_mod_scenes_and_hooks(tmp_path: Path) -> None:
    async def _run() -> None:
        bot = ErlcBot(config_path=tmp_path / "guilds.json")
        assert isinstance(bot.mod_scenes, ModSceneManager)

        # Verify setup_hook registers all persistent DynamicItems and command groups
        registered_items: list[type] = []
        orig_add_dynamic_items = bot.add_dynamic_items

        def _capture_dynamic_items(*items: type) -> None:
            registered_items.extend(items)
            orig_add_dynamic_items(*items)

        bot.add_dynamic_items = _capture_dynamic_items  # type: ignore[method-assign]
        bot.tree.sync = AsyncMock(return_value=[])  # type: ignore[method-assign]
        bot.status_loop.start = MagicMock()  # type: ignore[method-assign]
        bot.erlc_logs_loop.start = MagicMock()  # type: ignore[method-assign]
        bot.panel_refresh_loop.start = MagicMock()  # type: ignore[method-assign]

        await bot.setup_hook()

        assert VoteButton in registered_items
        assert SpamReportButton in registered_items
        for item_cls in TICKET_DYNAMIC_ITEMS:
            assert item_cls in registered_items

        staff_group = bot.tree.get_command("staff")
        assert isinstance(staff_group, discord.app_commands.Group)
        assert staff_group.get_command("feedback") is not None
        assert staff_group.get_command("panel") is None

        ticket_group = bot.tree.get_command("ticket")
        assert isinstance(ticket_group, discord.app_commands.Group)
        assert ticket_group.get_command("panel") is not None
        assert ticket_group.get_command("close") is not None
        assert ticket_group.get_command("add") is not None
        assert ticket_group.get_command("remove") is not None
        assert ticket_group.get_command("rename") is not None
        assert ticket_group.get_command("unclaim") is not None
        assert ticket_group.get_command("transfer") is not None
        assert ticket_group.get_command("blacklist") is not None
        assert ticket_group.get_command("unblacklist") is not None

        shift_group = bot.tree.get_command("shift")
        assert isinstance(shift_group, discord.app_commands.Group)
        assert shift_group.get_command("manage") is not None
        assert shift_group.get_command("active") is not None
        assert shift_group.get_command("leaderboard") is not None
        assert shift_group.get_command("quota") is not None

        loa_group = bot.tree.get_command("loa")
        assert isinstance(loa_group, discord.app_commands.Group)
        assert loa_group.get_command("request") is not None

        assert bot.tree.get_command("promote") is not None
        assert bot.tree.get_command("demote") is not None

        infraction_group = bot.tree.get_command("infraction")
        assert isinstance(infraction_group, discord.app_commands.Group)
        assert infraction_group.get_command("issue") is not None

        autorole_group = bot.tree.get_command("autorole")
        assert isinstance(autorole_group, discord.app_commands.Group)
        assert autorole_group.get_command("add") is not None
        assert autorole_group.get_command("panel") is not None

        su_group = bot.tree.get_command("su")
        assert isinstance(su_group, discord.app_commands.Group)
        assert su_group.get_command("reminder") is not None

        erlc_group = bot.tree.get_command("erlc")
        assert isinstance(erlc_group, discord.app_commands.Group)
        assert erlc_group.get_command("kick") is not None
        assert erlc_group.get_command("ban") is not None

        for expected_cmd in ("players", "serverinfo", "remove", "clear", "nowplaying", "loop"):
            assert bot.tree.get_command(expected_cmd) is not None
        assert bot.tree.get_command("sync") is None

        # Smart sync skips second sync when tree hash has not changed
        bot.tree.sync.assert_awaited_once()
        bot.tree.sync.reset_mock()
        await bot.sync_commands_if_needed()
        bot.tree.sync.assert_not_awaited()
        await bot.sync_commands_if_needed(force=True)
        bot.tree.sync.assert_awaited_once()

        # Verify on_ready calls mod_scenes.cleanup_empty_scenes
        bot.mod_scenes.cleanup_empty_scenes = AsyncMock()  # type: ignore[method-assign]
        bot._connection.user = SimpleNamespace(id=1, __str__=lambda self: "Bot#0001")  # type: ignore[assignment]
        await bot.on_ready()
        bot.mod_scenes.cleanup_empty_scenes.assert_awaited_once()

        # Verify on_voice_state_update routes to both music and mod_scenes
        bot.music.handle_voice_state_update = AsyncMock()  # type: ignore[method-assign]
        bot.mod_scenes.handle_voice_state_update = AsyncMock()  # type: ignore[method-assign]
        member = _make_member([10])
        before = MagicMock(spec=discord.VoiceState)
        after = MagicMock(spec=discord.VoiceState)
        await bot.on_voice_state_update(member, before, after)

        bot.music.handle_voice_state_update.assert_awaited_once_with(member, before, after)
        bot.mod_scenes.handle_voice_state_update.assert_awaited_once_with(member, before, after)

        await bot.close()

    asyncio.run(_run())


def test_customize_bot_profile_modal_and_ssrf_guard(
    tmp_path: Path, monkeypatch
) -> None:
    from erlc_bot import views as views_mod

    async def _run() -> None:
        # SSRF guard rejects loopback / private URLs
        assert await views_mod._is_safe_public_url("http://127.0.0.1/avatar.png") is False
        assert await views_mod._is_safe_public_url("http://192.168.1.5/avatar.png") is False
        assert await views_mod._is_safe_public_url("http://localhost:8096/img.png") is False

        bot = ErlcBot(config_path=tmp_path / "guilds.json")
        cfg = GuildConfig(
            allowed_role_ids=[10],
            server_key="srv-key",
            authorization="auth-key",
        )
        bot.config_store.set(42, cfg)

        # Hub button opens CustomizeBotProfileModal
        hub = CustomizeHubView(bot, 42, author_id=7, config=cfg)
        btn_ix = MagicMock(spec=discord.Interaction)
        btn_ix.response = SimpleNamespace(send_modal=AsyncMock())
        await hub.edit_bot_profile.callback(btn_ix)
        btn_ix.response.send_modal.assert_awaited_once()
        modal = btn_ix.response.send_modal.call_args.args[0]
        assert isinstance(modal, views_mod.CustomizeBotProfileModal)

        fake_png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
        monkeypatch.setattr(
            views_mod, "fetch_avatar_image_bytes", AsyncMock(return_value=fake_png)
        )

        bot_member = MagicMock(spec=discord.Member)
        bot_member.guild_avatar = None
        bot_member.edit = AsyncMock()
        guild = SimpleNamespace(id=42, me=bot_member)

        # 1. Set per-server name + avatar
        modal.bot_nickname._value = "Pinal County RP"
        modal.bot_avatar_url._value = "https://cdn.example.com/pcrp.png"
        ix = MagicMock(spec=discord.Interaction)
        ix.guild = guild
        ix.user = _make_member([10])
        ix.response = SimpleNamespace(send_message=AsyncMock(), defer=AsyncMock())
        ix.edit_original_response = AsyncMock()

        await modal.on_submit(ix)
        ix.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
        bot_member.edit.assert_awaited_once()
        edit_kwargs = bot_member.edit.call_args.kwargs
        assert edit_kwargs["nick"] == "Pinal County RP"
        assert edit_kwargs["avatar"] == fake_png

        reloaded = ConfigStore(tmp_path / "guilds.json").get(42)
        assert reloaded is not None
        assert reloaded.bot_nickname == "Pinal County RP"
        assert reloaded.bot_avatar_url == "https://cdn.example.com/pcrp.png"

        # 2. Clearing both resets nick=None and avatar=None
        bot_member.edit.reset_mock()
        bot_member.guild_avatar = object()
        modal2 = views_mod.CustomizeBotProfileModal(bot, 42, cfg)
        assert modal2.bot_nickname.default == "Pinal County RP"
        assert modal2.bot_avatar_url.default == "https://cdn.example.com/pcrp.png"
        modal2.bot_nickname._value = ""
        modal2.bot_avatar_url._value = ""
        ix2 = MagicMock(spec=discord.Interaction)
        ix2.guild = guild
        ix2.user = _make_member([10])
        ix2.response = SimpleNamespace(send_message=AsyncMock(), defer=AsyncMock())
        ix2.edit_original_response = AsyncMock()

        await modal2.on_submit(ix2)
        bot_member.edit.assert_awaited_once()
        reset_kwargs = bot_member.edit.call_args.kwargs
        assert reset_kwargs["nick"] is None
        assert reset_kwargs["avatar"] is None

        reloaded2 = ConfigStore(tmp_path / "guilds.json").get(42)
        assert reloaded2 is not None
        assert reloaded2.bot_nickname is None
        assert reloaded2.bot_avatar_url is None

        await bot.close()

    asyncio.run(_run())


def test_guild_soft_delete_restore_and_prune(tmp_path: Path) -> None:
    async def _run() -> None:
        bot = ErlcBot(config_path=tmp_path / "guilds.json", enable_dashboard=False)
        bot.config_store.set(
            42,
            GuildConfig(
                allowed_role_ids=[10],
                server_key="srv-key",
                authorization="auth-key",
            ),
        )
        fake_guild = SimpleNamespace(id=42)

        # Leaving guild soft-deletes instead of wiping immediately
        await bot.on_guild_remove(fake_guild)  # type: ignore[arg-type]
        assert bot.config_store.get(42) is None
        soft = bot.config_store.get(42, include_removed=True)
        assert soft is not None and soft.removed_at is not None

        # Re-joining restores full config intact
        await bot.on_guild_join(fake_guild)  # type: ignore[arg-type]
        restored = bot.config_store.get(42)
        assert restored is not None
        assert restored.server_key == "srv-key"
        assert restored.removed_at is None

        # Soft-delete older than grace period gets pruned
        await bot.on_guild_remove(fake_guild)  # type: ignore[arg-type]
        pruned = await bot.config_store.prune_soft_deleted_async(grace_seconds=0)
        assert pruned == ["42"]
        assert bot.config_store.get(42, include_removed=True) is None

        await bot.close()

    asyncio.run(_run())


def test_global_app_command_error_handler_and_advanced_setup(tmp_path: Path) -> None:
    from erlc_bot.views import SetupAdvancedView

    async def _run() -> None:
        bot = ErlcBot(config_path=tmp_path / "guilds.json", enable_dashboard=False)

        # 1. Global error handler sends clean ephemeral message
        ix = MagicMock(spec=discord.Interaction)
        ix.guild = SimpleNamespace(id=42)
        ix.user = _make_member([10])
        ix.command = SimpleNamespace(qualified_name="testcmd")
        ix.response = SimpleNamespace(
            is_done=lambda: False,
            send_message=AsyncMock(),
        )
        ix.followup = SimpleNamespace(send=AsyncMock())

        err = discord.app_commands.AppCommandError("boom")
        await bot._on_app_command_error(ix, err)
        ix.response.send_message.assert_awaited_once()
        assert "Something went wrong" in ix.response.send_message.call_args.args[0]

        # 2. SetupExtraChannelsView saves command_channel_ids and SetupAdvancedView saves DJ + feeds
        cfg = GuildConfig(allowed_role_ids=[10], server_key="k", authorization="a")
        bot.config_store.set(42, cfg)
        guild = MagicMock(spec=discord.Guild)
        guild.id = 42
        guild.get_channel = MagicMock(return_value=None)

        wizard = SetupWizardView(bot, guild, author_id=7, existing=cfg)
        assert discord.ChannelType.news in wizard.select_status_channel.channel_types
        extra = SetupExtraChannelsView(wizard)
        wizard.selected_command_channel_ids = [801, 802]
        save_extra_ix = MagicMock(spec=discord.Interaction)
        save_extra_ix.response = SimpleNamespace(edit_message=AsyncMock())
        await extra.save_extra_channels.callback(save_extra_ix)
        assert bot.config_store.get(42).command_channel_ids == [801, 802]  # type: ignore[union-attr]

        adv = SetupAdvancedView(wizard)
        wizard.selected_dj_role_ids = [901]
        wizard.selected_erlc_log_channel_id = 902
        wizard.selected_erlc_log_feeds = ["joinlogs", "modcalls"]
        save_adv_ix = MagicMock(spec=discord.Interaction)
        save_adv_ix.response = SimpleNamespace(edit_message=AsyncMock())
        await adv.save_advanced.callback(save_adv_ix)

        reloaded = ConfigStore(tmp_path / "guilds.json").get(42)
        assert reloaded is not None
        assert reloaded.command_channel_ids == [801, 802]
        assert reloaded.dj_role_ids == [901]
        assert reloaded.erlc_log_channel_id == 902
        assert reloaded.erlc_log_feeds == ["joinlogs", "modcalls"]

        await bot.close()

    asyncio.run(_run())


def test_main_exits_with_fatal_config_code_on_auth_or_intent_errors(monkeypatch) -> None:
    import pytest

    from erlc_bot import main as main_mod

    # 1. Missing token
    monkeypatch.delenv("DISCORD_TOKEN", raising=False)
    with pytest.raises(SystemExit) as exc_info:
        main_mod.main()
    assert exc_info.value.code == main_mod.EXIT_CODE_FATAL_CONFIG

    # 2. PrivilegedIntentsRequired
    monkeypatch.setenv("DISCORD_TOKEN", "dummy-token")
    fake_bot = MagicMock()
    fake_bot.run.side_effect = discord.PrivilegedIntentsRequired(None)
    monkeypatch.setattr(main_mod, "ErlcBot", lambda: fake_bot)
    with pytest.raises(SystemExit) as exc_info:
        main_mod.main()
    assert exc_info.value.code == main_mod.EXIT_CODE_FATAL_CONFIG

    # 3. LoginFailure
    fake_bot.run.side_effect = discord.LoginFailure("Improper token")
    with pytest.raises(SystemExit) as exc_info:
        main_mod.main()
    assert exc_info.value.code == main_mod.EXIT_CODE_FATAL_CONFIG


def test_clear_stale_guild_commands_once(tmp_path: Path) -> None:
    async def _run() -> None:
        bot = ErlcBot(config_path=tmp_path / "guilds.json", enable_dashboard=False)
        guild = SimpleNamespace(id=777)
        bot._connection._guilds[777] = guild  # type: ignore[assignment]
        bot.tree.clear_commands = MagicMock()  # type: ignore[method-assign]
        bot.tree.sync = AsyncMock(return_value=[])  # type: ignore[method-assign]

        first = await bot.clear_stale_guild_commands_once()
        assert first == 1
        bot.tree.clear_commands.assert_called_once_with(guild=guild)
        bot.tree.sync.assert_awaited_once_with(guild=guild)

        # Second call is a no-op because the cleanup marker is stored in SQLite
        bot.tree.clear_commands.reset_mock()
        bot.tree.sync.reset_mock()
        second = await bot.clear_stale_guild_commands_once()
        assert second == 0
        bot.tree.clear_commands.assert_not_called()
        bot.tree.sync.assert_not_awaited()

        await bot.close()

    asyncio.run(_run())


def test_on_guild_join_sends_welcome_dm_to_server_owner(tmp_path: Path) -> None:
    async def _run() -> None:
        bot = ErlcBot(
            config_path=tmp_path / "guilds.json",
            enable_dashboard=False,
            license_mode="server",
            license_owner_ids={855200534004891698},
        )
        owner = SimpleNamespace(id=555111, send=AsyncMock())
        guild = SimpleNamespace(id=999111, name="Liberty RP", owner=owner, owner_id=555111)

        await bot.on_guild_join(guild)  # type: ignore[arg-type]

        owner.send.assert_awaited_once()
        kwargs = owner.send.call_args.kwargs
        embed: discord.Embed = kwargs["embed"]
        view: discord.ui.View = kwargs["view"]

        assert "Hello" in (embed.title or "")
        assert "Liberty RP" in (embed.title or "")
        field_text = "\n".join(f"{f.name} {f.value}" for f in embed.fields)
        assert "/setup" in field_text
        assert "/activate" in field_text
        assert "/setup/999111" in field_text

        buttons = [c for c in view.children if isinstance(c, discord.ui.Button)]
        assert len(buttons) == 1
        assert buttons[0].url is not None and buttons[0].url.endswith("/setup/999111")

        # Fallback to fetch_user when guild.owner is None, and swallow Forbidden cleanly
        fetched_owner = SimpleNamespace(
            id=555222,
            send=AsyncMock(side_effect=discord.Forbidden(MagicMock(), "DMs disabled")),
        )
        bot.fetch_user = AsyncMock(return_value=fetched_owner)  # type: ignore[method-assign]
        guild2 = SimpleNamespace(id=999222, name="Closed DMs RP", owner=None, owner_id=555222)
        await bot.on_guild_join(guild2)  # type: ignore[arg-type]
        bot.fetch_user.assert_awaited_once_with(555222)
        fetched_owner.send.assert_awaited_once()

        await bot.close()

    asyncio.run(_run())


def test_global_erlc_authorization_hides_auth_input_in_setup_modal(
    tmp_path: Path, monkeypatch
) -> None:
    from erlc_bot.views import CredentialsModal

    async def _run() -> None:
        bot = ErlcBot(config_path=tmp_path / "guilds.json", enable_dashboard=False)
        bot.erlc.validate_credentials = AsyncMock(  # type: ignore[method-assign]
            return_value=(True, {"Name": "Global Auth RP", "JoinKey": "ABCD1"})
        )
        bot.update_guild_status = AsyncMock()  # type: ignore[method-assign]

        text_ch = MagicMock(spec=discord.TextChannel)
        text_ch.id = 555
        text_ch.mention = "<#555>"
        text_ch.permissions_for = MagicMock(
            return_value=SimpleNamespace(
                view_channel=True, send_messages=True, embed_links=True
            )
        )
        guild = MagicMock(spec=discord.Guild)
        guild.id = 777
        guild.me = MagicMock(spec=discord.Member)
        guild.get_channel = MagicMock(return_value=text_ch)

        # 1. With ERLC_GLOBAL_AUTHORIZATION unset -> modal asks for both keys
        monkeypatch.delenv("ERLC_GLOBAL_AUTHORIZATION", raising=False)
        wizard_no_global = SetupWizardView(bot, guild, author_id=1, existing=None)
        modal_both = CredentialsModal(wizard_no_global, existing=None)
        assert modal_both.authorization is not None
        assert len(modal_both.children) == 2

        # 2. With ERLC_GLOBAL_AUTHORIZATION set -> modal hides Bot Authorization Key
        monkeypatch.setenv("ERLC_GLOBAL_AUTHORIZATION", "global-bot-auth-xyz")
        wizard_global = SetupWizardView(bot, guild, author_id=1, existing=None)
        assert wizard_global.open_credentials_modal.label == "Enter Server Key & Validate"
        modal_single = CredentialsModal(wizard_global, existing=None)
        assert modal_single.authorization is None
        assert len(modal_single.children) == 1

        wizard_global.selected_role_ids = [10]
        wizard_global.selected_channel_id = 555
        ix = MagicMock(spec=discord.Interaction)
        ix.response = SimpleNamespace(send_message=AsyncMock(), defer=AsyncMock())
        ix.followup = SimpleNamespace(send=AsyncMock())

        await wizard_global.finish_setup(ix, "per-server-key-123", "")
        bot.erlc.validate_credentials.assert_awaited_once_with(
            "global-bot-auth-xyz", "per-server-key-123"
        )
        saved = bot.config_store.get(777)
        assert saved is not None
        assert saved.server_key == "per-server-key-123"
        assert saved.authorization == ""
        assert saved.resolve_authorization() == "global-bot-auth-xyz"
        assert saved.has_credentials() is True

        await bot.close()

    asyncio.run(_run())


def test_session_vote_banner_separate_from_startup_banner(tmp_path: Path) -> None:
    from erlc_bot.views import CustomizeBannersModal, SessionView

    async def _run() -> None:
        cfg = GuildConfig(
            allowed_role_ids=[10],
            server_key="k",
            authorization="a",
            vote_banner_url="https://example.com/vote-banner.png",
            session_banner_url="https://example.com/startup-banner.png",
            shutdown_banner_url="https://example.com/shutdown-banner.png",
        )
        store = ConfigStore(tmp_path / "guilds.json")
        store.set(55, cfg)
        reloaded = ConfigStore(tmp_path / "guilds.json").get(55)
        assert reloaded is not None
        assert reloaded.vote_banner_url == "https://example.com/vote-banner.png"
        assert reloaded.session_banner_url == "https://example.com/startup-banner.png"

        def _gallery_urls(view: SessionView) -> list[str]:
            urls: list[str] = []
            for item in view.walk_children():
                if isinstance(item, discord.ui.MediaGallery):
                    urls.extend(m.media.url for m in item.items)
            return urls

        vote_view = SessionView(
            guild_id=55, state="vote", server_name="Test", config=reloaded, votes=2, threshold=10
        )
        up_view = SessionView(
            guild_id=55, state="up", server_name="Test", config=reloaded
        )
        assert _gallery_urls(vote_view) == ["https://example.com/vote-banner.png"]
        assert _gallery_urls(up_view) == ["https://example.com/startup-banner.png"]

        # Falls back to session_banner_url when vote_banner_url is unset
        reloaded.vote_banner_url = None
        fallback_vote_view = SessionView(
            guild_id=55, state="vote", server_name="Test", config=reloaded, votes=1, threshold=10
        )
        assert _gallery_urls(fallback_vote_view) == ["https://example.com/startup-banner.png"]

        # CustomizeBannersModal exposes all 5 banner fields (including reminder_banner_url)
        bot = ErlcBot(config_path=tmp_path / "guilds.json", enable_dashboard=False)
        modal = CustomizeBannersModal(bot, 55, reloaded)
        assert len(modal.children) == 5
        assert modal.vote_banner_url is not None
        assert modal.reminder_banner_url is not None
        await bot.close()

    asyncio.run(_run())


def test_updating_ssu_settings_refreshes_status_and_session_embeds_even_when_offline(
    tmp_path: Path,
) -> None:
    from erlc_bot.views import CustomizeSettingsModal

    async def _run() -> None:
        bot = ErlcBot(config_path=tmp_path / "guilds.json", enable_dashboard=False)
        # Simulate ER:LC private server currently offline (fetch_server_status returns None)
        bot.erlc.fetch_server_status = AsyncMock(return_value=None)  # type: ignore[method-assign]
        bot.erlc.get_owner_name = AsyncMock(return_value="Owner")  # type: ignore[method-assign]

        cfg = GuildConfig(
            allowed_role_ids=[10],
            server_key="srv-key",
            authorization="auth-key",
            status_channel_id=501,
            status_message_id=601,
            session_channel_id=501,
            session_message_id=602,
            session_state="vote",
            vote_threshold=10,
            vote_voters=[1, 2],
            schedule_text="Old Schedule: 1:00 PM",
        )
        bot.config_store.set(88, cfg)

        status_partial = SimpleNamespace(edit=AsyncMock())
        session_partial = SimpleNamespace(edit=AsyncMock())
        channel = MagicMock(spec=discord.TextChannel)
        channel.id = 501
        channel.get_partial_message = MagicMock(
            side_effect=lambda mid: status_partial if mid == 601 else session_partial
        )
        bot.get_channel = MagicMock(return_value=channel)  # type: ignore[method-assign]

        modal = CustomizeSettingsModal(bot, 88, cfg)
        modal.vote_threshold._value = "20"
        modal.schedule_text._value = "Monday - Friday: 5:00 PM ~ 7:00 PM"
        modal.status_footer_text._value = "Updated footer notice!"

        ix = MagicMock(spec=discord.Interaction)
        ix.response = SimpleNamespace(send_message=AsyncMock())
        await modal.on_submit(ix)

        # Both the live status panel AND the active /ssv session vote card were edited immediately
        status_partial.edit.assert_awaited_once()
        session_partial.edit.assert_awaited_once()

        edited_status_view = status_partial.edit.call_args.kwargs["view"]
        status_texts = [
            item.content
            for item in edited_status_view.walk_children()
            if isinstance(item, discord.ui.TextDisplay)
        ]
        joined_status = "\n".join(status_texts)
        assert "5:00 PM" in joined_status
        assert "Updated footer notice!" in joined_status

        edited_session_view = session_partial.edit.call_args.kwargs["view"]
        session_texts = [
            item.content
            for item in edited_session_view.walk_children()
            if isinstance(item, discord.ui.TextDisplay)
        ]
        assert "2 / 20" in "\n".join(session_texts)

        await bot.close()

    asyncio.run(_run())


def test_application_emojis_dynamic_registry_and_views() -> None:
    from erlc_bot.emojis import (
        btn_emoji,
        clear_application_emojis,
        em,
        em_prefix,
        load_application_emojis,
    )
    from erlc_bot.feedback import SpamReportButton
    from erlc_bot.tickets import TicketClaimButton, TicketPanelView
    from erlc_bot.views import ServerStatusView, VoteButton

    async def _run() -> None:
        clear_application_emojis()
        try:
            # Fallback behavior when no application emojis are loaded
            assert em("checkmark", "✅") == "✅"
            assert em_prefix("nowifi") == ""
            assert btn_emoji("thumbsup", "✅") == "✅"
            assert btn_emoji("nowifi", None) is None

            mock_client = SimpleNamespace(
                fetch_application_emojis=AsyncMock(
                    return_value=[
                        SimpleNamespace(name="Checkmark", id=1001, animated=False),
                        SimpleNamespace(name="Failure", id=1002, animated=False),
                        SimpleNamespace(name="Whitethumbsup", id=1003, animated=False),
                        SimpleNamespace(name="Whitethumbsdown", id=1004, animated=False),
                        SimpleNamespace(name="Holdinghands", id=1005, animated=False),
                        SimpleNamespace(name="Nowifi", id=1006, animated=False),
                        SimpleNamespace(name="Headset", id=1007, animated=False),
                        SimpleNamespace(name="Partnership", id=1008, animated=False),
                    ]
                )
            )
            loaded = await load_application_emojis(mock_client)
            assert loaded == 8
            assert em("Checkmark", "✅") == "<:Checkmark:1001>"
            assert em("checkmark", "✅") == "<:Checkmark:1001>"
            assert em_prefix("nowifi") == "<:Nowifi:1006> "

            # VoteButton uses Whitethumbsup/Thumbsup PartialEmoji
            vote_btn = VoteButton(guild_id=1, votes=3, threshold=10)
            assert isinstance(vote_btn.item.emoji, discord.PartialEmoji)
            assert vote_btn.item.emoji.name == "Whitethumbsup"
            assert vote_btn.item.emoji.id == 1003

            # SpamReportButton uses Thumbsdown PartialEmoji
            spam_btn = SpamReportButton(guild_id=1)
            assert isinstance(spam_btn.item.emoji, discord.PartialEmoji)
            assert spam_btn.item.emoji.id == 1004

            # TicketClaimButton uses Partnership PartialEmoji
            claim_btn = TicketClaimButton(guild_id=1)
            assert isinstance(claim_btn.item.emoji, discord.PartialEmoji)
            assert claim_btn.item.emoji.id == 1008

            # ServerStatusView uses Holdinghands for players and Nowifi when offline
            cfg = GuildConfig(allowed_role_ids=[1], server_key="k", authorization="a")
            status_view = ServerStatusView(
                data={"CurrentPlayers": 5, "MaxPlayers": 40, "JoinKey": ""},
                owner_name="Owner",
                config=cfg,
                refresh_interval=30,
            )
            texts = "\n".join(
                item.content
                for item in status_view.walk_children()
                if isinstance(item, discord.ui.TextDisplay)
            )
            assert "<:Holdinghands:1005>" in texts
            assert "<:Nowifi:1006>" in texts
            buttons = [
                item
                for item in status_view.walk_children()
                if isinstance(item, discord.ui.Button)
            ]
            players_btn = next(b for b in buttons if b.custom_id == "erlc:status:players")
            assert isinstance(players_btn.emoji, discord.PartialEmoji)
            assert players_btn.emoji.id == 1005
            offline_btn = next(b for b in buttons if b.custom_id == "erlc:status:join_unavailable")
            assert isinstance(offline_btn.emoji, discord.PartialEmoji)
            assert offline_btn.emoji.id == 1006

            # TicketPanelView uses Headset for General Support and Partnership for Executive Support
            panel = TicketPanelView(guild_id=1, config=cfg, server_name="Test RP")
            panel_texts = "\n".join(
                item.content
                for item in panel.walk_children()
                if isinstance(item, discord.ui.TextDisplay)
            )
            assert "<:Headset:1007> **General Support**" in panel_texts
            assert "<:Partnership:1008> **Executive Support**" in panel_texts
        finally:
            clear_application_emojis()

    asyncio.run(_run())


def test_config_store_falls_back_to_in_place_write_on_ebusy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import errno

    guilds_path = tmp_path / "guilds.json"
    guilds_path.write_text("{}", encoding="utf-8")
    store = ConfigStore(guilds_path)

    def _raise_ebusy(self: Path, target: Path) -> Path:
        raise OSError(errno.EBUSY, "Device or resource busy", str(self), None, str(target))

    monkeypatch.setattr(Path, "replace", _raise_ebusy)

    store.set(999, GuildConfig(allowed_role_ids=[123], vote_threshold=10))

    assert not guilds_path.with_suffix(".tmp").exists()
    reloaded = ConfigStore(guilds_path).get(999)
    assert reloaded is not None
    assert reloaded.allowed_role_ids == [123]
    assert reloaded.vote_threshold == 10
