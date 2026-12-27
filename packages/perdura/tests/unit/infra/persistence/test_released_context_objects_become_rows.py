"""A released Context store holds the same objects as rows after its upgrade."""

from __future__ import annotations

import json
import shutil
import sqlite3
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path

import pytest
from helpers.inbox_entries import inbox_entry
from perdura.abi.execution.run_inbox_delivery import InputClaim, InputClaimKind
from perdura.abi.execution.syscall import OperationOutcome, OperationOutcomeCertainty
from perdura.infra.persistence.context.layout import context_store_path
from perdura.infra.persistence.message_log.object_rows import SQLiteRows
from perdura.infra.persistence.message_log.payload_bytes import encode_payload_bytes
from perdura.infra.persistence.message_log.released_upgrade import (
    RELEASED_UPGRADE_TRANSFORMS,
)
from perdura.infra.persistence.message_log.released_upgrade.context_rows import (
    write_context_rows,
)
from perdura.infra.persistence.message_log.released_upgrade.object_tables import (
    create_object_tables,
)
from perdura.infra.persistence.message_log.released_upgrade.retired_work import (
    convert_retired_work,
    read_retired_work,
)
from perdura.infra.persistence.message_log.released_upgrade.settled_inbox import (
    settle_inbox,
)
from perdura.infra.persistence.message_log.released_upgrade.stored_records import (
    add_partition,
    drop_partition,
    record_key,
    released_owner,
    released_records,
    rewrite_record,
)
from perdura.kernel.context.maintenance_effect import retained_steps
from perdura.kernel.context.rows import (
    CODE_RUN_ARCHIVE,
    CODE_RUN_RECORD,
    CODE_RUN_SETTLEMENT,
    CONTEXT,
    GOAL_REVISION,
    INPUT,
    MESSAGE,
    OPERATION,
    READ_CURSOR,
    RESULT_VERSION,
    SECTIONS,
    WORK_ITEM,
)
from perdura.kernel.context.section_rows import read_sections, read_tail
from perdura.kernel.inbox.claims import ended_by_cancel
from perdura.kernel.messaging.rows import RowReader
from perdura.primitive.identities import ContextId, LogPosition, MessageId
from pydantic import JsonValue

_FIXTURES = Path(__file__).parents[3] / "fixtures" / "persisted"
_STEPS = _FIXTURES / "released_step_work_1"
_OPEN = _FIXTURES / "released_open_calls_1"
_INPUTS = ("context.inbox_entry", "context.inbox_settled")


def _with_most(partition: str) -> Path:
    """The released Context store that holds the most of a partition."""

    def held(store: Path) -> tuple[int, int]:
        with closing(
            sqlite3.connect(f"{store.as_uri()}?mode=ro&immutable=1", uri=True)
        ) as connection:
            count, size = connection.execute(
                "SELECT COUNT(*), TOTAL(LENGTH(payload_json)) "
                "FROM actor_state_record WHERE partition = ?",
                (partition,),
            ).fetchone()
            return int(count), int(size)

    return max(sorted(_STEPS.glob("*/instance/contexts/*/domain.db")), key=held)


def _opener(capture: Path) -> Path:
    """The released Context that opened the others of a capture."""

    identities = json.loads((capture / "identities.json").read_text())
    opener = identities.get("personal_id") or identities["context_id"]
    return context_store_path(capture / "instance", ContextId(opener))


@pytest.fixture
def released(
    request: pytest.FixtureRequest, tmp_path: Path
) -> Iterator[sqlite3.Connection]:
    """A released store as the transforms before the rows leave it, without inputs."""

    wanted = getattr(request, "param", "context.step")
    store = wanted if isinstance(wanted, Path) else _with_most(wanted)
    shutil.copytree(store.parents[2], tmp_path / "instance", symlinks=True)
    copy = tmp_path / "instance" / store.relative_to(store.parents[2])
    with closing(sqlite3.connect(copy)) as connection:
        for transform in RELEASED_UPGRADE_TRANSFORMS:
            if transform is settle_inbox:
                break
            transform(connection)
        for partition in (*_INPUTS, "context.delivery", "context.delivery_circuit"):
            drop_partition(connection, partition)
        create_object_tables(connection)
        yield connection


