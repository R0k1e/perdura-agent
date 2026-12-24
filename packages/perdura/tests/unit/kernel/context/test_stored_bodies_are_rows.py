"""Stored bytes stay while a row names them, and only then may be deleted."""

from hashlib import sha256
from pathlib import Path

import pytest
from helpers.context_store import CONTEXT, SOURCE, open_context_store
from helpers.conversation_rows import code_call, code_claim
from helpers.row_commands import commit, refuse
from perdura.abi.execution.python_value import PythonValueId
from perdura.abi.execution.syscall import (
    OperationOutcome,
    OperationPhase,
    SyscallResult,
)
from perdura.abi.plugin.resource import MediaType, ResourceDigest
from perdura.abi.tool.handle_ready import CodeHandleIdentity
from perdura.kernel.context.code_run_state import CodeRunOutcome, CodeRunSettlement
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.rows import VALUE, ContextTransaction
from perdura.kernel.context.value_commands import ADOPT_VALUES, AdoptValues
from perdura.kernel.context.value_index import ResultBodyValue, StoredValue, ValueKind
from perdura.kernel.context.value_rows import (
    VALUE_COMMANDS,
    committed_digests,
    discardable_digests,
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


async def test_cleanup_deletes_only_python_values_nothing_names(tmp_path: Path) -> None:
    returned, handled = _value("returned"), _value("handled")
    unnamed = _value("unnamed")
    shares_text = _value("shares text", body="text")
    shares_file = _value("shares file", body="file")
    text = _value("text", ValueKind.LONG_TEXT)
    settlement = CodeRunSettlement(
        claim=code_claim("done"),
        outcome=CodeRunOutcome.SUCCEEDED,
        result=returned.ref,
    )
    handle = code_call(
        "handle",
        "code",
        {
            "identity": CodeHandleIdentity(code_id="code-1", name="watcher").model_dump(
                mode="json"
            )
        },
    ).model_copy(
        update={
            "phase": OperationPhase.SETTLED,
            "outcome": OperationOutcome.SUCCEEDED,
            "result": SyscallResult(value=handled.ref.model_dump(mode="json")),
            "terminal_message_id": MessageId("handle:done"),
            "terminal_at": OccurredAt(1.5),
        }
    )
    body = ResultBodyValue(digest=_digest("body"), size=ByteCount(4))
    store = await open_context_store(
        tmp_path / "domain.db",
        *(returned, handled, unnamed, shares_text, shares_file, text, body),
        settlement,
        handle,
        _resource("file", body="file"),
    )

    assert await store.read(discardable_digests) == {unnamed.digest}
    assert await store.read(committed_digests) == {
        item.digest for item in (returned, handled, unnamed, text, body)
    } | {_digest("file")}
    await store.log.close()


async def test_cleanup_waits_while_something_may_still_write_a_value(
    tmp_path: Path,
) -> None:
    store = await open_context_store(tmp_path / "domain.db", _value("unnamed"))
    claim, call = code_claim("busy"), code_call("busy", "tool", {})

    for row in (claim, call):
        await store.step(lambda tx, row=row: tx.put(row))
        assert await store.read(discardable_digests) is None
        await store.step(lambda tx, row=row: tx.delete(row))

    def waits_for_activation(tx: ContextTransaction) -> None:
        tx.put(tx.context.model_copy(update={"creation_requires_activation": True}))

    await store.step(waits_for_activation)
    assert await store.read(discardable_digests) is None

    await store.step(
        lambda tx: tx.put(
            tx.context.model_copy(update={"creation_message_id": MessageId("created")})
        )
    )
    assert await store.read(discardable_digests) == {_digest("unnamed")}
    await store.log.close()
