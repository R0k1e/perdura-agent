"""Single fail-closed transport policy authority for every HTTP plane."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from enum import StrEnum, unique
from urllib.parse import urlsplit

import anyio
from fastapi import Request, Response
from perdura.api.http.boundary import boundary_problem_response, host_stopping_error
from perdura.api.http.dashboard.authentication import (
    SIGN_IN_CODES_PATH,
    dashboard_cookie_name,
    is_unauthenticated_dashboard_request,
)
from perdura.api.http.deps import HostServerState
from perdura.api.http.streaming import live_stream_lifetime
from perdura.app.application_boundary import (
    BoundaryError,
    BoundaryProblem,
    ForbiddenBoundaryError,
    NotFoundBoundaryError,
    UnauthenticatedBoundaryError,
    UnavailableBoundaryError,
    ValidationBoundaryError,
)
from perdura.app.mcp_oauth_protocol import MCP_OAUTH_CALLBACK_PATH
from perdura.contracts.public.problem import (
    PlaneSaturationDetail,
    RemoteProblemBudget,
    RemoteProblemRefusal,
)
from pydantic import BaseModel, ConfigDict, Field, model_validator
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from .plane import HttpPlane
from .router_catalog import is_streaming_request
from .transport_authority import (
    SERVER_STATE_KEY,
    HttpOperatorCredential,
    HttpTransportAuthorityReader,
)


@unique
class HttpPlaneAuthMode(StrEnum):
    ANONYMOUS = "anonymous"
    BEARER = "bearer"
    ROUTE_OWNED = "route_owned"


@unique
class HttpPlaneCorsMode(StrEnum):
    SAME_OR_NATIVE = "same_or_native"
    DISABLED = "disabled"


class HttpPlanePolicy(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    plane: HttpPlane
    auth_mode: HttpPlaneAuthMode
    cors_mode: HttpPlaneCorsMode
    body_size_limit: int
    concurrency_limit: int
    stream_readers: int = Field(ge=0)
    streams_per_reader: int = Field(ge=0)
    stream_limit: int = Field(ge=0)

    @model_validator(mode="after")
    def stream_limit_matches_derivation(self) -> HttpPlanePolicy:
        expected = self.stream_readers * self.streams_per_reader
        if self.stream_limit != expected:
            raise ValueError(
                "stream_limit must equal stream_readers * streams_per_reader"
            )
        return self


HTTP_PLANE_POLICIES = {
    HttpPlane.PUBLIC: HttpPlanePolicy(
        plane=HttpPlane.PUBLIC,
        auth_mode=HttpPlaneAuthMode.BEARER,
        cors_mode=HttpPlaneCorsMode.SAME_OR_NATIVE,
        body_size_limit=8 * 1024 * 1024,
        concurrency_limit=64,
        stream_readers=16,
        streams_per_reader=64,
        stream_limit=1024,
    ),
    HttpPlane.DASHBOARD: HttpPlanePolicy(
        plane=HttpPlane.DASHBOARD,
        auth_mode=HttpPlaneAuthMode.BEARER,
        cors_mode=HttpPlaneCorsMode.SAME_OR_NATIVE,
        body_size_limit=2 * 1024 * 1024,
        concurrency_limit=32,
        stream_readers=16,
        streams_per_reader=4,
        stream_limit=64,
    ),
    HttpPlane.INGRESS: HttpPlanePolicy(
        plane=HttpPlane.INGRESS,
        auth_mode=HttpPlaneAuthMode.ROUTE_OWNED,
        cors_mode=HttpPlaneCorsMode.DISABLED,
        body_size_limit=8 * 1024 * 1024,
        concurrency_limit=32,
        stream_readers=0,
        streams_per_reader=0,
        stream_limit=0,
    ),
    HttpPlane.BRIDGE: HttpPlanePolicy(
        plane=HttpPlane.BRIDGE,
        auth_mode=HttpPlaneAuthMode.ROUTE_OWNED,
        cors_mode=HttpPlaneCorsMode.SAME_OR_NATIVE,
        body_size_limit=2 * 1024 * 1024,
        concurrency_limit=32,
        stream_readers=0,
        streams_per_reader=0,
        stream_limit=0,
    ),
    HttpPlane.HOST: HttpPlanePolicy(
        plane=HttpPlane.HOST,
        auth_mode=HttpPlaneAuthMode.ANONYMOUS,
        cors_mode=HttpPlaneCorsMode.SAME_OR_NATIVE,
        body_size_limit=64 * 1024,
        concurrency_limit=16,
        stream_readers=0,
        streams_per_reader=0,
        stream_limit=0,
    ),
}

NATIVE_CLIENT_ORIGINS = frozenset(
    {
        "http://tauri.localhost",
        "tauri://localhost",
    }
)


def http_plane_for_path(path: str) -> HttpPlane | None:
    if _matches_path_prefix(path, "/api/v1"):
        return HttpPlane.PUBLIC
    if _matches_path_prefix(path, "/ui-api/v1"):
        return HttpPlane.DASHBOARD
    if _matches_path_prefix(path, "/ingress/v1"):
        return HttpPlane.INGRESS
    if _matches_path_prefix(path, "/bridge/v1"):
        return HttpPlane.BRIDGE
    if (
        path in {"/health", "/", MCP_OAUTH_CALLBACK_PATH}
        or _matches_path_prefix(path, "/host")
        or _matches_path_prefix(path, "/dashboard")
    ):
        return HttpPlane.HOST
    return None


def _matches_path_prefix(path: str, prefix: str) -> bool:
    return path == prefix or path.startswith(f"{prefix}/")


class _BodyLimitExceeded(Exception):
    """Raised by the counting receive wrapper when the streamed body exceeds the
    plane's size limit.  Caught at the middleware boundary and converted to the
    canonical body-too-large problem response; never escapes this module."""


class HttpPlanePolicyMiddleware:
    def __init__(
        self,
        app: ASGIApp,
        authority_reader: HttpTransportAuthorityReader | None = None,
        api_token: HttpOperatorCredential | None = None,
        dashboard_contract_identity: str | None = None,
    ) -> None:
        self._app = app
        self._authority_reader = authority_reader
        self._api_token = api_token
        self._dashboard_contract_identity = dashboard_contract_identity
        self._work_limiters = {
            plane: anyio.CapacityLimiter(policy.concurrency_limit)
            for plane, policy in HTTP_PLANE_POLICIES.items()
        }
        self._stream_limiters = {
            plane: anyio.CapacityLimiter(policy.stream_limit)
            for plane, policy in HTTP_PLANE_POLICIES.items()
        }

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return
        request = Request(scope, receive=receive)
        plane = http_plane_for_path(request.url.path)
        if plane is None:
            await _problem_response(
                request,
                NotFoundBoundaryError(
                    problem=BoundaryProblem(
                        message="The HTTP path does not belong to a registered plane."
                    )
                ),
            )(scope, receive, send)
            return
        policy = HTTP_PLANE_POLICIES[plane]
        lifetime = live_stream_lifetime(scope["app"])
        if lifetime.stopping:
            response = _problem_response(request, host_stopping_error())
            _apply_cors_headers(request, response, policy)
            await response(scope, receive, send)
            return
        if not _origin_allowed(request, policy):
            await _problem_response(
                request,
                ForbiddenBoundaryError(
                    problem=BoundaryProblem(
                        message=(
                            "The request origin is not authorized for this HTTP plane."
                        )
                    )
                ),
            )(scope, receive, send)
            return
        authority_reader = self._authority_reader_for(request)
        if authority_reader is None:
            await _problem_response(
                request,
                UnavailableBoundaryError(
                    problem=BoundaryProblem(
                        message="The HTTP transport authority is unavailable."
                    )
                ),
            )(scope, receive, send)
            return
        identity_error = _admit_transport_authority(
            request,
            authority_reader=authority_reader,
            plane=plane,
        )
        if identity_error is not None:
            await _problem_response(request, identity_error)(scope, receive, send)
            return
        if request.method == "OPTIONS" and request.headers.get(
            "access-control-request-method"
        ):
            response = Response(status_code=204)
            _apply_cors_headers(request, response, policy)
            await response(scope, receive, send)
            return
        unauthenticated_dashboard = is_unauthenticated_dashboard_request(
            request.method, request.url.path
        )
        if (
            policy.auth_mode is HttpPlaneAuthMode.BEARER
            and not unauthenticated_dashboard
        ):
            authentication_error = self._authenticate_operator(request, plane)
            if authentication_error is not None:
                response = _problem_response(request, authentication_error)
                _apply_cors_headers(request, response, policy)
                await response(scope, receive, send)
                return
        expected_contract = request.headers.get("X-Perdura-Dashboard-Contract")
        if (
            plane is HttpPlane.DASHBOARD
            and not unauthenticated_dashboard
            and expected_contract is not None
            and expected_contract != self._dashboard_contract_identity
        ):
            response = _problem_response(
                request,
                UnavailableBoundaryError(
                    problem=BoundaryProblem(
                        message="Dashboard and Host versions differ. Restart the Host, then reload or update this client."
                    )
                ),
            )
            if self._dashboard_contract_identity is not None:
                response.headers["X-Perdura-Dashboard-Contract"] = (
                    self._dashboard_contract_identity
                )
            _apply_cors_headers(request, response, policy)
            await response(scope, receive, send)
            return
        content_length = request.headers.get("content-length")
        if content_length is not None:
            try:
                declared_length = int(content_length)
            except ValueError:
                await _problem_response(
                    request,
                    ValidationBoundaryError(
                        problem=BoundaryProblem(
                            message=(
                                "Content-Length must be a non-negative decimal integer."
                            )
                        )
                    ),
                )(scope, receive, send)
                return
            if declared_length < 0 or declared_length > policy.body_size_limit:
                await _problem_response(request, _body_too_large_error(policy))(
                    scope, receive, send
                )
                return
        request.state.auth_mode = policy.auth_mode
        request.state.capabilities = ()
        is_stream = is_streaming_request(plane, scope)
        budget = RemoteProblemBudget.STREAM if is_stream else RemoteProblemBudget.WORK
        limiter = (
            self._stream_limiters[plane] if is_stream else self._work_limiters[plane]
        )
        try:
            limiter.acquire_nowait()
        except anyio.WouldBlock:
            response = _problem_response(
                request,
                _saturation_error(policy, budget),
            )
            response.headers["Retry-After"] = "1"
            await response(scope, receive, send)
            return

        response_started = False

        async def send_with_cors(message: Message) -> None:
            nonlocal response_started
            if message["type"] == "http.response.start":
                response_started = True
                headers = list(message.get("headers", []))
                if (
                    plane is HttpPlane.DASHBOARD
                    and self._dashboard_contract_identity is not None
                ):
                    headers.append(
                        (
                            b"x-perdura-dashboard-contract",
                            self._dashboard_contract_identity.encode("ascii"),
                        )
                    )
                origin = request.headers.get("origin")
                if (
                    origin is not None
                    and policy.cors_mode is not HttpPlaneCorsMode.DISABLED
                ):
                    headers.extend(
                        [
                            (
                                b"access-control-allow-origin",
                                origin.encode("utf-8"),
                            ),
                            (b"vary", b"Origin"),
                        ]
                    )
                if origin is not None and plane is HttpPlane.DASHBOARD:
                    headers.append(
                        (
                            b"access-control-expose-headers",
                            b"X-Perdura-Dashboard-Contract, X-Request-ID",
                        )
                    )
                message["headers"] = headers
            await send(message)

        async def dispatch(handler_receive: Receive) -> None:
            streamed_body_size = 0

            async def limited_receive() -> Message:
                nonlocal streamed_body_size
                message = await handler_receive()
                if message["type"] == "http.request":
                    streamed_body_size += len(message.get("body", b""))
                    if streamed_body_size > policy.body_size_limit:
                        raise _BodyLimitExceeded()
                return message

            try:
                await self._app(scope, limited_receive, send_with_cors)
            except _BodyLimitExceeded:
                if response_started:
                    raise
                await _problem_response(request, _body_too_large_error(policy))(
                    scope, handler_receive, send_with_cors
                )

        try:
            with anyio.CancelScope() as request_scope:
                lifetime.scopes.add(request_scope)
                try:
                    if lifetime.stopping:
                        request_scope.cancel()
                    elif is_stream:
                        await dispatch(receive)
                    else:
                        await _cancel_on_disconnect(dispatch, receive)
                finally:
                    lifetime.scopes.discard(request_scope)
            if (
                request_scope.cancel_called
                and lifetime.stopping
                and not response_started
            ):
                with anyio.CancelScope(shield=True):
                    response = _problem_response(request, host_stopping_error())
                    _apply_cors_headers(request, response, policy)
                    await response(scope, receive, send_with_cors)
        finally:
            limiter.release()

    def _authority_reader_for(
        self,
        request: Request,
    ) -> HttpTransportAuthorityReader | None:
        if self._authority_reader is not None:
            return self._authority_reader
        server_state = getattr(
            getattr(request.app, "state", None),
            SERVER_STATE_KEY,
            None,
        )
        reader = getattr(server_state, "transport_authority", None)
        if isinstance(reader, HttpTransportAuthorityReader):
            return reader
        return None

    def _authenticate_operator(
        self, request: Request, plane: HttpPlane
    ) -> BoundaryError | None:
        authorization = request.headers.getlist("authorization")
        dashboard_session = False
        if authorization:
            parts = authorization[0].split(" ") if len(authorization) == 1 else []
            if len(parts) != 2 or parts[0].lower() != "bearer" or not parts[1]:
                return _unauthenticated_operator()
            candidate = parts[1]
        elif plane is HttpPlane.DASHBOARD and request.url.path != SIGN_IN_CODES_PATH:
            candidate = request.cookies.get(dashboard_cookie_name(request), "")
            dashboard_session = True
        else:
            return _unauthenticated_operator()
        if not candidate:
            return _unauthenticated_operator()
        api_token = self._api_token
        if api_token is None:
            server_state = getattr(
                getattr(request.app, "state", None), SERVER_STATE_KEY, None
            )
            if isinstance(server_state, HostServerState):
                api_token = server_state.api_token
        if api_token is None:
            return _unavailable_api_token()
        try:
            verified = api_token.verify(candidate, dashboard_session=dashboard_session)
        except (OSError, ValueError):
            return _unavailable_api_token()
        if not verified:
            return _unauthenticated_operator()
        request.state.principal_id = "local:operator"
        return None


def _unauthenticated_operator() -> UnauthenticatedBoundaryError:
    return UnauthenticatedBoundaryError(
        problem=BoundaryProblem(
            message="A valid Instance API bearer token is required."
        )
    )


def _unavailable_api_token() -> UnavailableBoundaryError:
    return UnavailableBoundaryError(
        problem=BoundaryProblem(message="The Instance API credential is unavailable.")
    )


async def _cancel_on_disconnect(
    handler: Callable[[Receive], Awaitable[None]],
    receive: Receive,
) -> None:
    body_send, body_receive = anyio.create_memory_object_stream[Message](1)
    async with body_send, body_receive:
        async with anyio.create_task_group() as task_group:

            async def relay() -> None:
                while True:
                    message = await receive()
                    if message["type"] == "http.disconnect":
                        task_group.cancel_scope.cancel()
                        return
                    await body_send.send(message)

            task_group.start_soon(relay)
            try:
                await handler(body_receive.receive)
            finally:
                task_group.cancel_scope.cancel()


def _saturation_error(
    policy: HttpPlanePolicy,
    budget: RemoteProblemBudget,
) -> UnavailableBoundaryError:
    limit = (
        policy.stream_limit
        if budget is RemoteProblemBudget.STREAM
        else policy.concurrency_limit
    )
    return UnavailableBoundaryError(
        problem=BoundaryProblem(
            message=f"The HTTP plane {budget.value} budget is exhausted.",
            detail=PlaneSaturationDetail(
                refusal=RemoteProblemRefusal.PLANE_SATURATION,
                plane=policy.plane.value,
                budget=budget,
                limit=limit,
            ).model_dump(mode="json"),
        )
    )


def _problem_response(request: Request, error: BoundaryError) -> Response:
    return boundary_problem_response(request, error)


def _body_too_large_error(policy: HttpPlanePolicy) -> ValidationBoundaryError:
    return ValidationBoundaryError(
        problem=BoundaryProblem(
            message="The request body exceeds this HTTP plane's size limit.",
            detail={
                "plane": policy.plane.value,
                "body_size_limit": policy.body_size_limit,
            },
        )
    )


def _origin_allowed(request: Request, policy: HttpPlanePolicy) -> bool:
    origin = request.headers.get("origin")
    if origin is None:
        return True
    if policy.cors_mode is HttpPlaneCorsMode.DISABLED:
        return False
    if (
        policy.cors_mode is HttpPlaneCorsMode.SAME_OR_NATIVE
        and origin in NATIVE_CLIENT_ORIGINS
    ):
        return True
    origin_authority = _normalized_authority(origin)
    request_authority = _request_authority(request)
    return origin_authority is not None and origin_authority == request_authority


def _admit_transport_authority(
    request: Request,
    *,
    authority_reader: HttpTransportAuthorityReader,
    plane: HttpPlane,
) -> BoundaryError | None:
    request.state.principal_id = None
    request.state.transport_kind = None
    request_authority = _request_authority(request)
    local_authority = _normalized_authority(authority_reader.local_url)
    remote_url = authority_reader.state().remote_url
    remote_authority = (
        _normalized_authority(remote_url) if remote_url is not None else None
    )
    if request_authority is None or local_authority is None:
        return ValidationBoundaryError(
            problem=BoundaryProblem(
                message="The HTTP request or configured local authority is invalid."
            )
        )
    if request_authority == local_authority:
        request.state.transport_kind = "loopback"
        return None
    public_base_url = authority_reader.public_base_url.strip()
    public_authority = (
        _normalized_authority(public_base_url) if public_base_url else None
    )
    if (
        plane is HttpPlane.INGRESS
        and public_authority is not None
        and request_authority == public_authority
    ):
        request.state.principal_id = None
        request.state.transport_kind = "ingress"
        return None
    if remote_authority is not None and request_authority == remote_authority:
        request.state.transport_kind = "funnel"
        if plane is HttpPlane.PUBLIC:
            return ForbiddenBoundaryError(
                problem=BoundaryProblem(
                    message="The Public API is not exposed on this address."
                )
            )
        return None
    return ForbiddenBoundaryError(
        problem=BoundaryProblem(
            message="The HTTP request authority is not an admitted transport."
        )
    )


def _request_authority(request: Request) -> tuple[str, str, int | None] | None:
    host = request.headers.get("host")
    if host is None:
        return None
    return _normalized_authority(f"{request.url.scheme}://{host}")


def _normalized_authority(
    url: str,
) -> tuple[str, str, int | None] | None:
    parsed = urlsplit(url)
    hostname = parsed.hostname
    if parsed.scheme not in {"http", "https"} or hostname is None:
        return None
    try:
        parsed_port = parsed.port
    except ValueError:
        return None
    default_port = 80 if parsed.scheme == "http" else 443
    port = None if parsed_port in {None, default_port} else parsed_port
    return parsed.scheme, hostname.lower(), port


def _apply_cors_headers(
    request: Request,
    response: Response,
    policy: HttpPlanePolicy,
) -> None:
    origin = request.headers.get("origin")
    if origin is None or policy.cors_mode is HttpPlaneCorsMode.DISABLED:
        return
    response.headers["Access-Control-Allow-Origin"] = origin
    response.headers["Access-Control-Allow-Methods"] = "GET, POST, PUT, PATCH, DELETE"
    response.headers["Access-Control-Allow-Headers"] = (
        "Authorization, Content-Type, Idempotency-Key, X-Request-ID"
    )
    if policy.plane is HttpPlane.DASHBOARD:
        response.headers["Access-Control-Allow-Headers"] += (
            ", X-Perdura-Dashboard-Contract"
        )
        response.headers["Access-Control-Expose-Headers"] = (
            "X-Perdura-Dashboard-Contract, X-Request-ID"
        )
    response.headers["Vary"] = "Origin"


__all__ = (
    "HTTP_PLANE_POLICIES",
    "NATIVE_CLIENT_ORIGINS",
    "HttpPlaneAuthMode",
    "HttpPlaneCorsMode",
    "HttpPlanePolicy",
    "HttpPlanePolicyMiddleware",
    "http_plane_for_path",
)
