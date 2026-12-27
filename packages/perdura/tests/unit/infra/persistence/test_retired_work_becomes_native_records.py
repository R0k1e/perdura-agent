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
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from helpers.context_definitions import context_message_registry
from helpers.context_view import ContextView
from perdura.abi.execution.context_operation_names import ContextHostOperation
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
from perdura.app.code_run_facts import code_run_figures
from perdura.app.context_receipt_period import ReceiptPeriodFacts
from perdura.app.receipt_rows import ReceiptGround, opening_item
from perdura.infra.diagnostics.message_log_access import (
    SqliteDiagnosticsMessageLogReader,
)
from perdura.infra.persistence.instance.generation_upgrade_runner import (
    run_message_log_generation_upgrades,
)
from perdura.infra.persistence.message_log import released_upgrade
from perdura.infra.persistence.message_log.codec import (
    decode_stored_message,
    stored_row,
)
from perdura.infra.persistence.message_log.record_payload import (
    pack_record_payload,
    unpack_record_payload,
)
from perdura.infra.persistence.message_log.released_upgrade.retired import (
    write_retired,
)
from perdura.infra.persistence.message_log.released_upgrade.retired_work import (
    model_call_turn,
)
from perdura.infra.persistence.message_log.retired_partitions import RetiredPartition
from perdura.kernel.context.archived_code_run import ArchivedCodeRunStatus
from perdura.kernel.context.change import CONTEXT_CHANGED
from perdura.kernel.context.code_run_state import InferencePhase, InferenceTurnRecord
from perdura.kernel.context.context_sections import ContextEntry, ContextSegment
from perdura.kernel.context.delegation import WORK_DELEGATED
from perdura.kernel.context.inference_admission import (
    INFERENCE_TERMINATED,
    InferenceTerminated,
)
from perdura.kernel.context.request_rows import recorded_requests
from perdura.kernel.context.rows import INPUT
from perdura.kernel.context.section_rows import read_sections
from perdura.kernel.context.work.messages import WORK_CREATED, WORK_STARTED
from perdura.kernel.execution.usage import (
    ModelPrices,
    turn_calls,
)
from perdura.kernel.operation.records import NativeOperationRecord
from perdura.kernel.run.display_name import inference_display
from perdura.kernel.run.name_record import RunNameRecord
from perdura.kernel.syscall.messages import SYSCALL_CANCELLED, SYSCALL_OUTCOME_UNKNOWN
from perdura.primitive.identities import InferenceAddress, OccurredAt, RunId
from pydantic import BaseModel

pytestmark = [pytest.mark.anyio, pytest.mark.no_dashboard_release_input]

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


@dataclass(frozen=True)
class _Released:
    """The Runs, Steps and calls of a store as the released build wrote them."""

    runs: tuple[dict[str, Any], ...]
    steps: tuple[dict[str, Any], ...]
    calls: tuple[dict[str, Any], ...]

    @classmethod
    def of(cls, store: Path) -> _Released:
        with closing(
            sqlite3.connect(f"file:{store}?immutable=1", uri=True)
        ) as connection:

            def records(partition: str) -> tuple[dict[str, Any], ...]:
                return tuple(
                    json.loads(unpack_record_payload(payload))
                    for (payload,) in connection.execute(
                        "SELECT payload_json FROM actor_state_record "
                        "WHERE partition = ? ORDER BY ordinal",
                        (partition,),
                    )
                )

            return cls(
                runs=records("context.execution"),
                steps=records("context.step"),
                calls=records("context.operation"),
            )

    @property
    def open_runs(self) -> set[str]:
        return {
            run["invocation"]["run_id"]
            for run in self.runs
            if run["phase"] not in _ENDED_RUN_PHASES
        }

    @property
    def usage(self) -> list[tuple[int, int]]:
        """The tokens of every provider call, those that failed first included."""

        answers = [
            call["result"]["value"]
            for call in self.calls
            if call["request"]["name"] == "model.infer" and call["result"]
        ]
        return sorted(
            (usage["input_tokens"], usage["output_tokens"])
            for answer in answers
            for usage in (
                *(attempt["usage"] for attempt in answer["prior_attempts"]),
                answer["usage"],
            )
        )


def _sources(released: Path) -> tuple[Path, ...]:
    return tuple(sorted((released / "instance/contexts").glob("*/domain.db")))


def _view(store: Path) -> ContextView:
    return SqliteDiagnosticsMessageLogReader(store).read(ContextView.of)


