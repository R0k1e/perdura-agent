"""A Run a Host stop caught between two Steps continues after the start.

A stop lets the executing Step settle, and a Step that settled to continue its
Run leaves that Run running with its next Step not yet started. Restart
recovery failed such a Run as an environment failure, logged an ERROR and
replaced it with a successor, though nothing of it was lost. The same Run now
admits its next Step after the start and completes, with no failure, no ERROR
and no successor.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING

import anyio
import pytest
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, open_lane_host
from helpers.queued_inference import execute_python_turn, scripted_inference
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.sqlite_transaction import sqlite_transaction
from loguru import logger
from perdura.abi.execution.run_phase import RunPhase
from perdura.bootstrap.application_host import ShutdownClock
from perdura.infra.persistence.context.layout import (
    context_shared_root,
    context_store_path,
    context_workspace_root,
)
from perdura.infra.persistence.message_log.payload_bytes import decode_payload_bytes
from perdura.kernel.execution.models import StepTerminalKind
from perdura.kernel.run.commands import RunTransitionKind
from perdura.kernel.run.messages import STEP_EXIT_RECORDED, STEP_STARTED
from perdura.primitive.identities import ContextId, RunId
from perdura.sdk import ContextCreateRequest, ContextCreateSpec, IdempotencyKey
from returns.result import Success

if TYPE_CHECKING:
    from loguru import Message

pytestmark = [
    pytest.mark.anyio,
    pytest.mark.contract_family("runtime.execution"),
]

_MARKERS = ".perdura"
_STARTED = "first_step_started.marker"
_RELEASE = "first_step_released.marker"

# The first Step computes until the Host's stop releases it, then ends without
# returning, so its Run continues to a next Step the stopping Host never starts.
_FIRST = execute_python_turn(
    "Compute until the stop releases this Step, then continue.",
    f"""from pathlib import Path

markers = Path(me.agentdir) / {_MARKERS!r}
markers.mkdir(parents=True, exist_ok=True)
(markers / {_STARTED!r}).write_text("started", encoding="utf-8")
released = Path(me.workspace) / {_MARKERS!r} / {_RELEASE!r}
while not released.exists():
    pass
first_step_done = True""",
)
# The next Step finishes the Run's work and parks it until something new.
_FINISH = execute_python_turn("The work is done.", "await suspend()")


@contextmanager
def _logged_errors() -> Iterator[list[tuple[str, str]]]:
    """Every ERROR or worse the Host runtime logs while the block runs."""

    records: list[tuple[str, str]] = []

    def record(message: Message) -> None:
        name = message.record["name"] or ""
        if name.startswith("perdura."):
            records.append((name, message.record["function"]))

    sink_id = logger.add(record, level="ERROR")
    try:
        yield records
    finally:
        logger.remove(sink_id)


def _step_facts(root: Path, context_id: ContextId) -> list[tuple[str, dict]]:
    """The Step facts the stopped Host committed, read from its store."""

    with sqlite_transaction(context_store_path(root, context_id)) as connection:
        rows = connection.execute(
            "SELECT name, data_json FROM message_log ORDER BY seq"
        ).fetchall()
    return [
        (str(name), json.loads(decode_payload_bytes(data)))
        for name, data in rows
        if str(name) in {str(STEP_STARTED), str(STEP_EXIT_RECORDED)}
    ]


async def _create(host: LaneHost) -> ContextId:
    created = await host.sdk.contexts.create(
        ContextCreateRequest(
            instructions="Do the work in two Steps",
            spec=ContextCreateSpec(model_id="fake-model", mcp_servers=()),
        ),
        idempotency_key=IdempotencyKey("between-steps"),
    )
    assert isinstance(created, Success), created
    return ContextId(created.unwrap().context_id)


async def _release_on_stop(workspace: Path, shutdown: ShutdownClock) -> None:
    await shutdown.provider_stop.wait()
    marker = workspace / _MARKERS / _RELEASE
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text("released", encoding="utf-8")


async def _stop_inside_the_first_step(root: Path) -> tuple[ContextId, RunId]:
    shutdown = ShutdownClock()
    async with anyio.create_task_group() as release:
        async with open_lane_host(root, shutdown_clock=shutdown) as host:
            context_id = await _create(host)
            running = await wait_for_context_state(
                host_server_state(host.app),
                context_id=str(context_id),
                predicate=lambda state: bool(state.runs)
                and state.active_step(state.runs[0].invocation.run_id) is not None,
                what="the Run to start its first Step",
            )
            started = context_shared_root(root, context_id) / _MARKERS / _STARTED
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                while not started.is_file():
                    await anyio.sleep(0.05)
            # The stop releases the Step; it settles inside the stop's window.
            release.start_soon(
                _release_on_stop, context_workspace_root(root, context_id), shutdown
            )
    return context_id, running.runs[0].invocation.run_id


async def test_a_run_a_stop_caught_between_steps_continues_in_the_same_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "between-steps"
    async with scripted_inference(root, monkeypatch, (_FIRST, _FINISH)):
        with _logged_errors() as errors:
            context_id, run_id = await _stop_inside_the_first_step(root)
            # The stopped Host left the Run between Steps: its one Step
            # settled to continue the Run, and no next Step started.
            stopped = _step_facts(root, context_id)
            assert [name for name, _ in stopped] == [
                str(STEP_STARTED),
                str(STEP_EXIT_RECORDED),
            ]
            exit_fact = stopped[1][1]
            assert exit_fact["terminal"]["kind"] == StepTerminalKind.COMPLETED.value
            assert exit_fact["transition"]["kind"] == RunTransitionKind.CONTINUE.value

            async with open_lane_host(root) as host:
                finished = await wait_for_context_state(
                    host_server_state(host.app),
                    context_id=str(context_id),
                    predicate=lambda state: state.run(run_id).phase
                    in {RunPhase.WAITING, RunPhase.FAILED},
                    what="the caught Run to finish after the start",
                )
                run = finished.run(run_id)
                assert run.phase is RunPhase.WAITING
                assert run.error is None
                assert run.failure_claim_origin is None
                assert len(run.step_ids) == 2
                assert [item.invocation.run_id for item in finished.runs] == [run_id]
                progress = await host.http.get(
                    f"/ui-api/v1/contexts/{context_id}/progress"
                )
                assert progress.status_code == 200, progress.text
                runs = progress.json()["inferences"]
                assert [item["inference_id"] for item in runs] == [run_id]
                assert all(item.get("failure_cause") is None for item in runs)
            assert errors == []
