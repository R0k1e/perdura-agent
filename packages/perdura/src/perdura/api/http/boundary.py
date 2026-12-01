from __future__ import annotations

from collections.abc import AsyncGenerator, AsyncIterator, Callable, Coroutine
from contextlib import aclosing
from typing import NoReturn, get_args

from fastapi import HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from opentelemetry.trace import get_current_span
from opentelemetry.trace.propagation.tracecontext import (
    TraceContextTextMapPropagator,
)
from perdura.api.http.streaming import keepalive_payload, sse_event
from perdura.app.application_boundary import (
    BoundaryCallContext,
    BoundaryError,
    BoundaryProblem,
    BoundarySourcePlane,
    BoundaryTraceContext,
    InternalBoundaryError,
    MutationCallContext,
    RemoteProblemKind,
    UnavailableBoundaryError,
    ValidationBoundaryError,
)
from perdura.contracts.messaging.channels import ChannelEvent as RecordedChannelEvent
from perdura.contracts.messaging.cursor import (
    MessageLogCursor,
    decode_message_log_cursor,
)
from perdura.contracts.public.channels.views import ChannelEvent, ChannelEventKind
from perdura.contracts.public.problem import (
    RequestValidationDetail,
    RequestValidationIssue,
)
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import CapabilityToken, PrincipalId, RequestId
from pydantic import BaseModel
from pydantic_core import ErrorType
from returns.result import Failure, Result

_APPLICATION_STATUS = {
    RemoteProblemKind.VALIDATION: 400,
    RemoteProblemKind.UNAUTHENTICATED: 401,
    RemoteProblemKind.FORBIDDEN: 403,
    RemoteProblemKind.NOT_FOUND: 404,
    RemoteProblemKind.CONTEXT_DELETED: 410,
    RemoteProblemKind.CONFLICT: 409,
    RemoteProblemKind.IDEMPOTENCY_CONFLICT: 409,
    RemoteProblemKind.RATE_LIMITED: 429,
    RemoteProblemKind.UNAVAILABLE: 503,
    RemoteProblemKind.TIMEOUT: 504,
    RemoteProblemKind.INTERNAL: 500,
}

IDEMPOTENCY_KEY_HEADER = "Idempotency-Key"
REQUEST_ID_HEADER = "X-Request-ID"
# The header an `EventSource` sends back on its own automatic reconnect,
# carrying the `id:` of the last event it received.
LAST_EVENT_ID_HEADER = "Last-Event-ID"
_TRACE_CONTEXT_PROPAGATOR = TraceContextTextMapPropagator()
_REQUEST_VALIDATION_CATEGORIES = frozenset(get_args(ErrorType))


def validated_request_id(request: Request) -> RequestId:
    request_id = request.headers.get(REQUEST_ID_HEADER)
    if request_id is None:
        request_id = getattr(request.state, "request_id", None)
    if (
        not isinstance(request_id, str)
        or not request_id
        or request_id != request_id.strip()
    ):
        _raise_invalid_header(REQUEST_ID_HEADER, "must be a non-empty string")
    if len(request_id) > 128 or any(ord(character) < 32 for character in request_id):
        _raise_invalid_header(REQUEST_ID_HEADER, "contains invalid characters")
    return RequestId(request_id)


def resumed_stream_cursor(
    request: Request,
    after_cursor: str | None,
) -> MessageLogCursor | None:
    """Where an event stream resumes: the stated parameter, else the reconnect header.

    A reconnecting `EventSource` cannot add a query parameter -- it re-requests
    the exact URL it was given and states its position only in `Last-Event-ID`,
    echoing the `id:` this Host wrote on the last event it delivered. Reading
    that header is what makes an automatic reconnect resume where it left off
    rather than restart at the current log position, which would silently drop
    everything committed during the outage.

    Both arrive from the caller, so both are decoded here, before either crosses
    into the Application: a cursor this Host did not issue is refused as one
    bounded 400. It is never downgraded to "start from now", because that
    downgrade turns a bad cursor into exactly the silent loss the header exists
    to prevent. The parameter wins when both are present: it is the caller
    saying something deliberate about this request, while the header is the
    browser repeating what it was last told.
    """
    stated_cursor = after_cursor if after_cursor is not None else None
    raw_cursor = (
        stated_cursor
        if stated_cursor is not None
        else request.headers.get(LAST_EVENT_ID_HEADER)
    )
    if raw_cursor is None or raw_cursor.strip() == "":
        return None
    cursor = MessageLogCursor(raw_cursor)
    try:
        decode_message_log_cursor(cursor)
    except ValueError as error:
        _raise_invalid_header(
            "after_cursor" if stated_cursor is not None else LAST_EVENT_ID_HEADER,
            f"is not a cursor this Host issued: {error}",
        )
    return cursor


