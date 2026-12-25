from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import MagicMock, patch

from erlc_bot.database import BotDatabase
from erlc_bot.status_monitor import (
    META_STATUS_WEBHOOK_MESSAGE_ID,
    META_STATUS_WEBHOOK_URL_HASH,
    BotStatusWatchdog,
    build_downtime_alert_payload,
    build_downtime_email_html,
    build_live_status_webhook_payload,
    resolve_alert_email,
    resolve_alert_user_id,
    resolve_status_interval_seconds,
    send_downtime_email_alert,
    upsert_status_webhook_message_sync,
    webhook_url_hash,
)


def test_status_env_resolvers_and_payloads() -> None:
    env = {
        "STATUS_UPDATE_INTERVAL_SECONDS": "10",
        "BOT_OWNER_IDS": "111222333,444555666",
        "STATUS_ALERT_EMAIL": "oscarlocurto@gmail.com",
    }
    assert resolve_status_interval_seconds(env) == 10
    assert resolve_status_interval_seconds({"STATUS_UPDATE_INTERVAL_SECONDS": "1"}) == 5
    assert resolve_alert_user_id(env) == "111222333"
    assert resolve_alert_user_id({**env, "STATUS_ALERT_USER_ID": "999888777"}) == "999888777"
    assert resolve_alert_email(env) == "oscarlocurto@gmail.com"

    live = build_live_status_webhook_payload(
        state="online",
        bot_name="Vector",
        guild_count=13,
        member_count=4200,
        latency_ms=42,
        active_voice_players=2,
        uptime_seconds=3665,
        commit_sha="c08eb23abcdef",
        commit_url="https://github.com/Joeysamf/Vector/commit/c08eb23abcdef",
        interval_seconds=10,
        now=1798225200,
    )
    embed = live["embeds"][0]
    assert "Online" in embed["title"]
    assert embed["color"] == 0x23A55A
    assert "<t:1798225200:T>" in embed["fields"][-1]["value"]
    assert "10s" in embed["footer"]["text"]

    alert = build_downtime_alert_payload(
        is_recovery=False,
        bot_name="Vector",
        user_id="111222333",
        reason="Connection refused",
        email_sent_to="oscarlocurto@gmail.com",
        now=1798225200,
    )
    assert "<@111222333>" in alert["content"]
    assert alert["allowed_mentions"]["users"] == ["111222333"]
    assert "down" in alert["embeds"][0]["title"].lower()


def test_upsert_status_webhook_post_patch_and_404_fallback() -> None:
    calls: list[tuple[str, str]] = []

    def fake_http(method: str, url: str, payload: dict, *, timeout: float = 8.0):
        calls.append((method, url))
        if method == "PATCH" and "/messages/555" in url:
            return 404, {"message": "Unknown Message"}
        if method == "PATCH":
            return 200, {"id": "999"}
        return 200, {"id": "777"}

    webhook = "https://discord.com/api/webhooks/12345/secret-token"
    with patch("erlc_bot.status_monitor._http_json_request", side_effect=fake_http):
        ok, mid = upsert_status_webhook_message_sync(webhook, {"embeds": []}, message_id=None)
        assert ok is True and mid == "777"
        assert calls[-1][0] == "POST" and "wait=true" in calls[-1][1]

        ok2, mid2 = upsert_status_webhook_message_sync(webhook, {"embeds": []}, message_id="999")
        assert ok2 is True and mid2 == "999"
        assert calls[-1] == ("PATCH", f"{webhook}/messages/999")

        # 404 on deleted message falls back to POST and returns new ID
        ok3, mid3 = upsert_status_webhook_message_sync(webhook, {"embeds": []}, message_id="555")
        assert ok3 is True and mid3 == "777"
        assert calls[-2][0] == "PATCH" and calls[-1][0] == "POST"


