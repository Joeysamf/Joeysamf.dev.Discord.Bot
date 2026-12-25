"""Live bot status Discord webhook updater (10s in-place edits) and out-of-band downtime watchdog.

Designed to use **only Python standard library modules at import time** so the standalone
host watchdog (``python3 -m erlc_bot.status_monitor``) can run on the host OS independently
of the Docker container or virtualenv, even if the bot container crashes or hangs.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import html
import json
import logging
import os
import smtplib
import sqlite3
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from email.message import EmailMessage
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

META_STATUS_WEBHOOK_MESSAGE_ID = "status_webhook_message_id"
META_STATUS_WEBHOOK_URL_HASH = "status_webhook_url_hash"

DEFAULT_STATUS_INTERVAL_SECONDS = 10
MIN_STATUS_INTERVAL_SECONDS = 5
MAX_STATUS_INTERVAL_SECONDS = 300
DEFAULT_WATCHDOG_FAILURE_THRESHOLD = 2
DEFAULT_HEALTH_URL = "http://127.0.0.1:8787/health"
DEFAULT_GITHUB_REPO_URL = "https://github.com/Joeysamf/Vector"


def _safe_webhook_url(raw: str | None) -> str | None:
    if not raw or not isinstance(raw, str):
        return None
    cleaned = raw.strip()
    if not cleaned:
        return None
    parsed = urllib.parse.urlparse(cleaned)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return None
    return cleaned


def _format_uptime(seconds: float) -> str:
    total = max(0, int(round(seconds)))
    days, rem = divmod(total, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, secs = divmod(rem, 60)
    parts: list[str] = []
    if days:
        parts.append(f"{days}d")
    if hours:
        parts.append(f"{hours}h")
    if minutes:
        parts.append(f"{minutes}m")
    parts.append(f"{secs}s")
    return " ".join(parts)


def webhook_url_hash(webhook_url: str) -> str:
    return hashlib.sha256(webhook_url.strip().encode("utf-8")).hexdigest()[:16]


def resolve_status_webhook_url(env: dict[str, str] | None = None) -> str | None:
    src = env if env is not None else os.environ
    return _safe_webhook_url(src.get("STATUS_WEBHOOK_URL", ""))


def resolve_status_interval_seconds(env: dict[str, str] | None = None) -> int:
    src = env if env is not None else os.environ
    raw = str(src.get("STATUS_UPDATE_INTERVAL_SECONDS", "")).strip()
    if not raw:
        return DEFAULT_STATUS_INTERVAL_SECONDS
    try:
        val = int(raw)
    except ValueError:
        return DEFAULT_STATUS_INTERVAL_SECONDS
    return max(MIN_STATUS_INTERVAL_SECONDS, min(MAX_STATUS_INTERVAL_SECONDS, val))


def resolve_alert_user_id(env: dict[str, str] | None = None) -> str | None:
    src = env if env is not None else os.environ
    explicit = str(src.get("STATUS_ALERT_USER_ID", "")).strip()
    if explicit.isdigit():
        return explicit
    owners_raw = str(src.get("BOT_OWNER_IDS", "")).strip()
    for part in owners_raw.replace(";", ",").split(","):
        cleaned = part.strip()
        if cleaned.isdigit():
            return cleaned
    return None


def resolve_alert_email(env: dict[str, str] | None = None) -> str | None:
    src = env if env is not None else os.environ
    raw = str(src.get("STATUS_ALERT_EMAIL", "")).strip()
    if raw and "@" in raw and "." in raw.split("@", 1)[-1]:
        return raw
    return None


def load_env_file(path: Path) -> dict[str, str]:
    """Parse a standard ``.env`` file into a dict without external dependencies."""
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    try:
        for raw_line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, val = line.split("=", 1)
            key = key.strip()
            if not key:
                continue
            val = val.strip()
            if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
                val = val[1:-1]
            values[key] = val
    except OSError:
        logger.warning("Could not read env file at %s", path)
    return values


def build_live_status_webhook_payload(
    *,
    state: str,
    bot_name: str = "Vector",
    guild_count: int | None = None,
    member_count: int | None = None,
    latency_ms: int | None = None,
    active_voice_players: int | None = None,
    uptime_seconds: float | None = None,
    commit_sha: str | None = None,
    commit_url: str | None = None,
    interval_seconds: int = DEFAULT_STATUS_INTERVAL_SECONDS,
    reason: str | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Build the live bot status Discord webhook embed payload."""
    ts = int(time.time() if now is None else now)
    norm_state = state.strip().lower()
    if norm_state == "online":
        title = f"🟢 {bot_name} — Online & Operational"
        color = 0x23A55A
        status_label = "🟢 Online"
        desc = "All core services, Discord gateway, and web dashboard are responding normally."
    elif norm_state in ("restarting", "degraded"):
        title = f"🟡 {bot_name} — Restarting / Degraded"
        color = 0xF0B232
        status_label = "🟡 Restarting" if norm_state == "restarting" else "🟡 Degraded"
        desc = reason or "Bot is restarting or reconnecting to Discord."
    else:
        title = f"🔴 {bot_name} — Offline / Down"
        color = 0xED4245
        status_label = "🔴 Offline"
        desc = reason or "The bot is currently unreachable or stopped."

    fields: list[dict[str, Any]] = [
        {"name": "Status", "value": status_label, "inline": True},
        {
            "name": "Gateway Ping",
            "value": f"`{latency_ms} ms`" if latency_ms is not None and latency_ms >= 0 else "`—`",
            "inline": True,
        },
        {
            "name": "Servers",
            "value": f"**{guild_count:,}**" if guild_count is not None else "—",
            "inline": True,
        },
    ]
    if member_count is not None:
        fields.append({"name": "Members", "value": f"**{member_count:,}**", "inline": True})
    if active_voice_players is not None:
        fields.append(
            {"name": "Voice Sessions", "value": f"**{active_voice_players}**", "inline": True}
        )
    if uptime_seconds is not None:
        fields.append({"name": "Uptime", "value": _format_uptime(uptime_seconds), "inline": True})
    if commit_sha:
        short_sha = commit_sha[:7]
        val = f"[`{short_sha}`]({commit_url})" if commit_url else f"`{short_sha}`"
        fields.append({"name": "Version", "value": val, "inline": True})

    fields.append(
        {
            "name": "Last Updated",
            "value": f"<t:{ts}:T> (<t:{ts}:R>)",
            "inline": False,
        }
    )

    embed: dict[str, Any] = {
        "title": title,
        "description": desc[:1000],
        "color": color,
        "fields": fields,
        "footer": {"text": f"Live Status Monitor • Updates every {interval_seconds}s"},
        "timestamp": datetime.fromtimestamp(ts, tz=timezone.utc).isoformat(),
    }
    return {"embeds": [embed]}


