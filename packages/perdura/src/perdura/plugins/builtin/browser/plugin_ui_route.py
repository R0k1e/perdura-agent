"""Fulfil the reserved Plugin UI origin inside its owning browser session."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, NamedTuple, Protocol
from urllib.parse import unquote, urlsplit
from weakref import WeakKeyDictionary

from perdura.abi.plugin.ui import (
    PLUGIN_UI_HOST,
    PluginUiResolver,
    PluginUiTarget,
    PluginUiUnavailable,
    parse_plugin_ui_url,
    plugin_ui_url,
)
from perdura.plugins.builtin.browser.playwright_api import PlaywrightError as Error
from perdura.primitive.identities import ContextId, PluginName, PluginVersion, RunId

if TYPE_CHECKING:
    from playwright.async_api import Page, Route

PLUGIN_UI_ROUTE_PATTERN = f"http://{PLUGIN_UI_HOST}/**"


class PluginUiSession(Protocol):
    context_id: str
    authorization_execution_id: str

    @property
    def closed(self) -> bool: ...

    def refuse_plugin_ui(self, refusal: PluginUiUnavailable) -> None: ...


class _Document(NamedTuple):
    name: PluginName
    version: PluginVersion
    target: PluginUiTarget


def plugin_ui_route(
    session: PluginUiSession,
    resolver: Callable[[], PluginUiResolver | None],
) -> Callable[[Route], Awaitable[None]]:
    """Bind the exact app to each top-level document that opens it."""
    documents: WeakKeyDictionary[Page, _Document] = WeakKeyDictionary()
    pending: WeakKeyDictionary[Page, object] = WeakKeyDictionary()

    async def handle(route: Route) -> None:
        request = route.request
        authority = resolver()
        try:
            if (
                authority is None
                or session.closed
                or request.service_worker is not None
            ):
                raise PluginUiUnavailable("Plugin UI session is unavailable")
            frame = request.frame
            page = frame.page
            entry = request.is_navigation_request() and frame is page.main_frame
            parts = urlsplit(request.url)
            path = unquote(parts.path)
            if (
                parts.netloc != PLUGIN_UI_HOST
                or "\\" in path
                or ".." in path.split("/")
                or "//" in path
            ):
                raise PluginUiUnavailable("Invalid Plugin UI request")
            run_id = RunId(session.authorization_execution_id)
            context_id = ContextId(session.context_id)
            navigation = None
            if entry:
                documents.pop(page, None)
                navigation = object()
                pending[page] = navigation
                named = parse_plugin_ui_url(request.url)
                if (
                    named is None
                    or request.url != plugin_ui_url(*named)
                    or request.method != "GET"
                ):
                    raise PluginUiUnavailable(
                        "The reserved location requires an exact app version"
                    )
                name, version = named
                target = await authority.resolve(
                    context_id=context_id, run_id=run_id, name=name, version=version
                )
                document = _Document(name, version, target)
            else:
                document = documents.get(page)
                if document is None or page.url != plugin_ui_url(
                    document.name, document.version
                ):
                    raise PluginUiUnavailable("Plugin UI requires its owning page")
                if frame is not page.main_frame:
                    frame_url = urlsplit(frame.url)
                    bound_frame = (
                        frame_url.netloc == PLUGIN_UI_HOST
                        and frame_url.path.startswith("/_app/assets/")
                    )
                    if frame.parent_frame is not page.main_frame or not (
                        bound_frame
                        or (
                            request.is_navigation_request()
                            and path.startswith("/_app/assets/")
                        )
                    ):
                        raise PluginUiUnavailable(
                            "Plugin UI request came from an unrelated frame"
                        )

            def is_current() -> bool:
                if (
                    session.closed
                    or page.is_closed()
                    or run_id != session.authorization_execution_id
                ):
                    return False
                if navigation is not None:
                    return pending.get(page) is navigation
                return documents.get(page) is document and page.url == plugin_ui_url(
                    document.name, document.version
                )

            response = await authority.respond(
                context_id=context_id,
                run_id=run_id,
                name=document.name,
                version=document.version,
                target=document.target,
                method=request.method,
                path=path,
                body=request.post_data_buffer,
                entry=entry,
                is_current=is_current,
            )
            if not is_current():
                raise PluginUiUnavailable("Plugin UI authority changed")
            if entry:
                documents[page] = document
            await route.fulfill(
                status=response.status,
                content_type=response.media_type,
                body=response.body,
                headers={**(response.headers or {}), "cache-control": "no-store"},
            )
        except PluginUiUnavailable as refusal:
            if request.is_navigation_request():
                session.refuse_plugin_ui(refusal)
                await route.abort("blockedbyclient")
            else:
                await route.fulfill(status=404)
        except Error:
            # Chromium may have already detached the frame or cancelled the request.
            try:
                await route.abort("blockedbyclient")
            except Error:
                pass

    return handle


__all__ = ["PLUGIN_UI_ROUTE_PATTERN", "PluginUiSession", "plugin_ui_route"]
