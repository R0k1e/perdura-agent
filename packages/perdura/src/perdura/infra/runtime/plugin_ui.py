"""Serve the verified app and shared Dashboard assets to an Agent browser."""

from __future__ import annotations

import json
import mimetypes
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Protocol
from urllib.parse import quote, unquote
from uuid import uuid4

from perdura.abi.json import JsonObject
from perdura.abi.plugin.permission import PermissionLevel
from perdura.abi.plugin.port import PluginPortBinding
from perdura.abi.plugin.ui import (
    PluginUiLocation,
    PluginUiResponse,
    PluginUiTarget,
    PluginUiUnavailable,
    plugin_display_name,
    plugin_ui_url,
)
from perdura.app.app_command_ports import (
    APP_REQUEST_BYTES,
    AppCommandDispatcher,
    AppPortProblem,
    AppPortProblemCode,
    app_port_boundary_error,
)
from perdura.app.command_app_assets import read_command_app_asset
from perdura.app.context_actor_access import ContextAccessDenied
from perdura.app.context_admission import ContextAdmissionCoordinator
from perdura.app.context_applications import (
    ContextApplication,
    effective_context_applications,
)
from perdura.app.context_runtime_queries import ContextRuntimeView
from perdura.app.plugin_port_use_cases import dispatch_context_plugin_port
from perdura.contracts.public.problem import RemoteProblem, RemoteProblemEnvelope
from perdura.infra.persistence.fs.path_guard import (
    resolve_confined_dashboard_asset,
    resolve_confined_plugin_asset,
)
from perdura.infra.resource.dashboard_assets import DASHBOARD_ASSETS_DIR
from perdura.infra.resource.plugin_ui_assets import plugin_ui_asset
from perdura.kernel.context.resolution import ResolvedContext
from perdura.primitive.identities import (
    ContextId,
    InferenceAddress,
    PluginName,
    PluginVersion,
    RequestId,
    RunId,
)
from pydantic import TypeAdapter
from returns.result import Failure

_PAYLOAD = TypeAdapter(JsonObject)
_AUTHORIZE = Callable[[ContextId, PluginName, PermissionLevel], Awaitable[None]]


class ContextPluginConfiguration(Protocol):
    def runtime_for(self, configuration: ResolvedContext) -> ContextRuntimeView: ...

    async def plugin_configuration(
        self, context_id: ContextId, run_id: RunId | None
    ) -> ResolvedContext: ...