def build_downtime_alert_payload(
    *,
    is_recovery: bool,
    bot_name: str = "Vector",
    user_id: str | None = None,
    reason: str = "Health check failed",
    downtime_seconds: float | None = None,
    email_sent_to: str | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Build a fresh Discord webhook alert message that pings the owner on outage/recovery."""
    ts = int(time.time() if now is None else now)
    mention = f"<@{user_id}>" if user_id and str(user_id).isdigit() else ""
    allowed_mentions: dict[str, Any] = (
        {"parse": [], "users": [str(user_id)]}
        if user_id and str(user_id).isdigit()
        else {"parse": []}
    )

    if is_recovery:
        title = f"✅ {bot_name} Is Back Online"
        color = 0x23A55A
        desc = f"**{bot_name}** has recovered and is passing health checks again."
        fields: list[dict[str, Any]] = [
            {"name": "Recovered At", "value": f"<t:{ts}:F> (<t:{ts}:R>)", "inline": False}
        ]
        if downtime_seconds is not None:
            fields.append(
                {"name": "Total Downtime", "value": _format_uptime(downtime_seconds), "inline": True}
            )
    else:
        title = f"🚨 ALERT: {bot_name} Is Down!"
        color = 0xED4245
        desc = f"**{bot_name}** failed consecutive health checks and appears to be offline."
        fields = [
            {"name": "Reason", "value": reason[:500] or "Unreachable", "inline": False},
            {"name": "Detected At", "value": f"<t:{ts}:F> (<t:{ts}:R>)", "inline": False},
        ]

    if email_sent_to:
        fields.append({"name": "Email Alert", "value": f"Sent to `{email_sent_to}`", "inline": True})

    payload: dict[str, Any] = {
        "allowed_mentions": allowed_mentions,
        "embeds": [
            {
                "title": title,
                "description": desc,
                "color": color,
                "fields": fields,
                "timestamp": datetime.fromtimestamp(ts, tz=timezone.utc).isoformat(),
            }
        ],
    }
    if mention:
        payload["content"] = (
            f"{mention} **{bot_name} is back online!**"
            if is_recovery
            else f"{mention} **{bot_name} is DOWN!** Immediate attention needed."
        )
    return payload


def _http_json_request(
    method: str,
    url: str,
    payload: dict[str, Any],
    *,
    timeout: float = 8.0,
) -> tuple[int, dict[str, Any] | None]:
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        method=method,
        headers={
            "Content-Type": "application/json",
            "User-Agent": "VectorStatusMonitor/1.0",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status = int(getattr(resp, "status", 200))
            raw = resp.read().decode("utf-8", errors="replace")
            if raw.strip():
                try:
                    parsed = json.loads(raw)
                    return status, parsed if isinstance(parsed, dict) else None
                except json.JSONDecodeError:
                    return status, None
            return status, None
    except urllib.error.HTTPError as exc:
        try:
            raw_err = exc.read().decode("utf-8", errors="replace")
            parsed_err = json.loads(raw_err) if raw_err.strip() else None
        except Exception:
            parsed_err = None
        return int(exc.code), parsed_err if isinstance(parsed_err, dict) else None
    except Exception as exc:
        logger.debug("Webhook HTTP %s failed: %s", method, exc)
        return 0, None


def _append_query_wait(webhook_url: str) -> str:
    parsed = urllib.parse.urlparse(webhook_url)
    qs = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
    qs["wait"] = ["true"]
    return urllib.parse.urlunparse(
        parsed._replace(query=urllib.parse.urlencode(qs, doseq=True))
    )


def _webhook_message_url(webhook_url: str, message_id: str) -> str:
    parsed = urllib.parse.urlparse(webhook_url)
    base_path = parsed.path.rstrip("/") + f"/messages/{message_id}"
    return urllib.parse.urlunparse(parsed._replace(path=base_path))


def upsert_status_webhook_message_sync(
    webhook_url: str | None,
    payload: dict[str, Any],
    *,
    message_id: str | None = None,
    timeout: float = 8.0,
) -> tuple[bool, str | None]:
    """Edit an existing Discord status webhook message, or create a new one if absent/deleted."""
    cleaned = _safe_webhook_url(webhook_url)
    if not cleaned:
        return False, message_id

    if message_id and str(message_id).isdigit():
        edit_url = _webhook_message_url(cleaned, str(message_id))
        status, data = _http_json_request("PATCH", edit_url, payload, timeout=timeout)
        if 200 <= status < 300:
            returned_id = str(data["id"]) if isinstance(data, dict) and data.get("id") else str(message_id)
            return True, returned_id
        if status == 429:
            logger.debug("Status webhook PATCH rate-limited (429); will retry next cycle.")
            return False, str(message_id)
        if status not in (404, 400):
            logger.warning("Status webhook PATCH returned HTTP %s", status)
            return False, str(message_id)
        # Message deleted or invalid -> fall through to POST a fresh message

    post_url = _append_query_wait(cleaned)
    status, data = _http_json_request("POST", post_url, payload, timeout=timeout)
    if 200 <= status < 300:
        new_id = str(data["id"]) if isinstance(data, dict) and data.get("id") else None
        return True, new_id
    logger.warning("Status webhook POST returned HTTP %s", status)
    return False, None


async def upsert_status_webhook_message(
    webhook_url: str | None,
    payload: dict[str, Any],
    *,
    message_id: str | None = None,
    timeout: float = 8.0,
) -> tuple[bool, str | None]:
    """Async wrapper around :func:`upsert_status_webhook_message_sync`."""
    return await asyncio.to_thread(
        upsert_status_webhook_message_sync,
        webhook_url,
        payload,
        message_id=message_id,
        timeout=timeout,
    )


def send_webhook_alert_sync(
    webhook_url: str | None,
    payload: dict[str, Any],
    *,
    timeout: float = 8.0,
) -> bool:
    cleaned = _safe_webhook_url(webhook_url)
    if not cleaned:
        return False
    status, _ = _http_json_request("POST", cleaned, payload, timeout=timeout)
    if 200 <= status < 300:
        return True
    logger.warning("Downtime Discord webhook alert returned HTTP %s", status)
    return False


def build_downtime_email_html(
    *,
    is_recovery: bool,
    bot_name: str = "Vector",
    reason: str = "Health check failed",
    health_url: str = DEFAULT_HEALTH_URL,
    consecutive_failures: int = 2,
    downtime_seconds: float | None = None,
    dashboard_base_url: str = "https://vector.joeysamf.dev",
    is_preview: bool = False,
    now: float | None = None,
) -> str:
    """Render a dark Vector-themed HTML alert card for downtime or recovery emails."""
    ts = time.time() if now is None else float(now)
    dt_utc = datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%b %d, %Y at %H:%M:%S UTC")
    base = (dashboard_base_url or "https://vector.joeysamf.dev").strip().rstrip("/")
    icon_url = f"{base}/assets/icon-192.png"
    dash_url = f"{base}/dashboard"
    admin_url = f"{base}/admin"
    live_health_url = f"{base}/health"

    if is_recovery:
        accent = "#23A55A"
        badge_bg = "#123524"
        badge_border = "#23A55A"
        badge_text = "RECOVERED · BACK ONLINE"
        headline = f"{bot_name} Is Back Online"
        subline = (
            f"{bot_name} has recovered and is passing health checks again."
            if not is_preview
            else f"Preview alert: {bot_name} recovery notification."
        )
        time_label = "Recovered At"
        metric_label = "Total Downtime"
        metric_val = _format_uptime(downtime_seconds) if downtime_seconds is not None else "—"
        detail_label = "Health Endpoint"
        detail_val = health_url
    else:
        accent = "#ED4245"
        badge_bg = "#3A1417"
        badge_border = "#ED4245"
        badge_text = "OFFLINE · ACTION REQUIRED" if not is_preview else "OFFLINE PREVIEW · TEST ALERT"
        headline = f"{bot_name} Is Down"
        subline = (
            f"{bot_name} failed {consecutive_failures} consecutive health checks and appears to be unreachable."
            if not is_preview
            else f"This is a test preview of your outage alert — {bot_name} is currently ONLINE and healthy."
        )
        time_label = "Detected At"
        metric_label = "Failed Checks"
        metric_val = f"{consecutive_failures} consecutive"
        detail_label = "Error Details"
        detail_val = reason or "Unreachable"

    preview_banner = (
        '<tr><td style="padding:0 28px 18px;">'
        '<div style="background:#1e222b;border:1px solid #38bdf8;border-radius:10px;'
        'padding:11px 14px;color:#bae6fd;font-size:13px;line-height:1.45;">'
        "<strong>Preview Mode:</strong> Your live Vector bot is currently online and healthy. "
        "This email shows the exact dark alert card sent during a real outage."
        "</div></td></tr>"
        if is_preview
        else ""
    )

    return f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width,initial-scale=1">
  <title>{html.escape(headline)}</title>
</head>
<body style="margin:0;padding:0;background-color:#07080b;color:#f4f4f6;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Helvetica,Arial,sans-serif;">
  <table role="presentation" width="100%" cellspacing="0" cellpadding="0" border="0" style="background-color:#07080b;padding:32px 14px;">
    <tr>
      <td align="center">
        <table role="presentation" width="100%" cellspacing="0" cellpadding="0" border="0" style="max-width:580px;background-color:#111318;border:1px solid #232732;border-radius:16px;overflow:hidden;">
          <tr>
            <td style="height:6px;background-color:{accent};font-size:0;line-height:0;">&nbsp;</td>
          </tr>
          <tr>
            <td style="padding:26px 28px 16px;">
              <table role="presentation" width="100%" cellspacing="0" cellpadding="0" border="0">
                <tr>
                  <td width="48" valign="middle">
                    <img src="{html.escape(icon_url)}" width="40" height="40" alt="{html.escape(bot_name)}" style="display:block;border-radius:10px;border:1px solid #2b303d;">
                  </td>
                  <td valign="middle" style="padding-left:12px;">
                    <div style="font-size:17px;font-weight:700;color:#ffffff;letter-spacing:-0.01em;">{html.escape(bot_name)}</div>
                    <div style="font-size:12px;color:#8e94a4;">Status Watchdog Monitor</div>
                  </td>
                  <td align="right" valign="middle">
                    <span style="display:inline-block;padding:5px 10px;border-radius:999px;background-color:{badge_bg};border:1px solid {badge_border};color:#ffffff;font-size:11px;font-weight:700;letter-spacing:0.04em;">{html.escape(badge_text)}</span>
                  </td>
                </tr>
              </table>
            </td>
          </tr>
          <tr>
            <td style="padding:4px 28px 18px;">
              <h1 style="margin:0 0 8px;font-size:23px;line-height:1.25;font-weight:700;color:#ffffff;">{html.escape(headline)}</h1>
              <p style="margin:0;font-size:14.5px;line-height:1.55;color:#b8becb;">{html.escape(subline)}</p>
            </td>
          </tr>
          {preview_banner}
          <tr>
            <td style="padding:0 28px 20px;">
              <table role="presentation" width="100%" cellspacing="0" cellpadding="0" border="0" style="background-color:#0b0d11;border:1px solid #20242e;border-radius:12px;">
                <tr>
                  <td style="padding:14px 16px;border-bottom:1px solid #1c2029;width:50%;">
                    <div style="font-size:11px;text-transform:uppercase;letter-spacing:0.06em;color:#7e8596;margin-bottom:4px;">{html.escape(time_label)}</div>
                    <div style="font-size:13.5px;font-weight:600;color:#f4f4f6;">{html.escape(dt_utc)}</div>
                  </td>
                  <td style="padding:14px 16px;border-bottom:1px solid #1c2029;width:50%;">
                    <div style="font-size:11px;text-transform:uppercase;letter-spacing:0.06em;color:#7e8596;margin-bottom:4px;">{html.escape(metric_label)}</div>
                    <div style="font-size:13.5px;font-weight:600;color:#f4f4f6;">{html.escape(metric_val)}</div>
                  </td>
                </tr>
                <tr>
                  <td colspan="2" style="padding:14px 16px;border-bottom:1px solid #1c2029;">
                    <div style="font-size:11px;text-transform:uppercase;letter-spacing:0.06em;color:#7e8596;margin-bottom:4px;">{html.escape(detail_label)}</div>
                    <div style="font-family:ui-monospace,SFMono-Regular,Menlo,Monaco,Consolas,monospace;font-size:12.5px;color:#e5e7eb;word-break:break-word;">{html.escape(detail_val[:500])}</div>
                  </td>
                </tr>
                <tr>
                  <td colspan="2" style="padding:12px 16px;">
                    <div style="font-size:11px;text-transform:uppercase;letter-spacing:0.06em;color:#7e8596;margin-bottom:4px;">Monitored Endpoint</div>
                    <div style="font-family:ui-monospace,SFMono-Regular,Menlo,Monaco,Consolas,monospace;font-size:12px;color:#9ca3af;">{html.escape(health_url)}</div>
                  </td>
                </tr>
              </table>
            </td>
          </tr>
          <tr>
            <td style="padding:0 28px 26px;">
              <table role="presentation" cellspacing="0" cellpadding="0" border="0">
                <tr>
                  <td style="padding-right:10px;">
                    <a href="{html.escape(dash_url)}" style="display:inline-block;padding:10px 18px;border-radius:10px;background-color:#eb5816;color:#ffffff;font-size:13.5px;font-weight:700;text-decoration:none;">Open Dashboard</a>
                  </td>
                  <td style="padding-right:10px;">
                    <a href="{html.escape(admin_url)}" style="display:inline-block;padding:10px 16px;border-radius:10px;background-color:#1b1f29;border:1px solid #2e3444;color:#f4f4f6;font-size:13.5px;font-weight:600;text-decoration:none;">Owner Admin</a>
                  </td>
                  <td>
                    <a href="{html.escape(live_health_url)}" style="display:inline-block;padding:10px 16px;border-radius:10px;background-color:#1b1f29;border:1px solid #2e3444;color:#f4f4f6;font-size:13.5px;font-weight:600;text-decoration:none;">Check /health</a>
                  </td>
                </tr>
              </table>
            </td>
          </tr>
          <tr>
            <td style="padding:14px 28px;background-color:#0c0e13;border-top:1px solid #1d212b;font-size:12px;color:#757c8c;">
              Sent automatically by <strong style="color:#c5cad6;">{html.escape(bot_name)} Out-of-Band Watchdog</strong> · Checks health every 10 seconds
            </td>
          </tr>
        </table>
      </td>
    </tr>
  </table>
</body>
</html>"""


def send_downtime_email_alert(
    *,
    to_email: str | None,
    subject: str,
    body_text: str,
    html_body: str | None = None,
    env: dict[str, str] | None = None,
    timeout: float = 12.0,
) -> tuple[bool, str]:
    """Send a downtime or recovery alert email via SMTP (plain-text + optional HTML card)."""
    if not to_email or "@" not in to_email:
        return False, "No valid recipient email configured."

    src = env if env is not None else os.environ
    smtp_host = str(src.get("ALERT_SMTP_HOST", "")).strip()
    smtp_user = str(src.get("ALERT_SMTP_USERNAME", "")).strip()
    smtp_pass = str(src.get("ALERT_SMTP_PASSWORD", "")).strip()
    smtp_from = str(src.get("ALERT_SMTP_FROM", "")).strip() or smtp_user
    use_tls = str(src.get("ALERT_SMTP_USE_TLS", "1")).strip().lower() not in ("0", "false", "no")
    try:
        smtp_port = int(str(src.get("ALERT_SMTP_PORT", "587")).strip() or "587")
    except ValueError:
        smtp_port = 587

    if not smtp_host or not smtp_from:
        return False, "SMTP not configured (set ALERT_SMTP_HOST and ALERT_SMTP_USERNAME/ALERT_SMTP_PASSWORD)."

    msg = EmailMessage()
    msg["From"] = smtp_from
    msg["To"] = to_email
    msg["Subject"] = subject
    msg.set_content(body_text)
    if html_body:
        msg.add_alternative(html_body, subtype="html")

    try:
        if smtp_port == 465:
            ctx = ssl.create_default_context()
            with smtplib.SMTP_SSL(smtp_host, smtp_port, timeout=timeout, context=ctx) as client:
                if smtp_user and smtp_pass:
                    client.login(smtp_user, smtp_pass)
                client.send_message(msg)
        else:
            with smtplib.SMTP(smtp_host, smtp_port, timeout=timeout) as client:
                client.ehlo()
                if use_tls:
                    ctx = ssl.create_default_context()
                    client.starttls(context=ctx)
                    client.ehlo()
                if smtp_user and smtp_pass:
                    client.login(smtp_user, smtp_pass)
                client.send_message(msg)
        return True, f"Sent to {to_email}"
    except Exception as exc:
        logger.warning("Failed sending downtime email to %s: %s", to_email, exc)
        return False, str(exc)


async def send_downtime_email_alert_async(
    *,
    to_email: str | None,
    subject: str,
    body_text: str,
    html_body: str | None = None,
    env: dict[str, str] | None = None,
) -> tuple[bool, str]:
    return await asyncio.to_thread(
        send_downtime_email_alert,
        to_email=to_email,
        subject=subject,
        body_text=body_text,
        html_body=html_body,
        env=env,
    )


def _read_status_message_id_from_db(db_path: Path, webhook_url: str) -> str | None:
    if not db_path.is_file():
        return None
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=2.0)
        try:
            rows = dict(
                conn.execute(
                    "SELECT key, value FROM bot_meta WHERE key IN (?, ?)",
                    (META_STATUS_WEBHOOK_MESSAGE_ID, META_STATUS_WEBHOOK_URL_HASH),
                ).fetchall()
            )
        finally:
            conn.close()
    except sqlite3.Error:
        return None
    saved_hash = rows.get(META_STATUS_WEBHOOK_URL_HASH)
    if saved_hash and saved_hash != webhook_url_hash(webhook_url):
        return None
    msg_id = rows.get(META_STATUS_WEBHOOK_MESSAGE_ID)
    return str(msg_id) if msg_id and str(msg_id).isdigit() else None


