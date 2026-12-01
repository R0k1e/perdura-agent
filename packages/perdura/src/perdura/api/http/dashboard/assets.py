"""Dashboard presentation asset transport."""

import mimetypes
import re
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request, Response
from perdura.api.http.deps import NO_CACHE, get_server_state

router = APIRouter()


def _dashboard_app_dir(request: Request) -> Path:
    return get_server_state(request).dashboard_assets_dir


def _required_file(path: Path, detail: str) -> Path:
    if not path.is_file():
        raise HTTPException(status_code=404, detail=detail)
    return path


@router.get("/dashboard/app/assets/{asset_name}", include_in_schema=False)
async def dashboard_app_asset(request: Request, asset_name: str) -> Response:
    asset_path = _required_file(
        _dashboard_app_dir(request) / "assets" / asset_name,
        "Dashboard asset not found",
    )
    media_type = mimetypes.guess_type(asset_path.name)[0] or "application/octet-stream"
    qualities: dict[str, float] = {}
    for entry in request.headers.get("accept-encoding", "").lower().split(","):
        name, *parameters = entry.strip().split(";")
        quality = 1.0
        for parameter in parameters:
            key, separator, value = parameter.strip().partition("=")
            if separator and key == "q":
                try:
                    quality = float(value)
                except ValueError:
                    quality = 0.0
        qualities[name] = quality if 0 <= quality <= 1 else 0.0
    encoding = max(
        ("br", "gzip", "identity"),
        key=lambda name: qualities.get(
            name, 0.0 if name == "identity" else qualities.get("*", 0.0)
        ),
    )
    headers = {"Vary": "Accept-Encoding"}
    headers.update(
        {"Cache-Control": "public, max-age=31536000, immutable"}
        if re.fullmatch(r".+-[A-Za-z0-9_-]{8,}\.[^.]+", asset_name)
        else NO_CACHE
    )
    if encoding != "identity" and qualities.get(encoding, qualities.get("*", 0.0)) > 0:
        suffix = ".br" if encoding == "br" else ".gz"
        asset_path = _required_file(
            asset_path.with_name(asset_path.name + suffix),
            "Dashboard compressed asset not built",
        )
        headers["Content-Encoding"] = encoding
    elif qualities.get("identity", 0.0 if qualities.get("*") == 0 else 1.0) == 0:
        raise HTTPException(status_code=406, detail="No acceptable asset encoding")
    return Response(
        content=asset_path.read_bytes(), media_type=media_type, headers=headers
    )


_PLUGIN_UI_ASSETS = frozenset(
    {
        "chart.js",
        "fullcalendar.js",
        "inter.woff2",
        "sortable.js",
        "theme.css",
        "webawesome.css",
        "webawesome.js",
        "blocks.js",
    }
)


@router.get("/dashboard/plugin-ui/{asset_name}", include_in_schema=False)
async def dashboard_plugin_ui_asset(request: Request, asset_name: str) -> Response:
    if asset_name not in _PLUGIN_UI_ASSETS:
        raise HTTPException(status_code=404, detail="Plugin UI asset not found")
    asset_path = _required_file(
        _dashboard_app_dir(request) / "plugin-ui" / asset_name,
        "Plugin UI asset not built",
    )
    return Response(
        content=asset_path.read_bytes(),
        media_type=mimetypes.guess_type(asset_path.name)[0],
        headers=NO_CACHE,
    )


@router.get("/dashboard/theme.css", include_in_schema=False)
async def dashboard_theme(request: Request) -> Response:
    theme_path = _required_file(
        _dashboard_app_dir(request) / "theme.css",
        "Dashboard theme not built",
    )
    return Response(
        content=theme_path.read_bytes(), media_type="text/css", headers=NO_CACHE
    )


@router.get(
    "/dashboard/ui",
    include_in_schema=False,
    name="dashboard_root_ui",
)
async def dashboard_ui(request: Request) -> Response:
    identity_path = _dashboard_app_dir(request) / "contract-identity"
    if (
        not identity_path.is_file()
        or identity_path.read_text(encoding="utf-8").strip()
        != request.app.state.dashboard_contract_identity
    ):
        return Response(
            content='<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"><title>Restart Perdura</title><link rel="stylesheet" href="/dashboard/plugin-ui/theme.css"><main class="app-page"><h1>Restart Perdura to continue</h1><p>The Dashboard was rebuilt for a different Host version.</p><p>Stop and restart your Perdura Host, then reload this page.</p><p>For desktop or mobile, update the app to the same release.</p><p>Your work remains stored in the Instance.</p></main></html>',
            status_code=503,
            media_type="text/html",
            headers=NO_CACHE,
        )
    index_path = _required_file(
        _dashboard_app_dir(request) / "index.html",
        "Dashboard UI not built",
    )
    return Response(
        content=index_path.read_bytes(), media_type="text/html", headers=NO_CACHE
    )


__all__ = ["router"]
