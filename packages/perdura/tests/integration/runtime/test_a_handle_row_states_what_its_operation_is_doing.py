"""A Handle's row states what its Operation is doing, through a real Agent run.

One Task starts a command that settles at once and one that outlives several
Steps, does other work, reads one result and unbinds its name. Each Step's recorded
prompt observation, the Handles section of the state segment it was sent, its
mailbox and the ``state()`` values its code read are compared with the Job's
Operation records. Contracts: HRO-A-BOUND-HANDLE-IS-LISTED,
HRO-STATES-ARE-REFRESHED, HRO-ROW-STATES-THE-OPERATION,
HRO-RUNNING-ROW-SAYS-HOW-FAR, HRO-SETTLED-ROW-SAYS-HOW-IT-ENDED,
HRO-CHANGE-IS-IN-THE-DELTA, HRO-ROW-NEVER-TRAILS-THE-READINESS,
HRO-STATE-AGREES-WITH-THE-ROW and HRO-NOTHING-IS-MINTED-AND-NOTHING-WAKES.
HRO-STATE-AGREES-WITH-THE-ROW and HRO-NOTHING-IS-MINTED-AND-NOTHING-WAKES.

The same Task then holds two more commands in a list before it finishes, and a
second test reads those Steps for HRO-FLAT-CONTAINER-IS-ONE-TALLY.
"""

from __future__ import annotations

import math
import os
import threading
from collections import deque
from collections.abc import Sequence
from pathlib import Path

import pytest
from helpers.grounded_work_prelude import GROUNDED_WORK_PRELUDE_STEPS, grounded_programs
from helpers.http_app import (
    open_test_http_client,
    read_test_context_state,
    read_test_context_step_context,
    read_test_context_steps,
)
from helpers.queued_inference import (
    ExecutePythonTurn,
    QueuedInferenceServer,
    ScriptedTurn,
    configure_local_provider,
    execute_python_turn,
    written_report_return,
)
from helpers.tool_sandbox_lane_support import (
    execute_agent_program,
    json_field,
    observed_once,
    read_written_json_object,
)
from perdura.abi.execution.syscall import OperationOutcome, OperationRecord
from perdura.abi.json import JsonObject
from perdura.abi.notice.agent_context import (
    AgentDataPlaneHandleObservation,
    AgentDataPlaneSectionKind,
)
from perdura.abi.plugin.permission import (
    PermissionRulesDraft,
)
from perdura.abi.tool.handle_status import ReferenceState, ResultState
from perdura.contracts.dashboard.steps import (
    DashboardStateSegmentForm,
    DashboardStepFullContextView,
)
from perdura.infra.persistence.context.layout import context_workspace_root
from perdura.kernel.execution.agent_prompt_instruction_entries import REMOVED_MARKER
from perdura.kernel.operation.handle_ready import HANDLE_READY
from perdura.primitive.identities import ContextId, OperationId
from perdura.sdk import ContextCreated

_OWNED_CONTEXT_PERMISSIONS = PermissionRulesDraft()

pytestmark = [
    pytest.mark.xdist_group("handle-row-states-its-operation"),
    pytest.mark.contract_family("runtime.handles"),
]

_OBSERVATION_KEY = "handle-row-operation"

_SLOW_TIMEOUT_SECONDS = 120

# The slow command blocks in a real bash read on this fifo. The test opens the
# write end only after the parked Step's handle row has been recorded.
_SLOW_RELEASE_NAME = "slow-release"

# quick_job settles at once and wakes the Task. slow_job stays pending through
# the Steps that follow, then the test releases it while the Task is parked.
_START_PROGRAM = execute_python_turn(
    "Start one quick and one slow shell command.",
    f"""from pathlib import Path
session = await shell.new_session()
release = str(Path(me.workspace) / {_SLOW_RELEASE_NAME!r})
quick_job = await session.spawn(["bash", "-c", "printf quick"])
slow_job = await session.spawn(
    [
        "bash",
        "-c",
        'mkfifo "$1" && read -r _ < "$1" && printf slow',
        "slow-hold",
        release,
    ],
    timeout={_SLOW_TIMEOUT_SECONDS},
)
probes = {{
    "quick_operation_id": str(quick_job.operation_id),
    "slow_operation_id": str(slow_job.operation_id),
}}
await scenario_work.wait(quick_job)
await suspend()""",
)


def _untouched(label: int) -> ExecutePythonTurn:
    return execute_python_turn(
        "Do work that touches no Handle.",
        f"untouched = {label}",
    )