def _written(connection: sqlite3.Connection) -> RowReader:
    write_context_rows(connection)
    return RowReader(SQLiteRows(connection, LogPosition(0)))


def _position(connection: sqlite3.Connection) -> LogPosition:
    owner = released_owner(connection)
    assert owner is not None
    return owner.position


def _append_fact(
    connection: sqlite3.Connection, name: str, identity: str, payload: str
) -> None:
    """Commit one more fact of this name, framed as the last fact is."""

    connection.execute("CREATE TEMP TABLE fact AS SELECT * FROM message_log LIMIT 0")
    connection.execute(
        "INSERT INTO fact SELECT * FROM message_log ORDER BY seq DESC LIMIT 1"
    )
    connection.execute(
        "UPDATE fact SET seq = seq + 1, message_id = ?, command_id = ?, "
        "batch_index = 0, batch_size = 1, name = ?, data_json = ?",
        (identity, identity, name, encode_payload_bytes(payload)),
    )
    connection.execute("INSERT INTO message_log SELECT * FROM fact")
    connection.execute("DROP TABLE fact")


def test_the_work_of_an_agent_is_in_its_context_once_and_in_order(
    released: sqlite3.Connection,
) -> None:
    rows = _written(released)

    worked = [
        (record.submitted_at, str(record.code_run_id))
        for record in rows.all(CODE_RUN_RECORD)
    ]
    entries = read_sections(rows).tail
    assert len(worked) > 1
    assert [entry.sources[0] for entry in entries if entry.kind == "code"] == [
        code_run_id for _at, code_run_id in sorted(worked)
    ]
    assert {entry.sources[0] for entry in entries if entry.kind == "message"} == {
        str(posted.message_id) for posted in rows.all(MESSAGE)
    }
    head = rows.get(SECTIONS, "singleton")
    assert head is not None
    assert head.seeded
    kept = retained_steps(head, read_tail(rows))
    assert len(kept) == min(10, len(worked))
    assert [
        entry.sources[0]
        for entry in entries
        if entry.kind == "code" and entry.version >= kept[0]
    ] == [code_run_id for _at, code_run_id in sorted(worked)[-10:]]
    tables = {
        name
        for (name,) in released.execute("SELECT name FROM sqlite_schema").fetchall()
    }
    assert not {name for name in tables if name.startswith("actor_state")}


def test_a_lost_result_body_does_not_keep_an_agent_from_opening(
    released: sqlite3.Connection, tmp_path: Path
) -> None:
    named = [
        record
        for record in released_records(released, "context.operation")
        if record.fields.get("value_ref") is not None
    ]
    assert named
    for bodies in (tmp_path / "instance/contexts").glob("*/resources"):
        shutil.rmtree(bodies)

    rows = _written(released)

    assert any("operation " in entry.text for entry in read_sections(rows).tail)


@pytest.mark.parametrize("released", ["context.operation"], indirect=True)
def test_a_released_tool_report_states_its_value_once(
    released: sqlite3.Connection,
) -> None:
    reported = {
        str(record.fields["operation_id"]): record.fields
        for record in released_records(released, "context.operation")
        if '"name":"tool.result"' in record.body.replace(" ", "")
    }
    assert reported

    rows = _written(released)

    for operation_id, before in reported.items():
        after = rows.get(OPERATION, operation_id)
        assert after is not None
        assert after.request.arguments == {}
        assert after.model_dump(mode="json")["result"] == before["result"]


