"""A CodeRun whose sandbox died states how.

Real Contexts run code that prints and then kills its own process. The
CodeRun settles interrupted with a statement of the signal, the next
inference reads that statement, and deaths by different signals are one
failure to the no-progress ceiling.
"""

from __future__ import annotations

import json
import signal
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import anyio
import pytest
from helpers.context_completion import RunOutcomeStatus
from helpers.http_app import (
    open_test_http_client,
    read_test_context_step_detail,
    read_test_context_steps,
)
from helpers.queued_inference import ExecutePythonTurn, execute_python_turn
from helpers.recorded_run import RecordedRun, run_and_record
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.sandbox_killing_inference import write_runtime_overlay
from perdura.infra.coderun.code_residency import ContextCodeRuntimeFactory
from perdura.infra.inbox.scheduler import ExecuteCodeRun, SettleCodeRunCallback
from perdura.kernel.context.code_run_state import (
    CodeRunClaim,
    CodeRunOutcome,
    CodeRunSettlement,
    CodeRunSubmission,
)
from perdura.kernel.context.file_permissions import CurrentFilePolicy
from perdura.kernel.context.rows import CODE_RUN_RECORD
from perdura.kernel.execution.sandbox_errors import SANDBOX_DEATH_STEP_ERROR_LOCATION
from perdura.kernel.messaging.rows import RowReader
from perdura.primitive.identities import ContextId

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = pytest.mark.contract_family("runtime.sandbox")

_PRINTED_BEFORE_THE_SIGNAL = "printed-before-the-signal"

_RETURN = execute_python_turn(
    "Returning after the failure.", '"recovered"  # perdura-test: report returned'
)


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Only a test-selected signal name is inserted into the fixed print-and-self-signal program; no package manager is invoked.",
)
def _dies_by(signal_name: str) -> ExecutePythonTurn:
    return execute_python_turn(
        "Printing, then ending this process.",
        f"""import os, signal, sys
print("{_PRINTED_BEFORE_THE_SIGNAL}")
sys.stdout.flush()
if signal.{signal_name} == signal.SIGQUIT:
    # Noninteractive launchers may inherit SIGQUIT ignored from their shell.
    signal.signal(signal.SIGQUIT, signal.SIG_DFL)
os.kill(os.getpid(), signal.{signal_name})""",
    )


# The same code every CodeRun, so a repeated death is a repeated observation: the
# signal is chosen by how many deaths the working directory has already seen.
_DIES_BY_THE_NEXT_SIGNAL = execute_python_turn(
    "Printing, then ending this process.",
    """import os, signal, sys
order = [signal.SIGKILL, signal.SIGTERM, signal.SIGABRT, signal.SIGQUIT]
seen = len(open("deaths").read()) if os.path.exists("deaths") else 0
with open("deaths", "a") as marker:
    marker.write("x")
print("printed-before-the-signal")
sys.stdout.flush()
chosen = order[seen % len(order)]
if chosen == signal.SIGQUIT:
    signal.signal(signal.SIGQUIT, signal.SIG_DFL)
os.kill(os.getpid(), chosen)""",
)


def _code_runs(run: RecordedRun) -> tuple[CodeRunSettlement, ...]:
    """The Context's CodeRun settlements in submission order."""

    return tuple(
        settlement
        for record in run.state.code_runs
        if (settlement := run.state.code_run_end(record.code_run_id)) is not None
    )


def _request_after(run: RecordedRun, settlement: CodeRunSettlement) -> str:
    """The Provider request whose input is this CodeRun's settlement."""

    inputs = [
        json.dumps(payload["messages"][-1]["content"])
        for payload in run.inference.received_payloads
        if isinstance(payload, dict)
        and str(settlement.claim.code_run_id) in str(payload["messages"][-1]["content"])
    ]
    assert inputs, settlement
    return inputs[0]


