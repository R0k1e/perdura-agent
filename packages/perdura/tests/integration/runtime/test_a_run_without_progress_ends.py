"""An inference whose CodeRuns bring nothing new loses its code tool.

Each test drives a native inference through the real Host, the real sandbox
and a scripted inference peer. With a limit of 3, the third consecutive
CodeRun without new input, state change or new observation closes the code
tool for the rest of that inference; the model can still answer in text.
Which CodeRuns count as progress -- a repeated or respelled observation, a
committed WorkItem change, a file write -- is decided by the progress verdict.
A failed CodeRun is judged by what it did: a value it printed or left in the
namespace before the same failure is not progress, while different code or a
file it changed is.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from helpers.queued_inference import (
    ExecutePythonTurn,
    execute_python_turn,
)
from helpers.recorded_run import RecordedRun, run_and_record
from helpers.sandbox_killing_inference import write_runtime_overlay
from perdura.abi.execution.file_write_capture import FILE_WRITE_OP_OPEN_WRITE
from perdura.abi.execution.syscall import (
    CodeRunOperationOrigin,
    OperationOutcome,
    OperationRecord,
)
from perdura.abi.execution.tool_outcome import TOOL_OUTCOME_SYSCALL
from perdura.abi.tool.effect import ToolEffect
from perdura.abi.tool.object_reference import OBJECT_GET
from perdura.kernel.context.code_run_state import CodeRunOutcome, CodeRunSettlement
from perdura.kernel.context.work.records import WorkPhase

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

_DIFFERENT_FAILURES = (
    execute_python_turn("Trying another approach.", 'raise ValueError("not yet")'),
    execute_python_turn("Trying another approach.", 'raise KeyError("missing")'),
    execute_python_turn("Trying another approach.", '{}["missing"]'),
    execute_python_turn("Trying another approach.", "int('not a number')"),
    execute_python_turn("Trying another approach.", "[][0]"),
)

_CHANGING_HEADER = (
    "print(__import__('time').time_ns(), 'x' * 5000, file=__import__('sys').stderr)\n3"
)
_REPEATED_OUTPUT = "print('x' * 5000)\n3"
_EQUAL_ASSIGNMENT = "x = 1\n3"

_NATIVE_FIXED_PROGRAMS = frozenset(
    {
        "3",
        _CHANGING_HEADER,
        _REPEATED_OUTPUT,
        _EQUAL_ASSIGNMENT,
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
        pytest.param((_EQUAL_ASSIGNMENT,) * 4, (0, 1, 2, 3), id="equal-assignment"),
        pytest.param((_CHANGING_HEADER,) * 4, (0, 0, 0, 0), id="changing-header"),
        pytest.param((_REPEATED_OUTPUT,) * 4, (0, 1, 2, 3), id="same-spooled-output"),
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
    settlements = recorded.state.code_run_ends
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
    # The result of each CodeRun, as the request after it carries it: a note
    # warns one step before the limit, and another says that code is off.
    results = [
        json.loads(sent["messages"][-1]["content"])
        for sent in recorded.inference.received_payloads[1:]
    ]
    assert ["note" in result for result in results] == [
        streak >= 2 for streak in streaks
    ]
    if streaks[-1] == 3:
        assert results[-2]["note"] != results[-1]["note"]
    assert [note.text for note in recorded.state.notes] == ["Finished observing."]


@pytest.mark.anyio
async def test_no_progress_warning_moves_with_the_configured_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The one-before-limit warning is computed from the configured limit itself."""

    limit = 4
    store_root = tmp_path / "instance"
    write_runtime_overlay(
        store_root, {"step_execution": {"max_steps_without_progress": limit}}
    )
    programs = ("3",) * (limit + 1)
    recorded = await run_and_record(
        store_root,
        monkeypatch,
        (
            *(_native_fixture_turn(code, title="Calculate") for code in programs),
            "Finished observing.",
        ),
        task="calculate three repeatedly under a higher limit",
    )

    assert recorded.result.error is None
    streaks = tuple(
        settlement.progress.streak
        for settlement in recorded.state.code_run_ends
        if settlement.progress is not None
    )
    assert streaks == (0, 1, 2, 3, 4)
    results = [
        json.loads(sent["messages"][-1]["content"])
        for sent in recorded.inference.received_payloads[1:]
    ]
    assert ["note" in result for result in results] == [
        streak >= limit - 1 for streak in streaks
    ]
    assert results[-2]["note"] != results[-1]["note"]


_OPEN_WORK = (
    "item = await work.create('inspect', done_when='the inspection is complete')"
)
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
    reason="Only the exact checked-in WorkItem create, state and complete programs are accepted; none launches a process or installs dependencies.",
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
    assert len(recorded.state.inference_facts) == 1
    assert recorded.inference.request_count == len(programs) + 1
    (item,) = recorded.state.work_items
    assert item.phase is WorkPhase.COMPLETED
    settlements = recorded.state.code_run_ends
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
    """Local state reads report their values, with no outside effect call.

    Each read first refreshes the Handle from the Host's committed state
    (`me.get`), which reads and changes nothing.
    """

    observed_claims = {settlement.claim.claim_id for settlement in observed}
    reported_claims = set()
    effects = []
    for operation in recorded.operations():
        if not isinstance(operation.origin, CodeRunOperationOrigin):
            continue
        if operation.request.name == OBJECT_GET:
            assert operation.outcome is OperationOutcome.SUCCEEDED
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
    assert len(effects) == 2
    assert {str(operation.request.name) for operation in effects} == {
        "work.create",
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
    created, *observed = recorded.state.code_run_ends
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
    initial, *active, completed, after, repeated = recorded.state.code_run_ends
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

    assert recorded.result.after_failed_program().error is None
    assert recorded.inference.request_count == len(programs) + 1
    settlements = recorded.state.code_run_ends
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
        settlement.namespace_commit for settlement in recorded.state.code_run_ends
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
    view = recorded.state.namespace_view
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
    printed = {settlement.stdout_tail for settlement in recorded.state.code_run_ends}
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
    tracebacks = {settlement.traceback for settlement in recorded.state.code_run_ends}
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
    assert all(settlement.traceback for settlement in recorded.state.code_run_ends)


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
        for settlement in recorded.state.code_run_ends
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
    first, *unchanged = recorded.state.code_run_ends
    assert first.progress is not None and first.progress.state_changed
    assert all(
        settlement.progress is not None and not settlement.progress.state_changed
        for settlement in unchanged
    )
