"""CLI operator reads through the native diagnostic application boundary."""

from __future__ import annotations

import json
import re
from collections.abc import Awaitable, Callable, Mapping
from datetime import datetime
from functools import partial
from time import time
from typing import TYPE_CHECKING, Annotated, Protocol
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
from perdura.cli.composition.observe import (
    open_recorded_diagnostics,
    read_from_running_host,
    read_recorded_diagnostic_records,
)
from perdura.cli.composition.observe_runtime import read_runtime_report
from perdura.cli.context import CliDependencies, cli_dependencies
from perdura.cli.protocol_stdout import protocol_stdout
from perdura.primitive.identities import (
    ContextId,
    InferenceAddress,
    PrincipalId,
    RequestId,
)
from pydantic import RootModel
from returns.result import Failure, Result

if TYPE_CHECKING:
    from perdura.app.diagnostics_queries import DiagnosticsQueries


class _ObservabilityCapableServices(Protocol):
    @property
    def diagnostics(self) -> DiagnosticsQueries: ...


observe_app = typer.Typer(
    add_completion=False,
)

CONTEXT_ID_OPTION = typer.Option(
    ..., "--context-id", help="Context owning the queried evidence."
)
TRACE_ID_OPTION = typer.Option(..., "--trace-id", help="Trace id to query spans for.")


OPTIONAL_CONTEXT_ID_OPTION = typer.Option(
    None, "--context-id", help="Only this Context."
)
SINCE_OPTION = typer.Option(
    "--since",
    help="Start time: an age such as 30m, 24h or 7d, or an ISO 8601 time.",
)
_AGE_UNITS = {"s": 1, "m": 60, "h": 3600, "d": 86400}


def _since(value: str | None) -> float | None:
    if value is None:
        return None
    age = re.fullmatch(r"(\d+)([smhd])", value)
    if age is not None:
        return max(0.0, time() - int(age[1]) * _AGE_UNITS[age[2]])
    try:
        return datetime.fromisoformat(value).timestamp()
    except ValueError:
        raise typer.BadParameter(
            f"--since takes an age such as 24h or an ISO 8601 time, not {value!r}."
        ) from None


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
    async with open_recorded_diagnostics(dependencies.store_root) as services:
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


def _read_observation(
    dependencies: CliDependencies,
    path: str,
    params: Mapping[str, str | float],
    *,
    offline: Callable[[], int],
) -> int:
    try:
        answered = read_from_running_host(dependencies.store_root, path, params)
    except ValueError as error:
        return _print_error("host_unavailable", str(error))
    if answered is None:
        return offline()
    typer.echo(json.dumps(answered, ensure_ascii=False), file=protocol_stdout())
    return 0


def _run_recorded_report[View: RootModel](
    dependencies: CliDependencies,
    read: Callable[[DiagnosticsQueries], Awaitable[Result[View, BoundaryError]]],
) -> int:
    async def run() -> int:
        async with open_recorded_diagnostics(dependencies.store_root) as services:
            result = await read(services.diagnostics)
        if isinstance(result, Failure):
            return _print_boundary_error(result.failure())
        typer.echo(
            json.dumps(result.unwrap().model_dump(mode="json"), ensure_ascii=False),
            file=protocol_stdout(),
        )
        return 0

    return anyio.run(run)


@observe_app.command("context")
def context_command(
    context: typer.Context,
    context_id: str = CONTEXT_ID_OPTION,
) -> int:
    """Print one Context's usage, Operation and failure totals."""
    return _run_observability_query(
        cli_dependencies(context),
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
    context_id: str | None = OPTIONAL_CONTEXT_ID_OPTION,
    since: Annotated[str | None, SINCE_OPTION] = None,
) -> int:
    """Print usage: one Context's, or the Instance's by workspace.

    The Instance report and a time window come from a running Host, with what
    it has not written yet, and otherwise from the recorded stores and files.
    """
    dependencies = cli_dependencies(context)
    started = _since(since)
    if context_id is not None and started is None:
        return _run_observability_query(
            dependencies,
            {"kind": "usage", "context_id": context_id},
            result_field="usage",
            context_id=ContextId(context_id),
        )
    params: dict[str, str | float] = {}
    if context_id is not None:
        params["context_id"] = context_id
    if started is not None:
        params["since"] = started
    selected = None if context_id is None else ContextId(context_id)
    return _read_observation(
        dependencies,
        "/ui-api/v1/observability/usage",
        params,
        offline=lambda: _run_recorded_report(
            dependencies,
            lambda diagnostics: diagnostics.instance_usage(
                _query_call_context(), selected, started
            ),
        ),
    )