def test_downtime_email_smtp_and_missing_config() -> None:
    ok_missing, msg = send_downtime_email_alert(
        to_email="oscarlocurto@gmail.com",
        subject="Alert",
        body_text="Down",
        env={},
    )
    assert ok_missing is False
    assert "SMTP not configured" in msg

    fake_smtp = MagicMock()
    fake_smtp.__enter__.return_value = fake_smtp
    env = {
        "ALERT_SMTP_HOST": "smtp.gmail.com",
        "ALERT_SMTP_PORT": "587",
        "ALERT_SMTP_USERNAME": "alerts@example.com",
        "ALERT_SMTP_PASSWORD": "app-password",
        "ALERT_SMTP_USE_TLS": "1",
    }
    with patch("erlc_bot.status_monitor.smtplib.SMTP", return_value=fake_smtp):
        ok_sent, detail = send_downtime_email_alert(
            to_email="oscarlocurto@gmail.com",
            subject="[ALERT] Vector Down",
            body_text="Bot is down",
            env=env,
        )
    assert ok_sent is True
    assert "oscarlocurto@gmail.com" in detail
    fake_smtp.starttls.assert_called_once()
    fake_smtp.login.assert_called_once_with("alerts@example.com", "app-password")
    fake_smtp.send_message.assert_called_once()

    # Verify dark HTML alert card renders both outage & recovery with HTML escaping
    outage_html = build_downtime_email_html(
        is_recovery=False,
        bot_name="Vector",
        reason="<urlopen error [Errno 111] Connection refused>",
        health_url="http://127.0.0.1:8787/health",
        consecutive_failures=2,
        now=1798225200,
    )
    assert "OFFLINE" in outage_html
    assert "#ED4245" in outage_html
    assert "&lt;urlopen error" in outage_html
    assert "https://vector.joeysamf.dev/dashboard" in outage_html
    assert "https://vector.joeysamf.dev/admin" in outage_html

    recovery_html = build_downtime_email_html(
        is_recovery=True,
        bot_name="Vector",
        downtime_seconds=95,
        now=1798225295,
    )
    assert "RECOVERED" in recovery_html
    assert "#23A55A" in recovery_html
    assert "1m 35s" in recovery_html

    # Verify multipart HTML alternative attaches cleanly
    fake_smtp_html = MagicMock()
    fake_smtp_html.__enter__.return_value = fake_smtp_html
    with patch("erlc_bot.status_monitor.smtplib.SMTP", return_value=fake_smtp_html):
        ok_html, _ = send_downtime_email_alert(
            to_email="oscarlocurto@gmail.com",
            subject="[ALERT] Vector Down",
            body_text="Bot is down",
            html_body=outage_html,
            env=env,
        )
    assert ok_html is True
    sent_msg = fake_smtp_html.send_message.call_args.args[0]
    assert sent_msg.is_multipart()
    subtypes = [part.get_content_subtype() for part in sent_msg.walk()]
    assert "plain" in subtypes and "html" in subtypes