def _usage(view: ContextView) -> list[tuple[int | None, int | None]]:
    return sorted(
        (call.usage.input_tokens, call.usage.output_tokens)
        for request in view.ask(recorded_requests)
        for call in request.calls
        if call.usage is not None
    )


def _log(store: Path) -> list[tuple[object, ...]]:
    with sqlite3.connect(f"file:{store}?immutable=1", uri=True) as connection:
        return connection.execute("SELECT * FROM message_log ORDER BY seq").fetchall()


def _appended(store: Path, source: Path) -> tuple[Message, ...]:
    """The Messages the upgrade appended after the rows the source holds."""

    rows = _log(store)
    before = _log(source)
    assert rows[: len(before)] == before
    definitions = context_message_registry()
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
    tmp_path: Path, scenario: str
) -> None:
    sources = _sources(_RELEASED / scenario)
    stores = await _upgraded(tmp_path, scenario)
    for source, store in zip(sources, stores, strict=True):
        before, after = _Released.of(source), _view(store)
        steps = before.steps

        assert [record.code_run_id for record in after.code_runs] == [
            step["step_id"] for step in steps
        ]
        assert [record.seq for record in after.code_runs] == [
            step["seq"] for step in steps
        ]
        assert [item.code_run_id for item in after.archived_code_runs] == [
            step["step_id"] for step in steps
        ]
        assert [admission.origin.run_id for admission in after.inferences] == [
            run["invocation"]["run_id"] for run in before.runs
        ]
        # A Run keeps its own start, as its list showed it.
        for run, admission in zip(before.runs, after.inferences, strict=True):
            assert admission.released_started_at == run["started_at"]
        # A CodeRun counts the time its code ran, not its model call.
        for step, record in zip(steps, after.code_runs, strict=True):
            execution = step["execution"]
            if step["terminal"] is not None and execution is not None:
                assert record.settled_at is not None
                assert record.started_at is not None
                assert record.settled_at - record.started_at == pytest.approx(
                    execution["execution_ms"] / 1000, abs=1e-3
                )
        answered = {turn.code_run_id for turn in after.turns}
        assert all(
            item.code
            for item in after.archived_code_runs
            if item.code_run_id in answered
        )
        # Every provider call the Steps made, in the turns after.
        assert _usage(after) == before.usage
        assert not any(
            operation.request.name == "model.infer" for operation in after.operations
        )
        # Every call ended, one that opened a workspace included.
        assert all(
            operation.outcome is not None
            for operation in after.operations
            if isinstance(operation.origin, CodeRunOperationOrigin)
        )


@pytest.mark.parametrize(
    ("scenario", "opened"),
    [("children_told", 3), ("child_published", 1), ("child_unpublished", 1)],
)
async def test_a_workspace_a_step_opened_ends_when_that_step_did(
    tmp_path: Path, scenario: str, opened: int
) -> None:
    ends: list[tuple[OperationOutcome | None, bool]] = []
    for source, store in zip(
        _sources(_RELEASED / scenario),
        await _upgraded(tmp_path, scenario),
        strict=True,
    ):
        after = _view(store)
        settled = {run.claim_id: run.settled_message_id for run in after.code_runs}
        ends.extend(
            (
                operation.outcome,
                isinstance(operation.origin, CodeRunOperationOrigin)
                and operation.terminal_message_id
                == settled[operation.origin.claim_message_id],
            )
            for operation in after.operations
            if operation.request.name == ContextHostOperation.OPEN.value
        )
        # The Step's own end states it: no Message says it ended otherwise.
        assert not any(
            message.meta.name.startswith("syscall.")
            for message in _appended(store, source)
        )
    assert ends == [(OperationOutcome.SUCCEEDED, True)] * opened


def _leave_a_command_running(store: Path) -> str:
    """Have the Host stop while the last command of a timer still ran."""

    with closing(sqlite3.connect(store)) as connection, connection:
        records = [
            (partition, key, json.loads(unpack_record_payload(payload)))
            for partition, key, payload in connection.execute(
                "SELECT partition, record_key, payload_json FROM actor_state_record "
                "WHERE partition IN ('context.operation', 'context.current_operation') "
                "ORDER BY ordinal"
            )
        ]
        commands = [
            record for record in records if record[2]["origin"]["kind"] == "event"
        ]
        last = str(commands[-1][2]["operation_id"])
        for partition, key, operation in commands:
            if operation["operation_id"] != last:
                continue
            for ended in ("outcome", "result", "terminal_message_id", "terminal_at"):
                operation[ended] = None
            operation["phase"] = OperationPhase.EXECUTING.value
            connection.execute(
                "UPDATE actor_state_record SET payload_json = ? "
                "WHERE partition = ? AND record_key = ?",
                (pack_record_payload(json.dumps(operation)), partition, key),
            )
    return last


