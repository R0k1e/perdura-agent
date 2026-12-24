"""Wait until a Context's work stops, and read how its latest Run ended.

A Context has no goal outcome. Tests that start work and need its end read
committed state: the work stops when nothing runs or is queued and the latest
Run settled, or waits non-interactively on an interaction or approval, or the
Context is paused. The returned value is the public projection a Step recorded
for its return. On the native path an inference returns nothing: the value is
that of the last expression its last succeeded CodeRun evaluated, read back
from the recorded excerpt. An inference whose last program raised, was
interrupted or was cancelled did not do its work, whatever the model answered:
it reads as failed, with what the program's settlement says. A test whose last
program fails on purpose reads `RunOutcome.after_failed_program`.
"""

from __future__ import annotations

import ast
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from enum import StrEnum, unique
from pathlib import Path

import anyio
from perdura.abi.execution.interaction_mode import RunInteractionMode
from perdura.abi.execution.run_wait_reason import RunWaitReasonKind
from perdura.kernel.context.code_run_state import CodeRunOutcome
from perdura.kernel.context.inference_reading import inference_read_facts
from perdura.kernel.context.state import ContextState
from perdura.kernel.run.failure import RunFailureClaimOrigin
from perdura.kernel.run.final_failure import run_finally_failed
from perdura.kernel.run.models import MUTATING_RUN_PHASES, RunPhase, RunRecord
from perdura.primitive.identities import ContextId, InferenceAddress, RunId
from perdura.primitive.json import JsonValue
from perdura.sdk import Client
from perdura.sdk import ContextId as RemoteContextId
from perdura.sdk.errors import RemoteFailure
from returns.result import Result, Success

from helpers.http_app import read_client_context_state, read_test_context_state
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS

_POLL_SECONDS = 0.02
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


@dataclass(frozen=True)
class RunOutcome:
    context_id: ContextId
    status: RunOutcomeStatus
    output: JsonValue | None
    error: str | None
    failure_origin: RunFailureClaimOrigin | None
    state: ContextState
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
        """Count the executions of the live Context or its retained Step-format fixture."""

        if self.state.runs and self.state.runs[-1].step_ids:
            return len(self.state.steps)
        return len(self.state.code_runs.records)


def _work_stopped(state: ContextState) -> bool:
    native = tuple(
        item for item in state.code_runs.admissions if item.lifecycle is not None
    )
    if native:
        if state.record.paused:
            return True
        return (
            state.code_runs.active_inference() is None and not state.code_runs.pending
        )
    if state.record.paused:
        return True
    if not state.runs:
        return False
    if any(run.phase in MUTATING_RUN_PHASES | {RunPhase.QUEUED} for run in state.runs):
        return False
    latest = state.runs[-1]
    if latest.phase in {RunPhase.SUCCEEDED, RunPhase.CANCELLED} or run_finally_failed(
        latest
    ):
        return True
    # The configuration comes last: an ended Run may hold it unread.
    return (
        latest.phase is RunPhase.WAITING
        and latest.wait_reason is not None
        and latest.wait_reason.kind is RunWaitReasonKind.APPROVAL_PENDING
        and latest.configuration.settings.interaction_mode
        is RunInteractionMode.NON_INTERACTIVE
    )


def _returned_output(state: ContextState, run: RunRecord) -> JsonValue | None:
    if run.step_ids:
        for step in reversed(state.steps):
            if step.run_id != run.invocation.run_id:
                continue
            terminal = step.terminal
            if (
                terminal is None
                or terminal.output is None
                or terminal.output.value is None
            ):
                continue
            projection = terminal.output.public_projection
            return (
                step.terminal.output.value_excerpt
                if projection is None
                else projection.value
            )
    return _last_code_run_value(state, run.invocation.run_id)


def _last_code_run_value(
    state: ContextState, run_id: RunId | InferenceAddress
) -> JsonValue | None:
    """The value the Run's last succeeded CodeRun ended with, when it had one.

    The record keeps the value's bounded `repr`; a literal reads back as the
    value, any other `repr` as its text.
    """

    for record in reversed(state.code_runs.records_of(run_id)):
        settlement = state.code_runs.settlement(record.code_run_id)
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
    state: ContextState, run_id: RunId | InferenceAddress
) -> str | None:
    records = state.code_runs.records_of(run_id)
    settlement = (
        state.code_runs.settlement(records[-1].code_run_id) if records else None
    )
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


def run_outcome(state: ContextState) -> RunOutcome:
    """How the latest Run of a Context ended, read from committed state."""

    facts = inference_read_facts(state)
    latest = facts[-1] if facts else None
    if latest is None:
        status = RunOutcomeStatus.PENDING
    elif latest.phase is RunPhase.SUCCEEDED:
        status = RunOutcomeStatus.RETURNED
    elif latest.phase is RunPhase.CANCELLED:
        status = RunOutcomeStatus.CANCELLED
    elif latest.phase is RunPhase.FAILED:
        status = RunOutcomeStatus.FAILED
    else:
        status = RunOutcomeStatus.PENDING
    admission = (
        None
        if latest is None
        else state.code_runs.inference_for_public_id(latest.inference_id)
    )
    historical = next(
        (
            run
            for run in state.runs
            if latest is not None and run.invocation.run_id == latest.inference_id
        ),
        None,
    )
    output = None
    failure = None
    error = (
        None
        if latest is None or latest.error is None
        else latest.error.developer.summary
    )
    if latest is not None and status is RunOutcomeStatus.RETURNED:
        failure = _last_program_failure(state, latest.inference_id)
        if admission is not None and admission.lifecycle is not None:
            output = _last_code_run_value(state, latest.inference_id)
        elif historical is not None:
            output = _returned_output(state, historical)
    outcome = RunOutcome(
        context_id=state.record.context_id,
        status=status,
        output=output,
        error=error,
        failure_origin=None if historical is None else historical.failure_claim_origin,
        state=state,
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


async def observe_outcome(read: Callable[[], Awaitable[ContextState]]) -> RunOutcome:
    """Wait until the read Context's work stops, with no bound of its own."""

    while True:
        state = await read()
        if _work_stopped(state):
            return run_outcome(state)
        await anyio.sleep(_POLL_SECONDS)


async def observe_store_outcome(store_root: Path, context_id: ContextId) -> RunOutcome:
    return await observe_outcome(
        lambda: read_test_context_state(store_root, context_id)
    )


async def wait_for_outcome(read: Callable[[], Awaitable[ContextState]]) -> RunOutcome:
    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        return await observe_outcome(read)


def context_family(
    states: tuple[ContextState, ...], context_id: ContextId
) -> tuple[ContextState, ...]:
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

    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        return Success(await observe_context_completion(client, context_id))


async def wait_for_store_outcome(store_root: Path, context_id: ContextId) -> RunOutcome:
    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        return await observe_store_outcome(store_root, context_id)


async def wait_for_store_completion(
    store_root: Path, context_id: RemoteContextId | ContextId
) -> Result[RunOutcome, RemoteFailure]:
    """`wait_for_context_completion` for a live test Host named by its store.

    For a client the test opened itself, such as a lane Host's SDK client.
    """

    return Success(
        await wait_for_store_outcome(store_root, _host_context_id(context_id))
    )
