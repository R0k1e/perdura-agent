"""The Runs and Steps a released build recorded become native records.

Each case upgrades a copy of one Instance of `released_step_work_1`, which a
v0.1.4 Host left stopped in one Step-era state, and reads what its retired
work becomes: an Inference per Run, a CodeRun and an archived CodeRun per
Step, a turn per model call, and the settlement of what the Host left open.
"""

from __future__ import annotations

import json
import shutil
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from helpers.aging_context import aging_definitions
from perdura.abi.execution.context_operations import ContextHostOperation
from perdura.abi.execution.run_name import RunNameSource
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.execution.syscall import (
    CodeRunOperationOrigin,
    OperationOutcome,
    OperationPhase,
    SyscallError,
)
from perdura.abi.notice.message import Message
from perdura.abi.notice.message_definition import MessageScope
from perdura.abi.notice.message_transform import MESSAGE_POSTED
from perdura.abi.plugin.provider import ProviderErrorCode, UsageMetrics
from perdura.app.code_run_facts import code_run_facts
from perdura.app.context_receipt_period import ReceiptPeriodFacts
from perdura.app.context_receipt_projection import opening_receipt_item
from perdura.app.receipt_buckets import ReceiptBuckets
from perdura.infra.persistence.instance.generation_upgrade_runner import (
    run_message_log_generation_upgrades,
)
from perdura.infra.persistence.message_log import released_upgrade
from perdura.infra.persistence.message_log.codec import (
    decode_stored_message,
    stored_row,
)
from perdura.infra.persistence.message_log.current_state_record import (
    read_current_state_on,
    read_current_state_partitions,
)
from perdura.infra.persistence.message_log.record_payload import (
    pack_record_payload,
    unpack_record_payload,
)
from perdura.infra.persistence.message_log.released_upgrade.retired import (
    write_retired,
)
from perdura.infra.persistence.message_log.released_upgrade.retired_work import (
    convert_retired_work,
    model_call_turn,
)
from perdura.infra.persistence.message_log.released_upgrade.workspace_delegations import (
    delegate_open_hand_offs,
)
from perdura.kernel.context.archived_code_run import ArchivedCodeRunStatus
from perdura.kernel.context.carried_steps import carried_sections, steps_to_carry
from perdura.kernel.context.change import CONTEXT_CHANGED
from perdura.kernel.context.code_run_state import InferencePhase, InferenceTurnRecord
from perdura.kernel.context.current_state import (
    CONTEXT_HISTORY_PARTITIONS,
    assemble_context_state,
    assemble_current_context_state,
)
from perdura.kernel.context.delegation import WORK_DELEGATED
from perdura.kernel.context.inference_admission import (
    INFERENCE_TERMINATED,
    InferenceTerminated,
)
from perdura.kernel.context.partitions.legacy_execution import CONTEXT_RUN_NAME
from perdura.kernel.context.state import ContextState, CurrentContextState
from perdura.kernel.context.work.messages import WORK_CREATED, WORK_STARTED
from perdura.kernel.execution.conversation_model import previous_conversation_model
from perdura.kernel.execution.usage import job_spend, recorded_requests, turn_calls
from perdura.kernel.legacy.steps import retained_steps
from perdura.kernel.messaging.actor_current_state import KIND_BAND_BITS
from perdura.kernel.messaging.actor_state_partitions import CONTEXT_STATE_PARTITIONS
from perdura.kernel.operation.records import NativeOperationRecord
from perdura.kernel.run.display_name import inference_displays
from perdura.kernel.run.models import RunNameEntry
from perdura.kernel.run.name_record import RunNameRecord
from perdura.kernel.syscall.messages import SYSCALL_CANCELLED, SYSCALL_OUTCOME_UNKNOWN
from perdura.primitive.identities import InferenceAddress, OccurredAt, RunId

pytestmark = [
    pytest.mark.anyio,
    pytest.mark.no_dashboard_release_input,
    pytest.mark.contract_family("runtime.storage"),
]