def _probe(key: str) -> ExecutePythonTurn:
    return execute_python_turn(
        "Read the local state of both Handles.",
        f"""probes[{key!r}] = {{
    "quick": await quick_job.state(),
    "slow": await slow_job.state(),
}}""",
    )


_WAIT_FOR_SLOW_PROGRAM = execute_python_turn(
    "Park until the slow command is ready.",
    """await scenario_work.wait(slow_job)
await suspend()""",
)

_READ_QUICK_PROGRAM = execute_python_turn(
    "Read the quick command's result and keep its name.",
    """probes["quick_value"] = await quick_job.get()""",
)

_UNBIND_QUICK_PROGRAM = execute_python_turn(
    "Unbind the finished Handle.",
    """del quick_job""",
)

# The short command read last keeps the Step open until the two listed
# commands have settled, so the next Step's observation states their endings.
_START_A_LIST_PROGRAM = execute_python_turn(
    "Start two shell commands and hold them in a list.",
    """batch = [
    await session.spawn(["bash", "-c", "printf a"]),
    await session.spawn(["bash", "-c", "printf b"]),
]
probes["held"] = {"commands": len(batch)}
settle_job = await session.spawn(["bash", "-c", "sleep 0.5"])
probes["list_operation_ids"] = [
    str(job.operation_id) for job in (*batch, settle_job)
]
await settle_job.get()""",
)

_FINISH_PROGRAM = execute_python_turn(
    "Close the session and report what the code read.",
    """await session.close()
await scenario_work.complete()
"""
    + written_report_return("probes"),
)

_STARTED = GROUNDED_WORK_PRELUDE_STEPS
_WOKEN_BY_QUICK = _STARTED + 1
_PROBE_A = _STARTED + 2
_PROBE_B = _STARTED + 4
_PARKED_ON_SLOW = _STARTED + 5
_WOKEN_BY_SLOW = _STARTED + 6
_PROBE_C = _STARTED + 7
_READ_QUICK = _STARTED + 8
_AFTER_THE_READ = _STARTED + 9
_UNBIND_QUICK = _STARTED + 10
_AFTER_THE_UNBIND = _STARTED + 11
# The last Step the single Handles' rows are followed through: it is sent the
# state the Task left after its last untouched Step.
_LAST_FOLLOWED = _STARTED + 12
_AFTER_THE_LIST_START = _STARTED + 13
_AFTER_THE_LIST_UNTOUCHED = _STARTED + 14

_PROGRAMS = (
    _START_PROGRAM,
    _untouched(1),
    _probe("a"),
    _untouched(2),
    _probe("b"),
    _WAIT_FOR_SLOW_PROGRAM,
    _untouched(3),
    _probe("c"),
    _READ_QUICK_PROGRAM,
    _untouched(4),
    _UNBIND_QUICK_PROGRAM,
    _untouched(5),
    _START_A_LIST_PROGRAM,
    _untouched(6),
    _FINISH_PROGRAM,
)

# One scripted model request per Step, counted from 1. The parked Step's
# prompt, including its pending handle row, is committed before this request
# is answered.
_PARKED_SLOW_TURN = (
    GROUNDED_WORK_PRELUDE_STEPS + _PROGRAMS.index(_WAIT_FOR_SLOW_PROGRAM) + 1
)


class _PendingObservationRelease(QueuedInferenceServer):
    """Open the slow command's fifo once the parked Step's row is recorded.

    ``_select_response`` is the window after that Step's prompt is committed
    and before its code runs. The write unblocks the real bash process; the
    operation then ends on its own and wakes the parked wait.
    """

    def __init__(self, responses: Sequence[ScriptedTurn], *, store_root: Path) -> None:
        super().__init__(responses)
        self._responses = deque(responses)
        self._store_root = store_root
        self._context_id: ContextId | None = None
        self._turns = 0
        self._lock = threading.Lock()

    async def remember_context(self, created: ContextCreated) -> None:
        self._context_id = ContextId(created.context_id)

    def _select_response(self) -> ScriptedTurn:
        with self._lock:
            self._turns += 1
            release = self._turns == _PARKED_SLOW_TURN
        if release:
            self._release_slow_command()
        return self._responses.popleft()

    def _release_slow_command(self) -> None:
        context_id = self._context_id
        if context_id is None:
            raise AssertionError(
                "slow command release ran before its Context was created"
            )
        path = context_workspace_root(self._store_root, context_id) / _SLOW_RELEASE_NAME
        try:
            descriptor = os.open(path, os.O_WRONLY | os.O_NONBLOCK)
        except OSError as error:
            raise AssertionError(
                f"slow command is not waiting on its release fifo: {error.strerror}"
            ) from error
        try:
            os.write(descriptor, b"release\n")
        finally:
            os.close(descriptor)