def check_bot_health(health_url: str, *, timeout: float = 4.0) -> tuple[bool, dict[str, Any] | None, str]:
    """Probe the bot's local ``/health`` endpoint."""
    try:
        req = urllib.request.Request(health_url, headers={"User-Agent": "VectorWatchdog/1.0"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status = int(getattr(resp, "status", 200))
            raw = resp.read().decode("utf-8", errors="replace")
            if status != 200:
                return False, None, f"HTTP {status}"
            data = json.loads(raw) if raw.strip() else {}
            if isinstance(data, dict) and data.get("ok"):
                return True, data, "ok"
            return False, data if isinstance(data, dict) else None, "Health endpoint returned ok=false"
    except Exception as exc:
        return False, None, str(exc)


class BotStatusWatchdog:
    """Out-of-band watchdog that detects bot crashes/hangs and fires Discord pings + email alerts."""

    def __init__(
        self,
        *,
        env_path: Path = Path("/opt/vector/.env"),
        db_path: Path = Path("/opt/vector/data/bot.db"),
        state_path: Path = Path("/opt/vector/data/watchdog_state.json"),
        health_url: str | None = None,
        failure_threshold: int = DEFAULT_WATCHDOG_FAILURE_THRESHOLD,
        bot_name: str = "Vector",
    ) -> None:
        self.env_path = env_path
        self.db_path = db_path
        self.state_path = state_path
        self.explicit_health_url = health_url
        self.failure_threshold = max(1, int(failure_threshold))
        self.bot_name = bot_name

    def _effective_env(self) -> dict[str, str]:
        merged = dict(os.environ)
        file_env = load_env_file(self.env_path)
        merged.update(file_env)
        return merged

    def _resolve_health_url(self, env: dict[str, str]) -> str:
        if self.explicit_health_url:
            return self.explicit_health_url
        port = str(env.get("DASHBOARD_PORT", "8787")).strip() or "8787"
        return f"http://127.0.0.1:{port}/health"

    def _load_state(self) -> dict[str, Any]:
        if not self.state_path.is_file():
            return {"consecutive_failures": 0, "is_down": False, "down_since": None, "last_ok_at": None}
        try:
            raw = json.loads(self.state_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                return raw
        except (OSError, json.JSONDecodeError):
            pass
        return {"consecutive_failures": 0, "is_down": False, "down_since": None, "last_ok_at": None}

    def _save_state(self, state: dict[str, Any]) -> None:
        try:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.state_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(state, indent=2), encoding="utf-8")
            tmp.replace(self.state_path)
        except OSError as exc:
            logger.debug("Could not persist watchdog state: %s", exc)

    def check_once(self, *, now: float | None = None) -> dict[str, Any]:
        ts = time.time() if now is None else float(now)
        env = self._effective_env()
        health_url = self._resolve_health_url(env)
        status_webhook = resolve_status_webhook_url(env)
        error_webhook = _safe_webhook_url(env.get("ERROR_WEBHOOK_URL", ""))
        alert_user_id = resolve_alert_user_id(env)
        alert_email = resolve_alert_email(env)
        interval_sec = resolve_status_interval_seconds(env)

        state = self._load_state()
        healthy, health_data, detail = check_bot_health(health_url)

        result: dict[str, Any] = {
            "healthy": healthy,
            "detail": detail,
            "alert_sent": False,
            "recovery_sent": False,
            "email_sent": False,
        }

        if healthy:
            was_down = bool(state.get("is_down"))
            down_since = state.get("down_since")
            state["consecutive_failures"] = 0
            state["is_down"] = False
            state["down_since"] = None
            state["last_ok_at"] = ts
            self._save_state(state)

            if was_down:
                downtime_sec = (
                    max(0.0, ts - float(down_since))
                    if isinstance(down_since, (int, float))
                    else None
                )
                email_ok = False
                if alert_email:
                    dash_base = str(env.get("DASHBOARD_BASE_URL", "")).strip() or "https://vector.joeysamf.dev"
                    recovery_html = build_downtime_email_html(
                        is_recovery=True,
                        bot_name=self.bot_name,
                        health_url=health_url,
                        downtime_seconds=downtime_sec,
                        dashboard_base_url=dash_base,
                        now=ts,
                    )
                    email_ok, _ = send_downtime_email_alert(
                        to_email=alert_email,
                        subject=f"[RECOVERED] {self.bot_name} Discord Bot is Back Online",
                        body_text=(
                            f"{self.bot_name} is back online and passing health checks.\n"
                            f"Recovered at: {datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()}\n"
                            + (
                                f"Total downtime: {_format_uptime(downtime_sec)}\n"
                                if downtime_sec is not None
                                else ""
                            )
                        ),
                        html_body=recovery_html,
                        env=env,
                    )
                alert_payload = build_downtime_alert_payload(
                    is_recovery=True,
                    bot_name=self.bot_name,
                    user_id=alert_user_id,
                    downtime_seconds=downtime_sec,
                    email_sent_to=alert_email if email_ok else None,
                    now=ts,
                )
                alert_target = status_webhook or error_webhook
                if alert_target:
                    send_webhook_alert_sync(alert_target, alert_payload)
                result["recovery_sent"] = True
                result["email_sent"] = email_ok
            return result

        # Health check failed
        failures = int(state.get("consecutive_failures") or 0) + 1
        state["consecutive_failures"] = failures
        if not state.get("is_down") and failures >= self.failure_threshold:
            state["is_down"] = True
            state["down_since"] = ts

            email_ok = False
            if alert_email:
                dash_base = str(env.get("DASHBOARD_BASE_URL", "")).strip() or "https://vector.joeysamf.dev"
                outage_html = build_downtime_email_html(
                    is_recovery=False,
                    bot_name=self.bot_name,
                    reason=detail,
                    health_url=health_url,
                    consecutive_failures=failures,
                    dashboard_base_url=dash_base,
                    now=ts,
                )
                email_ok, email_detail = send_downtime_email_alert(
                    to_email=alert_email,
                    subject=f"[ALERT] {self.bot_name} Discord Bot Is DOWN!",
                    body_text=(
                        f"ALERT: {self.bot_name} failed {failures} consecutive health checks "
                        f"and appears to be offline.\n\n"
                        f"Health endpoint: {health_url}\n"
                        f"Error: {detail}\n"
                        f"Detected at: {datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()}\n"
                    ),
                    html_body=outage_html,
                    env=env,
                )
                if not email_ok:
                    logger.warning("Downtime email alert not sent: %s", email_detail)

            # 1. Update live status card in-place to Offline
            if status_webhook:
                msg_id = _read_status_message_id_from_db(self.db_path, status_webhook)
                offline_payload = build_live_status_webhook_payload(
                    state="offline",
                    bot_name=self.bot_name,
                    interval_seconds=interval_sec,
                    reason=f"Bot health check failed ({detail}).",
                    now=ts,
                )
                upsert_status_webhook_message_sync(
                    status_webhook, offline_payload, message_id=msg_id
                )

            # 2. Post a fresh Discord ping alert (<@USER_ID>)
            alert_payload = build_downtime_alert_payload(
                is_recovery=False,
                bot_name=self.bot_name,
                user_id=alert_user_id,
                reason=detail,
                email_sent_to=alert_email if email_ok else None,
                now=ts,
            )
            sent_targets: set[str] = set()
            for target in (status_webhook, error_webhook):
                if target and target not in sent_targets:
                    send_webhook_alert_sync(target, alert_payload)
                    sent_targets.add(target)

            result["alert_sent"] = True
            result["email_sent"] = email_ok

        self._save_state(state)
        return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Vector live status watchdog & downtime alerter")
    parser.add_argument("--env-file", default="/opt/vector/.env", help="Path to .env file")
    parser.add_argument("--db-path", default="/opt/vector/data/bot.db", help="Path to SQLite bot.db")
    parser.add_argument(
        "--state-file",
        default="/opt/vector/data/watchdog_state.json",
        help="Path to persisted watchdog state JSON",
    )
    parser.add_argument("--health-url", default=None, help="Override bot /health URL")
    parser.add_argument(
        "--failures",
        type=int,
        default=DEFAULT_WATCHDOG_FAILURE_THRESHOLD,
        help="Consecutive failed checks before alerting (default: 2)",
    )
    parser.add_argument("--once", action="store_true", help="Run a single health check and exit")
    parser.add_argument(
        "--test-email",
        action="store_true",
        help="Send a test downtime alert email using configured SMTP settings and exit",
    )
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )
    watchdog = BotStatusWatchdog(
        env_path=Path(args.env_file),
        db_path=Path(args.db_path),
        state_path=Path(args.state_file),
        health_url=args.health_url,
        failure_threshold=args.failures,
    )

    if args.test_email:
        env = watchdog._effective_env()
        recipient = resolve_alert_email(env)
        dash_base = str(env.get("DASHBOARD_BASE_URL", "")).strip() or "https://vector.joeysamf.dev"
        health_url = watchdog._resolve_health_url(env)
        preview_html = build_downtime_email_html(
            is_recovery=False,
            bot_name=watchdog.bot_name,
            reason="<urlopen error [Errno 111] Connection refused>",
            health_url=health_url,
            consecutive_failures=watchdog.failure_threshold,
            dashboard_base_url=dash_base,
            is_preview=True,
        )
        ok, detail = send_downtime_email_alert(
            to_email=recipient,
            subject="[ALERT] Vector Discord Bot Is DOWN! (HTML Preview)",
            body_text=(
                "Preview alert: Vector failed 2 consecutive health checks.\n"
                "(This is a test preview — Vector is currently ONLINE and healthy.)"
            ),
            html_body=preview_html,
            env=env,
        )
        print(f"TEST_EMAIL_OK={ok}: {detail}")
        return 0 if ok else 1

    if args.once:
        res = watchdog.check_once()
        logger.info("Watchdog check: %s", res)
        return 0

    logger.info("Starting Vector out-of-band status watchdog (env=%s)", args.env_file)
    while True:
        try:
            res = watchdog.check_once()
            if res.get("alert_sent") or res.get("recovery_sent"):
                logger.warning("Watchdog event: %s", res)
        except Exception:
            logger.exception("Unhandled error in watchdog loop")
        interval = resolve_status_interval_seconds(watchdog._effective_env())
        time.sleep(interval)


if __name__ == "__main__":
    raise SystemExit(main())
