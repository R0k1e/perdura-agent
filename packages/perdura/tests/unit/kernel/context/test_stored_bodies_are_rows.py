"""Stored bytes stay while a row names them."""

import sqlite3
from contextlib import closing
from hashlib import sha256
from pathlib import Path

import pytest
from helpers.context_store import CONTEXT, SOURCE, open_context_store
from helpers.row_commands import commit, refuse
from perdura.abi.execution.python_value import PythonValueId
from perdura.abi.plugin.resource import MediaType, ResourceDigest
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.rows import VALUE
from perdura.kernel.context.value_commands import ADOPT_VALUES, AdoptValues
from perdura.kernel.context.value_index import ResultBodyValue, StoredValue, ValueKind
from perdura.kernel.context.value_rows import (
    VALUE_COMMANDS,
    committed_digests,
)
from perdura.kernel.resource.commands import (
    RegisterResource,
    register_resource_command_name,
)
from perdura.kernel.resource.context_rows import (
    context_resource_commands,
    registered_resource,
)
from perdura.kernel.resource.errors import ResourceNotRegistered
from perdura.kernel.resource.models import (
    ByteCount,
    ResourceRecord,
    ResourceScope,
    canonical_resource_locator,
)
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    OccurredAt,
    ResourceId,
)

_REGISTER = register_resource_command_name(ResourceScope.CONTEXT)


def _digest(text: str) -> ResourceDigest:
    return ResourceDigest(sha256(text.encode()).hexdigest())


def _value(
    name: str, kind: ValueKind = ValueKind.PYTHON_VALUE, *, body: str | None = None
) -> StoredValue:
    return StoredValue(
        kind=kind,
        python_value_id=PythonValueId(_digest(name)),
        digest=_digest(body or name),
    )


def _resource(name: str, *, body: str) -> ResourceRecord:
    return ResourceRecord(
        resource_id=ResourceId(name),
        digest=_digest(body),
        size=ByteCount(len(body)),
        media_type=MediaType("text/plain"),
        locator=canonical_resource_locator(_digest(body)),
    )


def _adopts(*values: StoredValue, context: ContextId = CONTEXT) -> AdoptValues:
    return AdoptValues(
        context_id=context,
        values=values,
        message_id=MessageId("adopted"),
        occurred_at=OccurredAt(2.0),
        source=SOURCE,
    )


async def test_adoption_indexes_each_value_once(tmp_path: Path) -> None:
    held, fresh = _value("held"), _value("fresh")
    store = await open_context_store(tmp_path / "domain.db", held)

    await commit(
        store,
        VALUE_COMMANDS,
        ADOPT_VALUES,
        _adopts(held, fresh),
        command_id="adopt",
    )

    assert await store.read(lambda rows: rows.all(VALUE)) == (held, fresh)
    await refuse(
        store,
        VALUE_COMMANDS,
        ADOPT_VALUES,
        _adopts(held, fresh),
        error=ContextCommandRefused,
        match="already indexed",
    )
    await refuse(
        store,
        VALUE_COMMANDS,
        ADOPT_VALUES,
        _adopts(_value("other"), context=ContextId("context-2")),
        error=ContextCommandRefused,
        match="another Context",
    )
    await store.log.close()


async def test_a_resource_is_registered_once_and_only_with_its_bytes(
    tmp_path: Path,
) -> None:
    store = await open_context_store(tmp_path / "domain.db")
    damaged = _resource("damaged", body="damaged")
    commands = context_resource_commands(
        lambda context_id, record: context_id == CONTEXT and record != damaged
    )

    def registers(record: ResourceRecord, message: str) -> RegisterResource:
        return RegisterResource(
            record=record, message_id=MessageId(message), occurred_at=OccurredAt(2.0)
        )

    record = _resource("report", body="text")
    facts = await commit(
        store, commands, _REGISTER, registers(record, "first"), command_id="register"
    )

    assert facts == ("context.resource_registered",)
    assert (
        await store.read(lambda rows: registered_resource(rows, record.resource_id))
        == record
    )
    await refuse(
        store,
        commands,
        _REGISTER,
        registers(record, "second"),
        error=ValueError,
        match="already registered",
    )
    await refuse(
        store,
        commands,
        _REGISTER,
        registers(damaged, "third"),
        error=ValueError,
        match="requires verified content integrity",
    )
    with pytest.raises(ResourceNotRegistered, match="scope='context'"):
        await store.read(lambda rows: registered_resource(rows, ResourceId("absent")))
    await store.log.close()


async def test_an_opening_keeps_the_bytes_of_every_value_and_resource(
    tmp_path: Path,
) -> None:
    value, text = _value("value"), _value("text", ValueKind.LONG_TEXT)
    body = ResultBodyValue(digest=_digest("body"), size=ByteCount(4))
    store = await open_context_store(
        tmp_path / "domain.db", value, text, body, _resource("file", body="file")
    )

    # No other row names the value: the Agent may still ask for it.
    assert await store.read(committed_digests) == {
        *(item.digest for item in (value, text, body)),
        _digest("file"),
    }
    await store.log.close()


async def test_an_opening_reads_no_value_to_keep_its_bytes(tmp_path: Path) -> None:
    path, value = tmp_path / "domain.db", _value("value")
    store = await open_context_store(path, value)
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute("UPDATE object SET body = X'7b7d' WHERE kind = 'value'")
    assert await store.read(committed_digests) == {value.digest}
    await store.log.close()
