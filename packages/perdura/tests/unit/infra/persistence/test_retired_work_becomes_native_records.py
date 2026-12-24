"""The Runs and Steps a released build recorded become native records.

Each case upgrades a copy of one Instance of `released_step_work_1`, which a
v0.1.4 Host left stopped in one Step-era state, and reads what its retired
work becomes: an Inference per Run, a CodeRun and an archived CodeRun per
Step, a turn per model call, and the settlement of what the Host left open.
"""

from __future__ import annotations

import shutil
import sqlite3
from pathlib import Path

import pytest
from perdura.abi.execution.syscall import (
    CodeRunOperationOrigin,
    OperationOutcome,
    SyscallError,
)
from perdura.abi.notice.message_definition import MessageScope
from perdura.abi.plugin.provider import ProviderErrorCode, UsageMetrics
from perdura.infra.persistence.instance.generation_upgrade_runner import (
    run_message_log_generation_upgrades,
)
from perdura.infra.persistence.message_log import released_upgrade
from perdura.infra.persistence.message_log.current_state_record import (
    read_current_state_partitions,
)
from perdura.infra.persistence.message_log.released_upgrade.retired_work import (
    RetiredWork,
    model_call_turn,
    read_retired_work,
)
from perdura.kernel.context.archived_code_run import ArchivedCodeRunStatus
from perdura.kernel.context.code_run_state import InferencePhase, InferenceTurnRecord
from perdura.kernel.context.current_state import assemble_context_state
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.usage import (
    ModelCall,
    job_spend,
    spend_of,
    turn_calls,
)
from perdura.kernel.legacy.runs import run_names
from perdura.kernel.legacy.steps import retained_steps
from perdura.kernel.messaging.actor_state_partitions import CONTEXT_STATE_PARTITIONS
from perdura.kernel.operation.records import NativeOperationRecord

pytestmark = [
    pytest.mark.anyio,
    pytest.mark.no_dashboard_release_input,
    pytest.mark.contract_family("runtime.storage"),
]

_RELEASED = Path(__file__).parents[3] / "fixtures/persisted/released_step_work_1"
_SCENARIOS = sorted(path.name for path in _RELEASED.iterdir() if path.is_dir())
_STOPPED = "Execution stopped before it finished"

# How the Host that stopped left each scenario's Inferences, once settled.
_ENDED = {
    "awaiting_approval": {InferencePhase.FAILED},
    "delegated": {InferencePhase.SUCCEEDED},
    "killed_cancel": {InferencePhase.CANCELLED},
    "killed_effect": {InferencePhase.FAILED},
    "killed_last": {InferencePhase.FAILED},
    "killed_pause": {InferencePhase.PAUSED},
    "killed_python": {InferencePhase.FAILED},
    "model_never_answered": {InferencePhase.FAILED},
    "stopped_between_steps": {InferencePhase.FAILED},
    "three_steps": {InferencePhase.SUCCEEDED},
    "two_steps": {InferencePhase.SUCCEEDED},
    "work_fact_before_receipt": {InferencePhase.FAILED},
}


async def _upgraded(tmp_path: Path, scenario: str) -> tuple[Path, ...]:
    root = tmp_path / "instance"
    shutil.copytree(_RELEASED / scenario / "instance", root)
    contexts = tuple(sorted((root / "contexts").glob("*/domain.db")))
    await run_message_log_generation_upgrades(
        root, (root / "_instance/db/domain.db", *contexts)
    )
    return contexts


def _state(store: Path) -> ContextState:
    return assemble_context_state(
        read_current_state_partitions(
            store, scope=MessageScope.CONTEXT, partitions=CONTEXT_STATE_PARTITIONS
        )
    )


def _work(store: Path) -> RetiredWork:
    """The Context's retired work; one that never ran has none to convert."""

    with sqlite3.connect(f"file:{store}?immutable=1", uri=True) as connection:
        work = read_retired_work(connection)
    return work or RetiredWork(
        admissions=(),
        records=(),
        archive=(),
        turns=(),
        operations={},
        removed_operations=frozenset(),
    )


@pytest.mark.parametrize("scenario", _SCENARIOS)
async def test_retired_work_keeps_every_step_call_and_cost(
    tmp_path: Path, scenario: str
) -> None:
    for store in await _upgraded(tmp_path, scenario):
        state = _state(store)
        work = _work(store)
        turns = work.turns
        steps = retained_steps(state)

        assert [record.seq for record in work.records] == sorted(
            int(step.seq) for step in steps
        )
        assert [item.code_run_id for item in work.archive] == [
            record.code_run_id for record in work.records
        ]
        answered = {turn.code_run_id for turn in turns}
        assert all(item.code for item in work.archive if item.code_run_id in answered)
        # Every provider call, its tokens, cost and failures, as each usage
        # output sums them: the Steps' requests before, their turns after.
        after = spend_of(
            (
                *(call for turn in turns for call in turn_calls(turn)),
                *(call for turn in state.code_runs.turns for call in turn_calls(turn)),
                *(
                    ModelCall(model_id=entry.record.model_id, usage=entry.record.usage)
                    for entry in run_names(state)
                ),
            )
        )
        assert after == job_spend(state)
        kept = tuple(
            operation
            for operations in work.operations.values()
            for operation in operations
        )
        assert not {str(operation.operation_id) for operation in kept} & (
            work.removed_operations
        )
        assert all(
            operation.outcome is not None
            for operation in kept
            if isinstance(operation.origin, CodeRunOperationOrigin)
        )