def request_call_context(
    request: Request,
    *,
    source_plane: BoundarySourcePlane,
) -> BoundaryCallContext:
    principal_value = getattr(request.state, "principal_id", None)
    if principal_value is not None and (
        not isinstance(principal_value, str)
        or not principal_value
        or principal_value != principal_value.strip()
    ):
        _raise_invalid_header("authenticated principal", "must be non-empty text")
    principal = (
        PrincipalId(principal_value) if isinstance(principal_value, str) else None
    )
    capability_values = getattr(request.state, "capabilities", ())
    if not isinstance(capability_values, tuple | frozenset):
        _raise_invalid_header(
            "authenticated capabilities",
            "must be a tuple or frozenset",
        )
    validated_capabilities: list[CapabilityToken] = []
    for index, value in enumerate(capability_values):
        if not isinstance(value, str) or not value or value != value.strip():
            _raise_invalid_header(
                "authenticated capabilities",
                f"contains invalid item at index {index}",
            )
        if len(value) > 256 or any(ord(character) < 32 for character in value):
            _raise_invalid_header(
                "authenticated capabilities",
                f"contains invalid characters at index {index}",
            )
        validated_capabilities.append(CapabilityToken(value))
    capabilities = frozenset(validated_capabilities)
    trace_context = _validated_trace_context(request)
    return BoundaryCallContext(
        request_id=validated_request_id(request),
        principal_id=principal,
        capabilities=capabilities,
        source_plane=source_plane,
        trace_context=trace_context,
    )


def mutation_call_context(
    request: Request,
    *,
    idempotency_key: str,
    source_plane: BoundarySourcePlane,
) -> MutationCallContext:
    return MutationCallContext(
        call=request_call_context(request, source_plane=source_plane),
        idempotency_key=validated_idempotency_key(idempotency_key),
    )


def validated_idempotency_key(value: str) -> IdempotencyKey:
    if not value or value != value.strip():
        _raise_invalid_header(IDEMPOTENCY_KEY_HEADER, "must be a non-empty string")
    if len(value) > 128 or any(ord(character) < 32 for character in value):
        _raise_invalid_header(IDEMPOTENCY_KEY_HEADER, "contains invalid characters")
    return IdempotencyKey(value)


def _validated_trace_context(request: Request) -> BoundaryTraceContext:
    traceparent = request.headers.get("traceparent")
    tracestate = request.headers.get("tracestate")
    if traceparent is None:
        if tracestate is not None:
            _raise_invalid_header("tracestate", "requires traceparent")
        return BoundaryTraceContext()
    carrier = {"traceparent": traceparent}
    if tracestate is not None:
        carrier["tracestate"] = tracestate
    extracted_context = _TRACE_CONTEXT_PROPAGATOR.extract(carrier=carrier)
    span_context = get_current_span(extracted_context).get_span_context()
    if not span_context.is_valid or not span_context.is_remote:
        _raise_invalid_header("traceparent", "must be a canonical W3C value")
    canonical_carrier: dict[str, str] = {}
    _TRACE_CONTEXT_PROPAGATOR.inject(
        carrier=canonical_carrier,
        context=extracted_context,
    )
    if canonical_carrier.get("traceparent") != traceparent:
        _raise_invalid_header("traceparent", "must be a canonical W3C value")
    if canonical_carrier.get("tracestate") != tracestate:
        _raise_invalid_header("tracestate", "must be a canonical W3C value")
    return BoundaryTraceContext(traceparent=traceparent, tracestate=tracestate)


def _raise_invalid_header(header: str, reason: str) -> NoReturn:
    raise HTTPException(
        status_code=400,
        detail={
            "code": RemoteProblemKind.VALIDATION.value,
            "message": f"{header} {reason}.",
        },
    )


async def invoke_application[ResultT](
    request: Request,
    operation: Coroutine[object, object, Result[ResultT, BoundaryError]],
) -> ResultT:
    result = await operation
    if isinstance(result, Failure):
        _raise_boundary_error(request, result.failure())
    return result.unwrap()


def invoke_application_call[ResultT](
    request: Request,
    operation: Callable[[], Result[ResultT, BoundaryError]],
) -> ResultT:
    result = operation()
    if isinstance(result, Failure):
        _raise_boundary_error(request, result.failure())
    return result.unwrap()


def _boundary_problem_detail(
    request: Request,
    error: BoundaryError,
) -> dict[str, object]:
    request_id = str(validated_request_id(request))
    if isinstance(error, InternalBoundaryError):
        message = error.message
        detail = None
    else:
        message = error.problem.message
        detail = error.problem.detail
    return {
        "code": error.kind.value,
        "message": message,
        "detail": detail,
        "request_id": request_id,
    }


