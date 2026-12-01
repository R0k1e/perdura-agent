"""A child whose goal settles again tells the parent waiting on it.

One Host at the full configuration serves two parents in turn. Each creates a
child, which fails; the parent is woken, reads the failure and sends the child
a retry, and the child returns. The first parent suspends with no timeout and
is woken by its child's newer outcome alone. The second parent returned before
its child settled again, and stays settled.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path

import httpx
import pytest
from helpers.grounded_work_prelude import OBSERVE_INPUT_PROGRAM
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_app import create_test_http_app, http_app_token
from helpers.queued_inference import (
    execute_python_turn,
    scripted_inference,
    written_report_return,
)
from helpers.tool_sandbox_lane_support import (
    observed_once,
    read_written_json_object,
)
from perdura.abi.execution.run_inbox_delivery import RunInboxDeliveryPhase
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.execution.syscall import OperationOutcome
from perdura.abi.json import JsonObject
from perdura.api.http.deps import HostServerState
from perdura.app.context_conversation_dispatch import ContextConversationDispatcher
from perdura.kernel.context.state import ContextState
from perdura.kernel.operation.handle_ready import HANDLE_READY, decode_handle_ready
from perdura.primitive.identities import ContextId as RuntimeContextId
from perdura.primitive.identities import OperationId
from perdura.sdk import (
    Client,
    ContextCreateRequest,
    ContextCreateSpec,
    IdempotencyKey,
)
from returns.result import Success

pytestmark = [
    pytest.mark.contract_family("runtime.execution"),
    pytest.mark.xdist_group("a-resettled-child-wakes-its-waiting-parent"),
]

_OBSERVATION_KEY = "a-resettled-child-wakes-its-waiting-parent"

_PARENT_DELEGATES = execute_python_turn(
    "Delegating the task to a child and waiting for it.",
    """child = await agents.create("Attempt the task.", returns=dict[str, int])
item = await work.create("Read the child result", refs=[me.mailbox[0][0]], done_when="the child result was read")
await item.start()
await item.wait(child)
await suspend()""",
)

_CHILD_FAILS = execute_python_turn(
    "Failing the first attempt.",
    'raise RunFailed("the first attempt failed")',
)

_PARENT_RETRIES = execute_python_turn(
    "Reading the child's failure and asking it to retry.",
    """try:
    await child.result()
except OperationFailed as failed:
    first_failure = failed.error.code
else:
    raise RuntimeError("The failed child had a result")
await child.send("Retry the task.")
await item.wait(child)
await suspend()""",
)

_CHILD_RETURNS = execute_python_turn(
    "Returning the retried attempt.",
    'return {"attempt": 2}',
)

_PARENT_READS_THE_RETRY = execute_python_turn(
    "Reading the child's retried result.",
    """report = {"child_value": await child.result(), "first_failure": first_failure}
await item.cancel()
"""
    + written_report_return(),
)

_PARENT_RETRIES_AND_RETURNS = execute_python_turn(
    "Reading the child's failure, asking it to retry and ending the goal.",
    """try:
    await child.result()
except OperationFailed as failed:
    report = {"first_failure": failed.error.code}
else:
    raise RuntimeError("The failed child had a result")