@pytest.mark.anyio
async def test_a_dead_sandbox_states_its_signal(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A sandbox that kills itself interrupts its CodeRun and says how it died.

    The inference that reads the settlement is given that statement.
    """

    run = await run_and_record(
        tmp_path / "instance",
        monkeypatch,
        (_dies_by("SIGKILL"), _RETURN),
        task="end the sandbox process once",
    )

    assert run.result.status is RunOutcomeStatus.RETURNED, run.result.error
    died, recovered = _code_runs(run)
    assert died.outcome is CodeRunOutcome.INTERRUPTED, died
    assert signal.SIGKILL.name in died.detail, died.detail
    # The instance's paths are not the Agent's.
    assert str(run.store_root) not in died.detail, died.detail
    assert json.dumps(died.detail)[1:-1] in _request_after(run, died)
    assert recovered.outcome is CodeRunOutcome.SUCCEEDED, (
        recovered.detail,
        recovered.exception_type,
        recovered.stdout_tail,
    )
    # The Dashboard's error of the dead CodeRun says where; a live one has none.
    context_id = ContextId(run.result.context_id)
    async with open_test_http_client(run.store_root):
        errors = [
            (
                await read_test_context_step_detail(
                    run.store_root, context_id, item.step_id
                )
            ).error
            for item in await read_test_context_steps(run.store_root, context_id)
        ]
    assert [None if error is None else error.location for error in errors] == [
        SANDBOX_DEATH_STEP_ERROR_LOCATION,
        None,
    ], errors


@pytest.mark.anyio
async def test_deaths_by_different_signals_are_one_signature(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    signals = (signal.SIGKILL, signal.SIGTERM, signal.SIGABRT, signal.SIGQUIT)
    write_runtime_overlay(
        tmp_path / "instance", {"execution": {"max_code_runs_without_progress": 3}}
    )
    run = await run_and_record(
        tmp_path / "instance",
        monkeypatch,
        # The limit leaves the model only a reply.
        (*(_DIES_BY_THE_NEXT_SIGNAL,) * len(signals), "The sandbox keeps dying."),
        task="end the sandbox process four ways",
    )

    deaths = _code_runs(run)
    assert [item.outcome for item in deaths] == [CodeRunOutcome.INTERRUPTED] * len(
        signals
    ), deaths
    for death, each in zip(deaths, signals, strict=True):
        assert each.name in death.detail, (
            each,
            [(item.detail, item.stdout_tail) for item in deaths],
        )
    # Four statements, one observation: the first is new, and the third repeat
    # reached the no-progress limit, so the model was asked once more with no
    # code tool.
    assert [
        None if item.progress is None else item.progress.streak for item in deaths
    ] == [0, 1, 2, 3], deaths
    assert deaths[-1].progress_limited is True, deaths[-1]
    assert run.inference.request_count == len(signals) + 1
    assert not run.inference.received_payloads[-1].get("tools")


def _third_was_claimed(rows: RowReader) -> bool:
    records = rows.all(CODE_RUN_RECORD)
    return len(records) == 3 and all(item.claim_id is not None for item in records)


@pytest.mark.anyio
async def test_code_after_a_death_never_reaches_the_dead_process(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The next program arrives while the dead CodeRun still leaves.

    Its settlement is committed, so the model answers at once. The dead CodeRun
    leaves only after the next one is claimed.
    """

    open_process = ContextCodeRuntimeFactory.__call__
    held: list[CodeRunClaim] = []

    @asynccontextmanager
    async def open_held_process(
        self: ContextCodeRuntimeFactory,
        first_submission: CodeRunSubmission,
        *,
        file_policy: CurrentFilePolicy,
    ) -> AsyncIterator[ExecuteCodeRun]:
        contexts = self.runtime.contexts
        owner = first_submission.context_id
        async with open_process(
            self, first_submission, file_policy=file_policy
        ) as execute:
            run_code = type(execute).__call__

            async def leave_after_the_next_claim(
                runs: ExecuteCodeRun,
                submission: CodeRunSubmission,
                claim: CodeRunClaim,
                settle: SettleCodeRunCallback,
            ) -> CodeRunSettlement:
                settlement = await run_code(runs, submission, claim, settle)
                if settlement.outcome is CodeRunOutcome.INTERRUPTED and not held:
                    held.append(claim)
                    subscription = contexts.subscribe(owner)
                    try:
                        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                            while True:
                                if await contexts.read(owner, _third_was_claimed):
                                    break
                                await subscription.receive()
                    finally:
                        await subscription.aclose()
                return settlement

            with monkeypatch.context() as patch:
                patch.setattr(type(execute), "__call__", leave_after_the_next_claim)
                yield execute

    monkeypatch.setattr(ContextCodeRuntimeFactory, "__call__", open_held_process)
    run = await run_and_record(
        tmp_path / "instance",
        monkeypatch,
        (
            execute_python_turn(
                "Binding a value and marking this process.",
                "import sys\nkept = 'bound'\nsys.marked_before_the_death = True",
            ),
            _dies_by("SIGKILL"),
            execute_python_turn(
                "Reading the committed value in a fresh process.",
                "import sys\n"
                "[kept, hasattr(sys, 'marked_before_the_death')]"
                "  # perdura-test: report returned",
            ),
        ),
        task="continue in a fresh process",
    )

    assert held
    assert run.result.status is RunOutcomeStatus.RETURNED, run.result.error
    # The value came back from the store. A mark on the interpreter is stored
    # nowhere, so it would show here had this code reached the old process.
    assert run.result.output == ["bound", False]
    assert [item.outcome for item in _code_runs(run)] == [
        CodeRunOutcome.SUCCEEDED,
        CodeRunOutcome.INTERRUPTED,
        CodeRunOutcome.SUCCEEDED,
    ]