@pytest.mark.parametrize("released", ["context.operation"], indirect=True)
def test_a_released_call_keeps_the_limit_it_stated(
    released: sqlite3.Connection,
) -> None:
    first, second, *_ = released_records(released, "context.operation")
    requested = first.fields["requested_at"]
    assert isinstance(requested, int | float)
    rewrite_record(
        released,
        "context.operation",
        first.key,
        {**first.fields, "deadline_at": requested + 600},
    )
    rewrite_record(
        released,
        "context.operation",
        second.key,
        {**second.fields, "deadline_at": None},
    )

    rows = _written(released)

    limited = rows.get(OPERATION, str(first.fields["operation_id"]))
    unlimited = rows.get(OPERATION, str(second.fields["operation_id"]))
    assert limited is not None and unlimited is not None
    assert limited.limit_seconds == pytest.approx(600)
    assert unlimited.limit_seconds is None


@pytest.mark.parametrize("released", ["context.operation"], indirect=True)
@pytest.mark.parametrize("outcome", ["timed_out", "cancelled"])
def test_a_released_call_says_whether_it_had_started(
    released: sqlite3.Connection, outcome: str
) -> None:
    """The release kept the start of a call only in its log."""

    ran, never, *_ = (
        record
        for record in released_records(released, "context.operation")
        if record.fields["outcome"] == "succeeded"
    )
    for call in (ran, never):
        rewrite_record(
            released,
            "context.operation",
            call.key,
            {
                **call.fields,
                "outcome": outcome,
                "result": None,
                "value_ref": None,
                "error": {
                    "category": "timeout",
                    "code": "stopped",
                    "developer": {"summary": "stopped"},
                    "agent_sentence": "It was stopped.",
                    "details": {},
                },
            },
        )
    released.execute("DELETE FROM message_log WHERE name = 'syscall.execution_started'")
    _append_fact(
        released,
        "syscall.execution_started",
        "ran-started",
        json.dumps({"operation_id": ran.fields["operation_id"]}),
    )

    rows = _written(released)

    read = [
        rows.get(OPERATION, str(call.fields["operation_id"])) for call in (ran, never)
    ]
    assert [None if call is None else call.certainty for call in read] == [
        OperationOutcomeCertainty.MAY_HAVE_RUN,
        OperationOutcomeCertainty.NOT_STARTED,
    ]


def test_a_summary_stands_for_the_steps_it_replaced(
    released: sqlite3.Connection,
) -> None:
    archive = tuple(released_records(released, "context.code_run_archive"))
    first = archive[0]
    rewrite_record(
        released,
        "context.code_run_archive",
        first.key,
        {**first.fields, "history_summary": "The totals were added up."},
    )

    rows = _written(released)

    sections = read_sections(rows)
    (summary,) = sections.history
    assert "The totals were added up." in summary.text
    assert summary.sources == (first.key,)
    told = {source for entry in sections.tail for source in entry.sources}
    assert first.key not in told
    assert {record.key for record in archive[1:]} <= told
    assert rows.get(CODE_RUN_ARCHIVE, first.key) is not None


@pytest.mark.parametrize(
    ("summary_at", "later"),
    [
        pytest.param(None, "maintenance", id="maintenance-without-a-summary"),
        pytest.param(None, "failed compaction", id="failed-compaction"),
        pytest.param(0, "maintenance", id="maintenance-after-a-summary"),
        pytest.param(0, "failed compaction", id="failed-compaction-after-a-summary"),
    ],
)
def test_only_a_stored_summary_stands_for_steps(
    released: sqlite3.Connection, summary_at: int | None, later: str
) -> None:
    records = sorted(
        released_records(released, "context.code_run_record"),
        key=lambda record: int(str(record.fields["seq"])),
    )
    archive = {
        record.key: record
        for record in released_records(released, "context.code_run_archive")
    }
    last = records[-1]
    rewrite_record(
        released,
        "context.code_run_record",
        last.key,
        {**last.fields, "origin": "maintenance"},
    )
    if later == "failed compaction":
        rewrite_record(
            released,
            "context.code_run_archive",
            last.key,
            {**archive[last.key].fields, "code": None, "status": "failed"},
        )
    if summary_at is not None:
        covered = records[summary_at].key
        rewrite_record(
            released,
            "context.code_run_archive",
            covered,
            {**archive[covered].fields, "history_summary": "The totals were added up."},
        )

    sections = read_sections(_written(released))

    told = [entry.sources[0] for entry in sections.tail if entry.kind == "settlement"]
    after = 0 if summary_at is None else summary_at + 1
    assert told == [record.key for record in records[after:]]
    assert len(sections.history) == (summary_at is not None)


