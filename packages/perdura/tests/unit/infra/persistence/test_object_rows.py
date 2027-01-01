"""Objects are rows: found by key and lookup, changed with their facts, checked."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
from perdura.abi.notice.message import (
    Message,
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_definition import MessageScope
from perdura.infra.persistence.message_log.object_rows import (
    OBJECT_SCHEMA_SQL,
    CommandRows,
    SQLiteRows,
)
from perdura.infra.persistence.message_log.schema import validate_existing_store
from perdura.infra.persistence.message_log.sqlite import SQLiteMessageLog
from perdura.kernel.instance.definitions import build_instance_message_definitions
from perdura.kernel.instance.setup import (
    SETUP_PHASE_CHANGED_NAME,
    SetupPhaseChanged,
)
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.command_refusal import CommandDecisionRefused
from perdura.kernel.messaging.definition_installation import (
    EffectiveMessageDefinitionRegistry,
)
from perdura.kernel.messaging.log_owner import LogOwnerId
from perdura.kernel.messaging.message_log import (
    AppendReceipt,
    CommandIdReuseDetected,
    StoredRowInvalid,
    StoreRefused,
)
from perdura.kernel.messaging.row_commands import execute_command, row_command
from perdura.kernel.messaging.rows import (
    EndingKind,
    KindTable,
    RowKind,
    RowPage,
    RowReader,
    RowStore,
    Transaction,
    decode_stored,
)
from perdura.kernel.operation.result_storage import ResultValueRef, result_value_ref
from perdura.primitive.identities import (
    CommandId,
    CommandName,
    LogPosition,
    MessageId,
    OccurredAt,
    RuntimeComponentId,
)
from perdura.primitive.setup_phase import SetupPhase
from pydantic import BaseModel, ConfigDict, JsonValue


class _Task(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str
    owner: str
    done: bool = False
    note: str = ""


class _Call(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str
    result: dict[str, JsonValue]
    value_ref: ResultValueRef | None = None


class _Owner(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    context_id: str


_TASK = RowKind(
    "task",
    (_Task,),
    lambda row: (row.name,),
    lookups={
        "open": lambda row: None if row.done else "1",
        "owner": lambda row: row.owner,
    },
)
_CONTEXT = RowKind("context", (_Owner,), lambda row: (row.context_id,))


class _Rows(Transaction):
    kinds = KindTable(_TASK, _CONTEXT)


def _database() -> sqlite3.Connection:
    connection = sqlite3.connect(":memory:")
    for statement in OBJECT_SCHEMA_SQL.values():
        connection.execute(statement)
    return connection


def _rows(connection: sqlite3.Connection) -> _Rows:
    return _Rows(SQLiteRows(connection, LogPosition(1)), LogPosition(0))


def test_rows_are_found_by_key_by_lookup_and_in_the_order_they_were_put() -> None:
    rows = _rows(_database())
    for number in range(9):
        rows.put(_Task(name=f"a\0{number}", owner=str(number % 3)))
    for number in range(8):
        rows.put(_Task(name=f"a\0{number}", owner=str(number % 3), done=True))

    assert rows.get(_TASK, "a\0004") == _Task(name="a\0004", owner="1", done=True)
    assert rows.get(_TASK, "a") is None
    assert [task.name for task in rows.where(_TASK, "open", "1")] == ["a\0008"]
    assert rows.number(_TASK, "a\0008") == 9
    newest = rows.page(_TASK, RowPage(limit=2, newest_first=True))
    assert [number for number, _task in newest] == [9, 8]
    older = RowPage(lookup=("owner", "1"), before=8, limit=5, newest_first=True)
    assert [number for number, _task in rows.page(_TASK, older)] == [5, 2]

    rows.put(_Owner(context_id="mine"))
    grouped = rows.stored_by_kind(_TASK, _CONTEXT)
    assert [decode_stored(_TASK, row).name for row in grouped[_TASK.name]] == [
        f"a\0{n}" for n in range(9)
    ]
    assert [
        decode_stored(_CONTEXT, row).context_id for row in grouped[_CONTEXT.name]
    ] == ["mine"]


def test_a_page_shows_damage_in_the_place_of_the_damaged_rows() -> None:
    connection = _database()
    rows = _rows(connection)
    for number in range(1, 8):
        rows.put(_Task(name=str(number), owner="me"))
    for key in ("1", "4", "5"):
        connection.execute("UPDATE object SET body = X'7b7d' WHERE key = ?", (key,))

    def names(page: RowPage) -> list[str]:
        return [
            f"!{row.key}" if isinstance(row, StoredRowInvalid) else row.name
            for _number, row in rows.readable(_TASK, page)
        ]

    every = ["!1", "2", "3", "!4", "!5", "6", "7"]
    assert names(RowPage()) == every
    assert names(RowPage(newest_first=True)) == every[::-1]
    assert names(RowPage(lookup=("owner", "me"), after=1, limit=4)) == every[1:5]
    assert names(RowPage(before=6, limit=3, newest_first=True)) == every[4:1:-1]
    assert rows.number(_TASK, "4") == 4
    # Its lookups are rows of their own, so a damaged row is still told by them.
    assert rows.found_by(_TASK, 4, "owner") == "me"
    assert rows.found_by(_TASK, 9, "owner") is None


def test_rows_are_read_by_their_names_in_one_question(tmp_path: Path) -> None:
    connection = _database()
    rows = _rows(connection)
    names = ("plain", "a\\b", "é")
    for name in names:
        rows.put(_Task(name=name, owner="me"))
    asked: list[str] = []
    connection.set_trace_callback(asked.append)
    found = rows.named(_TASK, (*names, "absent", "plain"))
    assert found == {name: _Task(name=name, owner="me") for name in names}
    assert rows.named(_TASK, ()) == {}
    assert len(asked) == 1

    # A Command also finds what it wrote, and not what it deleted.
    command = _Rows(
        CommandRows(connection, LogPosition(2), owner_database=tmp_path / "domain.db"),
        LogPosition(1),
    )
    command.put(_Task(name="new", owner="me"), _Task(name="plain", owner="you"))
    command.delete(command.get(_TASK, "é"))
    assert command.found_by(_TASK, 1, "owner") == "you"
    assert command.named(_TASK, (*names, "new")) == {
        "plain": _Task(name="plain", owner="you"),
        "a\\b": _Task(name="a\\b", owner="me"),
        "new": _Task(name="new", owner="me"),
    }


def test_rows_are_counted_and_named_without_their_bodies() -> None:
    connection = _database()
    rows = _rows(connection)
    names = ("plain", "a\0b", "a\\b", "a\\0b")
    for name in names:
        rows.put(_Task(name=name, owner="me"))
    rows.put(_Task(name="other", owner="you"))
    connection.execute("UPDATE object SET checksum = checksum + 1")

    assert rows.count(_TASK, "owner", "me") == 4
    assert rows.count(_TASK, "owner", "me", after=3) == 1
    assert rows.count(_TASK, "owner", "nobody") == 0
    assert rows.keys(_TASK, "owner", "me") == tuple(
        (number, (name,)) for number, name in enumerate(names, start=1)
    )
    with pytest.raises(ValueError, match="declares no lookup"):
        rows.count(_TASK, "colour", "red")


def test_an_equal_row_writes_nothing_and_a_deleted_row_leaves_no_lookup() -> None:
    connection = _database()
    rows = _rows(connection)
    task = _Task(name="one", owner="me")
    rows.put(task)
    written = connection.total_changes

    rows.put(task)
    assert connection.total_changes == written

    rows.delete(task, None)
    assert rows.get(_TASK, "one") is None

    # A damaged row, which has no object to name it by, is deleted by its key.
    rows.put(task)
    connection.execute("UPDATE object SET body = X'7b7d'")
    with pytest.raises(StoredRowInvalid):
        rows.get(_TASK, "one")
    rows.discard(_TASK, "one")
    assert rows.get(_TASK, "one") is None
    assert rows.count(_TASK, "owner", "me") == 0
    rows.put(task)
    assert rows.get(_TASK, "one") == task
    rows.delete(task, None)
    assert connection.execute("SELECT * FROM object_lookup").fetchall() == []


def test_a_command_steps_through_as_many_rows_whatever_the_store_holds() -> None:
    def steps(settled: int) -> int:
        connection = _database()
        rows = _rows(connection)
        for number in range(settled):
            rows.put(_Task(name=f"old-{number}", owner=str(number // 10), done=True))
        rows.put(*(_Task(name=f"live-{number}", owner="me") for number in range(5)))
        taken = 0

        def count() -> None:
            nonlocal taken
            taken += 1

        connection.set_progress_handler(count, 1)
        first = rows.where(_TASK, "open", "1")[0]
        rows.put(first.model_copy(update={"done": True}), _Task(name="new", owner="me"))
        rows.page(_TASK, RowPage(limit=20, newest_first=True))
        connection.set_progress_handler(None, 1)
        return taken

    assert steps(100) == steps(5_000)


def test_a_kind_refuses_a_row_of_another_model() -> None:
    for asked in (_TASK.key, _TASK.lookup_values):
        with pytest.raises(TypeError, match=r"_Owner.*task"):
            asked(_Owner(context_id="mine"))


def test_a_kind_with_an_end_names_how_its_unfinished_rows_are_found() -> None:
    with pytest.raises(ValueError, match=r"'task'.*'open'"):
        EndingKind(
            "task", (_Owner,), lambda row: (row.context_id,), unfinished=("open", "1")
        )


def test_a_large_call_result_is_one_file_and_its_row_reads_whole(
    tmp_path: Path,
) -> None:
    kind = RowKind("call", (_Call,), lambda row: (row.name,))

    class _Calls(Transaction):
        kinds = KindTable(kind)

    connection = sqlite3.connect(tmp_path / "domain.db")
    for statement in OBJECT_SCHEMA_SQL.values():
        connection.execute(statement)
    value: JsonValue = {"text": "page é " * 2_000, "status": 200}
    call = _Call(
        name="fetch",
        result={"value": value, "committed_message_ids": []},
        value_ref=result_value_ref("web.request", value),
    )
    rows = _Calls(SQLiteRows(connection, LogPosition(1)), LogPosition(0))
    rows.put(call)

    (kept,) = (path for path in (tmp_path / "resources").rglob("*") if path.is_file())
    assert connection.execute("SELECT length(body) FROM object").fetchone()[0] < 1_000
    assert rows.get(kind, "fetch") == call

    kept.unlink()
    with pytest.raises(StoredRowInvalid) as refusal:
        rows.get(kind, "fetch")
    assert "fetch" in str(refusal.value)


@pytest.mark.parametrize("note", ["short", "long " * 400], ids=["plain", "packed"])
@pytest.mark.parametrize("through", ["get", "page"])
def test_bytes_no_command_wrote_refuse_the_row_by_name(note: str, through: str) -> None:
    connection = _database()
    rows = _rows(connection)
    rows.put(_Task(name="kept", owner="me"), _Task(name="hit", owner="me", note=note))
    ((body,),) = connection.execute("SELECT body FROM object WHERE key = 'hit'")

    for offset in range(len(body)):
        damaged = bytearray(body)
        damaged[offset] ^= 1
        connection.execute(
            "UPDATE object SET body = ? WHERE key = 'hit'", (bytes(damaged),)
        )
        with pytest.raises(StoredRowInvalid) as refusal:
            if through == "get":
                rows.get(_TASK, "hit")
            else:
                rows.all(_TASK)
        assert (refusal.value.kind, refusal.value.key) == ("task", "hit")
        assert "kind='task' key='hit'" in str(refusal.value)
    assert rows.get(_TASK, "kept") == _Task(name="kept", owner="me")


def test_a_body_moved_under_another_key_is_refused() -> None:
    connection = _database()
    rows = _rows(connection)
    rows.put(_Task(name="one", owner="me"))
    connection.execute("UPDATE object SET key = 'two'")

    with pytest.raises(StoredRowInvalid, match="differs from its checksum"):
        rows.get(_TASK, "two")


class _Change(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    task: _Task
    refuse: bool = False
    silent: bool = False


_CHANGE = CommandName("tests.change_task")


def _change(tx: _Rows, data: _Change) -> None:
    held = tx.get(_TASK, data.task.name)
    tx.put(data.task)
    if data.refuse:
        raise ValueError("the task may not change")
    if data.silent:
        return
    position = tx.append(
        Message(
            meta=MessageMeta(
                id=MessageId(f"changed-{tx.start_position}"),
                name=SETUP_PHASE_CHANGED_NAME,
                source=RuntimeMessageSource(
                    kind=MessageSourceKind.RUNTIME,
                    content_authority=MessageAuthority.RUNTIME,
                    component_id=RuntimeComponentId("tests"),
                ),
                at=OccurredAt(1.0),
            ),
            data=SetupPhaseChanged(
                phase=SetupPhase.INCOMPLETE if held is None else SetupPhase.COMPLETE
            ),
        )
    )
    assert position == tx.start_position + 1


_COMMANDS = {_CHANGE: row_command(_Change, _change)}


def _command(command_id: str, task: _Task, **how: bool) -> Command:
    return Command(
        command_id=CommandId(command_id), name=_CHANGE, data=_Change(task=task, **how)
    )


async def _run(log: SQLiteMessageLog, command: Command) -> AppendReceipt:
    committed = await execute_command(
        log,
        _COMMANDS,
        command,
        lambda store, position, _command: _Rows(store, position),
    )
    return committed.receipt


async def _open(path: Path) -> SQLiteMessageLog:
    definitions = EffectiveMessageDefinitionRegistry(
        build_instance_message_definitions()
    )
    return await SQLiteMessageLog.open(
        path,
        definitions=definitions,
        scope=MessageScope.INSTANCE,
        owner_id=LogOwnerId("local"),
    )


def _tasks(store: RowStore, _position: LogPosition) -> tuple[_Task, ...]:
    return RowReader(store).all(_TASK)


@pytest.mark.anyio
async def test_a_command_commits_rows_facts_and_receipt_or_nothing(
    tmp_path: Path,
) -> None:
    log = await _open(tmp_path / "domain.db")
    first, second = _Task(name="one", owner="me"), _Task(name="one", owner="you")
    try:
        receipt = await _run(log, _command("first", first))
        assert await _run(log, _command("first", first)) == receipt
        with pytest.raises(CommandIdReuseDetected):
            await _run(log, _command("first", second))
        with pytest.raises(CommandDecisionRefused, match="may not change"):
            await _run(log, _command("refused", second, refuse=True))
        with pytest.raises(CommandDecisionRefused, match="changes nothing"):
            await _run(log, _command("silent", second, silent=True))

        assert await log.read_rows(_tasks) == (first,)
        assert await log.high_water() == LogPosition(1)
        assert await log.read_command_receipt(CommandId("refused")) is None

        await _run(log, _command("second", second))
        assert await log.read_rows(_tasks) == (second,)
        assert await log.high_water() == LogPosition(2)
    finally:
        await log.close()


@pytest.mark.anyio
async def test_a_damaged_row_is_no_refusal_of_the_command_that_reads_it(
    tmp_path: Path,
) -> None:
    path = tmp_path / "domain.db"
    log = await _open(path)
    try:
        await _run(log, _command("first", _Task(name="one", owner="me")))
        with sqlite3.connect(path) as connection:
            connection.execute("UPDATE object SET checksum = checksum + 1")
        connection.close()
        with pytest.raises(StoredRowInvalid, match="kind='task' key='one'"):
            await _run(log, _command("second", _Task(name="one", owner="you")))
        assert await log.high_water() == LogPosition(1)
    finally:
        await log.close()


async def _create_context(path: Path, *first: BaseModel) -> SQLiteMessageLog:
    definitions = EffectiveMessageDefinitionRegistry(
        build_instance_message_definitions()
    )
    return await SQLiteMessageLog.create_exclusive(
        path,
        definitions=definitions,
        scope=MessageScope.CONTEXT,
        owner_id=LogOwnerId("research"),
        first_rows=lambda store: _Rows(store, LogPosition(0)).put(*first),
    )


@pytest.mark.anyio
async def test_a_context_store_starts_with_its_rows_and_belongs_to_its_context(
    tmp_path: Path,
) -> None:
    path = tmp_path / "domain.db"
    task = _Task(name="one", owner="me")
    log = await _create_context(path, _Owner(context_id="research"), task)
    try:
        assert await log.read_rows(_tasks) == (task,)
        assert await log.high_water() == LogPosition(0)
    finally:
        await log.close()

    validate_existing_store(path)
    definitions = EffectiveMessageDefinitionRegistry(
        build_instance_message_definitions()
    )
    for scope, owner in (
        (MessageScope.CONTEXT, "another"),
        (MessageScope.INSTANCE, "local"),
    ):
        with pytest.raises(StoreRefused, match="belongs to another"):
            await SQLiteMessageLog.open(
                path,
                definitions=definitions,
                scope=scope,
                owner_id=LogOwnerId(owner),
            )


@pytest.mark.anyio
@pytest.mark.parametrize("first", [(), (_Owner(context_id="another"),)])
async def test_a_context_store_without_its_own_row_is_not_created(
    tmp_path: Path, first: tuple[BaseModel, ...]
) -> None:
    path = tmp_path / "domain.db"
    with pytest.raises(ValueError, match="must hold its own"):
        await _create_context(path, *first)
    assert list(tmp_path.iterdir()) == []
