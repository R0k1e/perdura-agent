"""The native document's shipped CSP admits persisted resource images."""

from __future__ import annotations

import base64
import json
from pathlib import Path

import pytest
from playwright.async_api import Route, async_playwright

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("public.api")]


async def test_native_csp_loads_persisted_images_from_supported_hosts() -> None:
    config = json.loads(
        (
            Path(__file__).resolve().parents[5]
            / "apps/dashboard-desktop/src-tauri/tauri.conf.json"
        ).read_text(encoding="utf-8")
    )
    csp = "; ".join(
        f"{directive} {sources}"
        for directive, sources in config["app"]["security"]["csp"].items()
    )
    image = base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+j8xkAAAAASUVORK5CYII="
    )

    async def serve(route: Route) -> None:
        if route.request.url == "http://tauri.localhost/":
            await route.fulfill(
                content_type="text/html",
                headers={"Content-Security-Policy": csp},
                body="<!doctype html><body></body>",
            )
        else:
            await route.fulfill(content_type="image/png", body=image)

    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch()
        try:
            page = await browser.new_page()
            await page.route("**/*", serve)
            await page.goto("http://tauri.localhost/")
            for origin in (
                "http://127.0.0.1:8765",
                "http://127.0.0.1:8420",
                "https://host.tailnet.ts.net",
            ):
                loaded = await page.evaluate(
                    """url => new Promise(resolve => {
                        const image = new Image();
                        image.onload = () => resolve(image.naturalWidth > 0);
                        image.onerror = () => resolve(false);
                        image.src = url;
                        document.body.append(image);
                    })""",
                    f"{origin}/ui-api/v1/contexts/context/resources/resource",
                )
                assert loaded, origin
        finally:
            await browser.close()