@observe_app.command("resources")
def resources_command(
    context: typer.Context,
    since: Annotated[str | None, SINCE_OPTION] = None,
) -> int:
    """Print the first value, last value and slope of each sampled resource."""
    dependencies = cli_dependencies(context)
    started = _since(since)
    return _read_observation(
        dependencies,
        "/ui-api/v1/observability/resources",
        {} if started is None else {"since": started},
        offline=lambda: _run_recorded_report(
            dependencies,
            lambda diagnostics: diagnostics.resources(_query_call_context(), started),
        ),
    )


@observe_app.command("diagnostics")
def diagnostics_command(
    context: typer.Context,
    context_id: str | None = OPTIONAL_CONTEXT_ID_OPTION,
    inference_id: str | None = typer.Option(
        None, "--inference-id", help="One inference; needs --context-id."
    ),
    code_run_id: str | None = typer.Option(None, "--code-run-id", help="One CodeRun."),
    since: Annotated[str | None, SINCE_OPTION] = None,
    limit: int = typer.Option(100, "--limit", min=1, max=10_000),
) -> int:
    """Print recorded diagnostics, newest first, whether or not a Host runs."""
    dependencies = cli_dependencies(context)
    if inference_id is not None and context_id is None:
        raise typer.BadParameter("--inference-id needs --context-id.")
    records = read_recorded_diagnostic_records(
        dependencies.store_root,
        context_id=None if context_id is None else ContextId(context_id),
        inference_id=None if inference_id is None else InferenceAddress(inference_id),
        code_run_id=code_run_id,
        since=_since(since),
        limit=limit,
    )
    typer.echo(
        json.dumps(
            [record.model_dump(mode="json") for record in records], ensure_ascii=False
        ),
        file=protocol_stdout(),
    )
    return 0


@observe_app.command("trace")
def trace_command(
    context: typer.Context,
    trace_id: str = TRACE_ID_OPTION,
    context_id: str = CONTEXT_ID_OPTION,
) -> int:
    """Print one trace's ordered span list."""
    return _run_observability_query(
        cli_dependencies(context),
        {
            "kind": "trace_detail",
            "trace_id": trace_id,
        },
        result_field="spans",
        context_id=ContextId(context_id),
    )


def _print_runtime_report(
    context: typer.Context,
    report: str,
    context_id: str | None,
    since: str | None,
    limit: int,
) -> int:
    read = partial(
        read_runtime_report,
        cli_dependencies(context).store_root,
        report,
        context_id=None if context_id is None else ContextId(context_id),
        since=_since(since),
        limit=limit,
    )
    try:
        answered = anyio.run(read)
    except ValueError as error:
        return _print_error("report_unavailable", str(error))
    typer.echo(json.dumps(answered, ensure_ascii=False), file=protocol_stdout())
    return 0


@observe_app.command("wakes")
def wakes_command(
    context: typer.Context,
    context_id: str | None = OPTIONAL_CONTEXT_ID_OPTION,
    since: Annotated[str | None, SINCE_OPTION] = None,
    limit: int = typer.Option(100, "--limit", min=1, max=10_000),
) -> int:
    """Print why each inference was admitted and what it did.

    The totals cover the window; the rows are its newest inferences.
    """
    return _print_runtime_report(context, "wakes", context_id, since, limit)


@observe_app.command("maintenance")
def maintenance_command(
    context: typer.Context,
    context_id: str | None = OPTIONAL_CONTEXT_ID_OPTION,
    since: Annotated[str | None, SINCE_OPTION] = None,
    limit: int = typer.Option(100, "--limit", min=1, max=10_000),
) -> int:
    """Print the context size around each Maintenance and what was read back."""
    return _print_runtime_report(context, "maintenance", context_id, since, limit)


__all__ = ["observe_app"]
