"""Wait until a Context's work stops, and read how its latest Run ended.

A Context has no goal outcome. Tests that start work and need its end read
committed state: the work stops when an inference ended and neither one nor
any code is left, or when the Context is paused. An inference returns nothing,
so the value is that of the last expression its last succeeded CodeRun
evaluated, read back from the recorded excerpt. An inference whose last program
raised, was interrupted or was cancelled did not do its work, whatever the
model answered: it reads as failed, with what the program's settlement says. A
test whose last program fails on purpose reads
`RunOutcome.after_failed_program`.

Code that outlives its window ends after its inference, and its end wakes the
Agent once more. That later inference runs nothing itself: it reads as the end
of the code it was told of, so how fast the machine is changes no outcome. Until
a report ended and the Agent was told, the Run that wrote it is pending.
"""

from __future__ import annotations

import ast
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from enum import StrEnum, unique
from pathlib import Path

import anyio
from perdura.kernel.context.code_run_state import (
    CODE_RUN_SETTLED,
    CodeRunOutcome,
    CodeRunRecord,
    CodeRunSettled,
)
from perdura.kernel.inbox.claims import find_input
from perdura.kernel.run.models import RunPhase
from perdura.primitive.identities import ContextId, InferenceAddress
from perdura.primitive.json import JsonValue
from perdura.sdk import Client
from perdura.sdk import ContextId as RemoteContextId
from perdura.sdk.errors import RemoteFailure
from returns.result import Result, Success

from helpers.context_view import ContextView
from helpers.host_context_observation import (
    describe_context_progress,
    report_is_open,
)
from helpers.http_app import read_client_context_state, read_test_context_state
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS

_POLL_SECONDS = 0.1
_UNFINISHED_PROGRAM = frozenset(
    {CodeRunOutcome.FAILED, CodeRunOutcome.INTERRUPTED, CodeRunOutcome.CANCELLED}
)


@unique
class RunOutcomeStatus(StrEnum):
    """How the Context's latest Run stands when its work stopped."""

    RETURNED = "returned"
    FAILED = "failed"
    CANCELLED = "cancelled"
    PENDING = "pending"


_ENDED = {
    RunPhase.SUCCEEDED: RunOutcomeStatus.RETURNED,
    RunPhase.CANCELLED: RunOutcomeStatus.CANCELLED,
    RunPhase.FAILED: RunOutcomeStatus.FAILED,
}


@dataclass(frozen=True)
class RunOutcome:
    context_id: ContextId
    status: RunOutcomeStatus
    output: JsonValue | None
    error: str | None
    state: ContextView
    # How the inference itself ended, when its last program did not finish.
    _answered: RunOutcome | None = field(default=None, repr=False)

    def after_failed_program(self) -> RunOutcome:
        """How the inference ended after a last program that fails on purpose.

        Refused when that program finished, so the expectation stays true.
        """

        assert self._answered is not None, "The last program did not fail."
        return self._answered

    @property
    def step_count(self) -> int:
        """How many pieces of code the Context ran."""

        return len(self.state.code_runs)


def _work_stopped(view: ContextView) -> bool:
    if view.record.paused:
        return True
    return (
        bool(view.inference_facts)
        and view.active_inference is None
        and not view.open_code_runs
        and not view.is_told_of_code()
    )


def _code_runs_answered_by(
    view: ContextView, address: InferenceAddress
) -> tuple[CodeRunRecord, ...]:
    """The code an inference ran, or else the one whose end woke it."""

    records = view.code_runs_of(address)
    inference = view.inference_at(address)
    if records or inference is None:
        return records
    input_id = inference.origin.input_message_id
    entry = view.ask(lambda rows: find_input(rows, input_id))
    if entry is None or entry.name != CODE_RUN_SETTLED:
        return ()
    settled = CodeRunSettled.model_validate(entry.body)
    record = view.code_run(settled.code_run_id)
    return () if record is None else (record,)


def _last_code_run_value(
    view: ContextView, records: tuple[CodeRunRecord, ...]
) -> JsonValue | None:
    """The value the last succeeded CodeRun ended with, when it had one.

    The record keeps the value's bounded `repr`; a literal reads back as the
    value, any other `repr` as its text.
    """

    for record in reversed(records):
        settlement = view.code_run_end(record.code_run_id)
        if settlement is None or settlement.outcome is not CodeRunOutcome.SUCCEEDED:
            continue
        excerpt = settlement.value_excerpt
        if excerpt is None:
            return None
        try:
            value: object = ast.literal_eval(excerpt)
        except (ValueError, SyntaxError):
            return excerpt
        return _json_value(value, excerpt)
    return None


def _json_value(value: object, excerpt: str) -> JsonValue:
    if value is None or isinstance(value, bool | int | float | str):
        return value
    if isinstance(value, list | tuple):
        return [_json_value(item, excerpt) for item in value]
    if isinstance(value, dict) and all(isinstance(key, str) for key in value):
        return {str(key): _json_value(item, excerpt) for key, item in value.items()}
    return excerpt


