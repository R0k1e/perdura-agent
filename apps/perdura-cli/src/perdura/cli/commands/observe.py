"""CLI operator reads through the native diagnostic application boundary."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Protocol
from uuid import uuid4

import anyio
import typer
from perdura.abi.json import JsonObject
from perdura.app.application_boundary import (
    BoundaryCallContext,
    BoundaryError,
    BoundarySourcePlane,
    BoundaryTraceContext,
    InternalBoundaryError,
)
from perdura.cli.compositions import OPEN_RECORDED_DIAGNOSTICS
from perdura.cli.context import CliDependencies
from perdura.cli.protocol_stdout import protocol_stdout
from perdura.primitive.identities import (
    ContextId,
    PrincipalId,
    RequestId,
)
from returns.result import Failure

if TYPE_CHECKING:
    from perdura.app.diagnostics_queries import DiagnosticsApplicationService


class _ObservabilityCapableServices(Protocol):
    @property
    def diagnostics(self) -> DiagnosticsApplicationService: ...


observe_app = typer.Typer(
    add_completion=False,
)

CONTEXT_ID_OPTION = typer.Option(
    ..., "--context-id", help="Context owning the queried evidence."
)
TRACE_ID_OPTION = typer.Option(..., "--trace-id", help="Trace id to query spans for.")


def _dependencies(context: typer.Context) -> CliDependencies:
    dependencies = context.find_root().obj
    if not isinstance(dependencies, CliDependencies):
        raise RuntimeError("observe CLI dependencies are unavailable")
    return dependencies


def _query_call_context() -> BoundaryCallContext:
    return BoundaryCallContext(
        request_id=RequestId(uuid4().hex),
        principal_id=PrincipalId("local-cli"),
        capabilities=frozenset(),
        source_plane=BoundarySourcePlane.LOCAL_CLI,
        trace_context=BoundaryTraceContext(),
    )


def _print_error(error_code: str, message: str) -> int:
    typer.echo(json.dumps({"error": error_code, "message": message}), err=True)
    return 2


def _print_boundary_error(error: BoundaryError) -> int:
    message = (
        error.message
        if isinstance(error, InternalBoundaryError)
        else error.problem.message
    )
    return _print_error(error.kind.value, message)


async def _dispatch_observability_query(
    services: _ObservabilityCapableServices,
    request_payload: JsonObject,
    context_id: ContextId,
) -> tuple[JsonObject | None, int]:
    call = _query_call_context()
    kind = request_payload.get("kind")
    if kind == "context":
        result = await services.diagnostics.context(call, context_id)
        if isinstance(result, Failure):
            return None, _print_boundary_error(result.failure())
        view = result.unwrap().root
        return {
            "context": {
                "context_id": str(view.context_id),
                "inference_count": view.inference_count,
                "code_run_count": view.code_run_count,
                "failed_inference_count": view.failed_inference_count,
                "failed_code_run_count": view.failed_code_run_count,
                "usage": view.usage.model_dump(mode="json"),
                "operations": view.operations.model_dump(mode="json"),
                "warning_count": view.warning_count,
                "error_count": view.error_count,
                "state_bytes": view.state_bytes.model_dump(mode="json"),
                "subtree_state_bytes": view.subtree_state_bytes.model_dump(mode="json"),
                "subtree_context_count": view.subtree_context_count,
            }
        }, 0
    elif kind == "usage":
        result = await services.diagnostics.usage(call, context_id, None)
        if isinstance(result, Failure):
            return None, _print_boundary_error(result.failure())
        view = result.unwrap().root
        return {
            "usage": {
                "summary": view.summary.model_dump(mode="json"),
                "history": [item.model_dump(mode="json") for item in view.history],
                "by_model": [item.model_dump(mode="json") for item in view.by_model],
            }
        }, 0
    elif kind == "trace_detail":
        trace_id = request_payload.get("trace_id")
        if not isinstance(trace_id, str):
            return None, _print_error("invalid_trace", "A trace id is required.")
        result = await services.diagnostics.trace(call, trace_id)
        if not isinstance(result, Failure) and any(
            span.context_id != context_id for span in result.unwrap().root
        ):
            return None, _print_error(
                "owner_mismatch", "Trace belongs to another Context."
            )
    else:
        return None, _print_error("invalid_query", "Unknown diagnostic query.")
    if isinstance(result, Failure):
        return None, _print_boundary_error(result.failure())
    return {
        "spans": [
            {
                "span_id": span.span_id,
                "trace_id": span.trace_id,
                "parent_span_id": span.parent_span_id,
                "name": span.name,
                "start_ns": span.start_ns,
                "end_ns": span.end_ns,
                "duration_ns": span.duration_ns,
                "status_code": span.status_code,
                "status_message": span.status_message,
                "service_name": span.service_name,
                "context_id": str(span.context_id),
                "code_run_id": span.attributes.get("perdura.code_run_id"),
            }
            for span in result.unwrap().root
        ]
    }, 0


async def _open_and_dispatch_observability_query(
    dependencies: CliDependencies,
    request_payload: JsonObject,
    context_id: ContextId,
) -> tuple[JsonObject | None, int]:
    async with dependencies.compositions.resolve(OPEN_RECORDED_DIAGNOSTICS)(
        dependencies.store_root
    ) as services:
        return await _dispatch_observability_query(
            services, request_payload, context_id
        )


def _run_observability_query(
    dependencies: CliDependencies,
    request_payload: JsonObject,
    *,
    result_field: str,
    context_id: ContextId,
) -> int:
    result, exit_code = anyio.run(
        _open_and_dispatch_observability_query,
        dependencies,
        request_payload,
        context_id,
    )
    if result is None:
        return exit_code
    typer.echo(
        json.dumps(result[result_field], ensure_ascii=False), file=protocol_stdout()
    )
    return 0


@observe_app.command("context")
def context_command(
    context: typer.Context,
    context_id: str = CONTEXT_ID_OPTION,
) -> int:
    """Print one Context's usage, Operation and failure totals."""
    return _run_observability_query(
        _dependencies(context),
        {
            "kind": "context",
            "context_id": context_id,
        },
        result_field="context",
        context_id=ContextId(context_id),
    )


@observe_app.command("usage")
def usage_command(
    context: typer.Context,
    context_id: str = CONTEXT_ID_OPTION,
) -> int:
    """Print one Context's usage (tokens, cost, cache effectiveness)."""
    return _run_observability_query(
        _dependencies(context),
        {
            "kind": "usage",
            "context_id": context_id,
        },
        result_field="usage",
        context_id=ContextId(context_id),
    )


@observe_app.command("trace")
def trace_command(
    context: typer.Context,
    trace_id: str = TRACE_ID_OPTION,
    context_id: str = CONTEXT_ID_OPTION,
) -> int:
    """Print one trace's ordered span list."""
    return _run_observability_query(
        _dependencies(context),
        {
            "kind": "trace_detail",
            "trace_id": trace_id,
        },
        result_field="spans",
        context_id=ContextId(context_id),
    )


__all__ = ["observe_app"]