@pytest.mark.parametrize("scenario", _SCENARIOS)
async def test_what_a_stopped_host_left_open_is_settled_as_it_would_be(
    tmp_path: Path, scenario: str
) -> None:
    ended: set[InferencePhase] = set()
    for store in await _upgraded(tmp_path, scenario):
        work = _work(store)
        committed = {
            message.meta.id: message
            for _command, messages in work.settlements
            for message in messages
        }
        settled_by = {}
        for admission in work.admissions:
            lifecycle = admission.lifecycle
            assert lifecycle is not None
            ended.add(lifecycle.phase)
            if lifecycle.terminal_message_id in committed:
                settled_by[str(admission.origin.run_id)] = lifecycle.terminal_message_id
                if lifecycle.phase is InferencePhase.FAILED:
                    assert lifecycle.failure is not None
                    assert lifecycle.failure.developer.summary == _STOPPED
        for record, archived in zip(work.records, work.archive, strict=True):
            if archived.status is ArchivedCodeRunStatus.INTERRUPTED:
                assert record.settled_message_id == settled_by.get(str(record.run_id))
            assert record.settled_at is not None
    assert ended == _ENDED[scenario]


async def test_a_model_call_states_each_failed_provider_call_first(
    tmp_path: Path,
) -> None:
    (store,) = await _upgraded(tmp_path, "three_steps")
    call = next(
        operation
        for operation in _state(store).operations.operations
        if operation.request.name == "model.infer"
        and operation.outcome is OperationOutcome.SUCCEEDED
    )
    assert isinstance(call, NativeOperationRecord)
    assert call.result is not None and isinstance(call.result.value, dict)
    spent = {"input_tokens": 3, "output_tokens": 0, "total_tokens": 3}
    retried = call.model_copy(
        update={
            "result": call.result.model_copy(
                update={
                    "value": {
                        **call.result.value,
                        "prior_attempts": [
                            {"code": "rate_limited", "usage": spent},
                            {"code": "timeout", "usage": None},
                        ],
                    }
                }
            )
        }
    )
    failed = call.model_copy(
        update={
            "outcome": OperationOutcome.FAILED,
            "result": None,
            "error": SyscallError.model_validate(
                {
                    "category": "external",
                    "code": "transport_failed",
                    "developer": {"summary": "the provider closed the connection"},
                    "agent_sentence": "The model call failed.",
                    "details": {},
                    "provider_called": True,
                    "usage": spent,
                    "prior_attempts": [{"code": "rate_limited", "usage": None}],
                }
            ),
        }
    )
    unnamed = failed.model_copy(
        update={
            "error": failed.error.model_copy(update={"code": "provider.refused"})
            if failed.error is not None
            else None
        }
    )

    def turn(operation: NativeOperationRecord) -> InferenceTurnRecord:
        result = model_call_turn(
            operation,
            code_run_id="code-run",
            run_id="run",
            inference_id="inference",
            model_id="fake-model",
            seq=0,
            turn=0,
        )
        assert result is not None
        return result

    answered = turn(retried)
    assert answered.usages[:2] == (UsageMetrics.model_validate(spent), None)
    assert answered.failure_codes == (
        ProviderErrorCode.RATE_LIMITED,
        ProviderErrorCode.TIMEOUT,
    )
    refused = turn(failed)
    assert refused.finish_reason == "error"
    assert refused.failure_codes == (
        ProviderErrorCode.RATE_LIMITED,
        ProviderErrorCode.TRANSPORT_FAILED,
    )
    assert refused.usages == (None, UsageMetrics.model_validate(spent))
    assert turn(unnamed).failure_codes == ()
    # Every usage output reads each call failed, with its reason when known.
    assert [
        (call.failed, call.reason)
        for result in (answered, refused, turn(unnamed))
        for call in turn_calls(result)
    ] == [
        (True, ProviderErrorCode.RATE_LIMITED),
        (True, ProviderErrorCode.TIMEOUT),
        (False, None),
        (True, ProviderErrorCode.RATE_LIMITED),
        (True, ProviderErrorCode.TRANSPORT_FAILED),
        (True, None),
        (True, None),
    ]


def _stored(store: Path) -> tuple[list[tuple[object, ...]], list[tuple[object, ...]]]:
    with sqlite3.connect(f"file:{store}?immutable=1", uri=True) as connection:
        records = connection.execute(
            "SELECT partition, record_key, payload_json FROM actor_state_record "
            "ORDER BY partition, record_key"
        ).fetchall()
        log = connection.execute("SELECT * FROM message_log ORDER BY seq").fetchall()
    return records, log


@pytest.mark.parametrize("scenario", _SCENARIOS)
async def test_an_interrupted_upgrade_repeated_writes_the_same_records(
    tmp_path: Path, scenario: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    once = await _upgraded(tmp_path / "once", scenario)

    def interrupted(connection: sqlite3.Connection) -> None:
        raise RuntimeError("The Host stopped during the upgrade")

    # Every transform runs, and the step stops before it seals the copy.
    monkeypatch.setattr(
        released_upgrade,
        "RELEASED_UPGRADE_TRANSFORMS",
        (*released_upgrade.RELEASED_UPGRADE_TRANSFORMS[:-1], interrupted),
    )
    with pytest.raises(RuntimeError, match="stopped during the upgrade"):
        await _upgraded(tmp_path / "again", scenario)
    monkeypatch.undo()
    again = tuple(sorted((tmp_path / "again/instance/contexts").glob("*/domain.db")))
    await run_message_log_generation_upgrades(
        tmp_path / "again/instance",
        (tmp_path / "again/instance/_instance/db/domain.db", *again),
    )

    assert [store.relative_to(tmp_path / "again") for store in again] == [
        store.relative_to(tmp_path / "once") for store in once
    ]
    for first, repeated in zip(once, again, strict=True):
        assert _stored(repeated) == _stored(first)
        # The archive, the turns and the settlement of what the Host left
        # open are read from the store alone, so a repeat reads them again.
        assert _work(repeated) == _work(first)
