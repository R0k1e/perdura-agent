"""An inference a Host stop caught between two turns continues after the start.

A stop ends the running CodeRun before its inference's next model request,
which leaves that inference open with nothing running. After the start the
same inference asks for its next turn and ends, with no failure, no ERROR and
no other inference.
"""

from __future__ import annotations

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
from loguru import logger
from perdura.abi.execution.run_phase import RunPhase
from perdura.bootstrap.application_host import ShutdownClock
from perdura.infra.persistence.context.layout import (
    context_shared_root,
    context_workspace_root,
)
from perdura.kernel.context.code_run_state import CodeRunOutcome
from perdura.kernel.context.inference_reading import (
    InferenceReadFacts,
    inference_read_facts,
)
from perdura.primitive.identities import ContextId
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

# The first CodeRun computes until the Host's stop releases it, so its
# inference's next model request is one the stopping Host never makes.
_FIRST = execute_python_turn(
    "Compute until the stop releases this code, then continue.",
    f"""from pathlib import Path

markers = Path(me.agentdir) / {_MARKERS!r}
markers.mkdir(parents=True, exist_ok=True)
(markers / {_STARTED!r}).write_text("started", encoding="utf-8")
released = Path(me.workspace) / {_MARKERS!r} / {_RELEASE!r}
while not released.exists():
    pass
first_step_done = True""",
)
# The next turn ends the inference.
_FINISH = "The work is done."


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


async def _create(host: LaneHost) -> ContextId:
    created = await host.sdk.contexts.create(
        ContextCreateRequest(
            instructions="Do the work in two turns",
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


async def _stop_inside_the_first_code_run(
    root: Path,
) -> tuple[ContextId, InferenceReadFacts]:
    shutdown = ShutdownClock()
    async with anyio.create_task_group() as release:
        async with open_lane_host(root, shutdown_clock=shutdown) as host:
            context_id = await _create(host)
            running = await wait_for_context_state(
                host_server_state(host.app),
                context_id=str(context_id),
                predicate=lambda state: bool(state.code_runs.running),
                what="the inference to start its first CodeRun",
            )
            started = context_shared_root(root, context_id) / _MARKERS / _STARTED
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                while not started.is_file():
                    await anyio.sleep(0.05)
            # The stop releases the CodeRun; it settles inside the stop's window.
            release.start_soon(
                _release_on_stop, context_workspace_root(root, context_id), shutdown
            )
    (caught,) = inference_read_facts(running)
    return context_id, caught


async def test_an_inference_a_stop_caught_between_turns_continues(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "between-steps"
    async with scripted_inference(root, monkeypatch, (_FIRST, _FINISH)):
        with _logged_errors() as errors:
            context_id, caught = await _stop_inside_the_first_code_run(root)

            async with open_lane_host(root) as host:
                finished = await wait_for_context_state(
                    host_server_state(host.app),
                    context_id=str(context_id),
                    predicate=lambda state: bool(state.code_runs.notes)
                    and state.code_runs.active_inference() is None,
                    what="the caught inference to finish after the start",
                )
                assert [note.text for note in finished.code_runs.notes] == [_FINISH]
                (inference,) = inference_read_facts(finished)
                assert inference.inference_id == caught.inference_id
                assert inference.phase is RunPhase.SUCCEEDED, inference.error
                # The CodeRun the stop caught settled in the stop's window, or
                # the start settled it interrupted; either way it is not re-run.
                (first,) = finished.code_runs.settled
                assert first.outcome in {
                    CodeRunOutcome.SUCCEEDED,
                    CodeRunOutcome.INTERRUPTED,
                }, first.traceback
                progress = await host.http.get(
                    f"/ui-api/v1/contexts/{context_id}/progress"
                )
                assert progress.status_code == 200, progress.text
                runs = progress.json()["inferences"]
                assert [item["inference_id"] for item in runs] == [
                    str(caught.inference_id)
                ]
                assert all(item.get("failure_cause") is None for item in runs)
            assert errors == []