def host_stopping_error() -> UnavailableBoundaryError:
    return UnavailableBoundaryError(
        problem=BoundaryProblem(message="The Host is stopping.")
    )


def boundary_problem_response(
    request: Request,
    error: BoundaryError,
) -> JSONResponse:
    """Serialize one Application failure using the canonical HTTP wire envelope."""

    return JSONResponse(
        status_code=_APPLICATION_STATUS[error.kind],
        content={"detail": _boundary_problem_detail(request, error)},
    )


def _declared_validation_fields(request: Request) -> frozenset[str]:
    names = {"body", "query", "path", "header", "cookie"}
    route = request.scope.get("route")
    if not isinstance(route, APIRoute):
        return frozenset(names)
    visited: set[type[BaseModel]] = set()

    def collect(annotation: object) -> None:
        for argument in get_args(annotation):
            collect(argument)
        if not isinstance(annotation, type) or not issubclass(annotation, BaseModel):
            return
        if annotation in visited:
            return
        visited.add(annotation)
        for field_name, field in annotation.model_fields.items():
            names.add(field.alias or field_name)
            collect(field.annotation)

    pending = [route.dependant]
    dependency_ids: set[int] = set()
    while pending:
        dependant = pending.pop()
        identity = id(dependant)
        if identity in dependency_ids:
            continue
        dependency_ids.add(identity)
        pending.extend(dependant.dependencies)
        fields = (
            *dependant.body_params,
            *dependant.query_params,
            *dependant.path_params,
            *dependant.header_params,
            *dependant.cookie_params,
        )
        for parameter in fields:
            names.add(parameter.alias)
            collect(parameter.field_info.annotation)
    return frozenset(names)


def request_validation_problem_response(
    request: Request,
    error: RequestValidationError,
) -> JSONResponse:
    # Type-boundary rationale: FastAPI's error dictionaries are untyped external
    # values. Only declared location names/indexes and known categories survive.
    errors = error.errors()
    missing_idempotency = any(
        item["type"] == "missing"
        and tuple(item["loc"]) == ("header", IDEMPOTENCY_KEY_HEADER)
        for item in errors
    )
    if missing_idempotency:
        return boundary_problem_response(
            request,
            ValidationBoundaryError(
                problem=BoundaryProblem(
                    message="Idempotency-Key must be a non-empty string."
                )
            ),
        )
    declared_names = _declared_validation_fields(request)
    issues: list[RequestValidationIssue] = []
    for item in errors:
        location: list[str | int] = []
        for segment in item["loc"]:
            if isinstance(segment, int) and not isinstance(segment, bool):
                location.append(segment)
            elif isinstance(segment, str) and segment in declared_names:
                location.append(segment)
            else:
                location.append("*")
        raw_category = item["type"]
        category = (
            raw_category
            if isinstance(raw_category, str)
            and raw_category in _REQUEST_VALIDATION_CATEGORIES
            else "value_error"
        )
        issues.append(
            RequestValidationIssue(location=tuple(location), category=category)
        )
    detail = RequestValidationDetail(issues=tuple(issues))
    summary = "; ".join(
        f"{'.'.join(str(segment) for segment in issue.location)} ({issue.category})"
        for issue in issues
    )
    return boundary_problem_response(
        request,
        ValidationBoundaryError(
            problem=BoundaryProblem(
                message=f"Request validation failed: {summary}."
                if summary
                else "Request validation failed.",
                detail=detail.model_dump(mode="json"),
            )
        ),
    )


def _raise_boundary_error(request: Request, error: BoundaryError) -> NoReturn:
    raise HTTPException(
        status_code=_APPLICATION_STATUS[error.kind],
        detail=_boundary_problem_detail(request, error),
    )


async def serialize_channel_events(
    stream: AsyncGenerator[ChannelEvent] | AsyncGenerator[RecordedChannelEvent],
) -> AsyncIterator[str]:
    async with aclosing(stream):
        async for event in stream:
            if event.kind is ChannelEventKind.KEEPALIVE:
                yield keepalive_payload()
                continue
            if event.data is None:
                raise ValueError(
                    "Channel message event requires canonical message data"
                )
            yield sse_event(
                event.kind.value,
                event.data.model_dump(mode="json"),
                event_id=None if event.cursor is None else str(event.cursor),
            )


__all__ = [
    "IDEMPOTENCY_KEY_HEADER",
    "LAST_EVENT_ID_HEADER",
    "REQUEST_ID_HEADER",
    "boundary_problem_response",
    "host_stopping_error",
    "invoke_application",
    "invoke_application_call",
    "mutation_call_context",
    "request_call_context",
    "request_validation_problem_response",
    "resumed_stream_cursor",
    "serialize_channel_events",
    "validated_idempotency_key",
    "validated_request_id",
]
