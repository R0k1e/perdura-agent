"""The no-progress verdict of one Step from its facts and earlier verdicts.

Pure properties of `step_progress`, and what `admit_progress` counts as new
input; the public behaviour is covered through the Run API in
tests/integration/runtime/test_a_run_without_progress_ends.py.
"""

from __future__ import annotations

from helpers.declared_waker_fixtures import (
    RUN_ID,
    STEP_ID,
    continue_exit,
    delivery,
    inbox,
    state_with_active_step,
)
from hypothesis import given
from hypothesis import strategies as st
from perdura.abi.execution.syscall import (
    OperationPhase,
    StepOperationOrigin,
    SyscallName,
    SyscallRequest,
)
from perdura.abi.notice.message import MessageAuthority
from perdura.abi.notice.message_name import MessageName
from perdura.abi.notice.message_transform import MESSAGE_POSTED
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.models import StepProgress, text_sha256
from perdura.kernel.execution.progress import execution_progress
from perdura.kernel.execution.step_observation import step_observation_digest
from perdura.kernel.execution.step_report import STEP_REPORT
from perdura.kernel.operation.records import NativeOperationRecord
from perdura.kernel.run.no_progress import admit_progress
from perdura.primitive.identities import MessageId, OccurredAt, OperationId

_DIGESTS = st.sampled_from(("a" * 64, "b" * 64, "c" * 64))


@st.composite
def _histories(draw: st.DrawFn) -> tuple[StepProgress, ...]:
    """Earlier verdicts, oldest first, each derived by `execution_progress` itself."""

    history: list[StepProgress] = []
    for _ in range(draw(st.integers(min_value=0, max_value=8))):
        history.append(
            execution_progress(
                new_input=draw(st.booleans()),
                state_changed=draw(st.booleans()),
                observation_digest=draw(_DIGESTS),
                earlier=tuple(reversed(history)),
            )
        )
    return tuple(history)


@given(_histories(), _DIGESTS, st.booleans(), st.booleans())
def test_new_input_or_a_state_change_is_progress(
    history: tuple[StepProgress, ...],
    digest: str,
    new_input: bool,
    state_changed: bool,
) -> None:
    verdict = execution_progress(
        new_input=new_input,
        state_changed=state_changed,
        observation_digest=digest,
        earlier=tuple(reversed(history)),
    )
    if new_input or state_changed:
        assert verdict.streak == 0


@given(_histories(), _DIGESTS)
def test_the_streak_grows_by_one_or_resets(
    history: tuple[StepProgress, ...], digest: str
) -> None:
    verdict = execution_progress(
        new_input=False,
        state_changed=False,
        observation_digest=digest,
        earlier=tuple(reversed(history)),
    )
    previous = history[-1].streak if history else 0
    assert verdict.streak in (0, previous + 1)


@given(_histories(), _DIGESTS)
def test_a_repeat_of_the_last_observation_is_no_progress(
    history: tuple[StepProgress, ...], digest: str
) -> None:
    last = execution_progress(
        new_input=False,
        state_changed=False,
        observation_digest=digest,
        earlier=tuple(reversed(history)),
    )
    repeated = execution_progress(
        new_input=False,
        state_changed=False,
        observation_digest=digest,
        earlier=(last, *reversed(history)),
    )
    assert repeated.streak == last.streak + 1


def test_alternating_observations_without_change_are_no_progress() -> None:
    history: list[StepProgress] = []
    for digest in ("a" * 64, "b" * 64, "a" * 64, "b" * 64, "a" * 64):
        history.append(
            execution_progress(
                new_input=False,
                state_changed=False,
                observation_digest=digest,
                earlier=tuple(reversed(history)),
            )
        )
    assert [verdict.streak for verdict in history] == [0, 0, 1, 2, 3]


def test_a_step_with_no_recorded_verdict_bounds_the_window() -> None:
    repeated = execution_progress(
        new_input=False,
        state_changed=False,
        observation_digest="a" * 64,
        earlier=(None,),
    )
    assert repeated.streak == 0


def _state_delivering(name: MessageName) -> ContextState:
    """The active Step of a Run, having consumed one delivery named `name`."""

    state = state_with_active_step()
    frame, row = delivery("delivered", wake_eligible=True, position=3, name=name)
    steps = tuple(
        step.model_copy(update={"inbox_message_ids": (frame.message_id,)})
        if step.step_id == STEP_ID
        else step
        for step in state.steps
    )
    return state.model_copy(update={"steps": steps, "inbox": inbox((frame, row))})


def _verdict(state: ContextState) -> StepProgress:
    admitted, _ = admit_progress(continue_exit(), state, max_steps_without_progress=3)
    progress = admitted.terminal.progress
    assert progress is not None
    return progress


def test_a_delivery_that_is_not_a_call_output_is_new_input() -> None:
    """A wake brings something new even when the Step observes the same."""

    assert _verdict(_state_delivering(MESSAGE_POSTED)).new_input is True


