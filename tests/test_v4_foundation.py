"""Unit tests for V4 foundation layer: permissions, config, database, and uploads."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import erlc_bot
from erlc_bot.config import (
    ALL_SETUP_FEATURES,
    ConfigStore,
    GuildConfig,
)
from erlc_bot.database import BotDatabase
from erlc_bot.permissions import (
    ERLC_ADMIN_ONLY_COMMANDS,
    can_run_erlc_command,
    extract_erlc_command_name,
    is_erlc_admin,
    is_erlc_mod,
    is_mod_manager,
)
from erlc_bot.uploads import (
    ALLOWED_UPLOAD_SLOTS,
    DEFAULT_UPLOADS_DIR,
    MAX_UPLOAD_BYTES,
    save_uploaded_attachment,
    validate_and_save_upload,
)


def _make_member(
    user_id: int = 1001,
    role_ids: list[int] | None = None,
    *,
    administrator: bool = False,
    manage_guild: bool = False,
) -> SimpleNamespace:
    return SimpleNamespace(
        id=user_id,
        roles=[SimpleNamespace(id=rid) for rid in (role_ids or [])],
        guild_permissions=SimpleNamespace(
            administrator=administrator,
            manage_guild=manage_guild,
        ),
    )


# ---------------------------------------------------------------------------
# Version
# ---------------------------------------------------------------------------


def test_package_version_is_4_0_0() -> None:
    assert erlc_bot.__version__ == "4.0.0"


# ---------------------------------------------------------------------------
# Permissions (3-tier RBAC)
# ---------------------------------------------------------------------------


def test_admin_only_commands_constant() -> None:
    expected = {
        "ban",
        "unban",
        "banid",
        "unbanid",
        "shutdown",
        "kickall",
        "killall",
        "serverlock",
        "admin",
        "unadmin",
        "mod",
        "unmod",
        "helper",
        "unhelper",
    }
    assert ERLC_ADMIN_ONLY_COMMANDS == expected
    assert isinstance(ERLC_ADMIN_ONLY_COMMANDS, frozenset)


def test_extract_erlc_command_name() -> None:
    assert extract_erlc_command_name(":ban Player1 Reason") == "ban"
    assert extract_erlc_command_name(";SHUTDOWN") == "shutdown"
    assert extract_erlc_command_name(";:  Kick Player2") == "kick"
    assert extract_erlc_command_name("h Hello everyone") == "h"
    assert extract_erlc_command_name("   :   ") == ""
    assert extract_erlc_command_name("") == ""


def test_three_tier_rbac_hierarchy(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BOT_OWNER_IDS", "99999")
    cfg = GuildConfig(
        mod_role_ids=[10],
        mod_user_ids=[2001],
        admin_role_ids=[20],
        admin_user_ids=[3001],
        allowed_role_ids=[25],
        mod_manager_role_ids=[30],
        mod_manager_user_ids=[4001],
    )

    plain = _make_member(1000, role_ids=[99])
    mod_by_role = _make_member(1001, role_ids=[10])
    mod_by_user = _make_member(2001)
    admin_by_role = _make_member(1002, role_ids=[20])
    admin_by_legacy_role = _make_member(1003, role_ids=[25])
    admin_by_user = _make_member(3001)
    mgr_by_role = _make_member(1004, role_ids=[30])
    mgr_by_user = _make_member(4001)
    mgr_by_discord_admin = _make_member(1005, administrator=True)
    mgr_by_manage_guild = _make_member(1006, manage_guild=True)
    bot_owner = _make_member(99999)
    bot_with_owner = SimpleNamespace(owner_id=88888)
    bot_owner_via_bot = _make_member(88888)

    # Plain member: no tier
    assert not is_erlc_mod(plain, cfg)
    assert not is_erlc_admin(plain, cfg)
    assert not is_mod_manager(plain, cfg)

    # Tier 1: ER:LC Mod
    for mod in (mod_by_role, mod_by_user):
        assert is_erlc_mod(mod, cfg)
        assert not is_erlc_admin(mod, cfg)
        assert not is_mod_manager(mod, cfg)

    # Tier 2: ER:LC Admin (includes legacy allowed_role_ids)
    for admin in (admin_by_role, admin_by_legacy_role, admin_by_user):
        assert is_erlc_mod(admin, cfg)
        assert is_erlc_admin(admin, cfg)
        assert not is_mod_manager(admin, cfg)

    # Tier 3: Mod Manager (role, user, Discord admin/manage_guild, bot owner)
    for mgr in (
        mgr_by_role,
        mgr_by_user,
        mgr_by_discord_admin,
        mgr_by_manage_guild,
        bot_owner,
    ):
        assert is_erlc_mod(mgr, cfg)
        assert is_erlc_admin(mgr, cfg)
        assert is_mod_manager(mgr, cfg)

    assert is_mod_manager(bot_owner_via_bot, cfg, bot=bot_with_owner)
    assert is_erlc_admin(bot_owner_via_bot, cfg, bot=bot_with_owner)
    assert is_erlc_mod(bot_owner_via_bot, cfg, bot=bot_with_owner)

    # None config still allows bot owners and Discord server admins
    assert is_mod_manager(bot_owner, None)
    assert is_mod_manager(mgr_by_discord_admin, None)
    assert not is_erlc_mod(plain, None)


def test_can_run_erlc_command_enforces_mod_restrictions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("BOT_OWNER_IDS", raising=False)
    cfg = GuildConfig(
        mod_role_ids=[10],
        admin_role_ids=[20],
        mod_manager_role_ids=[30],
    )
    plain = _make_member(100)
    mod = _make_member(101, role_ids=[10])
    admin = _make_member(102, role_ids=[20])
    mgr = _make_member(103, role_ids=[30])

    # Unprivileged user denied everything
    allowed, reason = can_run_erlc_command(plain, cfg, ":h Hello")
    assert not allowed
    assert reason is not None

    # Mod can run non-admin commands
    for cmd in (":h Hello", ":m Server announcement", ":kick Troll1 RDM", ":pm Player Hi", ":tp A B"):
        allowed, reason = can_run_erlc_command(mod, cfg, cmd)
        assert allowed is True
        assert reason is None

    # Mod is denied every admin-only command with a clear explanation
    for restricted in ERLC_ADMIN_ONLY_COMMANDS:
        allowed, reason = can_run_erlc_command(mod, cfg, f":{restricted.upper()} target")
        assert allowed is False
        assert reason is not None
        assert restricted in reason.lower()

    # Admin and Mod Manager can run every admin-only command
    for staff in (admin, mgr):
        for restricted in ERLC_ADMIN_ONLY_COMMANDS:
            allowed, reason = can_run_erlc_command(staff, cfg, f":{restricted} target")
            assert allowed is True
            assert reason is None


# ---------------------------------------------------------------------------
# GuildConfig V4 Serialization & Validation
# ---------------------------------------------------------------------------


def test_all_setup_features_constant() -> None:
    expected = (
        "erlc",
        "erlc_automation",
        "sessions",
        "tickets",
        "music",
        "staff_management",
        "feedback",
        "mod_scenes",
        "autoroles",
        "welcome",
        "stats_channels",
        "branding",
    )
    assert ALL_SETUP_FEATURES == expected


def test_guild_config_v4_roundtrip_and_validation(tmp_path: Path) -> None:
    db = BotDatabase(tmp_path / "bot.db")
    try:
        store = ConfigStore(tmp_path / "guilds.json", db=db)

        raw_input = {
            "allowed_role_ids": [111],
            "enabled_features": ["erlc", "tickets", "unknown_feature", "erlc", "welcome"],
            "mod_role_ids": [10, 11],
            "mod_user_ids": [1001],
            "admin_role_ids": [20],
            "admin_user_ids": [2001],
            "mod_manager_role_ids": [30],
            "mod_manager_user_ids": [3001],
            "join_role_ids": [40, 41],
            "reaction_role_channel_id": 5001,
            "reaction_role_message_id": 5002,
            "reaction_role_title": "Pick Your Roles",
            "reaction_role_description": "React below to grab notification roles.",
            "reaction_role_mappings": [
                {"emoji": "🚓", "role_id": 6001, "label": "LEO Ping"},
                {"emoji": "🚒", "role_id": 6002, "label": ""},
                {"emoji": "", "role_id": 6003, "label": "Missing emoji"},
                {"emoji": "⚠️", "role_id": "not-an-int", "label": "Bad role"},
                "not-a-dict",
            ],
            "welcome_channel_id": 7001,
            "welcome_message": "Welcome {user} to {server}!",
            "ticket_categories": [
                {
                    "key": "General",
                    "short_slug": "gen",
                    "label": "General Support",
                    "emoji": "🏠",
                    "description": "General help",
                    "select_description": "Ask anything",
                    "role_ids": [8001, "bad", True],
                },
                {
                    "key": "general",  # duplicate key should be ignored
                    "label": "Duplicate",
                },
                {
                    "key": "appeals",
                    "label": "Ban Appeals",
                },
                {"key": "", "label": "No key"},
                {"key": "no_label"},
            ],
            "member_count_channel_id": 9001,
            "member_count_format": "Members: {count}",
            "join_code_channel_id": 9002,
            "join_code_format": "Code: {code}",
            "reminder_banner_url": "https://cdn.example.com/reminder.png",
            "staff_promotions_channel_id": 9101,
            "staff_infractions_channel_id": 9102,
            "shift_log_channel_id": 999999,  # legacy field, must be ignored
        }

        cfg = GuildConfig.from_dict(raw_input)
        assert not hasattr(cfg, "shift_log_channel_id")
        assert cfg.allowed_role_ids == [111]
        assert cfg.enabled_features == ["erlc", "tickets", "welcome"]
        assert cfg.mod_role_ids == [10, 11]
        assert cfg.mod_user_ids == [1001]
        assert cfg.admin_role_ids == [20]
        assert cfg.admin_user_ids == [2001]
        assert cfg.mod_manager_role_ids == [30]
        assert cfg.mod_manager_user_ids == [3001]
        assert cfg.join_role_ids == [40, 41]
        assert cfg.reaction_role_channel_id == 5001
        assert cfg.reaction_role_message_id == 5002
        assert cfg.reaction_role_title == "Pick Your Roles"
        assert cfg.reaction_role_description == "React below to grab notification roles."
        assert cfg.reaction_role_mappings == [
            {"emoji": "🚓", "role_id": 6001, "label": "LEO Ping"},
            {"emoji": "🚒", "role_id": 6002, "label": ""},
        ]
        assert cfg.welcome_channel_id == 7001
        assert cfg.welcome_message == "Welcome {user} to {server}!"
        assert cfg.ticket_categories == [
            {
                "key": "general",
                "short_slug": "gen",
                "label": "General Support",
                "emoji": "🏠",
                "description": "General help",
                "select_description": "Ask anything",
                "role_ids": [8001],
            },
            {
                "key": "appeals",
                "short_slug": "appeals",
                "label": "Ban Appeals",
                "emoji": "🎫",
                "description": "",
                "select_description": "",
                "role_ids": [],
            },
        ]
        assert cfg.ticket_roles_for_category("general") == [8001]
        assert cfg.ticket_roles_for_category("appeals") == []
        assert cfg.member_count_channel_id == 9001
        assert cfg.member_count_format == "Members: {count}"
        assert cfg.join_code_channel_id == 9002
        assert cfg.join_code_format == "Code: {code}"
        assert cfg.reminder_banner_url == "https://cdn.example.com/reminder.png"
        assert cfg.staff_promotions_channel_id == 9101
        assert cfg.staff_infractions_channel_id == 9102

        serialized = cfg.to_dict()
        assert "shift_log_channel_id" not in serialized

        # Persist through SQLite + JSON ConfigStore and reload
        store.set(424242, cfg)
        reloaded_store = ConfigStore(tmp_path / "guilds.json", db=db)
        reloaded = reloaded_store.get(424242)
        assert reloaded is not None
        assert reloaded.to_dict() == serialized
    finally:
        db.close()


# ---------------------------------------------------------------------------
# BotDatabase Staff Management (Infractions & Rank Changes)
# ---------------------------------------------------------------------------


def test_database_staff_infractions_crud(tmp_path: Path) -> None:
    db = BotDatabase(tmp_path / "bot.db")
    try:
        inf1 = db.create_infraction(
            guild_id=100,
            target_user_id=501,
            issuer_user_id=901,
            action_type="Warning",
            reason="Missed patrol check-in",
            notes="First verbal warning",
        )
        inf2 = db.create_infraction(
            guild_id=100,
            target_user_id=502,
            issuer_user_id=901,
            action_type="Strike",
            reason="Abuse of mod commands",
            notes="   ",
        )
        inf_other_guild = db.create_infraction(
            guild_id=200,
            target_user_id=501,
            issuer_user_id=902,
            action_type="Warning",
            reason="Different guild",
        )

        # Per-guild case numbers start at 1 and increment independently
        assert inf1["case_number"] == 1
        assert inf2["case_number"] == 2
        assert inf_other_guild["case_number"] == 1
        assert inf1["notes"] == "First verbal warning"
        assert inf2["notes"] is None
        assert inf1["voided"] is False
        assert inf1["voided_by"] is None
        assert inf1["void_reason"] is None
        assert inf1["voided_at"] is None

        # List all in guild 100 (newest case first)
        all_g100 = db.list_infractions(100)
        assert [row["case_number"] for row in all_g100] == [2, 1]

        # Filter by target_user_id and limit
        only_501 = db.list_infractions(100, target_user_id=501)
        assert len(only_501) == 1
        assert only_501[0]["case_number"] == 1
        assert len(db.list_infractions(100, limit=1)) == 1

        # Void case #1
        voided = db.void_infraction(
            guild_id=100,
            case_number=1,
            voided_by=999,
            void_reason="Appealed and approved",
        )
        assert voided is not None
        assert voided["voided"] is True
        assert voided["voided_by"] == 999
        assert voided["void_reason"] == "Appealed and approved"
        assert isinstance(voided["voided_at"], float)

        # Voiding nonexistent case or wrong guild returns None
        assert db.void_infraction(100, 99, 999, "Nope") is None
        assert db.void_infraction(999, 1, 999, "Wrong guild") is None

        # include_voided filtering
        active_only = db.list_infractions(100, include_voided=False)
        assert [row["case_number"] for row in active_only] == [2]
        with_voided = db.list_infractions(100, include_voided=True)
        assert [row["case_number"] for row in with_voided] == [2, 1]
    finally:
        db.close()


def test_database_staff_rank_changes_crud_and_legacy_shifts_preserved(
    tmp_path: Path,
) -> None:
    db = BotDatabase(tmp_path / "bot.db")
    try:
        rc1 = db.create_rank_change(
            guild_id=100,
            target_user_id=501,
            issuer_user_id=901,
            change_type="promotion",
            old_role_id=None,
            new_role_id=10001,
            reason="Passed trial moderation",
        )
        rc2 = db.create_rank_change(
            guild_id=100,
            target_user_id=501,
            issuer_user_id=902,
            change_type="promotion",
            old_role_id=10001,
            new_role_id=10002,
            reason="Consistent activity",
        )
        rc3 = db.create_rank_change(
            guild_id=100,
            target_user_id=502,
            issuer_user_id=902,
            change_type="demotion",
            old_role_id=10002,
            new_role_id=None,
            reason="Resigned from senior staff",
        )
        rc_other_guild = db.create_rank_change(
            guild_id=200,
            target_user_id=501,
            issuer_user_id=903,
            change_type="promotion",
            old_role_id=20001,
            new_role_id=20002,
            reason="Other guild promo",
        )

        assert rc1["case_number"] == 1
        assert rc1["old_role_id"] is None
        assert rc1["new_role_id"] == 10001
        assert rc2["case_number"] == 2
        assert rc3["case_number"] == 3
        assert rc3["new_role_id"] is None
        assert rc_other_guild["case_number"] == 1

        all_g100 = db.list_rank_changes(100)
        assert [row["case_number"] for row in all_g100] == [3, 2, 1]

        user_501 = db.list_rank_changes(100, target_user_id=501)
        assert [row["case_number"] for row in user_501] == [2, 1]
        assert len(db.list_rank_changes(100, target_user_id=501, limit=1)) == 1

        # Existing staff_shifts table remains intact for safe migration
        shift = db.start_shift(100, 501, "StaffMember")
        assert shift is not None
        ended = db.end_shift(100, 501)
        assert ended is not None
    finally:
        db.close()


# ---------------------------------------------------------------------------
# Uploads
# ---------------------------------------------------------------------------


_PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
_JPG_BYTES = b"\xff\xd8\xff\xe0" + b"\x00" * 32
_GIF89_BYTES = b"GIF89a" + b"\x00" * 32
_GIF87_BYTES = b"GIF87a" + b"\x00" * 32
_WEBP_BYTES = b"RIFF\x24\x00\x00\x00WEBP" + b"\x00" * 24


def test_upload_constants() -> None:
    assert ALLOWED_UPLOAD_SLOTS == (
        "status_banner",
        "vote_banner",
        "session_banner",
        "shutdown_banner",
        "reminder_banner",
        "ticket_banner",
        "ticket_logo",
        "bot_avatar",
    )
    assert DEFAULT_UPLOADS_DIR.parts[-2:] == ("data", "uploads")


@pytest.mark.parametrize(
    ("payload", "expected_ext"),
    [
        (_PNG_BYTES, "png"),
        (_JPG_BYTES, "jpg"),
        (_GIF89_BYTES, "gif"),
        (_GIF87_BYTES, "gif"),
        (_WEBP_BYTES, "webp"),
    ],
)
def test_validate_and_save_upload_supported_formats(
    tmp_path: Path, payload: bytes, expected_ext: str
) -> None:
    url, saved = validate_and_save_upload(
        payload,
        f"banner.{expected_ext}",
        f"image/{expected_ext}",
        guild_id=123456,
        slot="status_banner",
        uploads_dir=tmp_path,
        public_base_url="https://vector.joeysamf.dev/",
    )

    assert saved == payload
    assert url.startswith(
        f"https://vector.joeysamf.dev/uploads/123456/status_banner.{expected_ext}?v="
    )
    disk_file = tmp_path / "123456" / f"status_banner.{expected_ext}"
    assert disk_file.exists()
    assert disk_file.read_bytes() == payload


def test_validate_and_save_upload_fallback_and_cleanup(tmp_path: Path) -> None:
    # First save PNG with no public_base_url -> returns fallback_url
    url, _ = validate_and_save_upload(
        _PNG_BYTES,
        "banner.png",
        "image/png",
        guild_id=555,
        slot="reminder_banner",
        uploads_dir=tmp_path,
        public_base_url=None,
        fallback_url="https://cdn.discordapp.com/attachments/1/2/banner.png",
    )
    assert url == "https://cdn.discordapp.com/attachments/1/2/banner.png"
    assert (tmp_path / "555" / "reminder_banner.png").exists()

    # Overwrite same slot with JPEG -> stale PNG removed, empty fallback returns ""
    url2, _ = validate_and_save_upload(
        _JPG_BYTES,
        "banner.jpg",
        "image/jpeg",
        guild_id=555,
        slot="reminder_banner",
        uploads_dir=tmp_path,
        public_base_url=None,
        fallback_url=None,
    )
    assert url2 == ""
    assert not (tmp_path / "555" / "reminder_banner.png").exists()
    assert (tmp_path / "555" / "reminder_banner.jpg").exists()


def test_validate_and_save_upload_rejections(tmp_path: Path) -> None:
    # Invalid slot
    with pytest.raises(ValueError, match="slot"):
        validate_and_save_upload(
            _PNG_BYTES, "x.png", "image/png", 123, "bad_slot", uploads_dir=tmp_path
        )

    # Empty data
    with pytest.raises(ValueError, match="empty"):
        validate_and_save_upload(
            b"", "x.png", "image/png", 123, "bot_avatar", uploads_dir=tmp_path
        )

    # Oversized (> 8 MB)
    oversized = _PNG_BYTES + b"\x00" * MAX_UPLOAD_BYTES
    with pytest.raises(ValueError, match="maximum size"):
        validate_and_save_upload(
            oversized, "huge.png", "image/png", 123, "bot_avatar", uploads_dir=tmp_path
        )

    # Invalid magic bytes (spoofed SVG/text)
    with pytest.raises(ValueError, match="Unsupported image format"):
        validate_and_save_upload(
            b"<svg xmlns='http://www.w3.org/2000/svg'></svg>",
            "fake.png",
            "image/png",
            123,
            "ticket_logo",
            uploads_dir=tmp_path,
        )


def test_save_uploaded_attachment(tmp_path: Path) -> None:
    async def _run() -> None:
        attachment = SimpleNamespace(
            filename="logo.webp",
            content_type="image/webp",
            size=len(_WEBP_BYTES),
            url="https://cdn.discordapp.com/attachments/1/2/logo.webp",
            read=AsyncMock(return_value=_WEBP_BYTES),
        )

        url, data = await save_uploaded_attachment(
            attachment,  # type: ignore[arg-type]
            guild_id=777,
            slot="ticket_logo",
            uploads_dir=tmp_path,
            public_base_url="https://vector.joeysamf.dev",
        )
        assert data == _WEBP_BYTES
        assert url.startswith("https://vector.joeysamf.dev/uploads/777/ticket_logo.webp?v=")
        assert (tmp_path / "777" / "ticket_logo.webp").read_bytes() == _WEBP_BYTES

        # Without public_base_url falls back to attachment.url
        url_fallback, _ = await save_uploaded_attachment(
            attachment,  # type: ignore[arg-type]
            guild_id=777,
            slot="ticket_logo",
            uploads_dir=tmp_path,
            public_base_url=None,
        )
        assert url_fallback == attachment.url

        # Oversized attachment rejected before read() is invoked
        big_attachment = SimpleNamespace(
            filename="huge.png",
            content_type="image/png",
            size=MAX_UPLOAD_BYTES + 1,
            url="https://cdn.discordapp.com/attachments/1/2/huge.png",
            read=AsyncMock(return_value=_PNG_BYTES),
        )
        with pytest.raises(ValueError, match="maximum size"):
            await save_uploaded_attachment(
                big_attachment,  # type: ignore[arg-type]
                guild_id=777,
                slot="ticket_logo",
                uploads_dir=tmp_path,
            )
        big_attachment.read.assert_not_awaited()

    asyncio.run(_run())