@pytest.mark.parametrize(
    ("released", "call", "calls"),
    [
        pytest.param(_opener(_STEPS / scenario), "workspace.open", calls, id=scenario)
        for scenario, calls in (
            ("child_published", 1),
            ("child_unpublished", 1),
            ("children_told", 3),
        )
    ]
    + [
        pytest.param(_opener(_OPEN / scenario), call, 1, id=scenario)
        for scenario, call in (
            ("opened_workspace", "workspace.open"),
            ("opened_helper", "agents.create"),
        )
    ],
    indirect=["released"],
)
def test_a_call_that_opened_a_context_is_not_called_unknown(
    released: sqlite3.Connection, call: str, calls: int
) -> None:
    rows = _written(released)

    told = [
        line
        for entry in read_sections(rows).tail
        for line in entry.text.splitlines()
        if line.startswith(f"operation {call}:")
    ]
    assert told == [f"operation {call}: succeeded"] * calls
    ends = [
        operation.outcome
        for operation in rows.all(OPERATION)
        if operation.request.name == call
    ]
    assert ends == [OperationOutcome.SUCCEEDED] * calls


@pytest.mark.parametrize("released", ["context.work_item"], indirect=True)
def test_a_work_item_says_when_its_facts_were_committed(
    released: sqlite3.Connection,
) -> None:
    facts = released.execute(
        "SELECT seq, name, occurred_at FROM message_log "
        "WHERE name GLOB 'work.*' ORDER BY seq"
    ).fetchall()

    # A hand-off left open becomes one more WorkItem, whose facts come after.
    for index, (_seq, name, _at) in enumerate(facts):
        if index and name == "work.created":
            facts = facts[:index]
            break
    (item,) = (
        one
        for one in _written(released).all(WORK_ITEM)
        if one.clock.created_at == facts[0][2]
    )

    assert facts[0][1] == "work.created"
    assert item.clock.created_at == facts[0][2]
    assert (item.clock.position, item.clock.updated_at) == (facts[-1][0], facts[-1][2])
    ended = [at for _seq, name, at in facts if name == "work.completed"]
    assert item.clock.terminal_at == (ended[-1] if ended else None)


def test_a_read_cursor_stands_on_the_row_of_its_message(
    released: sqlite3.Connection,
) -> None:
    message = tuple(released_records(released, "context.communication_message"))[-1]
    fields = message.fields
    reader = str(fields["sender_endpoint_id"])
    channel = str(fields["channel_id"])
    drop_partition(released, "context.communication_read_cursor")
    add_partition(
        released,
        "context.communication_read_cursor",
        [
            (
                record_key(channel, reader),
                {
                    "channel_id": channel,
                    "reader_endpoint_id": reader,
                    "through_message_id": message.key,
                    "through_index": 0,
                },
            )
        ],
        changed=_position(released),
    )

    rows = _written(released)

    (cursor,) = rows.all(READ_CURSOR)
    assert cursor.through_index == rows.number(MESSAGE, message.key)


@pytest.mark.parametrize("released", ["context.result_store"], indirect=True)
def test_the_result_of_a_goal_stays_among_the_results(
    released: sqlite3.Connection,
) -> None:
    (held,) = released_records(released, "context.work_result_version")
    stored = held.fields["version"]
    assert isinstance(stored, dict)
    of_work = stored["ref"]
    assert isinstance(of_work, dict)

    def of_goal(seq: int) -> tuple[str, dict[str, JsonValue]]:
        identity = f"goal-{seq}"
        ref = {**of_work, "version_id": identity}
        return (
            record_key("goal_result_version", identity),
            {"seq": seq, "version": {**stored, "work_item_id": None, "ref": ref}},
        )

    drop_partition(released, "context.legacy_execution")
    add_partition(
        released,
        "context.legacy_execution",
        [of_goal(8), of_goal(7)],
        changed=_position(released),
    )

    rows = _written(released)

    assert [str(row.version.ref.version_id) for row in rows.all(RESULT_VERSION)] == [
        str(of_work["version_id"]),
        "goal-7",
        "goal-8",
    ]


