"""Prepare a trusted widget or the declared files of an App-owned page."""

import json
import re
from base64 import b64encode
from collections.abc import Callable
from html import escape
from pathlib import PurePosixPath

from perdura.abi.plugin.ui import (
    APP_PAGE_IMAGE_TYPES,
    CommandAppView,
    CommandAppWidget,
)
from perdura.app.application_boundary import (
    BoundaryError,
    BoundaryProblem,
    NotFoundBoundaryError,
)
from perdura.app.plugin_scaffold import plugin_template_file
from perdura.contracts.dashboard.plugins import PluginAssetContent
from returns.result import Failure, Result, Success

_FIELD = re.compile(r"__(?:ACTIONS|PORTS|PORT|TITLE)__")


def read_command_app_asset(
    view: CommandAppView,
    path: str,
    read_file: Callable[[str], Result[PluginAssetContent, BoundaryError]],
) -> Result[PluginAssetContent, BoundaryError]:
    if view.page_files and path == "dashboard/index.html":
        page: dict[str, str] = {}
        for filename in view.page_files:
            asset = read_file(filename)
            if isinstance(asset, Failure):
                return asset
            data = asset.unwrap().content
            media_type = APP_PAGE_IMAGE_TYPES.get(PurePosixPath(filename).suffix)
            page[filename.removeprefix("dashboard/")] = (
                f"data:{media_type};base64,{b64encode(data).decode('ascii')}"
                if media_type is not None
                else data.decode("utf-8")
            )
        # Even a literal </script> in a file must remain inert in the envelope.
        package = json.dumps(page).replace("<", "\\u003c")
        return Success(
            PluginAssetContent(
                content=(
                    '<!doctype html><html><head><meta charset="utf-8">'
                    '<meta name="viewport" content="width=device-width, initial-scale=1">'
                    '</head><body><script type="application/json" id="app-package">'
                    f"{package}</script></body></html>"
                ).encode(),
                media_type="text/html",
                command_app=True,
                own_page=True,
            )
        )
    asset = _render_widget_asset(view, path) if not view.page_files else None
    if asset is None:
        return Failure(
            NotFoundBoundaryError(
                problem=BoundaryProblem(message="Command App asset is unavailable")
            )
        )
    return Success(asset)


def _render_widget_asset(view: CommandAppView, path: str) -> PluginAssetContent | None:
    if path == "dashboard/index.html":
        template = plugin_template_file(f"{view.widget}.html")
        ports = "".join(
            f'<button type="submit" value="{escape(command.name)}" disabled>'
            f"{escape(command.name)}</button>"
            for command in view.commands
        )
        page = view.list_page
        actions = (
            "".join(
                f'<wa-button data-port="{escape(action.command)}"'
                f"{' variant=brand' if index == 0 else ''}>"
                f"{escape(action.label)}</wa-button>"
                for index, action in enumerate(page.actions)
            )
            if page is not None
            else ""
        )
        fields = {
            "__ACTIONS__": actions,
            "__PORTS__": ports,
            "__PORT__": escape(
                page.status if page is not None else view.commands[0].name
            ),
            "__TITLE__": escape(view.title),
        }
        html = _FIELD.sub(lambda match: fields[match.group()], template)
        return PluginAssetContent(
            content=html.encode(), media_type="text/html", command_app=True
        )
    if path == "dashboard/app.js":
        return PluginAssetContent(
            content=plugin_template_file(f"{view.widget}.js").encode(),
            media_type="text/javascript",
        )
    if path == "dashboard/accent.css" and view.widget is not CommandAppWidget.FORM:
        return PluginAssetContent(
            content=plugin_template_file(f"{view.widget}.css").encode(),
            media_type="text/css",
        )
    return None
