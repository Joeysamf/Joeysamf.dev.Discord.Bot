from __future__ import annotations

from pathlib import Path

from erlc_bot.admin_panel import _fmt_ts_html
from erlc_bot.erlc_intel import _render_telemetry_svg
from erlc_bot.transcripts import TicketTranscript, render_transcript_html


def test_shared_fx_js_local_timezone_helpers() -> None:
    fx_path = Path(__file__).resolve().parent.parent / "erlc_bot" / "web" / "shared" / "fx.js"
    js = fx_path.read_text(encoding="utf-8")
    assert "vectorFormatLocalTime" in js
    assert "vectorFormatLocalTimes" in js
    assert "data-local-utc-hours" in js
    assert "data-local-tz-label" in js
    assert "Intl.DateTimeFormat" in js


def test_transcript_html_renders_local_time_tags_and_formatter() -> None:
    transcript = TicketTranscript(
        transcript_id="tr_local_tz_1",
        guild_id=100,
        guild_name="Test RP",
        guild_icon_url=None,
        channel_id=101,
        channel_name="ticket-test",
        category_key="general",
        category_label="General",
        category_emoji="🎫",
        owner_id=1,
        owner_name="PlayerOne",
        closed_by_id=2,
        closed_by_name="ModOne",
        close_reason="Resolved",
        created_at="2026-12-25T18:00:00+00:00",
        closed_at="2026-12-25T19:00:00+00:00",
        messages=[
            {
                "id": 10,
                "author_id": 1,
                "author_name": "PlayerOne",
                "author_bot": False,
                "created_at": "2026-12-25T18:15:00+00:00",
                "content": "Event starts at <t:1798225200:F> (<t:1798225200:R>)",
                "embeds": [],
                "attachments": [],
            }
        ],
    )
    rendered = render_transcript_html(transcript)
    assert '<time data-ts="2026-12-25T19:00:00+00:00" data-fmt="datetime">' in rendered
    assert '<time data-ts="2026-12-25T18:15:00+00:00" data-fmt="datetime">' in rendered
    assert '<time class="ts-pill" data-ts="1798225200" data-fmt="full">' in rendered
    assert '<time class="ts-pill" data-ts="1798225200" data-fmt="relative">' in rendered
    assert "document.querySelectorAll('time[data-ts]')" in rendered


def test_admin_panel_and_telemetry_svg_emit_data_ts() -> None:
    assert '<time data-ts="1798225200" data-fmt="datetime">' in _fmt_ts_html(1798225200)
    assert _fmt_ts_html(None, empty="Never") == "Never"

    svg = _render_telemetry_svg(
        [
            {"recorded_at": 1798221600, "player_count": 10, "queue_count": 1, "staff_count": 2},
            {"recorded_at": 1798225200, "player_count": 20, "queue_count": 3, "staff_count": 4},
        ]
    )
    assert 'data-ts="1798221600" data-fmt="short"' in svg
    assert 'data-ts="1798225200" data-fmt="short"' in svg


def test_erlc_console_js_uses_local_time_not_hardcoded_utc() -> None:
    src = (
        Path(__file__).resolve().parent.parent / "erlc_bot" / "erlc_intel.py"
    ).read_text(encoding="utf-8")
    assert '+ " UTC"' not in src
    assert "vectorFormatLocalTime" in src
    assert 'type="datetime-local"' in src