async def test_a_command_running_at_the_stop_ends_in_the_upgrade(
    tmp_path: Path,
) -> None:
    root = tmp_path / "released"
    shutil.copytree(_RELEASED.parent / "released_commands_1/paused_trigger", root)
    commands = [
        _leave_a_command_running(source)
        for source in _sources(root)
        if any(call["origin"]["kind"] == "event" for call in _Released.of(source).calls)
    ]
    ends = [
        (str(operation.operation_id), operation.outcome)
        for store in await _upgraded_from(tmp_path, root)
        for operation in _view(store).operations
        if str(operation.operation_id) in commands
    ]
    assert ends == [(commands[0], OperationOutcome.OUTCOME_UNKNOWN)]


@pytest.mark.parametrize("scenario", _SCENARIOS)
async def test_what_a_stopped_host_left_open_is_settled_as_it_would_be(
    tmp_path: Path, scenario: str
) -> None:
    sources = _sources(_RELEASED / scenario)
    stores = await _upgraded(tmp_path, scenario)
    ended: set[InferencePhase] = set()
    for source, store in zip(sources, stores, strict=True):
        before, after = _Released.of(source), _view(store)
        # What the upgrade appended besides the delegations of open hand-offs.
        appended = {
            message.meta.id: message
            for message in _appended(store, source)
            if message.meta.name not in _HAND_OFF_NAMES
        }
        logged = {str(row[6]) for row in _log(source)}
        for admission in after.inferences:
            lifecycle = admission.lifecycle
            assert lifecycle is not None
            ended.add(lifecycle.phase)
            if lifecycle.phase is InferencePhase.QUEUED:
                # A Run with a restart left goes on, as after a native stop.
                assert str(admission.origin.run_id) in before.open_runs
                assert lifecycle.terminal_message_id is None
                continue
            terminal = lifecycle.terminal_message_id
            if str(admission.origin.run_id) in before.open_runs:
                # Open work ends with the fact recovery at open would write.
                assert terminal is not None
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
        # A store whose work had all ended gains no row.
        if not before.open_runs and all(
            call["phase"] == OperationPhase.SETTLED for call in before.calls
        ):
            assert not appended
        for record, archived in zip(
            after.code_runs, after.archived_code_runs, strict=True
        ):
            assert record.settled_at is not None
            if archived.status is ArchivedCodeRunStatus.INTERRUPTED:
                assert str(record.settled_message_id) in {*logged, *map(str, appended)}
        # The appended facts wake nothing: no input arrives for them.
        assert not appended.keys() & {
            identity
            for entry in after.ask(lambda rows: rows.all(INPUT))
            for identity in (entry.message_id, entry.source_message_id)
        }
    assert ended == _ENDED[scenario]


async def test_an_idle_maintenance_round_the_host_stopped_ends(
    tmp_path: Path,
) -> None:
    # The released build never restarted an idle Maintenance round.
    stores = await _upgraded(tmp_path, "idle_maintenance")
    admissions = [
        admission for store in stores for admission in _view(store).inferences
    ]
    (round_,) = (admission for admission in admissions if admission.maintenance)
    assert round_.lifecycle is not None
    assert round_.lifecycle.phase is InferencePhase.FAILED
    assert len(admissions) == 2


async def test_a_model_call_states_each_failed_provider_call_first() -> None:
    (source,) = _sources(_RELEASED / "three_steps")
    call = NativeOperationRecord.model_validate(
        next(
            call
            for call in _Released.of(source).calls
            if call["request"]["name"] == "model.infer"
            and call["outcome"] == OperationOutcome.SUCCEEDED
        )
    )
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
            "SELECT kind, key, body, changed FROM object ORDER BY kind, key"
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
    # The archive, the turns and the facts that settle what the Host left
    # open are read from the source alone, so a repeat writes them again.
    for first, repeated in zip(once, again, strict=True):
        assert _stored(repeated) == _stored(first)


