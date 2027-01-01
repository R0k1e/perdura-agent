"""Compose the wake and Maintenance reports over the recorded Context stores."""

from pathlib import Path

from anyio import to_thread
from perdura.abi.json import JsonObject
from perdura.cli.composition.state_snapshot import read_committed_instance_state
from perdura.infra.diagnostics.runtime_reports import maintenance_report, wake_report
from perdura.infra.telemetry.resource_sampler import ready_context_ids
from perdura.primitive.identities import ContextId

_REPORTS = {"wakes": wake_report, "maintenance": maintenance_report}


async def read_runtime_report(
    store_root: Path,
    report: str,
    *,
    context_id: ContextId | None,
    since: float | None,
    limit: int,
) -> JsonObject:
    instance = await read_committed_instance_state(store_root)
    context_ids = ready_context_ids(instance.contexts)
    if context_id is not None:
        if context_id not in context_ids:
            raise ValueError(f"No open or closed Context {context_id} is recorded.")
        context_ids = (context_id,)
    answered = await to_thread.run_sync(
        lambda: _REPORTS[report](store_root, context_ids, since=since, limit=limit)
    )
    if context_id is not None:
        unavailable = answered.get("unavailable_context_ids")
        if isinstance(unavailable, list) and str(context_id) in unavailable:
            raise ValueError(f"Context {context_id} could not be read.")
    return answered
