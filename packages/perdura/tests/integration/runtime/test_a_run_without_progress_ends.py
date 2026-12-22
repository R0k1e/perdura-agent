"""A Run whose Steps bring nothing new ends.

The Run goes through the public HTTP plane with the real Context, the real
sandbox and a scripted inference peer. Repeated successful Steps without
progress must not keep a Run alive. With the default limit of 3 a Run ends at the third consecutive Step without new input,
state change or new observation; the report one Step earlier carries the first
Step of that streak. Which Steps count as progress -- a repeated or alternating
observation, a refused reply, a wake that delivers new input -- is decided by
the progress verdict and held by its unit tests. A failed Step is judged by
what it did: a value it printed or left in the namespace before the same
failure is not progress, while different code or a file it wrote is.
"""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest
from helpers.context_completion import (
    RunOutcome,
    RunOutcomeStatus,
    wait_for_store_completion,
)
from helpers.host_state import host_server_state
from helpers.http_app import (
    create_test_http_app,
    http_app_token,
    read_test_context_steps,
)
from helpers.queued_inference import (
    ExecutePythonTurn,
    ScriptedTurn,
    execute_python_turn,
    scripted_inference,
)
from helpers.recorded_run import RecordedRun, run_and_record
from helpers.sandbox_killing_inference import write_runtime_overlay
from perdura.abi.execution.file_write_capture import FILE_WRITE_OP_OPEN_WRITE
from perdura.abi.execution.run_limit import RunLimit
from perdura.abi.execution.syscall import (
    CodeRunOperationOrigin,
    OperationOutcome,
    OperationRecord,
)
from perdura.abi.execution.tool_outcome import TOOL_OUTCOME_SYSCALL
from perdura.abi.tool.effect import ToolEffect
from perdura.kernel.context.code_run_state import CodeRunOutcome, CodeRunSettlement
from perdura.kernel.context.state import ContextState
from perdura.kernel.context.work.records import WorkPhase
from perdura.kernel.execution.execution_identity import (
    derive_step_report_message_id,
)
from perdura.kernel.execution.step_report import StepReport
from perdura.kernel.run.failure import RunFailureClaimOrigin
from perdura.primitive.identities import ContextId
from perdura.sdk import (
    Client,
    ContextCreateRequest,
    ContextCreateSpec,
    IdempotencyKey,
)
from perdura.sdk import ContextId as SDKContextIdentity
from returns.result import Success

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

_RETURN = execute_python_turn("Returning.", """return {"done": True}""")

_BUILD_TREE = execute_python_turn(
    "Building a small tree to inspect.",
    """import os
os.makedirs("tree/a", exist_ok=True)
with open("tree/a/notes.txt", "w") as handle:
    handle.write("one")
print("built")""",
)

# 10M-1-knowledge_update-1: the same walk, the same output, 73 times.
_WALK = execute_python_turn(
    "Listing the tree again.",
    """import os
for root, dirs, files in os.walk("tree"):
    print(root, sorted(dirs), sorted(files))""",
)


_WALK_VARIANTS = (
    execute_python_turn(
        "Listing the tree sorted by name.",
        """import os
for root, dirs, files in os.walk("tree"):
    print(root, sorted(dirs, key=str), sorted(files, key=str))""",
    ),
    execute_python_turn(
        "Listing the tree sorted by length.",
        """import os
for root, dirs, files in os.walk("tree"):
    print(root, sorted(dirs, key=len), sorted(files, key=len))""",
    ),
    execute_python_turn(
        "Listing the tree sorted in reverse.",
        """import os
for root, dirs, files in os.walk("tree"):
    print(root, sorted(dirs, reverse=False), sorted(files, reverse=False))""",
    ),
    execute_python_turn(
        "Listing the tree sorted by lowercase name.",
        """import os
for root, dirs, files in os.walk("tree"):
    print(root, sorted(dirs, key=str.lower), sorted(files, key=str.lower))""",
    ),
)

_WALK_RESPELLED = execute_python_turn(
    "Listing the tree again.",
    """# the same walk, respelled
import os

for root, dirs, files in os.walk( "tree" ):
    print( root, sorted(dirs), sorted(files) )  # same output""",
)