await child.send("Retry the task.")
await item.cancel()
"""
    + written_report_return(),
)

_TURNS = (
    # The waiting parent.
    OBSERVE_INPUT_PROGRAM,
    _PARENT_DELEGATES,
    _CHILD_FAILS,
    _PARENT_RETRIES,
    _CHILD_RETURNS,
    _PARENT_READS_THE_RETRY,
    # The parent that returned.
    OBSERVE_INPUT_PROGRAM,
    _PARENT_DELEGATES,
    _CHILD_FAILS,
    _PARENT_RETRIES_AND_RETURNS,
    _CHILD_RETURNS,
)


@dataclass(frozen=True)
class _OpenHost:
    client: Client
    state: HostServerState


@asynccontextmanager
async def _open_host(
    store_root: Path,
    monkeypatch: pytest.MonkeyPatch,
    turns: tuple[object, ...] = _TURNS,
) -> AsyncIterator[_OpenHost]:
    async with scripted_inference(store_root, monkeypatch, turns):
        app = create_test_http_app(store_root)
        async with app.router.lifespan_context(app):
            async with Client.connect(
                "http://perdura.test",
                transport=httpx.ASGITransport(app=app),
                token=http_app_token(app),
            ) as client:
                yield _OpenHost(client=client, state=host_server_state(app))


async def _create_parent(host: _OpenHost, goal: str) -> str:
    started = await host.client.contexts.create(
        ContextCreateRequest(
            goal=goal,
            spec=ContextCreateSpec(
                model_id="fake-model",
                mcp_servers=(),
            ),
        ),
        idempotency_key=IdempotencyKey(f"run:{goal}"),
    )
    assert isinstance(started, Success), started
    return started.unwrap().context_id


async def _child_of(
    host: _OpenHost, parent_id: str
) -> tuple[RuntimeContextId, OperationId]:
    """The parent's one child, once its goal returned after it reopened."""

    (entry,) = (
        entry
        for entry in host.state.services.runtime.state.contexts.entries
        if entry.intent.parent_context_id == RuntimeContextId(parent_id)
    )
    child = await wait_for_context_state(
        host.state,
        context_id=str(entry.intent.context_id),
        predicate=lambda current: len(current.runs) == 2
        and current.record.goal_outcome is not None,
        what="the reopened child settling its goal again",
    )
    creator = child.record.goal_signature.creator
    assert creator is not None
    return entry.intent.context_id, creator.operation_id


def _readiness(state: ContextState, operation_id: OperationId) -> list[JsonObject]:
    """Every handle.ready of the child's Handle, with how it was delivered."""

    rows: list[JsonObject] = []
    for frame in state.inbox.frames_named(HANDLE_READY):
        ready = decode_handle_ready(frame.payload, schema_version=frame.schema_version)
        if ready.operation_id != operation_id:
            continue
        deliveries = state.inbox.deliveries_of_message(frame.message_id)
        rows.append(
            {
                "message_id": str(frame.message_id),
                "status": ready.status.value,
                "wakes": any(
                    run.invocation.wake_message_id == frame.message_id
                    for run in state.runs
                ),
                "consumed": any(
                    item.phase is RunInboxDeliveryPhase.CONSUMED for item in deliveries
                ),
            }
        )
    return rows


async def _waiting_parent(host: _OpenHost, store_root: Path) -> JsonObject:
    parent_id = await _create_parent(host, "delegate a task and wait for its retry")
    parent = await wait_for_context_state(
        host.state,
        context_id=parent_id,
        predicate=lambda current: current.record.goal_outcome is not None,
        what="the parent returning its child's retried result",
    )
    _, operation_id = await _child_of(host, parent_id)
    output = await read_written_json_object(
        store_root, RuntimeContextId(parent_id), context="waiting parent report"
    )
    return {
        "report": output,
        "runs": len(parent.runs),
        "wakes": [
            str(run.invocation.wake_message_id)
            if run.invocation.wake_message_id
            else None
            for run in parent.runs
        ],
        "deadlines": len(parent.schedules.schedules),
        "readiness": _readiness(parent, operation_id),
    }


async def _returned_parent(host: _OpenHost) -> JsonObject:
    parent_id = await _create_parent(host, "delegate a task, ask for a retry and end")
    returned = await wait_for_context_state(
        host.state,
        context_id=parent_id,
        predicate=lambda current: current.record.goal_outcome is not None,
        what="the parent returning after it asked its child to retry",
    )
    _, operation_id = await _child_of(host, parent_id)
    parent = await wait_for_context_state(
        host.state,
        context_id=parent_id,
        predicate=lambda current: len(_readiness(current, operation_id)) == 2,
        what="the parent receiving its child's newer outcome",
    )
    outcome = returned.record.goal_outcome
    assert outcome is not None
    current = parent.record.goal_outcome
    return {
        "runs_at_return": len(returned.runs),
        "runs": len(parent.runs),
        "outcome_kept": current is not None
        and current.message_id == outcome.message_id,
        "readiness": _readiness(parent, operation_id),
    }


async def _observe(root: Path, monkeypatch: pytest.MonkeyPatch) -> JsonObject:
    root.mkdir(parents=True, exist_ok=True)
    store_root = root / "instance"
    async with _open_host(store_root, monkeypatch) as host:
        waiting = await _waiting_parent(host, store_root)
        returned = await _returned_parent(host)
    return {"waiting": waiting, "returned": returned}


