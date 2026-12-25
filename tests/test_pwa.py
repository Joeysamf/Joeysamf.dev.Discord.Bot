from __future__ import annotations

import asyncio
from pathlib import Path

from aiohttp.test_utils import TestClient, TestServer

from erlc_bot.dashboard import TicketDashboardServer
from erlc_bot.main import ErlcBot


def test_pwa_manifest_service_worker_icons_and_meta_tags(tmp_path: Path) -> None:
    async def _run() -> None:
        bot = ErlcBot(
            config_path=tmp_path / "guilds.json",
            enable_dashboard=False,
            license_mode="disabled",
        )
        server = TicketDashboardServer(bot, uploads_dir=tmp_path / "uploads")

        async with TestClient(TestServer(server.app)) as client:
            r_manifest = await client.get("/manifest.webmanifest")
            assert r_manifest.status == 200
            assert "manifest+json" in r_manifest.content_type
            manifest = await r_manifest.json()
            assert manifest["short_name"] == "Vector"
            assert manifest["display"] == "standalone"
            assert manifest["start_url"] == "/dashboard"
            icon_sizes = {icon["sizes"] for icon in manifest["icons"]}
            assert {"192x192", "512x512"}.issubset(icon_sizes)

            r_sw = await client.get("/sw.js")
            assert r_sw.status == 200
            assert "javascript" in r_sw.content_type
            assert r_sw.headers.get("Service-Worker-Allowed") == "/"
            sw_text = await r_sw.text()
            assert "addEventListener('fetch'" in sw_text
            assert "/auth/" in sw_text
            assert "/api/" in sw_text

            for icon_url in (
                "/assets/icon-192.png",
                "/assets/icon-512.png",
                "/assets/apple-touch-icon.png",
                "/apple-touch-icon.png",
            ):
                r_icon = await client.get(icon_url)
                assert r_icon.status == 200
                assert r_icon.content_type == "image/png"
                raw = await r_icon.read()
                assert raw[:8] == b"\x89PNG\r\n\x1a\n"

            r_home = await client.get("/")
            assert r_home.status == 200
            home_html = await r_home.text()
            assert 'rel="manifest" href="/manifest.webmanifest"' in home_html
            assert 'rel="apple-touch-icon"' in home_html
            assert 'data-pwa-install="1"' in home_html
            assert "/static/shared/fx.js?v=4" in home_html

            r_fx = await client.get("/static/shared/fx.js")
            assert r_fx.status == 200
            fx_js = await r_fx.text()
            assert "navigator.serviceWorker.register('/sw.js')" in fx_js
            assert "beforeinstallprompt" in fx_js

        await bot.close()

    asyncio.run(_run())