async def _run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    responses: tuple[ScriptedTurn, ...],
    task: str,
) -> tuple[RunOutcome, tuple[str, ...], ContextState]:
    """One public Run, each Step's status, and the Context's state after it."""

    store_root = tmp_path / "instance"
    write_runtime_overlay(
        store_root, {"step_execution": {"max_steps_without_progress": 3}}
    )
    async with scripted_inference(store_root, monkeypatch, responses):
        app = create_test_http_app(store_root)
        async with app.router.lifespan_context(app):
            state = host_server_state(app)
            transport = httpx.ASGITransport(app=app)
            async with Client.connect(
                "http://perdura.test",
                transport=transport,
                token=http_app_token(app),
            ) as client:
                result = await _execute(client, store_root, task)
            steps = await read_test_context_steps(store_root, result.context_id)
            snapshot = state.services.runtime.resident_state(
                ContextId(result.context_id)
            )
            return result, tuple(step.status for step in steps), snapshot


def _streak_starts(
    snapshot: ContextState, result: RunOutcome
) -> tuple[int | None, ...]:
    """Each Step report's `no_progress_since`, or None where it states none."""

    starts: list[int | None] = []
    for step_id in (step.step_id for step in snapshot.steps):
        step = snapshot.step(step_id)
        report_id = (
            None
            if step.terminal_message_id is None
            else derive_step_report_message_id(step.terminal_message_id)
        )
        if report_id is None or not snapshot.inbox.has_frame(report_id):
            starts.append(None)
            continue
        report = StepReport.model_validate(snapshot.inbox.frame(report_id).payload)
        starts.append(
            None if report.no_progress_since is None else int(report.no_progress_since)
        )
    return tuple(starts)


async def _execute(client: Client, store_root: Path, task: str) -> RunOutcome:
    result_created = await client.contexts.create(
        ContextCreateRequest(
            instructions=task,
            spec=ContextCreateSpec(
                model_id="fake-model",
                mcp_servers=(),
            ),
        ),
        idempotency_key=IdempotencyKey(f"run:{task}"),
    )
    assert isinstance(result_created, Success), result_created
    result = await wait_for_store_completion(
        store_root, SDKContextIdentity(result_created.unwrap().context_id)
    )
    assert isinstance(result, Success), result
    return result.unwrap()


def _assert_limit_killed(result: RunOutcome) -> None:
    assert result.status is RunOutcomeStatus.FAILED, result
    assert result.error is not None
    assert result.failure_origin is RunFailureClaimOrigin.SYSTEM_LIMIT
    assert result.error