_RELEASED = Path(__file__).parents[3] / "fixtures/persisted/released_step_work_1"
_SCENARIOS = sorted(path.name for path in _RELEASED.iterdir() if path.is_dir())
# How 0.1.4 ended a Run at restart by the Step it left open, after one call.
_STOPPED = (
    "This Step stopped after 1 recorded operation(s); "
    "whether its later code ran or took effect is unknown"
)
_ENDED_RUN_PHASES = {
    RunPhase.SUCCEEDED,
    RunPhase.FAILED,
    RunPhase.CANCELLED,
    RunPhase.PAUSED,
    RunPhase.WAITING,
}
_SETTLEMENT_NAMES = {
    INFERENCE_TERMINATED,
    SYSCALL_CANCELLED,
    SYSCALL_OUTCOME_UNKNOWN,
}
# The facts of a delegation an open released hand-off becomes.
_HAND_OFF_NAMES = {
    WORK_DELEGATED,
    WORK_CREATED,
    WORK_STARTED,
    CONTEXT_CHANGED,
    MESSAGE_POSTED,
}

# How the Host that stopped left each scenario's Inferences, once settled. A
# Run with a restart left stays queued and goes on, as a restart of the
# release went on with it; `killed_last` had none left.
_ENDED = {
    "awaiting_approval": {InferencePhase.QUEUED},
    "card_held": {InferencePhase.SUCCEEDED},
    "child_published": {InferencePhase.QUEUED, InferencePhase.SUCCEEDED},
    "child_unpublished": {InferencePhase.QUEUED, InferencePhase.SUCCEEDED},
    "children_told": {InferencePhase.SUCCEEDED},
    "delegated": {InferencePhase.SUCCEEDED},
    "goal_revised": {InferencePhase.QUEUED},
    "idle_maintenance": {InferencePhase.SUCCEEDED, InferencePhase.FAILED},
    "instance_settings": set(),
    "killed_cancel": {InferencePhase.CANCELLED},
    "killed_effect": {InferencePhase.QUEUED},
    "killed_last": {InferencePhase.FAILED},
    "killed_pause": {InferencePhase.PAUSED},
    "killed_python": {InferencePhase.QUEUED},
    "model_never_answered": {InferencePhase.QUEUED},
    "namespace_kinds": {InferencePhase.SUCCEEDED},
    "retired_subscriptions": {InferencePhase.SUCCEEDED},
    "stopped_between_steps": {InferencePhase.QUEUED},
    "three_steps": {InferencePhase.SUCCEEDED},
    "two_steps": {InferencePhase.SUCCEEDED},
    "work_fact_before_receipt": {InferencePhase.QUEUED},
}


async def _upgraded(tmp_path: Path, scenario: str) -> tuple[Path, ...]:
    return await _upgraded_from(tmp_path, _RELEASED / scenario)


async def _upgraded_from(tmp_path: Path, released: Path) -> tuple[Path, ...]:
    root = tmp_path / "instance"
    shutil.copytree(released / "instance", root)
    contexts = tuple(sorted((root / "contexts").glob("*/domain.db")))
    await run_message_log_generation_upgrades(
        root, (root / "_instance/db/domain.db", *contexts)
    )
    return contexts


async def _unconverted(
    tmp_path: Path, scenario: str, monkeypatch: pytest.MonkeyPatch
) -> tuple[Path, ...]:
    """The upgrade without the conversion: Runs and Steps as the build left them."""

    with monkeypatch.context() as patch:
        patch.setattr(
            released_upgrade,
            "RELEASED_UPGRADE_TRANSFORMS",
            tuple(
                transform
                for transform in released_upgrade.RELEASED_UPGRADE_TRANSFORMS
                # The hand-offs become delegations from the converted work.
                if transform not in (convert_retired_work, delegate_open_hand_offs)
            ),
        )
        return await _upgraded(tmp_path, scenario)


def _state(store: Path) -> ContextState:
    return assemble_context_state(
        read_current_state_partitions(
            store, scope=MessageScope.CONTEXT, partitions=CONTEXT_STATE_PARTITIONS
        )
    )