def test_an_earlier_steps_report_is_not_new_input() -> None:
    """A Step's own report is the call's output, read but never new input."""

    assert _verdict(_state_delivering(STEP_REPORT)).new_input is False


def _query(date: str) -> NativeOperationRecord:
    """A read-only call asking for one date, as a Step issues it."""

    return NativeOperationRecord(
        host_handle_source_operation_id=None,
        operation_id=OperationId(f"query:{date}"),
        context_id=state_with_active_step().record.context_id,
        run_id=RUN_ID,
        origin=StepOperationOrigin(step_id=STEP_ID),
        request=SyscallRequest(
            name=SyscallName("memory.search"),
            result_authority=MessageAuthority.RUNTIME,
            arguments={"date": date},
        ),
        request_message_id=MessageId(f"query:{date}:requested"),
        requested_at=OccurredAt(1.0),
        deadline_at=None,
        phase=OperationPhase.EXECUTING,
    )


def _empty_result_digest(*dates: str, code: str | None = "pass") -> str:
    """The observation of a Step that ran `code`, queried `dates` and printed nothing."""

    terminal = continue_exit().terminal
    return step_observation_digest(
        terminal,
        printed_sha256=text_sha256(""),
        operations=tuple(_query(date) for date in dates),
        code=code,
    )


def _verdicts(digests: tuple[str, ...]) -> list[StepProgress]:
    history: list[StepProgress] = []
    for digest in digests:
        history.append(
            execution_progress(
                new_input=False,
                state_changed=False,
                observation_digest=digest,
                earlier=tuple(reversed(history)),
            )
        )
    return history


def test_querying_a_different_date_each_step_is_progress() -> None:
    digests = tuple(
        _empty_result_digest(date)
        for date in ("2026-01-01", "2026-01-02", "2026-01-03")
    )
    assert [verdict.streak for verdict in _verdicts(digests)] == [0, 0, 0]


def test_the_same_query_with_the_same_empty_result_is_no_progress() -> None:
    digests = (_empty_result_digest("2026-01-01"),) * 4
    assert [verdict.streak for verdict in _verdicts(digests)] == [0, 1, 2, 3]


def _code_digests(*codes: str) -> tuple[str, ...]:
    return tuple(_empty_result_digest(code=code) for code in codes)


def test_different_code_with_the_same_observation_is_progress() -> None:
    digests = _code_digests("print(1)", "print(2)", "print(1)", "x = 3")
    assert [verdict.streak for verdict in _verdicts(digests)] == [0, 0, 1, 0]


def test_code_differing_only_in_whitespace_and_comments_is_identical() -> None:
    digests = _code_digests(
        "value = compute(1, 2)\nprint(value)",
        "# a comment\nvalue   =   compute( 1,2 )\n\n\nprint(value)  # trailing\n",
    )
    assert digests[0] == digests[1]
    assert [verdict.streak for verdict in _verdicts(digests * 2)] == [0, 1, 2, 3]


def test_unparsable_code_is_compared_as_written() -> None:
    first, second, third = _code_digests("print(", "print(", "print( ")
    assert first == second != third


def _failure_digest(
    *,
    message: str = "NotAvailableInAStep: time.sleep is not available in a Step",
    exception_type: str | None = "NotAvailableInAStep",
    location: str = "agent_code:3",
    printed: str = "",
    code: str = "import time\nt0 = time.time()\ntime.sleep(5)",
) -> str:
    """The observation of a Step whose code raised uncaught."""

    terminal = continue_exit(failed=True).terminal
    error = terminal.error
    assert error is not None
    failed = terminal.model_copy(
        update={
            "error": error.model_copy(
                update={
                    "developer": error.developer.model_copy(
                        update={"summary": f"Line 3: time.sleep(5)\n{message}"}
                    ),
                    "location": location,
                    "exception_type": exception_type,
                }
            )
        }
    )
    return step_observation_digest(
        failed,
        printed_sha256=text_sha256(printed),
        operations=(),
        code=code,
    )


def test_a_failed_step_is_its_attempt_not_what_it_printed_or_said() -> None:
    """Printed text and the exception message vary on every attempt; the
    attempt is the code, the failure's kind and place, and the requests."""

    assert _failure_digest(printed="started 1.0") == _failure_digest(
        printed="started 2.0"
    )
    assert _failure_digest(
        message="ValueError: at 1.0", exception_type="ValueError"
    ) == (_failure_digest(message="ValueError: at 2.0", exception_type="ValueError"))


def test_a_different_raise_place_type_or_code_is_a_different_attempt() -> None:
    same = _failure_digest()
    assert _failure_digest(location="agent_code:2") != same
    assert _failure_digest(exception_type="ValueError") != same
    assert _failure_digest(code="import time\ntime.sleep(5)") != same


def test_a_failure_stated_without_a_raise_is_its_summary() -> None:
    """A condition the Host states has no exception type; its fixed summary
    tells one condition from another."""

    assert _failure_digest(exception_type=None, message="one") != _failure_digest(
        exception_type=None, message="two"
    )