async def test_the_first_inference_carries_what_each_step_did(tmp_path: Path) -> None:
    (store,) = await _upgraded(tmp_path, "three_steps")

    view = _view(store)
    entries = _entries(view, ContextSegment.TAIL)
    shown = [entry.text for entry in entries if entry.kind != "message"]
    added, opened, reported = (str(record.code_run_id) for record in view.code_runs)
    assert shown == [
        f"{added} \"Add up.\"\ntotal = 6 * 7\nprint('the total is', total)",
        f"{added} succeeded\nstdout:\nthe total is 42\n",
        f"{opened} \"Open the ledger.\"\nraise ValueError('the ledger is locked')",
        f"{opened} failed\nLine 1: raise ValueError('the ledger is locked')\n"
        "ValueError: the ledger is locked",
        f'{reported} "Report."\nawait me.dashboard.send("Reported.")\nreturn',
        f"{reported} succeeded\nvalue: None\noperation user_channel.send: succeeded",
    ]


def _entries(view: ContextView, segment: ContextSegment) -> tuple[ContextEntry, ...]:
    return view.ask(read_sections).segment(segment)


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
    view = _view(store)

    (summary,) = _entries(view, ContextSegment.HISTORY)
    assert summary.text == "Steps 0 to 1, summarized:\nIt added up and found it locked."
    assert summary.sources == tuple(
        str(record.code_run_id) for record in view.code_runs[:2]
    )
    assert [
        entry.text.split("\n")[0]
        for entry in _entries(view, ContextSegment.TAIL)
        if entry.kind != "message"
    ] == [
        f'{view.code_runs[2].code_run_id} "Report."',
        f"{view.code_runs[2].code_run_id} succeeded",
    ]


class _RunNameEntry(BaseModel):
    """The released record of one Run's name."""

    run_id: RunId
    record: RunNameRecord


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
            RetiredPartition.RUN_NAME,
            (
                (
                    str(run_id),
                    _RunNameEntry(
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


async def test_a_run_name_and_its_cost_stay_with_the_inference(tmp_path: Path) -> None:
    root = tmp_path / "released"
    shutil.copytree(_RELEASED / "three_steps", root)
    (released,) = _sources(root)
    run_id = _name_its_run(released)
    (store,) = await _upgraded_from(tmp_path / "after", root)

    view = _view(store)
    (admission,) = view.inferences
    assert admission.origin.run_id == run_id
    assert admission.name is not None
    assert admission.name.name == "Add up the ledger"
    # What the upgraded store spent besides the Steps' calls is the naming call.
    assert _usage(view) == sorted((*_Released.of(released).usage, (120, 7)))


async def test_every_reader_finds_the_name_of_a_released_run(tmp_path: Path) -> None:
    root = tmp_path / "released"
    shutil.copytree(_RELEASED / "three_steps", root)
    (released,) = (root / "instance/contexts").glob("*/domain.db")
    named = InferenceAddress(_name_its_run(released))
    (store,) = await _upgraded_from(tmp_path / "after", root)
    view = _view(store)
    (admission,) = view.inferences
    assert admission.lifecycle is not None
    assert admission.lifecycle.settled_at is not None
    assert admission.name is not None
    ended = float(admission.lifecycle.settled_at)

    display = view.ask(lambda rows: inference_display(rows, admission))
    assert display.name == "Add up the ledger"
    assert display.recorded == admission.name

    # The naming call counts once, when the work it named ended.
    ((address, counted_at, naming),) = view.ask(ReceiptPeriodFacts.of).named
    assert (address, counted_at) == (named, ended)
    assert naming.usage == admission.name.usage
    calls = [
        (request.inference_id, request.completed_at, call.usage)
        for request in view.ask(lambda rows: recorded_requests(rows, named))
        for call in request.calls
        if call.model_id == "scripted-model"
    ]
    assert calls == [(named, ended, admission.name.usage)]


async def test_the_last_released_turn_names_its_model(tmp_path: Path) -> None:
    """The next prompt asks which model the last turn ran on."""

    (store,) = await _upgraded(tmp_path, "three_steps")

    assert _view(store).turns[-1].model_id == "fake-model"


async def test_the_receipt_of_an_upgraded_workspace_carries_its_opening_item(
    tmp_path: Path,
) -> None:
    stores = await _upgraded_from(tmp_path, _RELEASED / "work_fact_before_receipt")
    (view,) = (view for store in stores if (view := _view(store)).work_items)

    assert [
        run.code_run_id for run in view.ask(lambda held: code_run_figures(held, None))
    ] == [record.code_run_id for record in view.code_runs]
    # The Task the workspace opened with created its one item, so the
    # receipt carries that item.
    (item,) = view.work_items
    ground = ReceiptGround(
        now=OccurredAt(2.0),
        prices=ModelPrices(),
        created_at=OccurredAt(1.0),
        originating_requests=(),
        agent_opened=False,
        pending=(),
    )
    assert view.ask(lambda held: opening_item(held, ground)) == item.work_item_id