def _log(store: Path) -> list[tuple[object, ...]]:
    with sqlite3.connect(f"file:{store}?immutable=1", uri=True) as connection:
        return connection.execute("SELECT * FROM message_log ORDER BY seq").fetchall()


def _appended(store: Path, source: Path) -> tuple[Message, ...]:
    """The Messages the upgrade appended after the rows the source holds."""

    rows = _log(store)
    before = _log(source)
    assert rows[: len(before)] == before
    definitions = aging_definitions()
    return tuple(
        decode_stored_message(
            stored_row(row, path=store, scope=MessageScope.CONTEXT),
            path=store,
            scope=MessageScope.CONTEXT,
            definitions=definitions,
        )
        for row in rows[len(before) :]
    )


@pytest.mark.parametrize("scenario", _SCENARIOS)
async def test_retired_work_keeps_every_step_call_and_cost(
    tmp_path: Path, scenario: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    sources = await _unconverted(tmp_path / "source", scenario, monkeypatch)
    stores = await _upgraded(tmp_path / "upgraded", scenario)
    for source, store in zip(sources, stores, strict=True):
        before, after = _state(source), _state(store)
        steps = retained_steps(before)

        assert (after.runs, after.steps) == ((), ())
        assert [record.code_run_id for record in after.code_runs.records] == [
            step.step_id for step in steps
        ]
        assert [record.seq for record in after.code_runs.records] == [
            int(step.seq) for step in steps
        ]
        assert [item.code_run_id for item in after.archived_code_runs] == [
            step.step_id for step in steps
        ]
        assert [
            admission.origin.run_id for admission in after.code_runs.admissions
        ] == [run.invocation.run_id for run in before.runs]
        # A Run that asked no model keeps its own start, as its list showed it.
        asked = {turn.run_id for turn in after.code_runs.turns}
        for run, admission in zip(before.runs, after.code_runs.admissions, strict=True):
            assert admission.released_started_at == (
                None if run.invocation.run_id in asked else run.started_at
            )
        # A CodeRun counts the time its code ran, not its model call.
        for step, record in zip(steps, after.code_runs.records, strict=True):
            execution = step.execution
            if step.terminal is not None and execution is not None:
                assert execution.execution_ms is not None
                assert record.settled_at is not None
                assert record.started_at is not None
                assert record.settled_at - record.started_at == pytest.approx(
                    execution.execution_ms / 1000, abs=1e-3
                )
        answered = {turn.code_run_id for turn in after.code_runs.turns}
        assert all(
            item.code
            for item in after.archived_code_runs
            if item.code_run_id in answered
        )
        # Every provider call, its tokens, cost and failures, as each usage
        # output sums them: the Steps' model calls before, their turns after.
        assert job_spend(after) == job_spend(before)
        assert not any(
            operation.request.name == "model.infer"
            for operation in after.operations.operations
        )
        # Every call ended, but a workspace that still works records its own.
        assert all(
            operation.outcome is not None
            or operation.request.name == ContextHostOperation.OPEN.value
            for operation in after.operations.operations
            if isinstance(operation.origin, CodeRunOperationOrigin)
        )


@pytest.mark.parametrize("scenario", _SCENARIOS)
async def test_what_a_stopped_host_left_open_is_settled_as_it_would_be(
    tmp_path: Path, scenario: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    sources = await _unconverted(tmp_path / "source", scenario, monkeypatch)
    stores = await _upgraded(tmp_path / "upgraded", scenario)
    ended: set[InferencePhase] = set()
    for source, store in zip(sources, stores, strict=True):
        state = _state(store)
        # What the upgrade appended besides the delegations of open hand-offs.
        delegated = {
            message.meta.id
            for message in _appended(store, source)
            if message.meta.name in _HAND_OFF_NAMES
        }
        appended = {
            message.meta.id: message
            for message in _appended(store, source)
            if message.meta.id not in delegated
        }
        logged = {str(row[6]) for row in _log(source)}
        open_runs = {
            str(run.invocation.run_id)
            for run in _state(source).runs
            if run.phase not in _ENDED_RUN_PHASES
        }
        for admission in state.code_runs.admissions:
            lifecycle = admission.lifecycle
            assert lifecycle is not None
            ended.add(lifecycle.phase)
            if lifecycle.phase is InferencePhase.QUEUED:
                # A Run with a restart left goes on, as after a native stop.
                assert str(admission.origin.run_id) in open_runs
                assert lifecycle.terminal_message_id is None
                continue
            terminal = lifecycle.terminal_message_id
            if str(admission.origin.run_id) in open_runs:
                # Open work ends with the fact recovery at open would write.
                message = appended[terminal]
                assert isinstance(message.data, InferenceTerminated)
                assert message.data.phase is lifecycle.phase
                if lifecycle.phase is InferencePhase.FAILED:
                    assert message.data.failure is not None
                    assert message.data.failure.developer.summary == _STOPPED
            else:
                # Work that ended points to the Message that states its end.
                assert str(terminal) in logged
        assert all(
            message.meta.name in _SETTLEMENT_NAMES for message in appended.values()
        )
        open_operations = [
            operation
            for operation in _state(source).current_operations.operations
            if operation.phase is not OperationPhase.SETTLED
        ]
        # A store whose work had all ended gains no row.
        if not open_runs and not open_operations:
            assert not appended
        for record, archived in zip(
            state.code_runs.records, state.archived_code_runs, strict=True
        ):
            assert record.settled_at is not None
            if archived.status is ArchivedCodeRunStatus.INTERRUPTED:
                assert str(record.settled_message_id) in {*logged, *map(str, appended)}
        # The appended facts wake nothing: no input arrives for them. A Run
        # that goes on or waits to resume keeps its own input.
        held = {
            str(admission.origin.operation_id)
            for admission in state.code_runs.admissions
            if admission.lifecycle is not None
            and admission.lifecycle.phase
            in {InferencePhase.QUEUED, InferencePhase.PAUSED}
        }
        assert {
            entry.message_id
            for entry in state.inbox.entries
            if entry.message_id not in delegated
            and (entry.claimed_by is None or entry.claimed_by.consumer_id not in held)
        } <= {entry.message_id for entry in _state(source).inbox.entries}
    assert ended == _ENDED[scenario]


async def test_an_idle_maintenance_round_the_host_stopped_ends(
    tmp_path: Path,
) -> None:
    # The released build never restarted an idle Maintenance round.
    stores = await _upgraded(tmp_path, "idle_maintenance")
    admissions = [
        admission
        for store in stores
        for admission in _state(store).code_runs.admissions
    ]
    (round_,) = (admission for admission in admissions if admission.maintenance)
    assert round_.lifecycle is not None
    assert round_.lifecycle.phase is InferencePhase.FAILED
    assert len(admissions) == 2


async def test_a_model_call_states_each_failed_provider_call_first(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (store,) = await _unconverted(tmp_path, "three_steps", monkeypatch)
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
async def test_each_record_keeps_its_place_after_dropped_ones(
    tmp_path: Path, scenario: str
) -> None:
    # The current reader plans writes by each record's place in its kind's
    # band, so a record the upgrade drops leaves no gap behind it.
    for store in await _upgraded(tmp_path, scenario):
        with closing(
            sqlite3.connect(f"file:{store}?immutable=1", uri=True)
        ) as connection:
            bands: dict[tuple[str, int], list[int]] = {}
            for partition, ordinal in connection.execute(
                "SELECT partition, ordinal FROM actor_state_record "
                "ORDER BY partition, ordinal"
            ):
                band = ordinal >> KIND_BAND_BITS
                bands.setdefault((partition, band), []).append(
                    ordinal - (band << KIND_BAND_BITS)
                )
        assert {
            key: places
            for key, places in bands.items()
            if places != list(range(len(places)))
        } == {}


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
    # The archive, the turns and the facts that settle what the Host left
    # open are read from the source alone, so a repeat writes them again.
    for first, repeated in zip(once, again, strict=True):
        assert _stored(repeated) == _stored(first)


async def test_the_first_inference_carries_what_each_step_did(tmp_path: Path) -> None:
    (store,) = await _upgraded(tmp_path, "three_steps")
    state = _state(store)

    through = steps_to_carry(state)
    assert through == 3
    sections = carried_sections(state, through)

    shown = [entry.text for entry in sections.tail if entry.kind != "message"]
    assert shown == [
        "Step 0 \"Add up.\"\ntotal = 6 * 7\nprint('the total is', total)",
        "Step 0 succeeded\nstdout:\nthe total is 42\n",
        "Step 1 \"Open the ledger.\"\nraise ValueError('the ledger is locked')",
        "Step 1 failed\nLine 1: raise ValueError('the ledger is locked')\n"
        "ValueError: the ledger is locked",
        'Step 2 "Report."\nawait me.dashboard.send("Reported.")\nreturn',
        "Step 2 succeeded\nvalue: None\noperation user_channel.send: succeeded",
    ]
    assert sections.head.carried_steps == through
    carried = state.model_copy(update={"context_sections": sections})
    assert steps_to_carry(carried) is None


def _compact_history(store: Path, *, through: int, text: str) -> None:
    """Have the released conversation summarize its Steps up to ``through``."""

    with closing(sqlite3.connect(store)) as connection, connection:
        (payload,) = connection.execute(
            "SELECT payload_json FROM actor_state_record "
            "WHERE partition = 'context.conversation' AND record_key = 'lineage'"
        ).fetchone()
        lineage = json.loads(unpack_record_payload(payload))
        lineage["code_history"] |= {
            "compacted_text": text,
            "compacted_until_step_index": through,
            "compacted_prefix_mode": "retained_turns_summary",
        }
        connection.execute(
            "UPDATE actor_state_record SET payload_json = ? "
            "WHERE partition = 'context.conversation' AND record_key = 'lineage'",
            (pack_record_payload(json.dumps(lineage)),),
        )


async def test_a_summary_of_earlier_steps_stays_in_the_work_history(
    tmp_path: Path,
) -> None:
    root = tmp_path / "released"
    shutil.copytree(_RELEASED / "three_steps", root)
    (released,) = (root / "instance/contexts").glob("*/domain.db")
    _compact_history(released, through=1, text="It added up and found it locked.")
    (store,) = await _upgraded_from(tmp_path, root)
    state = _state(store)

    sections = carried_sections(state, 3)

    (summary,) = sections.history
    assert summary.text == "Steps 0 to 1, summarized:\nIt added up and found it locked."
    assert summary.sources == tuple(
        str(record.code_run_id) for record in state.code_runs.records[:2]
    )
    assert [
        entry.text.split("\n")[0] for entry in sections.tail if entry.kind != "message"
    ] == [
        'Step 2 "Report."',
        "Step 2 succeeded",
    ]


def _name_its_run(store: Path) -> str:
    """Record the name a released build's naming call gave the store's Run."""

    with closing(sqlite3.connect(store)) as connection, connection:
        ((payload,),) = connection.execute(
            "SELECT payload_json FROM actor_state_record "
            "WHERE partition = 'context.execution'"
        ).fetchall()
        run_id = RunId(
            json.loads(unpack_record_payload(payload))["invocation"]["run_id"]
        )
        connection.execute(
            "DELETE FROM actor_state_partition WHERE partition = 'context.run_name'"
        )
        write_retired(
            connection,
            CONTEXT_RUN_NAME,
            (
                (
                    str(run_id),
                    RunNameEntry(
                        run_id=run_id,
                        record=RunNameRecord(
                            name="Add up the ledger",
                            source=RunNameSource.AUTO,
                            model_id="scripted-model",
                            usage=UsageMetrics(input_tokens=120, output_tokens=7),
                        ),
                    ),
                    0,
                ),
            ),
        )
    return str(run_id)


async def test_a_run_name_and_its_cost_stay_with_the_inference(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "released"
    shutil.copytree(_RELEASED / "three_steps", root)
    (released,) = (root / "instance/contexts").glob("*/domain.db")
    run_id = _name_its_run(released)
    with monkeypatch.context() as patch:
        patch.setattr(
            released_upgrade,
            "RELEASED_UPGRADE_TRANSFORMS",
            tuple(
                transform
                for transform in released_upgrade.RELEASED_UPGRADE_TRANSFORMS
                if transform is not convert_retired_work
            ),
        )
        (unconverted,) = await _upgraded_from(tmp_path / "before", root)
    (store,) = await _upgraded_from(tmp_path / "after", root)

    (admission,) = _state(store).code_runs.admissions
    assert admission.origin.run_id == run_id
    assert admission.name is not None
    assert admission.name.name == "Add up the ledger"
    # The unconverted store reads its name through no Inference: what the
    # converted one spends more is the naming call.
    spent, before = job_spend(_state(store)).usage, job_spend(_state(unconverted)).usage
    assert spent.input_tokens == (before.input_tokens or 0) + 120
    assert spent.output_tokens == (before.output_tokens or 0) + 7


async def test_every_reader_finds_the_name_of_a_released_run(tmp_path: Path) -> None:
    root = tmp_path / "released"
    shutil.copytree(_RELEASED / "three_steps", root)
    (released,) = (root / "instance/contexts").glob("*/domain.db")
    named = InferenceAddress(_name_its_run(released))
    (store,) = await _upgraded_from(tmp_path / "after", root)
    state = _state(store)
    (admission,) = state.code_runs.admissions
    assert admission.lifecycle is not None
    assert admission.lifecycle.settled_at is not None
    assert admission.name is not None
    ended = float(admission.lifecycle.settled_at)

    ((_, display),) = inference_displays(state)
    assert display.name == "Add up the ledger"
    assert display.recorded == admission.name

    # The naming call counts once, when the work it named ended.
    assert ReceiptPeriodFacts.from_state(
        state, ReceiptBuckets.from_state(state)
    ).named_runs == ((named, ended, admission.name),)
    calls = [
        (request.inference_id, request.completed_at, call.usage)
        for request in recorded_requests(state, named)
        for call in request.calls
        if call.model_id == "scripted-model"
    ]
    assert calls == [(named, ended, admission.name.usage)]


async def test_a_released_turn_that_names_no_model_leaves_it_unknown(
    tmp_path: Path,
) -> None:
    """The next prompt asks which model the last turn ran on."""

    (store,) = await _upgraded(tmp_path, "three_steps")
    state = _state(store)
    assert previous_conversation_model(state) == "fake-model"

    *earlier, last = state.code_runs.turns
    unnamed = state.model_copy(
        update={
            "code_runs": state.code_runs.model_copy(
                update={"turns": (*earlier, last.model_copy(update={"model_id": None}))}
            )
        }
    )
    assert previous_conversation_model(unnamed) is None


def _current(store: Path) -> CurrentContextState:
    """The state a Context opens with: reading a history field raises."""

    with closing(sqlite3.connect(store)) as connection:
        return assemble_current_context_state(
            read_current_state_on(
                connection,
                path=store,
                scope=MessageScope.CONTEXT,
                omitted_partitions=CONTEXT_HISTORY_PARTITIONS,
            )
        )


async def test_the_upgraded_workspace_is_read_through_its_code_runs_only(
    tmp_path: Path,
) -> None:
    stores = await _upgraded_from(tmp_path, _RELEASED / "work_fact_before_receipt")
    (store,) = (store for store in stores if _state(store).work.items)
    current = _current(store)

    # Neither read reaches the history, which a current state does not hold.
    records = _state(store).code_runs.records
    assert current.code_runs.records == records
    assert [fact.code_run_id for fact in code_run_facts(current)] == [
        str(record.code_run_id) for record in records
    ]
    # The Task the workspace opened with created its one item, so the
    # receipt carries that item.
    (item,) = current.work.items
    assert (
        await opening_receipt_item(
            current,
            opening_words=(),
            opened_at=OccurredAt(1.0),
            instructions_revised=False,
            agent_opened=False,
        )
        == item.work_item_id
    )