@pytest.mark.anyio
async def test_an_identical_walk_ends_at_the_third_step_without_progress(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """NOPROG-008: the first walk binds names and prints new text; the next
    three observe the same thing and change nothing, so the third ends the
    Run, and the report before it names where the streak started."""

    result, statuses, snapshot = await _run(
        tmp_path,
        monkeypatch,
        (_BUILD_TREE, *([_WALK] * 8), _RETURN),
        "list the tree until you find the notes",
    )

    _assert_limit_killed(result)
    assert statuses == ("succeeded",) * 5
    assert _streak_starts(snapshot, result)[3] == 2
    # The Run's failure names the limit that ended it.
    failure = snapshot.runs[-1].error
    assert failure is not None
    assert failure.limit is RunLimit.NO_PROGRESS


@pytest.mark.anyio
async def test_the_same_output_from_different_code_is_not_a_loop(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each Step tries a different approach to the same listing, so each
    observes something its window has not and the Run is not ended."""

    result, statuses, _ = await _run(
        tmp_path,
        monkeypatch,
        (_BUILD_TREE, *_WALK_VARIANTS, _RETURN),
        "list the tree in different ways",
    )

    assert result.output == {"done": True}
    assert statuses == ("succeeded",) * 6


@pytest.mark.anyio
async def test_a_respelled_walk_with_comments_is_still_no_progress(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    result, statuses, _ = await _run(
        tmp_path,
        monkeypatch,
        (_BUILD_TREE, _WALK, _WALK_RESPELLED, _WALK, _WALK_RESPELLED, _RETURN),
        "list the tree until you find the notes",
    )

    _assert_limit_killed(result)
    assert statuses == ("succeeded",) * 5


@pytest.mark.anyio
async def test_repeated_local_handle_state_does_not_count_as_progress(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    observe = execute_python_turn("Reading the same local state.", "await item.state()")
    result, statuses, snapshot = await _run(
        tmp_path,
        monkeypatch,
        (
            execute_python_turn(
                "Opening a commitment.",
                "item = await work.create('inspect', done_when='the inspection is complete')\nawait item.start()",
            ),
            *([observe] * 8),
            _RETURN,
        ),
        "read local state without changing it",
    )
    _assert_limit_killed(result)
    assert len(statuses) < 9
    assert any(start is not None for start in _streak_starts(snapshot, result))


@pytest.mark.anyio
async def test_a_real_work_change_breaks_a_local_observation_streak(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    observe = execute_python_turn("Reading local state.", "await item.state()")
    result, statuses, _ = await _run(
        tmp_path,
        monkeypatch,
        (
            execute_python_turn(
                "Opening a commitment.",
                "item = await work.create('inspect', done_when='the inspection is complete')\nawait item.start()",
            ),
            observe,
            observe,
            execute_python_turn("Recording completed work.", "await item.complete()"),
            observe,
            _RETURN,
        ),
        "complete work after observing it",
    )
    assert result.output == {"done": True}
    assert statuses == ("succeeded",) * 6


# The fresh-install loop: a timestamp is taken, then the same refused line fails.
_TIMESTAMP_THEN_FAIL = execute_python_turn(
    "Timing a pause.",
    """import time
t0 = time.time()
time.sleep(5)""",
)

_PRINT_TIMESTAMP_THEN_FAIL = execute_python_turn(
    "Timing a pause.",
    """import time
print("started", time.time())
time.sleep(5)""",
)

_WRITE_THEN_FAIL = execute_python_turn(
    "Logging a pause.",
    """import time
with open("pauses.log", "a") as handle:
    handle.write(f"{time.time()}\n")
time.sleep(5)""",
)

_FAIL_WITH_A_TIMESTAMP_MESSAGE = execute_python_turn(
    "Checking the clock.",
    """import time
raise ValueError(f"not ready at {time.time()}")""",
)


_DIFFERENT_FAILURES = (
    execute_python_turn("Trying another approach.", 'raise ValueError("not yet")'),
    execute_python_turn("Trying another approach.", 'raise KeyError("missing")'),
    execute_python_turn("Trying another approach.", '{}["missing"]'),
    execute_python_turn("Trying another approach.", "int('not a number')"),
    execute_python_turn("Trying another approach.", "[][0]"),
)


@pytest.mark.anyio
async def test_a_timestamp_before_the_same_failure_is_no_progress(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The timestamp changes the namespace on every Step, but a failed Step's
    values are not progress: the first failure is new, the next three repeat
    it, and the fourth Step ends the Run."""

    result, statuses, _ = await _run(
        tmp_path,
        monkeypatch,
        (*([_TIMESTAMP_THEN_FAIL] * 8), _RETURN),
        "pause for five seconds",
    )

    _assert_limit_killed(result)
    assert statuses == ("failed",) * 4


@pytest.mark.anyio
async def test_a_printed_timestamp_before_the_same_failure_is_no_progress(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    result, statuses, _ = await _run(
        tmp_path,
        monkeypatch,
        (*([_PRINT_TIMESTAMP_THEN_FAIL] * 8), _RETURN),
        "pause for five seconds",
    )

    _assert_limit_killed(result)
    assert statuses == ("failed",) * 4


@pytest.mark.anyio
async def test_an_exception_message_that_varies_is_the_same_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    result, statuses, _ = await _run(
        tmp_path,
        monkeypatch,
        (*([_FAIL_WITH_A_TIMESTAMP_MESSAGE] * 8), _RETURN),
        "wait until the clock is ready",
    )

    _assert_limit_killed(result)
    assert statuses == ("failed",) * 4


@pytest.mark.anyio
async def test_different_code_failing_each_step_is_not_ended(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    result, statuses, _ = await _run(
        tmp_path,
        monkeypatch,
        (*_DIFFERENT_FAILURES, _RETURN),
        "try approaches until one works",
    )

    assert result.output == {"done": True}
    assert statuses == ("failed",) * 5 + ("succeeded",)


@pytest.mark.anyio
async def test_a_failing_step_that_writes_a_file_each_time_is_not_ended(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    result, statuses, _ = await _run(
        tmp_path,
        monkeypatch,
        (*([_WRITE_THEN_FAIL] * 5), _RETURN),
        "log each pause",
    )

    assert result.output == {"done": True}
    assert statuses == ("failed",) * 5 + ("succeeded",)


pytestmark = pytest.mark.contract_family("runtime.execution")


_NATIVE_FIXED_PROGRAMS = frozenset(
    {
        "3",
        "# same calculation\n3",
        "3 # again",
        "1 + 2",
        "6 // 2",
        "9 - 6",
        "3 * 1",
        "import time\nstamp = time.time_ns()\nraise ValueError('not ready')",
        "import time\nprint(time.time_ns())\nraise ValueError('not ready')",
        "import time\nraise ValueError(f'not ready at {time.time_ns()}')",
        "from pathlib import Path\npath = Path('progress.txt')\nbefore = path.read_text() if path.exists() else ''\npath.write_text('b' if before == 'a' else 'a')\nraise ValueError('not ready')",
        "from pathlib import Path\npath = Path('progress.txt')\npath.write_text('a')\nraise ValueError('not ready')",
        "from pathlib import Path\npath = Path('progress.txt')\npath.write_text('temporary')\npath.write_text('a')\nraise ValueError('not ready')",
        *(turn.code for turn in _DIFFERENT_FAILURES),
    }
)


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Only exact checked-in arithmetic, timestamp, failure and scratch-file programs are accepted; none launches a process or installs dependencies.",
)
def _native_fixture_turn(program: str, *, title: str):
    if program not in _NATIVE_FIXED_PROGRAMS:
        raise ValueError("Unknown native progress fixture program")
    summary = {"Calculate": "Calculate.", "Check": "Try again."}[title]
    turn = execute_python_turn(summary, program)
    return ExecutePythonTurn(
        summary=turn.summary,
        code=turn.code,
        raw_arguments=json.dumps({"code": program, "title": title}),
    )


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("programs", "streaks"),
    [
        pytest.param(("3", "3", "3", "3"), (0, 1, 2, 3), id="repeated"),
        pytest.param(
            ("3", "# same calculation\n3", "3 # again", "3"),
            (0, 1, 2, 3),
            id="respelled",
        ),
        pytest.param(
            ("1 + 2", "6 // 2", "9 - 6", "3 * 1"),
            (0, 0, 0, 0),
            id="different-code",
        ),
    ],
)
async def test_native_code_progress_controls_whether_the_next_turn_can_call_code(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    programs: tuple[str, ...],
    streaks: tuple[int, ...],
) -> None:
    """The observation limit closes the tool for this inference only."""
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    store_root = tmp_path / "instance"
    write_runtime_overlay(
        store_root, {"step_execution": {"max_steps_without_progress": 3}}
    )
    recorded = await run_and_record(
        store_root,
        monkeypatch,
        (
            *(_native_fixture_turn(code, title="Calculate") for code in programs),
            "Finished observing.",
        ),
        task="calculate three repeatedly",
    )

    assert recorded.result.error is None
    assert recorded.inference.request_count == len(programs) + 1
    settlements = recorded.state.code_runs.settled
    assert len(settlements) == len(programs)
    for settlement, streak in zip(settlements, streaks, strict=True):
        assert settlement.outcome is CodeRunOutcome.SUCCEEDED
        assert settlement.value_excerpt == "3"
        assert settlement.progress is not None
        assert settlement.progress.streak == streak
        assert settlement.progress_limited is (streak == 3)
    payload = recorded.inference.received_payloads[-1]
    assert isinstance(payload, dict)
    assert bool(payload.get("tools")) is (streaks[-1] < 3)
    assert [note.text for note in recorded.state.code_runs.notes] == [
        "Finished observing."
    ]


_OPEN_WORK = "item = await work.create('inspect', done_when='the inspection is complete')\nawait item.start()"
_READ_WORK = "(await item.state())['phase']"
_COMPLETE_WORK = "await item.complete()"
_NATIVE_WORK_PROGRAMS = frozenset(
    {
        f"{_OPEN_WORK}\n{_COMPLETE_WORK}",
        _OPEN_WORK,
        _READ_WORK,
        _COMPLETE_WORK,
    }
)


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Only the exact checked-in WorkItem create, start, state and complete programs are accepted; none launches a process or installs dependencies.",
)
def _native_work_turn(program: str) -> ExecutePythonTurn:
    if program not in _NATIVE_WORK_PROGRAMS:
        raise ValueError("Unknown native WorkItem fixture program")
    turn = execute_python_turn("Observe the work.", program)
    return ExecutePythonTurn(
        summary=turn.summary,
        code=turn.code,
        raw_arguments=json.dumps({"code": program}),
    )


async def _native_workitem_progress(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    programs: tuple[str, ...],
    *,
    streaks: tuple[int, ...],
    changed: tuple[bool, ...],
) -> RecordedRun:
    """Read the committed verdict and the actual next tool offer for each call."""

    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    store_root = tmp_path / "instance"
    write_runtime_overlay(
        store_root, {"step_execution": {"max_steps_without_progress": 3}}
    )
    recorded = await run_and_record(
        store_root,
        monkeypatch,
        (
            *(_native_work_turn(program) for program in programs),
            "Finished observing.",
        ),
        task="observe the committed WorkItem",
    )

    assert recorded.result.error is None
    assert len(recorded.state.runs) == 1
    assert recorded.inference.request_count == len(programs) + 1
    (item,) = recorded.state.work.items
    assert item.phase is WorkPhase.COMPLETED
    settlements = recorded.state.code_runs.settled
    assert len(settlements) == len(programs)
    assert len({settlement.progress_chain for settlement in settlements}) == 1
    for settlement, streak, state_changed in zip(
        settlements, streaks, changed, strict=True
    ):
        assert settlement.outcome is CodeRunOutcome.SUCCEEDED, settlement.traceback
        assert settlement.claimed_inline and not settlement.wakes
        assert settlement.progress is not None
        assert settlement.progress.streak == streak
        assert settlement.progress.state_changed is state_changed
        assert settlement.progress_limited is (streak >= 3)
    tool_offers = []
    for payload in recorded.inference.received_payloads:
        assert isinstance(payload, dict)
        tool_offers.append(bool(payload.get("tools")))
    assert tool_offers == [True] * len(programs) + [streaks[-1] < 3]
    return recorded


def _work_effect_operations(
    recorded: RecordedRun, observed: tuple[CodeRunSettlement, ...]
) -> tuple[OperationRecord, ...]:
    """Local state reads report their values, with no outside effect call."""

    observed_claims = {settlement.claim.claim_id for settlement in observed}
    reported_claims = set()
    effects = []
    for operation in recorded.operations():
        if not isinstance(operation.origin, CodeRunOperationOrigin):
            continue
        if operation.origin.claim_message_id in observed_claims:
            assert operation.origin.claim_message_id not in reported_claims
            reported_claims.add(operation.origin.claim_message_id)
            assert operation.request.name == TOOL_OUTCOME_SYSCALL
            assert operation.request.tool_name == "work.item.state"
            assert operation.request.tool_effect is ToolEffect.OBSERVE
            assert operation.outcome is OperationOutcome.SUCCEEDED
        if operation.request.name != TOOL_OUTCOME_SYSCALL:
            effects.append(operation)
    assert reported_claims == observed_claims
    assert len(effects) == 3
    assert {str(operation.request.name) for operation in effects} == {
        "work.create",
        "work.start",
        "work.complete",
    }
    assert all(
        operation.request.tool_effect is ToolEffect.MUTATE
        and operation.outcome is OperationOutcome.SUCCEEDED
        for operation in effects
    )
    return tuple(effects)


@pytest.mark.anyio
async def test_repeated_native_terminal_work_observation_is_no_progress(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    recorded = await _native_workitem_progress(
        tmp_path,
        monkeypatch,
        (f"{_OPEN_WORK}\n{_COMPLETE_WORK}", *([_READ_WORK] * 4)),
        streaks=(0, 0, 1, 2, 3),
        changed=(True, False, False, False, False),
    )
    created, *observed = recorded.state.code_runs.settled
    assert [item.value_excerpt for item in observed] == ["'completed'"] * 4
    assert (
        len({item.progress.observation_digest for item in observed if item.progress})
        == 1
    )
    operations = _work_effect_operations(recorded, tuple(observed))
    assert all(
        isinstance(operation.origin, CodeRunOperationOrigin)
        and operation.origin.claim_message_id == created.claim.claim_id
        for operation in operations
    )


@pytest.mark.anyio
async def test_a_native_work_completion_resets_the_local_observation_streak(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    recorded = await _native_workitem_progress(
        tmp_path,
        monkeypatch,
        (_OPEN_WORK, *([_READ_WORK] * 3), _COMPLETE_WORK, _READ_WORK, _READ_WORK),
        streaks=(0, 0, 1, 2, 0, 0, 1),
        changed=(True, False, False, False, True, False, False),
    )
    initial, *active, completed, after, repeated = recorded.state.code_runs.settled
    assert [item.value_excerpt for item in active] == ["'active'"] * 3
    assert [after.value_excerpt, repeated.value_excerpt] == ["'completed'"] * 2
    assert initial.progress_chain == completed.progress_chain
    operations = _work_effect_operations(recorded, (*active, after, repeated))
    (completion,) = tuple(
        operation
        for operation in operations
        if str(operation.request.name) == "work.complete"
    )
    assert isinstance(completion.origin, CodeRunOperationOrigin)
    assert completion.origin.claim_message_id == completed.claim.claim_id
    assert completion.request.tool_effect is ToolEffect.MUTATE
    assert completion.outcome is OperationOutcome.SUCCEEDED


async def _native_failed_code_run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    programs: tuple[str, ...],
    *,
    expected_streaks: tuple[int, ...],
) -> RecordedRun:
    """Run failed observations until the next provider request has the verdict."""
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    store_root = tmp_path / "instance"
    write_runtime_overlay(
        store_root, {"step_execution": {"max_steps_without_progress": 3}}
    )
    recorded = await run_and_record(
        store_root,
        monkeypatch,
        (
            *(_native_fixture_turn(program, title="Check") for program in programs),
            "Finished checking.",
        ),
        task="observe what failed code changes",
    )

    assert recorded.result.error is None
    assert recorded.inference.request_count == len(programs) + 1
    settlements = recorded.state.code_runs.settled
    assert len(settlements) == len(programs)
    for settlement, streak in zip(settlements, expected_streaks, strict=True):
        assert settlement.outcome is CodeRunOutcome.FAILED
        assert settlement.progress is not None
        assert settlement.progress.streak == streak
        assert settlement.progress_limited is (streak == 3)
    payload = recorded.inference.received_payloads[-1]
    assert isinstance(payload, dict)
    assert bool(payload.get("tools")) is (expected_streaks[-1] < 3)
    return recorded


@pytest.mark.anyio
async def test_a_native_failed_code_run_with_changing_namespace_values_is_no_progress(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    recorded = await _native_failed_code_run(
        tmp_path,
        monkeypatch,
        ("import time\nstamp = time.time_ns()\nraise ValueError('not ready')",) * 4,
        expected_streaks=(0, 1, 2, 3),
    )

    commits = [
        settlement.namespace_commit for settlement in recorded.state.code_runs.settled
    ]
    assert all(commit is not None for commit in commits)
    assert (
        len(
            {
                commit.generation.manifest_sha256
                for commit in commits
                if commit is not None
            }
        )
        == 4
    )
    view = recorded.state.code_runs.namespace_view
    assert view is not None
    assert any(
        variable.public_path == "stamp" for variable in view.observed().variables
    )


@pytest.mark.anyio
async def test_a_native_failed_code_run_with_changing_output_is_no_progress(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    recorded = await _native_failed_code_run(
        tmp_path,
        monkeypatch,
        ("import time\nprint(time.time_ns())\nraise ValueError('not ready')",) * 4,
        expected_streaks=(0, 1, 2, 3),
    )
    printed = {
        settlement.stdout_tail for settlement in recorded.state.code_runs.settled
    }
    assert len(printed) == 4
    assert all(text.strip().isdigit() for text in printed)


@pytest.mark.anyio
async def test_a_native_failed_code_run_with_changing_exception_message_is_no_progress(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    recorded = await _native_failed_code_run(
        tmp_path,
        monkeypatch,
        ("import time\nraise ValueError(f'not ready at {time.time_ns()}')",) * 4,
        expected_streaks=(0, 1, 2, 3),
    )
    tracebacks = {
        settlement.traceback for settlement in recorded.state.code_runs.settled
    }
    assert len(tracebacks) == 4
    assert all(
        traceback is not None and "ValueError: not ready at " in traceback
        for traceback in tracebacks
    )


@pytest.mark.anyio
async def test_a_native_inference_can_try_distinct_failed_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    recorded = await _native_failed_code_run(
        tmp_path,
        monkeypatch,
        tuple(turn.code for turn in _DIFFERENT_FAILURES),
        expected_streaks=(0, 0, 0, 0, 0),
    )
    assert all(settlement.traceback for settlement in recorded.state.code_runs.settled)


@pytest.mark.anyio
async def test_a_native_failed_code_run_that_changes_a_file_each_time_makes_progress(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_then_fail = (
        "from pathlib import Path\n"
        "path = Path('progress.txt')\n"
        "before = path.read_text() if path.exists() else ''\n"
        "path.write_text('b' if before == 'a' else 'a')\n"
        "raise ValueError('not ready')"
    )
    recorded = await _native_failed_code_run(
        tmp_path,
        monkeypatch,
        (write_then_fail,) * 6,
        # Repeating the same two writes is still progress: every one changes
        # the actual file, even after its observation has been seen earlier.
        expected_streaks=(0, 0, 0, 0, 0, 0),
    )
    writes = [
        operation
        for operation in recorded.operations()
        if str(operation.request.name) == FILE_WRITE_OP_OPEN_WRITE
    ]
    assert len(writes) == 6
    written_contents = []
    for operation in writes:
        assert operation.outcome is OperationOutcome.SUCCEEDED
        assert isinstance(operation.request.arguments, dict)
        written_contents.append(operation.request.arguments["after_text"])
    assert written_contents == ["a", "b", "a", "b", "a", "b"]
    assert all(
        settlement.progress is not None and settlement.progress.state_changed
        for settlement in recorded.state.code_runs.settled
    )


@pytest.mark.anyio
@pytest.mark.parametrize(
    "writes",
    [
        pytest.param("path.write_text('a')", id="identical-bytes"),
        pytest.param(
            "path.write_text('temporary')\npath.write_text('a')",
            id="restored-bytes",
        ),
    ],
)
async def test_a_native_failed_code_run_that_leaves_file_bytes_unchanged_is_no_progress(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, writes: str
) -> None:
    write_then_fail = (
        "from pathlib import Path\n"
        "path = Path('progress.txt')\n"
        f"{writes}\n"
        "raise ValueError('not ready')"
    )
    recorded = await _native_failed_code_run(
        tmp_path,
        monkeypatch,
        (write_then_fail,) * 5,
        # Creating the file is progress. Its first unchanged observation is
        # new; the next three repeat it and close the inference's code tool.
        expected_streaks=(0, 0, 1, 2, 3),
    )
    first, *unchanged = recorded.state.code_runs.settled
    assert first.progress is not None and first.progress.state_changed
    assert all(
        settlement.progress is not None and not settlement.progress.state_changed
        for settlement in unchanged
    )
