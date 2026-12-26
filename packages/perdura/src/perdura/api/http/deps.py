from __future__ import annotations

import re
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated

from fastapi import Depends, Header, HTTPException, Request
from fastapi.responses import JSONResponse
from loguru import logger
from opentelemetry import trace as otel_trace
from perdura.api.http.boundary import REQUEST_ID_HEADER, mutation_call_context
from perdura.api.http.transport_authority import (
    SERVER_STATE_KEY,
    HttpOperatorCredential,
    HttpTransportAuthorityReader,
)
from perdura.app.application_boundary import BoundarySourcePlane, MutationCallContext
from perdura.app.application_services import ApplicationServices
from perdura.app.health import HealthApplicationService
from perdura.app.plugin.use_cases import PluginUseCases
from perdura.app.plugin_port_use_cases import PluginPortUseCases
from perdura.app.setup_dashboard_service import SetupApplicationService
from perdura.app.webhook_use_cases import WebhookIngressAuthenticator
from starlette.applications import Starlette
from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

_EXPECTED_AUTH_REJECTIONS = frozenset({401, 403})
_PAIRING_PATH_PATTERN = re.compile(
    r"^(/ui-api/v1/(?:auth|backend)/pairing/)([^/]+)(/.*)?$"
)


def _access_log_path(path: str) -> str:
    """Redact bearer-equivalent pairing handles from HTTP access log paths."""
    return _PAIRING_PATH_PATTERN.sub(r"\1[redacted]\3", path)


def _access_log_level(status_code: int | None, *, raised: bool) -> str:
    """Routine requests stay at DEBUG; a failure the operator may act on does not.

    A request that ends without a response and without an error was abandoned
    by its client, which the Dashboard does whenever a fresher read replaces
    an in-flight one.
    """

    if raised or (status_code is not None and status_code >= 500):
        return "WARNING"
    if status_code is None:
        return "DEBUG"
    if 400 <= status_code < 500 and status_code not in _EXPECTED_AUTH_REJECTIONS:
        return "INFO"
    return "DEBUG"


NO_CACHE = {"Cache-Control": "no-store, must-revalidate", "Pragma": "no-cache"}


@dataclass(frozen=True)
class HostServerState:
    services: ApplicationServices
    webhook_authenticator: WebhookIngressAuthenticator
    dashboard_url: str | None
    dashboard_assets_dir: Path
    transport_authority: HttpTransportAuthorityReader
    api_token: HttpOperatorCredential | None = None


def _require_server_state_from_app(app: Starlette) -> HostServerState:
    state = getattr(getattr(app, "state", None), SERVER_STATE_KEY, None)
    if not isinstance(state, HostServerState):
        raise RuntimeError("Host server state not initialized")
    return state


def get_server_state(request: Request) -> HostServerState:
    return _require_server_state_from_app(request.app)


def get_setup_service(request: Request) -> SetupApplicationService:
    return get_server_state(request).services.setup


def get_health_service(request: Request) -> HealthApplicationService:
    return get_server_state(request).services.health


def get_plugin_port_use_cases(request: Request) -> PluginPortUseCases:
    return get_server_state(request).services.plugin_ports


def get_plugin_use_cases(request: Request) -> PluginUseCases:
    return get_server_state(request).services.plugins


def get_application_services(request: Request) -> ApplicationServices:
    return get_server_state(request).services


def get_webhook_authenticator(request: Request) -> WebhookIngressAuthenticator:
    return get_server_state(request).webhook_authenticator


SetupServiceDep = Annotated[SetupApplicationService, Depends(get_setup_service)]
HealthServiceDep = Annotated[HealthApplicationService, Depends(get_health_service)]
PluginPortUseCasesDep = Annotated[
    PluginPortUseCases,
    Depends(get_plugin_port_use_cases),
]
PluginUseCasesDep = Annotated[
    PluginUseCases,
    Depends(get_plugin_use_cases),
]
ApplicationServicesDep = Annotated[
    ApplicationServices,
    Depends(get_application_services),
]
WebhookIngressAuthenticatorDep = Annotated[
    WebhookIngressAuthenticator,
    Depends(get_webhook_authenticator),
]

IdempotencyKeyHeader = Annotated[
    str,
    Header(alias="Idempotency-Key", min_length=1, max_length=128),
]


def get_dashboard_mutation_context(
    request: Request,
    idempotency_key: IdempotencyKeyHeader,
) -> MutationCallContext:
    return mutation_call_context(
        request,
        idempotency_key=idempotency_key,
        source_plane=BoundarySourcePlane.DASHBOARD,
    )


def get_local_remote_access_mutation_context(
    request: Request,
    idempotency_key: IdempotencyKeyHeader,
) -> MutationCallContext:
    if getattr(request.state, "transport_kind", None) != "loopback":
        raise HTTPException(
            status_code=403,
            detail={
                "code": "forbidden",
                "message": "Remote requests cannot change access from anywhere.",
            },
        )
    return get_dashboard_mutation_context(request, idempotency_key)


def get_public_mutation_context(
    request: Request,
    idempotency_key: IdempotencyKeyHeader,
) -> MutationCallContext:
    return mutation_call_context(
        request,
        idempotency_key=idempotency_key,
        source_plane=BoundarySourcePlane.PUBLIC,
    )


def get_bridge_mutation_context(
    request: Request,
    idempotency_key: IdempotencyKeyHeader,
) -> MutationCallContext:
    return mutation_call_context(
        request,
        idempotency_key=idempotency_key,
        source_plane=BoundarySourcePlane.BRIDGE,
    )


DashboardMutationContextDep = Annotated[
    MutationCallContext,
    Depends(get_dashboard_mutation_context),
]
LocalRemoteAccessMutationContextDep = Annotated[
    MutationCallContext,
    Depends(get_local_remote_access_mutation_context),
]
PublicMutationContextDep = Annotated[
    MutationCallContext,
    Depends(get_public_mutation_context),
]
BridgeMutationContextDep = Annotated[
    MutationCallContext,
    Depends(get_bridge_mutation_context),
]


class RequestIdMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self._app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return
        request = Request(scope, receive=receive)
        request_id = request.headers.get(REQUEST_ID_HEADER) or str(uuid.uuid4())
        request.state.request_id = request_id
        span = otel_trace.get_current_span()
        span.set_attribute("http.request_id", request_id)
        status_code: int | None = None
        raised = False

        async def send_with_request_id(message: Message) -> None:
            nonlocal status_code
            if message["type"] == "http.response.start":
                status_code = message["status"]
                MutableHeaders(scope=message)[REQUEST_ID_HEADER] = request_id
            await send(message)

        with logger.contextualize(request_id=request_id):
            started_at = time.perf_counter()
            try:
                if isinstance(
                    getattr(request.app.state, SERVER_STATE_KEY, None),
                    HostServerState,
                ):
                    await self._app(scope, receive, send_with_request_id)
                else:
                    response = JSONResponse(
                        status_code=503,
                        content={
                            "detail": {
                                "code": "unavailable",
                                "message": "Host application services are unavailable.",
                                "detail": None,
                                "request_id": request_id,
                            }
                        },
                    )
                    await response(scope, receive, send_with_request_id)
            except Exception:
                raised = True
                raise
            finally:
                client = request.client.host if request.client is not None else "-"
                logger.log(
                    _access_log_level(status_code, raised=raised),
                    "http.access method={} path={} status={} duration_ms={} client={}",
                    request.method,
                    _access_log_path(request.url.path),
                    status_code if status_code is not None else "-",
                    f"{(time.perf_counter() - started_at) * 1000.0:.1f}",
                    client,
                )