def _last_program_failure(
    view: ContextView, records: tuple[CodeRunRecord, ...]
) -> str | None:
    settlement = view.code_run_end(records[-1].code_run_id) if records else None
    if settlement is None or settlement.outcome not in _UNFINISHED_PROGRAM:
        return None
    return "\n".join(
        part
        for part in (
            f"The last program is {settlement.outcome.value}.",
            settlement.detail,
            settlement.traceback,
            settlement.stderr_tail,
        )
        if part
    )


def run_outcome(view: ContextView) -> RunOutcome:
    """How the latest Run of a Context ended, read from committed state."""

    latest = view.inference_facts[-1] if view.inference_facts else None
    status = (
        RunOutcomeStatus.PENDING
        if latest is None
        else _ENDED.get(latest.phase, RunOutcomeStatus.PENDING)
    )
    output = None
    failure = None
    error = (
        None
        if latest is None or latest.error is None
        else latest.error.developer.summary
    )
    if status is RunOutcomeStatus.RETURNED and report_is_open(view):
        status = RunOutcomeStatus.PENDING
    if latest is not None and status is RunOutcomeStatus.RETURNED:
        records = _code_runs_answered_by(view, latest.inference_id)
        failure = _last_program_failure(view, records)
        output = _last_code_run_value(view, records)
    outcome = RunOutcome(
        context_id=view.record.context_id,
        status=status,
        output=output,
        error=error,
        state=view,
    )
    if failure is None:
        return outcome
    return replace(
        outcome,
        status=RunOutcomeStatus.FAILED,
        output=None,
        error=failure,
        _answered=outcome,
    )


async def observe_outcome(read: Callable[[], Awaitable[ContextView]]) -> RunOutcome:
    """Wait until the read Context's work stops, with no bound of its own."""

    while True:
        state = await read()
        if _work_stopped(state):
            return run_outcome(state)
        await anyio.sleep(_POLL_SECONDS)


async def wait_for_outcome(read: Callable[[], Awaitable[ContextView]]) -> RunOutcome:
    """Wait, bounded by the shared backstop, and name what did not end."""

    seen: ContextView | None = None

    async def remembered() -> ContextView:
        nonlocal seen
        seen = await read()
        return seen

    try:
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            return await observe_outcome(remembered)
    except TimeoutError:
        progress = (
            "it was never read" if seen is None else describe_context_progress(seen)
        )
        raise AssertionError(
            f"The Context's work never stopped within "
            f"{RUNTIME_OBSERVATION_BUDGET_SECONDS}s; {progress}"
        ) from None


def context_family(
    states: tuple[ContextView, ...], context_id: ContextId
) -> tuple[ContextView, ...]:
    """The Context first, then every Context below it, in creation order."""

    family = [state for state in states if state.record.context_id == context_id]
    if len(family) != 1:
        raise KeyError(context_id)
    members = {context_id}
    grew = True
    while grew:
        grew = False
        for state in states:
            record = state.record
            if record.context_id not in members and record.parent_context_id in members:
                family.append(state)
                members.add(record.context_id)
                grew = True
    return tuple(family)


def _host_context_id(context_id: RemoteContextId | ContextId) -> ContextId:
    return ContextId(
        context_id.root if isinstance(context_id, RemoteContextId) else str(context_id)
    )


async def observe_context_completion(
    client: Client, context_id: RemoteContextId | ContextId
) -> RunOutcome:
    """Wait until the Context's work stops, with no bound of its own.

    For a caller that bounds the wait itself, such as by whether any Context of
    a group it started is still advancing.
    """

    host_id = _host_context_id(context_id)
    return await observe_outcome(lambda: read_client_context_state(client, host_id))


async def wait_for_context_completion(
    client: Client, context_id: RemoteContextId | ContextId
) -> Result[RunOutcome, RemoteFailure]:
    """Wait, bounded by the shared backstop, until the Context's work stops.

    Always a ``Success``: committed state, not a remote read, is observed.
    """

    host_id = _host_context_id(context_id)
    return Success(
        await wait_for_outcome(lambda: read_client_context_state(client, host_id))
    )


async def wait_for_store_outcome(store_root: Path, context_id: ContextId) -> RunOutcome:
    return await wait_for_outcome(
        lambda: read_test_context_state(store_root, context_id)
    )


async def wait_for_store_completion(
    store_root: Path, context_id: RemoteContextId | ContextId
) -> Result[RunOutcome, RemoteFailure]:
    """`wait_for_context_completion` for a live test Host named by its store.

    For a client the test opened itself, such as a lane Host's SDK client.
    """

    return Success(
        await wait_for_store_outcome(store_root, _host_context_id(context_id))
    )