def _observed(
    step: DashboardStepFullContextView,
) -> dict[str, AgentDataPlaneHandleObservation]:
    assert step.live_handles is not None
    return {handle.public_path: handle for handle in step.live_handles}


def _handles_section_rows(step: DashboardStepFullContextView) -> tuple[str, ...]:
    """The rows of the Handles section this Step's state segment was sent with."""

    assert step.data_plane_sections is not None
    return tuple(
        row
        for section in step.data_plane_sections
        if section.kind == AgentDataPlaneSectionKind.HANDLES
        for row in section.body.splitlines()
    )


def _stated_names(step: DashboardStepFullContextView) -> frozenset[str]:
    """The public paths the Handles section states with a row of their own."""

    return frozenset(
        row.partition(":")[0]
        for row in _handles_section_rows(step)
        if not row.endswith(REMOVED_MARKER)
    )


def _removed_names(step: DashboardStepFullContextView) -> frozenset[str]:
    return frozenset(
        row.removesuffix(REMOVED_MARKER)
        for row in _handles_section_rows(step)
        if row.endswith(REMOVED_MARKER)
    )


def _ready_statuses(step: DashboardStepFullContextView) -> dict[str, str]:
    """The status each ``handle.ready`` of this Step's mailbox states, by Operation."""

    assert step.mailbox_items is not None
    return {
        str(item.message.data["operation_id"]): str(item.message.data["status"])
        for item in step.mailbox_items
        if str(item.message.meta.name) == str(HANDLE_READY)
    }


def _settled_elapsed_seconds(record: OperationRecord) -> int:
    return math.floor(float(record.terminal_clock) - float(record.requested_at))