async def _scenario(
    module_temp_root: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> JsonObject:
    observation = await observed_once(
        module_temp_root,
        _OBSERVATION_KEY,
        lambda attempt_root: _observe(attempt_root, monkeypatch),
    )
    scenario = observation[name]
    assert isinstance(scenario, dict), name
    return scenario


@pytest.mark.anyio
async def test_a_parent_waiting_on_its_child_is_woken_by_its_newer_outcome(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The child's second settlement wakes the parked parent once, unpolled."""

    waiting = await _scenario(module_temp_root, monkeypatch, "waiting")

    report = waiting["report"]
    assert isinstance(report, dict)
    assert report["child_value"] == {"attempt": 2}
    assert isinstance(report["first_failure"], str)
    # Created, woken by the failure, woken by the retried result: no poll and
    # no deadline woke it.
    assert waiting["runs"] == 3
    assert waiting["deadlines"] == 0
    readiness = waiting["readiness"]
    assert isinstance(readiness, list)
    assert [(row["status"], row["wakes"], row["consumed"]) for row in readiness] == [
        (OperationOutcome.FAILED.value, True, True),
        (OperationOutcome.SUCCEEDED.value, True, True),
    ]
    wakes = waiting["wakes"]
    assert isinstance(wakes, list)
    assert wakes[1:] == [row["message_id"] for row in readiness]


@pytest.mark.anyio
async def test_a_parent_that_returned_is_not_reopened_by_the_newer_child_outcome(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The newer outcome reaches the settled parent's inbox and wakes nothing."""

    returned = await _scenario(module_temp_root, monkeypatch, "returned")

    assert returned["runs"] == returned["runs_at_return"] == 2
    assert returned["outcome_kept"] is True
    readiness = returned["readiness"]
    assert isinstance(readiness, list)
    assert [(row["status"], row["wakes"], row["consumed"]) for row in readiness] == [
        (OperationOutcome.FAILED.value, True, True),
        (OperationOutcome.SUCCEEDED.value, False, False),
    ]


def _reopen_after_the_parent_parks(
    host: _OpenHost, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Let a settled child take its parent's Message only once the parent parks.

    A busy Host can admit the child's reopening Run after the parent has
    already registered its wait on the child and parked.
    """

    runtime = host.state.services.runtime
    dispatch = ContextConversationDispatcher.dispatch_pending_context_conversation

    async def late_reopen(
        self: ContextConversationDispatcher, context_id: RuntimeContextId
    ) -> None:
        state = runtime.resident_state(context_id)
        creator = state.record.goal_signature.creator
        if (
            creator is not None
            and state.record.goal_outcome is not None
            and any(
                item.channel_id is not None and item.assigned_run_id is None
                for item in state.conversation_inputs
            )
        ):

            def parent_parked() -> bool:
                parent = runtime.resident_state(creator.context_id)
                return len(parent.runs) >= 2 and parent.runs[-1].phase is (
                    RunPhase.WAITING
                )

            activity = runtime.subscribe_activity()
            try:
                while not parent_parked():
                    await activity.receive()
            finally:
                await activity.aclose()
        await dispatch(self, context_id)

    monkeypatch.setattr(
        ContextConversationDispatcher,
        "dispatch_pending_context_conversation",
        late_reopen,
    )


@pytest.mark.anyio
async def test_a_parent_waits_for_the_outcome_after_its_message_even_before_the_child_reopens(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The parent's wait is for the outcome its retry asks for, not the failure."""

    store_root = tmp_path / "instance"
    async with _open_host(store_root, monkeypatch, _TURNS[:6]) as host:
        _reopen_after_the_parent_parks(host, monkeypatch)
        waiting = await _waiting_parent(host, store_root)

    assert waiting["runs"] == 3
    readiness = waiting["readiness"]
    assert isinstance(readiness, list)
    assert [(row["status"], row["wakes"], row["consumed"]) for row in readiness] == [
        (OperationOutcome.FAILED.value, True, True),
        (OperationOutcome.SUCCEEDED.value, True, True),
    ]