@pytest.mark.parametrize("name", ["previous_instructions", "previous_goal"])
def test_revised_instructions_are_counted_under_both_of_their_names(
    released: sqlite3.Connection, name: str
) -> None:
    for number, revised in enumerate((None, "Count the pears."), start=1):
        _append_fact(
            released,
            "context.metadata_changed",
            f"changed-{number}",
            json.dumps({"title": "Fruit", name: revised}),
        )

    (revision,) = _written(released).all(GOAL_REVISION)

    assert revision.value == 1


def test_a_cancel_of_the_release_still_ends_the_code_before_it(
    released: sqlite3.Connection,
) -> None:
    """A later pause was all that the release itself remembered."""

    for number, action in enumerate(("cancel", "pause"), start=1):
        _append_fact(
            released,
            "context.controlled",
            f"controlled-{number}",
            json.dumps({"action": action}),
        )

    rows = _written(released)

    (context,) = rows.all(CONTEXT)
    ended = rows.all(CODE_RUN_SETTLEMENT)
    assert context.last_cancel_revision == 1
    assert ended
    assert all(ended_by_cancel(context, end.claim) for end in ended)


def test_code_the_release_started_after_a_control_says_so(tmp_path: Path) -> None:
    store = _with_most("context.step")
    shutil.copy(store, tmp_path / "domain.db")
    with closing(sqlite3.connect(tmp_path / "domain.db")) as connection:
        connection.execute(
            "UPDATE message_log SET name = 'context.controlled' "
            "WHERE seq = (SELECT MIN(seq) FROM message_log)"
        )
        for transform in RELEASED_UPGRADE_TRANSFORMS:
            if transform is convert_retired_work:
                break
            transform(connection)
        work = read_retired_work(connection)
    assert work is not None
    assert {end.claim.control_revision for end in work.settled} == {1}


def test_a_record_of_a_kind_no_release_wrote_refuses_the_store(
    released: sqlite3.Connection,
) -> None:
    add_partition(
        released, "context.unheard", [("one", {})], changed=_position(released)
    )

    with pytest.raises(ValueError, match=r"context\.unheard"):
        write_context_rows(released)


def test_an_input_that_a_retired_run_holds_refuses_the_store(
    released: sqlite3.Connection,
) -> None:
    held: dict[str, JsonValue] = {"position": 1, "claimed_by": {"kind": "run"}}
    add_partition(
        released, "context.inbox_entry", [("held", held)], changed=_position(released)
    )

    with pytest.raises(ValueError, match=r"retired Run still holds.*held"):
        write_context_rows(released)


def test_a_settled_input_still_says_which_inference_took_it(
    released: sqlite3.Connection,
) -> None:
    """An Inference that ran full before the upgrade hands on what it claimed."""

    claim = InputClaim(kind=InputClaimKind.INFERENCE, consumer_id="ran-full")
    entries = [
        inbox_entry(
            MessageId(name),
            source_context_id=ContextId("personal"),
            position=LogPosition(number),
            claimed_by=claim,
        )
        for number, name in enumerate(("first", "second"), start=1)
    ]
    add_partition(
        released,
        "context.inbox_settled",
        [(str(item.message_id), item.model_dump(mode="json")) for item in entries],
        changed=_position(released),
    )

    taken = _written(released).where(INPUT, "claimed_by", "ran-full")

    assert [(item.message_id, item.ended) for item in taken] == [
        ("first", True),
        ("second", True),
    ]