async def _follow_the_handles(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> JsonObject:
    store_root = root / "instance"
    store_root.mkdir(parents=True, exist_ok=True)
    inference = _PendingObservationRelease(
        grounded_programs(*_PROGRAMS), store_root=store_root
    )
    with inference:
        await configure_local_provider(store_root, inference.port, monkeypatch)
        async with open_test_http_client(store_root) as client:
            run = await execute_agent_program(
                client,
                "follow two shell commands",
                permissions=_OWNED_CONTEXT_PERMISSIONS,
                inference=inference,
                configure_created=inference.remember_context,
            )

            recorded_steps = await read_test_context_steps(store_root, run.context_id)
            steps: JsonObject = {
                str(index): (
                    await read_test_context_step_context(
                        store_root,
                        run.context_id,
                        recorded_steps[index].step_id,
                    )
                ).model_dump(mode="json")
                for index in range(_WOKEN_BY_QUICK, _AFTER_THE_LIST_UNTOUCHED + 1)
            }
            probes = await read_written_json_object(
                store_root, run.context_id, context="handle row run output"
            )
            state = await read_test_context_state(store_root, run.context_id)
            records: JsonObject = {
                name: state.operations.require(
                    OperationId(str(probes[f"{name}_operation_id"]))
                )
                .public_record()
                .model_dump(mode="json")
                for name in ("quick", "slow")
            }
            ready_operation_ids = sorted(
                str(frame.payload["operation_id"])
                for frame in state.inbox.frames
                if frame.meta.name == HANDLE_READY
            )
    return {
        "steps": steps,
        "probes": probes,
        "records": records,
        "ready_operation_ids": list(ready_operation_ids),
    }


async def _observation(
    module_temp_root: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[
    dict[int, DashboardStepFullContextView],
    JsonObject,
    dict[str, OperationRecord],
    list[str],
]:
    observation = await observed_once(
        module_temp_root,
        _OBSERVATION_KEY,
        lambda attempt_root: _follow_the_handles(attempt_root, monkeypatch),
    )
    steps = observation["steps"]
    probes = observation["probes"]
    records = observation["records"]
    ready = observation["ready_operation_ids"]
    assert isinstance(steps, dict)
    assert isinstance(probes, dict)
    assert isinstance(records, dict)
    assert isinstance(ready, list)
    return (
        {
            int(index): DashboardStepFullContextView.model_validate(step)
            for index, step in steps.items()
        },
        probes,
        {
            name: OperationRecord.model_validate(record)
            for name, record in records.items()
        },
        [str(operation_id) for operation_id in ready],
    )


@pytest.mark.anyio
async def test_a_handle_row_follows_its_operation_through_a_run(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    all_steps, probes, records, ready_operation_ids = await _observation(
        module_temp_root, monkeypatch
    )
    steps = {
        index: step
        for index, step in all_steps.items()
        if _WOKEN_BY_QUICK <= index <= _LAST_FOLLOWED
    }
    quick_operation_id = str(probes["quick_operation_id"])
    slow_operation_id = str(probes["slow_operation_id"])
    quick_record = records["quick"]
    slow_record = records["slow"]

    assert quick_record.outcome is OperationOutcome.SUCCEEDED

    assert slow_record.outcome is OperationOutcome.SUCCEEDED

    assert quick_record.deadline_at is None

    assert slow_record.deadline_at is not None

    woken = _observed(steps[_WOKEN_BY_QUICK])

    assert woken["quick_job"].state.reference is ReferenceState.PRESENT

    assert woken["quick_job"].state.result is ResultState.COMPLETED

    assert woken["slow_job"].state.result is ResultState.PENDING

    for index in range(_WOKEN_BY_QUICK, _UNBIND_QUICK + 1):
        assert "quick_job" in _observed(steps[index]), index

    for index in range(_WOKEN_BY_QUICK, _LAST_FOLLOWED + 1):
        assert "slow_job" in _observed(steps[index]), index

    for index, step in steps.items():
        observed = _observed(step)
        assert observed["session"].operation is None, index
        assert observed["slow_job"].operation is not None, index

    running_steps = range(_WOKEN_BY_QUICK, _PARKED_ON_SLOW + 1)

    running = [_observed(steps[index])["slow_job"].operation for index in running_steps]

    assert all(operation is not None for operation in running)

    running_members = [operation for operation in running if operation is not None]

    assert [operation.outcome for operation in running_members] == [None] * len(
        running_members
    )

    assert {operation.deadline_seconds for operation in running_members} == {
        _SLOW_TIMEOUT_SECONDS
    }

    assert {operation.read for operation in running_members} == {False}

    elapsed = [operation.elapsed_seconds for operation in running_members]

    assert elapsed == sorted(elapsed)

    assert elapsed[-1] <= _settled_elapsed_seconds(slow_record)

    for index in running_steps:
        assert _observed(steps[index])["slow_job"].state.result is ResultState.PENDING

    for index in range(_WOKEN_BY_SLOW, _LAST_FOLLOWED + 1):
        observation = _observed(steps[index])["slow_job"]
        settled = observation.operation
        assert settled is not None
        assert settled.outcome is OperationOutcome.SUCCEEDED, index
        assert settled.elapsed_seconds == _settled_elapsed_seconds(slow_record), index
        assert settled.deadline_seconds == _SLOW_TIMEOUT_SECONDS, index
        assert settled.read is False, index
        assert observation.state.result is ResultState.COMPLETED, index

    for index in range(_WOKEN_BY_QUICK, _UNBIND_QUICK + 1):
        observation = _observed(steps[index])["quick_job"]
        settled = observation.operation
        assert settled is not None
        assert settled.outcome is OperationOutcome.SUCCEEDED, index
        assert settled.elapsed_seconds == _settled_elapsed_seconds(quick_record), index
        assert settled.deadline_seconds is None, index
        assert settled.read is (index > _READ_QUICK), index
        assert observation.state.result is ResultState.COMPLETED, index

    readiness_steps: dict[str, int] = {}

    for index, step in steps.items():
        for operation_id, status in _ready_statuses(step).items():
            readiness_steps.setdefault(operation_id, index)
            named = [
                handle
                for handle in _observed(step).values()
                if handle.state.identity.get("operation_id") == operation_id
            ]
            assert named, (index, operation_id)
            for handle in named:
                assert handle.operation is not None
                assert handle.operation.outcome is not None
                assert handle.operation.outcome.value == status, (
                    index,
                    operation_id,
                )

    assert readiness_steps == {
        quick_operation_id: _WOKEN_BY_QUICK,
        slow_operation_id: _WOKEN_BY_SLOW,
    }

    for key, index in (("a", _PROBE_A), ("b", _PROBE_B), ("c", _PROBE_C)):
        probe = json_field(probes, key, context="handle row probes")
        observed = _observed(steps[index])
        for name, public_path in (("quick", "quick_job"), ("slow", "slow_job")):
            reported = json_field(probe, name, context=f"handle row probes.{key}")
            expected = observed[public_path].state
            assert reported["reference"] == expected.reference.value, (key, name)
            for field, value in expected.details.items():
                assert reported[field] == value, (key, name, field)

    assert {"quick_job", "slow_job"} <= _stated_names(steps[_WOKEN_BY_QUICK])

    for index in range(_WOKEN_BY_QUICK + 1, _LAST_FOLLOWED + 1):
        step = steps[index]
        if step.state_form is not DashboardStateSegmentForm.CHANGES:
            continue
        before = _observed(steps[index - 1])
        after = _observed(step)
        differing = frozenset(
            (path for path, handle in after.items() if before.get(path) != handle)
        )
        assert _stated_names(step) == differing, index
        assert _removed_names(step) == frozenset(before) - frozenset(after), index

    changes_steps = frozenset(
        (
            index
            for index, step in steps.items()
            if step.state_form is DashboardStateSegmentForm.CHANGES
        )
    )

    assert frozenset(range(_WOKEN_BY_QUICK + 1, _LAST_FOLLOWED + 1)) <= changes_steps

    assert "slow_job" in _stated_names(steps[_WOKEN_BY_SLOW])

    quick_stated_in = frozenset(
        index
        for index in range(_WOKEN_BY_QUICK + 1, _LAST_FOLLOWED + 1)
        if "quick_job" in _stated_names(steps[index])
    )

    assert quick_stated_in == {_AFTER_THE_READ}

    assert _removed_names(steps[_AFTER_THE_UNBIND]) == {"quick_job"}

    assert _handles_section_rows(steps[_UNBIND_QUICK]) == ()

    # The commands the Task later holds in a list each have their own one
    # readiness, and nothing else is minted.
    list_operation_ids = probes["list_operation_ids"]
    assert isinstance(list_operation_ids, list)
    assert ready_operation_ids == sorted(
        (quick_operation_id, slow_operation_id, *map(str, list_operation_ids))
    )

    assert probes["quick_value"] is not None

    # HRO-STATES-ARE-REFRESHED: the Step woken by the quick command's
    # readiness, whose code touches no Handle, already observes its ending.

    # HRO-A-BOUND-HANDLE-IS-LISTED: a name stays observed while it is bound,
    # through its settlement and through the read of its result.

    # HRO-ROW-STATES-THE-OPERATION: only a Handle that names a recorded
    # Operation carries the member.

    # HRO-RUNNING-ROW-SAYS-HOW-FAR: while the slow command runs, each Step
    # states how long it has run against the deadline it declared.

    # HRO-SETTLED-ROW-SAYS-HOW-IT-ENDED: every Step started after the ending
    # states the same outcome and the same elapsed time, which is the
    # Operation's own, not the Step's.

    # HRO-ROW-NEVER-TRAILS-THE-READINESS: a Step that holds a readiness
    # observes the Handle with the outcome that readiness states.

    # HRO-STATE-AGREES-WITH-THE-ROW: state() in a Step's code returns what
    # that Step's observation holds.

    # HRO-CHANGE-IS-IN-THE-DELTA: a CHANGES segment states a Handle exactly
    # when its observation differs from the previous Step's.

    # HRO-NOTHING-IS-MINTED-AND-NOTHING-WAKES: each Operation has the one
    # readiness it always had, and the Task parked on the slow command was
    # woken by that command's ending.


@pytest.mark.anyio
async def test_a_list_of_handles_is_stated_once_for_the_list(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """HRO-FLAT-CONTAINER-IS-ONE-TALLY through a real Agent run."""

    steps, probes, _records, _ready = await _observation(module_temp_root, monkeypatch)
    after_start = steps[_AFTER_THE_LIST_START]
    after_untouched = steps[_AFTER_THE_LIST_UNTOUCHED]
    assert json_field(probes, "held", context="handle row probes") == {"commands": 2}

    # Each element is observed, with the ending the Job records for it.
    observed = _observed(after_start)
    elements = [observed["batch[0]"], observed["batch[1]"]]
    assert [element.operation is not None for element in elements] == [True, True]
    assert {element.operation.outcome for element in elements if element.operation} == {
        OperationOutcome.SUCCEEDED
    }

    # The list has one row and no element has one; nothing moved in the next
    # Step, so that Step does not state the list again.
    stated = _stated_names(after_start)
    assert "batch" in {name.partition("  # ")[0] for name in stated}
    assert {name for name in stated if name.startswith("batch[")} == frozenset()
    assert {
        name for name in _stated_names(after_untouched) if name.startswith("batch")
    } == frozenset()