class DashboardPluginUi:
    def __init__(
        self,
        *,
        query: ContextPluginConfiguration,
        coordinator: ContextAdmissionCoordinator,
        authorize: _AUTHORIZE,
        app_data_dir: Callable[[ContextId, str], Path],
        app_commands: AppCommandDispatcher | None = None,
        dashboard_assets: Path = DASHBOARD_ASSETS_DIR,
    ) -> None:
        self._query = query
        self._coordinator = coordinator
        self._authorize = authorize
        self._app_data_dir = app_data_dir
        self._app_commands = (
            app_commands if app_commands is not None else AppCommandDispatcher()
        )
        self._assets = dashboard_assets

    def _applications(
        self, context_id: ContextId, configuration: ResolvedContext
    ) -> tuple[ContextApplication, ...]:
        return effective_context_applications(
            self._query.runtime_for(configuration).registry,
            context_id=context_id,
            configuration=configuration,
        )

    async def locations(
        self,
        *,
        context_id: ContextId,
        run_id: RunId | None,
    ) -> tuple[PluginUiLocation, ...]:
        configuration = await self._query.plugin_configuration(context_id, run_id)
        return tuple(
            PluginUiLocation(
                name=item.binding.name,
                version=item.binding.version,
                url=plugin_ui_url(item.binding.name, item.binding.version),
            )
            for item in self._applications(context_id, configuration)
        )

    async def _application(
        self,
        context_id: ContextId,
        run_id: RunId | None,
        name: PluginName,
        version: PluginVersion,
    ) -> tuple[ContextApplication, ContextRuntimeView]:
        try:
            configuration = await self._query.plugin_configuration(context_id, run_id)
            app = next(
                item
                for item in self._applications(context_id, configuration)
                if item.binding.name == name and item.binding.version == version
            )
            view = self._query.runtime_for(configuration)
            current = await self._query.plugin_configuration(context_id, None)
            if not any(
                item.binding == app.binding
                and item.origin.context_id == app.selected.origin.context_id
                for item in current.plugins
            ):
                raise PluginUiUnavailable("Plugin UI binding has changed")
        except (ContextAccessDenied, LookupError, StopIteration, ValueError) as error:
            raise PluginUiUnavailable("The exact Plugin UI is unavailable") from error
        return app, view

    @staticmethod
    def _identity(app: ContextApplication) -> PluginUiTarget:
        return PluginUiTarget(
            app.binding.binding_message_id, app.binding.content_digest
        )

    async def resolve(
        self,
        *,
        context_id: ContextId,
        run_id: RunId | None,
        name: PluginName,
        version: PluginVersion,
    ) -> PluginUiTarget:
        async with self._coordinator.hold():
            app, _ = await self._application(context_id, run_id, name, version)
            await self._authorize(context_id, name, PermissionLevel.READ)
        return self._identity(app)

    async def respond(
        self,
        *,
        context_id: ContextId,
        run_id: RunId | None,
        name: PluginName,
        version: PluginVersion,
        target: PluginUiTarget,
        method: str,
        path: str,
        body: bytes | None,
        entry: bool,
        is_current: Callable[[], bool],
    ) -> PluginUiResponse:
        async with self._coordinator.hold():
            app, runtime = await self._application(context_id, run_id, name, version)
            if self._identity(app) != target:
                raise PluginUiUnavailable("Plugin UI binding has changed")
            await self._authorize(
                context_id,
                name,
                PermissionLevel.READ_WRITE
                if method == "POST"
                else PermissionLevel.READ,
            )
        if not is_current():
            raise PluginUiUnavailable("Plugin UI document changed")
        view = app.registration.view
        if method == "POST" and path.startswith("/_app/ports/"):
            port = unquote(path.removeprefix("/_app/ports/"))
            if view.command_app is not None:
                return await self._command_response(app, target, context_id, port, body)
            if port not in view.ports or body is None:
                raise PluginUiUnavailable("Plugin UI port is unavailable")
            try:
                result = await dispatch_context_plugin_port(
                    runtime.registry,
                    instance_key=app.key,
                    context_id=context_id,
                    inference_id=None
                    if run_id is None
                    else InferenceAddress(str(run_id)),
                    port_name=port,
                    request=_PAYLOAD.validate_json(body),
                    data_dir=self._app_data_dir(context_id, app.key.name),
                )
            except (ValueError, LookupError, PermissionError, TimeoutError) as error:
                raise PluginUiUnavailable("Plugin UI port call failed") from error
            return _json_response(result)
        if method != "GET":
            raise PluginUiUnavailable("Plugin UI request is unavailable")
        if entry and path == f"/{name}/{version}":
            return self._dashboard_asset("index.html")
        if path == "/_app/descriptor":
            return _json_response(
                {
                    "id": f"context:{context_id}:plugin:{name}",
                    "context_id": context_id,
                    "inference_id": run_id,
                    "plugin_name": name,
                    "content_revision": int(str(target.digest)[:12], 16),
                    "src": f"/_app/assets/{quote(view.path, safe='/')}",
                    "title": plugin_display_name(name),
                    "bridge": {
                        "bridge_version": view.requires_host_bridge,
                        "context_port": "perdura.context.get",
                        "ports": view.ports,
                        "own_page": bool(
                            view.command_app and view.command_app.page_files
                        ),
                    },
                }
            )
        if path == "/dashboard/theme.css":
            return self._dashboard_asset("theme.css")
        if path.startswith("/dashboard/plugin-ui/"):
            return self._dashboard_asset(path.removeprefix("/dashboard/"))
        if path.startswith("/dashboard/app/assets/"):
            return self._dashboard_asset(path.removeprefix("/dashboard/app/"))
        root = app.registration.plugin_root
        if path.startswith("/_app/assets/") and root is not None:
            file_path = path.removeprefix("/_app/assets/")
            if view.command_app is not None:
                asset = read_command_app_asset(
                    view.command_app,
                    file_path,
                    lambda filename: resolve_confined_dashboard_asset(root, filename),
                )
                if isinstance(asset, Failure):
                    raise PluginUiUnavailable("Command App asset is unavailable")
                rendered = asset.unwrap()
                content, headers = plugin_ui_asset(
                    rendered.content,
                    rendered.media_type,
                    dashboard_assets_dir=self._assets,
                    command_app=rendered.command_app,
                    own_page=rendered.own_page,
                )
                return PluginUiResponse(
                    content, rendered.media_type or "application/octet-stream", headers
                )
            asset = resolve_confined_dashboard_asset(root, file_path)
            if not isinstance(asset, Failure):
                value = asset.unwrap()
                content, headers = plugin_ui_asset(
                    value.content, value.media_type, dashboard_assets_dir=self._assets
                )
                return PluginUiResponse(
                    content, value.media_type or "application/octet-stream", headers
                )
        raise PluginUiUnavailable("Plugin UI resource is unavailable")

    async def _command_response(
        self,
        app: ContextApplication,
        target: PluginUiTarget,
        context_id: ContextId,
        port: str,
        body: bytes | None,
    ) -> PluginUiResponse:
        if body is not None and len(body) > APP_REQUEST_BYTES:
            return _command_problem(
                AppPortProblem(
                    code=AppPortProblemCode.REQUEST_TOO_LARGE,
                    message="The App command input is too large.",
                )
            )
        try:
            request = _PAYLOAD.validate_json(body or b"")
        except ValueError:
            return _command_problem(
                AppPortProblem(
                    code=AppPortProblemCode.INVALID_REQUEST,
                    message="Send a JSON object to the App command.",
                )
            )
        result = await self._app_commands.dispatch(
            registration=app.registration,
            binding=PluginPortBinding.create(
                instance_key=app.key,
                context_id=context_id,
                inference_id=None,
                activation_message_id=target.activation,
            ),
            digest=target.digest,
            port_name=port,
            request=request,
        )
        if isinstance(result, Failure):
            return _command_problem(result.failure())
        return _json_response(result.unwrap())

    def _dashboard_asset(self, path: str) -> PluginUiResponse:
        asset = resolve_confined_plugin_asset(self._assets, path)
        if isinstance(asset, Failure):
            raise PluginUiUnavailable("Dashboard asset is unavailable")
        content = asset.unwrap()
        media_type, _ = mimetypes.guess_type(path)
        return PluginUiResponse(
            content.content,
            media_type or "application/octet-stream",
            {"x-content-type-options": "nosniff"},
        )


def _json_response(value: object) -> PluginUiResponse:
    return PluginUiResponse(json.dumps(value).encode(), "application/json")


def _command_problem(problem: AppPortProblem) -> PluginUiResponse:
    error = app_port_boundary_error(problem)
    response = RemoteProblemEnvelope(
        detail=RemoteProblem.model_validate(
            {
                "code": error.kind,
                "message": problem.message,
                "detail": {"app_port_problem": problem.model_dump(mode="json")},
                "request_id": RequestId(uuid4().hex),
            }
        )
    )
    status = {
        AppPortProblemCode.UNAVAILABLE: 503,
        AppPortProblemCode.BUSY: 409,
        AppPortProblemCode.PORT_NOT_GRANTED: 404,
        AppPortProblemCode.PERMISSION_REFUSED: 403,
        AppPortProblemCode.TIMED_OUT: 504,
        AppPortProblemCode.OUTCOME_UNKNOWN: 409,
    }.get(problem.code, 400)
    return PluginUiResponse(
        response.model_dump_json().encode(), "application/json", status=status
    )