def test_watchdog_detects_outage_pings_emails_and_recovers(tmp_path: Path) -> None:
    webhook = "https://discord.com/api/webhooks/12345/status-token"
    env_file = tmp_path / ".env"
    env_file.write_text(
        f"STATUS_WEBHOOK_URL={webhook}\n"
        "STATUS_UPDATE_INTERVAL_SECONDS=10\n"
        "STATUS_ALERT_USER_ID=555666777\n"
        "STATUS_ALERT_EMAIL=oscarlocurto@gmail.com\n"
        "ALERT_SMTP_HOST=smtp.gmail.com\n"
        "ALERT_SMTP_PORT=587\n"
        "ALERT_SMTP_USERNAME=bot@example.com\n"
        "ALERT_SMTP_PASSWORD=secret\n",
        encoding="utf-8",
    )
    db_path = tmp_path / "bot.db"
    db = BotDatabase(db_path)
    db.set_meta(META_STATUS_WEBHOOK_MESSAGE_ID, "88888")
    db.set_meta(META_STATUS_WEBHOOK_URL_HASH, webhook_url_hash(webhook))
    db.close()

    wd = BotStatusWatchdog(
        env_path=env_file,
        db_path=db_path,
        state_path=tmp_path / "watchdog_state.json",
        failure_threshold=2,
    )

    webhook_calls: list[tuple[str, str, dict]] = []
    emails_sent: list[tuple[str | None, str]] = []

    def fake_http(method: str, url: str, payload: dict, *, timeout: float = 8.0):
        webhook_calls.append((method, url, payload))
        return 200, {"id": "88888"}

    def fake_email(*, to_email, subject, body_text, html_body=None, env=None, timeout=12.0):
        emails_sent.append((to_email, subject))
        assert html_body and "vector.joeysamf.dev/dashboard" in html_body
        return True, f"Sent to {to_email}"

    with (
        patch("erlc_bot.status_monitor._http_json_request", side_effect=fake_http),
        patch("erlc_bot.status_monitor.send_downtime_email_alert", side_effect=fake_email),
    ):
        # 1st failure: no false alarm yet
        with patch("erlc_bot.status_monitor.check_bot_health", return_value=(False, None, "Connection refused")):
            r1 = wd.check_once(now=1000.0)
            assert r1["healthy"] is False
            assert r1["alert_sent"] is False
            assert webhook_calls == []
            assert emails_sent == []

            # 2nd consecutive failure: marks status card Offline (PATCH 88888) + pings user (POST) + emails
            r2 = wd.check_once(now=1010.0)
            assert r2["alert_sent"] is True
            assert r2["email_sent"] is True
            assert len(emails_sent) == 1
            assert emails_sent[0][0] == "oscarlocurto@gmail.com"
            assert any(m == "PATCH" and "/messages/88888" in u for m, u, _ in webhook_calls)
            assert any(
                m == "POST" and "<@555666777>" in p.get("content", "")
                for m, _, p in webhook_calls
            )

            # 3rd failure while already down: does NOT spam repeat alerts
            r3 = wd.check_once(now=1020.0)
            assert r3["alert_sent"] is False
            assert len(emails_sent) == 1

        # Recovery: sends Back Online Discord alert + recovery email
        with patch("erlc_bot.status_monitor.check_bot_health", return_value=(True, {"ok": True}, "ok")):
            r4 = wd.check_once(now=1100.0)
            assert r4["healthy"] is True
            assert r4["recovery_sent"] is True
            assert r4["email_sent"] is True
            assert len(emails_sent) == 2
            assert "RECOVERED" in emails_sent[1][1]


def test_bot_live_status_webhook_persists_message_id(tmp_path: Path, monkeypatch) -> None:
    from erlc_bot.main import ErlcBot

    webhook = "https://discord.com/api/webhooks/12345/live-token"
    monkeypatch.setenv("STATUS_WEBHOOK_URL", webhook)
    monkeypatch.setenv("STATUS_UPDATE_INTERVAL_SECONDS", "10")

    async def _run() -> None:
        bot = ErlcBot(
            config_path=tmp_path / "guilds.json",
            enable_dashboard=False,
            enable_lifecycle_webhooks=True,
            license_mode="disabled",
        )
        seen_ids: list[str | None] = []

        def fake_upsert(url, payload, *, message_id=None, timeout=8.0):
            seen_ids.append(message_id)
            return True, "424242"

        with patch(
            "erlc_bot.status_monitor.upsert_status_webhook_message_sync",
            side_effect=fake_upsert,
        ):
            assert await bot._push_live_status_webhook(state="online") is True
            assert await bot._push_live_status_webhook(state="online") is True

        assert seen_ids == [None, "424242"]
        assert bot.db.get_meta(META_STATUS_WEBHOOK_MESSAGE_ID) == "424242"
        await bot.close()

    asyncio.run(_run())
