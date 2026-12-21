"""An Agent whose work was done in Steps goes on with it in native inferences.

Each test lets a Host work in Steps, stops it in one state, and opens the same
store on the CodeRun path with a scripted endpoint that keeps what it receives.
"""

from __future__ import annotations

import asyncio
import sqlite3
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from multiprocessing.connection import Connection
from pathlib import Path

import anyio
import pytest
from helpers.actor_deadline import actor_test_deadline
from helpers.conversation_runs import (
    converse,
    permitted_personal_context,
    post_directed_message,
)
from helpers.host_context_observation import wait_for_context_state
from helpers.host_crash import hold_host_at_cut, kill_host_at_cut
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, headers, open_lane_host
from helpers.native_active_run import start_native_run
from helpers.queued_inference import (
    QueuedInferenceServer,
    code_tool_turn,
    execute_python_turn,
    scripted_inference,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.runtime_context import runtime_context
from helpers.sandbox_killing_inference import write_runtime_overlay
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.execution.step_mode import StepMode
from perdura.abi.execution.syscall import OperationOutcome, OperationRecord
from perdura.abi.json import is_string_object_dict
from perdura.abi.notice.message import (
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.bootstrap.application_host import ShutdownClock
from perdura.infra.persistence.context.layout import (
    context_store_path,
    context_store_root,
)
from perdura.infra.runtime.context_host import ContextHostRuntime
from perdura.infra.runtime.python_value_repository import (
    FilesystemPythonValueRepository,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.models import (
    ErrorCategory,
    StepError,
    StepExecutionRecord,
    StepOutput,
    StepTerminal,
    StepTerminalKind,
    StepTextOutput,
)
from perdura.kernel.execution.python_value import (
    PythonValueProducer,
    PythonValueProducerId,
    PythonValueProducerKind,
    PythonValueSlot,
)
from perdura.kernel.execution.step_interruption import StepFailureOrigin
from perdura.kernel.messaging.actor_current_state import digest_partition_rows
from perdura.kernel.messaging.actor_state_partitions import ActorStatePartition
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.idempotency import derive_message_id
from perdura.kernel.run.commands import (
    RecordStepExit,
    RunContinue,
    RunReturn,
    StartStep,
)
from perdura.kernel.run.definitions import RECORD_STEP_EXIT, START_STEP
from perdura.kernel.run.final_failure import awaits_system_recovery
from perdura.kernel.run.inbox_lane import (
    next_step_wake_message_ids,
    pending_inbox_ids_for_mode,
    pending_lane_from,
)
from perdura.kernel.run.models import SETTLED_RUN_PHASES
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    RunId,
    RuntimeComponentId,
    StepId,
)

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.execution")]

_SUMS = "total = 6 * 7\nprint('the total is', total)"
_FAILS = "raise ValueError('the ledger is locked')"
_UNTIL_RELEASED = (
    "from pathlib import Path\n"
    "(Path(me.agentdir) / 'mark').write_text('x')\n"
    "while not (Path(me.agentdir) / 'released').exists():\n"
    "    pass\n"
    "print('the first part is done')"
)
_REPLIES = 'await me.dashboard.send("Reported.")\nreturn'
_LONG = (
    "from pathlib import Path\n"
    "with (Path(me.agentdir) / 'mark').open('a') as mark:\n"
    "    mark.write('x')\n"
    "import asyncio\n"
    "await asyncio.sleep(900)"
)
_EFFECT = (
    "from pathlib import Path\n"
    "mark = Path(me.agentdir) / 'mark'\n"
    "ran = shell.external(['/bin/sh', '-c', f'printf x >> \"{mark}\"; sleep 900'], "
    "justification='Mark the ledger.')\n"
    "print((await ran)['stdout'])"
)
_CUTS = {
    "python": _LONG,
    "effect": _EFFECT,
    "pause": _LONG,
    "cancel": _LONG,
    "last": _LONG,
}
_OPEN = frozenset({RunPhase.RUNNING, RunPhase.PAUSING, RunPhase.CANCELLING})


def _request_text(payload: object) -> str:
    """The whole text of one received model request, in prompt order."""

    assert is_string_object_dict(payload)
    messages = payload["messages"]
    assert isinstance(messages, list)
    parts: list[str] = []
    for message in messages:
        assert is_string_object_dict(message)
        content = message.get("content")
        if isinstance(content, list):
            parts.extend(
                str(block.get("text", ""))
                for block in content
                if is_string_object_dict(block)
            )
        else:
            parts.append(str(content or ""))
    return "\n".join(parts)


_SOURCE = RuntimeMessageSource(
    kind=MessageSourceKind.RUNTIME,
    content_authority=MessageAuthority.RUNTIME,
    component_id=RuntimeComponentId("test:recorded-step-upgrade"),
)


@dataclass(frozen=True)
class _RecordedTurn:
    summary: str
    code: str
    stdout: str = ""
    error: str | None = None


_SUMS_STEP = _RecordedTurn("Add up.", _SUMS, "the total is 42\n")
_FAILS_STEP = _RecordedTurn(
    "Open the ledger.", _FAILS, error="ValueError: the ledger is locked"
)
_REPLIES_STEP = _RecordedTurn("Report.", _REPLIES)


@asynccontextmanager
async def _historical_run(
    store: Path, monkeypatch: pytest.MonkeyPatch, *, context_id: str | None = None
) -> AsyncIterator[tuple[LaneHost, ContextHostRuntime, ContextId, RunId, StepId]]:
    """Commit the old Run and active Step into the actual Host's Context store."""
    async with scripted_inference(store, monkeypatch, ("Never read.",)) as inference:
        inference.hold_first_response()
        async with open_lane_host(store) as host:
            if context_id is None:
                context_id = await permitted_personal_context(host)
            await post_directed_message(host, context_id, "Add up the ledger.")
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                while not inference.received_payloads:
                    await anyio.sleep(0.01)
            runtime = host_server_state(host.app).services.runtime
            assert isinstance(runtime, ContextHostRuntime)
            owner = ContextId(context_id)
            queued = await runtime.snapshot(owner)
            run = queued.runs[-1]
            assert run.phase is RunPhase.QUEUED
            step_id = await start_native_run(
                runtime,
                owner,
                run.invocation.run_id,
                started_at=float(runtime.command_time()),
            )
            seeded = await runtime.snapshot(owner)
            active = seeded.active_step(run.invocation.run_id)
            assert active is not None and active.step_id == step_id
            yield host, runtime, owner, run.invocation.run_id, step_id
        inference.release_first_response()


async def _next_recorded_step(
    runtime: ContextHostRuntime, owner: ContextId, run_id: RunId
) -> StepId:
    state = await runtime.snapshot(owner)
    run = state.run(run_id)
    seq = state.next_step_seq()
    step_id = StepId(f"{run_id}:recorded-{seq}")
    command_id = CommandId(f"{step_id}:start")
    definitions = runtime.contexts.artifacts_for(owner).message_definitions
    lane = pending_lane_from(definitions)
    await runtime.commands.submit(
        owner,
        Command(
            command_id=command_id,
            name=START_STEP,
            data=StartStep(
                context_id=owner,
                run_id=run_id,
                step_id=step_id,
                seq=seq,
                attempt=run.attempt,
                inbox_message_ids=pending_inbox_ids_for_mode(
                    state, run, StepMode.NORMAL, lane
                ),
                wake_message_ids=next_step_wake_message_ids(
                    state, run, lane, definitions
                ),
                message_id=derive_message_id(command_id, 0),
                occurred_at=runtime.command_time(),
                source=_SOURCE,
            ),
        ),
        deadline=actor_test_deadline(),
    )
    return step_id


async def _record_turn_exit(
    runtime: ContextHostRuntime,
    owner: ContextId,
    run_id: RunId,
    step_id: StepId,
    turn: _RecordedTurn,
    *,
    returned: bool = False,
) -> None:
    step = (await runtime.snapshot(owner)).step(step_id)
    ref = None
    if returned:
        ref = FilesystemPythonValueRepository(
            context_store_root(runtime.instance_root, owner)
        ).write(
            None,
            producer=PythonValueProducer(
                kind=PythonValueProducerKind.STEP,
                producer_id=PythonValueProducerId(str(step_id)),
            ),
            slot=PythonValueSlot.STEP_RETURN_VALUE,
            created_at=runtime.command_time(),
        )
    output = StepOutput(value=ref) if turn.error is None else None
    if turn.error is None:
        terminal = StepTerminal(
            kind=StepTerminalKind.COMPLETED, output=output, error=None
        )
    else:
        terminal = StepTerminal(
            kind=StepTerminalKind.FAILED,
            output=None,
            failure_origin=StepFailureOrigin.LIVE,
            error=StepError(
                category=ErrorCategory.EXECUTION_FAILED,
                developer=DeveloperDiagnostic(summary=turn.error),
                agent_sentence=turn.error,
                location="sandbox",
            ),
        )
    command_id = CommandId(f"{step_id}:exit")
    await runtime.commands.submit(
        owner,
        Command(
            command_id=command_id,
            name=RECORD_STEP_EXIT,
            data=RecordStepExit(
                context_id=owner,
                run_id=run_id,
                step_id=step_id,
                attempt=step.attempt,
                terminal=terminal,
                transition=RunReturn(value=ref) if ref is not None else RunContinue(),
                execution=StepExecutionRecord(
                    runtime_context=runtime_context(
                        step_index=int(step.seq),
                        context_id=owner,
                        run_id=run_id,
                        step_id=step_id,
                    ),
                    canonical_code=turn.code,
                    intent_summary=turn.summary,
                    execution_result=output,
                    text_output=StepTextOutput(
                        display=turn.stdout, total_characters=len(turn.stdout)
                    ),
                    execution_ms=1.0,
                ),
                message_id=derive_message_id(command_id, 0),
                occurred_at=runtime.command_time(),
                source=_SOURCE,
            ),
        ),
        deadline=actor_test_deadline(),
    )


async def _work_in_steps(
    store: Path,
    monkeypatch: pytest.MonkeyPatch,
    *turns: _RecordedTurn,
    context_id: str | None = None,
) -> str:
    """Seed the old settled Run with its committed code and observed outcomes."""
    async with _historical_run(store, monkeypatch, context_id=context_id) as (
        _,
        runtime,
        owner,
        run_id,
        step_id,
    ):
        for index, turn in enumerate(turns):
            if index:
                step_id = await _next_recorded_step(runtime, owner, run_id)
            await _record_turn_exit(
                runtime, owner, run_id, step_id, turn, returned=index == len(turns) - 1
            )
        settled = await runtime.snapshot(owner)
        assert settled.run(run_id).phase is RunPhase.SUCCEEDED
    return str(owner)


def _hold_while_code_runs(root: Path, connection: Connection, cut: str) -> None:
    """Run one Step's code, send its control if the cut names one, and hold."""

    async def run(monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", raising=False)
        turn = execute_python_turn("Long work.", _CUTS[cut])
        if cut == "last":
            write_runtime_overlay(
                root, {"step_execution": {"max_system_recovery_restarts": 0}}
            )
        async with scripted_inference(root, monkeypatch, (turn,)):
            async with open_lane_host(root) as host:
                await _allow_host_commands(host)
                context_id = await permitted_personal_context(host)
                await post_directed_message(host, context_id, "Add up the ledger.")
                with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    while not _marks(root):
                        await anyio.sleep(0.05)
                if cut in {"pause", "cancel"}:
                    await _control(host, context_id, cut, revision=0)
                    await _reached(
                        host,
                        context_id,
                        lambda state: state.runs[0].phase is not RunPhase.RUNNING,
                        "the control to reach the Run",
                    )
                hold_host_at_cut(connection, context_id.encode())

    with pytest.MonkeyPatch.context() as monkeypatch:
        asyncio.run(run(monkeypatch))


def _hold_while_approval_waits(root: Path, connection: Connection, cut: str) -> None:
    """Hold while a command outside the sandbox waits to be approved."""

    del cut

    async def run(monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", raising=False)
        turn = execute_python_turn("Mark.", _EFFECT)
        async with scripted_inference(root, monkeypatch, (turn,)):
            async with open_lane_host(root) as host:
                context_id = await permitted_personal_context(host)
                await post_directed_message(host, context_id, "Add up the ledger.")
                await _reached(
                    host,
                    context_id,
                    lambda state: any(
                        operation.authorization is not None
                        for operation in state.unsettled_operations()
                    ),
                    "the command to await its approval",
                )
                hold_host_at_cut(connection, context_id.encode())

    with pytest.MonkeyPatch.context() as monkeypatch:
        asyncio.run(run(monkeypatch))


def _external_calls(state: ContextState) -> list[OperationRecord]:
    return [
        operation
        for operation in state.operations.operations
        if operation.request.tool_name == "shell.external"
    ]


async def _allow_host_commands(host: LaneHost) -> None:
    allowed = await host.http.patch(
        "/ui-api/v1/settings/instance",
        json={
            "execution": {"always_allow": [{"kind": "shell-external", "target": "*"}]}
        },
        headers=headers("allow-host-commands", "allow-host-commands"),
    )
    assert allowed.status_code == 200, allowed.text


async def _control(
    host: LaneHost, context_id: str, action: str, *, revision: int
) -> None:
    answer = await host.http.post(
        f"/ui-api/v1/contexts/{context_id}:{action}",
        json={"expected_revision": revision},
        headers=headers(action, action),
    )
    assert answer.status_code == 200, answer.text


def _marks(store: Path) -> str:
    return "".join(path.read_text() for path in store.rglob("mark"))


def _forget_sections(store: Path, context_id: str) -> None:
    """Leave the store as a release without context sections wrote it."""

    partitions = (
        ActorStatePartition.CONTEXT_SECTIONS_HEAD.value,
        ActorStatePartition.CONTEXT_SECTION_ENTRY.value,
    )
    with sqlite3.connect(context_store_path(store, ContextId(context_id))) as database:
        database.execute(
            "DELETE FROM actor_state_record WHERE partition IN (?, ?)", partitions
        )
        database.execute(
            "DELETE FROM actor_state_partition WHERE partition IN (?, ?)", partitions
        )
        database.execute(
            "UPDATE actor_state_root SET root_sha256 = ?",
            (
                digest_partition_rows(
                    tuple(
                        database.execute(
                            "SELECT partition, record_count, last_changed_position "
                            "FROM actor_state_partition ORDER BY partition"
                        )
                    )
                ),
            ),
        )


async def _reached(
    host: LaneHost,
    context_id: str,
    predicate: Callable[[ContextState], bool],
    what: str,
) -> ContextState:
    """The complete state once `predicate` holds, opening the Context if needed."""

    context = ContextId(context_id)
    runtime = host_server_state(host.app).services.runtime
    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        await runtime.snapshot(context)
    await wait_for_context_state(
        host_server_state(host.app),
        context_id=context_id,
        predicate=predicate,
        what=what,
    )
    return await runtime.snapshot(context)


async def _settled(host: LaneHost, context_id: str) -> ContextState:
    return await _reached(
        host,
        context_id,
        lambda state: (
            state.runs[-1].phase in SETTLED_RUN_PHASES - {RunPhase.PAUSED}
            and not awaits_system_recovery(state.runs[-1])
        ),
        "the Agent to answer natively",
    )


def _last(inference: QueuedInferenceServer) -> str:
    return _request_text(inference.received_payloads[-1])


@pytest.mark.parametrize("sections", ["absent", "kept"])
async def test_the_first_native_request_holds_the_work_done_in_steps(
    sections: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = tmp_path / "instance"
    context_id = await _work_in_steps(
        store,
        monkeypatch,
        _SUMS_STEP,
        _FAILS_STEP,
        _REPLIES_STEP,
    )
    if sections == "absent":
        _forget_sections(store, context_id)
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    async with scripted_inference(store, monkeypatch, ("Noted.",) * 4) as inference:
        async with open_lane_host(store) as host:
            await converse(host, context_id, "What did you just do?")
        first = _last(inference)
        async with open_lane_host(store) as host:
            await converse(host, context_id, "And before that?")
        second = _last(inference)
    order = [
        first.index(part)
        for part in (
            "Add up the ledger.",
            "total = 6 * 7",
            "the total is 42",
            "raise ValueError",
            "ValueError: the ledger is locked",
            "Reported.",
            "What did you just do?",
        )
    ]
    assert order == sorted(order)
    for text in (first, second):
        assert text.count("total = 6 * 7") == 1
        assert text.count("the total is 42") == 1


async def test_a_first_request_the_host_stops_leaves_the_old_work_in_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = tmp_path / "instance"
    context_id = await _work_in_steps(
        store,
        monkeypatch,
        _SUMS_STEP,
        _REPLIES_STEP,
    )
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    async with scripted_inference(store, monkeypatch, ("Never read.",)) as inference:
        inference.hold_first_response()
        async with open_lane_host(store) as host:
            await post_directed_message(host, context_id, "What did you just do?")
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                while not inference.received_payloads:
                    await anyio.sleep(0.01)
        stopped = _request_text(inference.received_payloads[0])
        inference.release_first_response()
    async with scripted_inference(store, monkeypatch, ("Noted.",) * 4) as inference:
        async with open_lane_host(store) as host:
            await _settled(host, context_id)
        asked_again = _request_text(inference.received_payloads[0])
    for text in (stopped, asked_again):
        assert text.count("total = 6 * 7") == 1
        assert text.count("the total is 42") == 1


async def test_old_work_joins_what_an_agent_already_wrote_natively(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = tmp_path / "instance"
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    edits = code_tool_turn(
        "Keep a note.",
        "me.context.tail.append({'kind': 'note', 'text': 'The ledger is blue.'})\nNone",
    )
    async with scripted_inference(store, monkeypatch, (edits, "Kept.")):
        async with open_lane_host(store) as host:
            context_id = await permitted_personal_context(host)
            await converse(host, context_id, "Remember the colour.")
            before = await _reached(host, context_id, lambda _: True, "its state")
    assert before.context_sections.head.carried_steps == 0
    await _work_in_steps(
        store,
        monkeypatch,
        _SUMS_STEP,
        _REPLIES_STEP,
        context_id=context_id,
    )
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    async with scripted_inference(store, monkeypatch, ("Noted.",) * 4) as inference:
        async with open_lane_host(store) as host:
            await converse(host, context_id, "What did you just do?")
            after = await _reached(host, context_id, lambda _: True, "its state")
        request = _last(inference)
    earlier = [(entry.id, entry.text) for entry in before.context_sections.tail]
    now = [(entry.id, entry.text) for entry in after.context_sections.tail]
    assert [entry for entry in now if entry in earlier] == earlier
    parts = (
        "The ledger is blue.",
        "total = 6 * 7",
        "the total is 42",
        "Reported.",
        "What did you just do?",
    )
    places = [request.rindex(part) for part in parts]
    assert places == sorted(places)


async def test_a_call_awaiting_approval_ends_without_starting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = tmp_path / "instance"
    killed = await kill_host_at_cut(_hold_while_approval_waits, store, "approval")
    context_id = killed.decode()
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    async with scripted_inference(store, monkeypatch, ("Noted.",) * 8) as inference:
        async with open_lane_host(store) as host:
            state = await _settled(host, context_id)
        (request,) = map(_request_text, inference.received_payloads)
    (external,) = _external_calls(state)
    assert external.outcome is OperationOutcome.CANCELLED
    assert "shell.external: not started" in request
    assert _marks(store) == ""


async def test_a_run_past_its_last_recovery_fails_for_good(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = tmp_path / "instance"
    killed = await kill_host_at_cut(_hold_while_code_runs, store, "last")
    context_id = killed.decode()
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    async with scripted_inference(store, monkeypatch, ("Noted.",) * 8) as inference:
        async with open_lane_host(store) as host:
            failed = await _settled(host, context_id)
            assert [run.phase for run in failed.runs] == [RunPhase.FAILED]
            assert not inference.received_payloads
            await converse(host, context_id, "Where are you?")
        request = _last(inference)
    assert "await asyncio.sleep(900)" in request
    assert _marks(store) == "x"


@pytest.mark.parametrize("cut", ["python", "effect"])
async def test_interrupted_code_is_answered_without_running_again(
    cut: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = tmp_path / "instance"
    killed = await kill_host_at_cut(_hold_while_code_runs, store, cut)
    context_id = killed.decode()
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    async with scripted_inference(store, monkeypatch, ("Noted.",) * 8) as inference:
        async with open_lane_host(store) as host:
            state = await _settled(host, context_id)
        request = _last(inference)
    assert [run.phase for run in state.runs] == [RunPhase.FAILED, RunPhase.SUCCEEDED]
    assert state.runs[1].invocation.recovery_of == state.runs[0].invocation.run_id
    assert len(state.runs[0].step_ids) == 1
    assert not state.runs[1].step_ids
    assert len(inference.received_payloads) == 1
    assert _marks(store) == "x"
    assert "Add up the ledger." in request
    assert _CUTS[cut].splitlines()[-1] in request
    if cut == "effect":
        assert OperationOutcome.OUTCOME_UNKNOWN in {
            operation.outcome for operation in _external_calls(state)
        }
        assert "shell.external: outcome_unknown" in request


async def test_a_run_between_two_steps_is_answered_from_its_own_input(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = tmp_path / "instance"
    shutdown = ShutdownClock()

    async def release_on_stop() -> None:
        await shutdown.provider_stop.wait()
        (mark,) = store.rglob("mark")
        mark.with_name("released").touch()

    monkeypatch.delenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", raising=False)
    turn = execute_python_turn("First part.", _UNTIL_RELEASED)
    async with scripted_inference(store, monkeypatch, (turn,)):
        async with anyio.create_task_group() as stopping:
            async with open_lane_host(store, shutdown_clock=shutdown) as host:
                context_id = await permitted_personal_context(host)
                await post_directed_message(host, context_id, "Add up the ledger.")
                with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    while not _marks(store):
                        await anyio.sleep(0.05)
                stopping.start_soon(release_on_stop)
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    async with scripted_inference(store, monkeypatch, ("Noted.",) * 8) as inference:
        async with open_lane_host(store) as host:
            state = await _settled(host, context_id)
        (request,) = map(_request_text, inference.received_payloads)
    assert [run.phase for run in state.runs] == [RunPhase.FAILED, RunPhase.SUCCEEDED]
    assert state.runs[1].invocation.recovery_of == state.runs[0].invocation.run_id
    assert len(state.steps) == 1
    assert "Add up the ledger." in request
    assert request.count("the first part is done") == 2
    # Its own input is what is answered, not the report of its last Step.
    posted = state.communication.messages[0].message_id
    assert str(posted) in request.rpartition("[Input]")[2]


async def test_a_step_whose_model_never_answered_is_answered_natively(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = tmp_path / "instance"
    async with _historical_run(store, monkeypatch) as (_, _, owner, _, _):
        context_id = str(owner)
    async with scripted_inference(store, monkeypatch, ("Noted.",) * 8) as inference:
        async with open_lane_host(store) as host:
            state = await _settled(host, context_id)
        assert "Add up the ledger." in _last(inference)
    assert [run.phase for run in state.runs] == [RunPhase.FAILED, RunPhase.SUCCEEDED]
    assert len(state.runs[0].step_ids) == 1


@pytest.mark.parametrize(
    ("control", "ended"),
    [("pause", RunPhase.PAUSED), ("cancel", RunPhase.CANCELLED)],
)
async def test_a_controlled_run_ends_as_it_was_asked_to(
    control: str,
    ended: RunPhase,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = tmp_path / "instance"
    killed = await kill_host_at_cut(_hold_while_code_runs, store, control)
    context_id = killed.decode()
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    async with scripted_inference(store, monkeypatch, ("Noted.",) * 8) as inference:
        async with open_lane_host(store) as host:
            stopped = await _reached(
                host,
                context_id,
                lambda state: state.runs[0].phase not in _OPEN,
                "the controlled Run to end",
            )
            assert stopped.runs[0].phase is ended
            assert not inference.received_payloads
            if control == "pause":
                await _control(host, context_id, "resume", revision=1)
            await converse(host, context_id, "Where are you?")
            state = await _settled(host, context_id)
        request = _last(inference)
    assert state.runs[-1].phase is RunPhase.SUCCEEDED
    assert len(state.runs[0].step_ids) == 1
    assert "await asyncio.sleep(900)" in request
    assert _marks(store) == "x"
