"""A call that ends with a large result stores the result once, as a file.

The command that settles the call writes its row and appends its fact in one
commit. Both keep a reference to the file, and both read the whole result back.
"""

import sqlite3
from contextlib import closing
from hashlib import sha256
from pathlib import Path

import pytest
from helpers.context_store import CONTEXT, SOURCE, ContextStore, open_context_store
from perdura.abi.execution.syscall import (
    CodeRunOperationOrigin,
    SyscallName,
    SyscallRequest,
    SyscallResult,
)
from perdura.abi.json import JsonValue
from perdura.abi.notice.message import Message, MessageAuthority, MessageMeta
from perdura.abi.notice.message_name import MessageName
from perdura.kernel.context.rows import OPERATION, ContextTransaction
from perdura.kernel.messaging.row_commands import row_command
from perdura.kernel.operation.records import NativeOperationState
from perdura.kernel.operation.result_storage import result_value_ref
from perdura.kernel.syscall.messages import (
    SYSCALL_EXECUTION_STARTED,
    SYSCALL_REQUESTED,
    SYSCALL_SUCCEEDED,
    SyscallExecutionStarted,
    SyscallRequested,
    SyscallSucceeded,
    reduce_syscall_message,
)
from perdura.primitive.identities import (
    CommandName,
    MessageId,
    OccurredAt,
    OperationId,
)

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.persistence")]

_CALL = OperationId("fetch")
_REQUEST = MessageId("requested")


async def _commit(
    store: ContextStore,
    name: MessageName,
    data: SyscallRequested | SyscallExecutionStarted | SyscallSucceeded,
    *,
    message_id: MessageId,
    at: float,
) -> None:
    """Write the row of the call and append the fact, in one command."""

    fact = Message(
        meta=MessageMeta(
            id=message_id,
            name=name,
            at=OccurredAt(at),
            source=SOURCE,
            caused_by=None if message_id == _REQUEST else _REQUEST,
        ),
        data=data,
    )

    def write(tx: ContextTransaction, _: object) -> None:
        held = tx.get(OPERATION, str(_CALL))
        before = NativeOperationState(operations=() if held is None else (held,))
        tx.put(reduce_syscall_message(before, fact).require(_CALL))
        tx.fact(
            fact.meta.id,
            name,
            data,
            at=fact.meta.at,
            source=SOURCE,
            caused_by=fact.meta.caused_by,
        )

    command = CommandName("test.record")
    await store.run(
        {command: row_command(type(data), write)},
        command,
        data,
        command_id=f"record-{message_id}",
    )


async def test_the_row_and_the_fact_of_a_settled_call_refer_to_one_file(
    tmp_path: Path,
) -> None:
    path = tmp_path / "domain.db"
    # Digests hardly compress, so a copy left in the store shows in its size.
    value: JsonValue = {
        "status": 200,
        "text": "".join(sha256(bytes([n])).hexdigest() for n in range(200)),
    }
    settled = SyscallSucceeded(
        operation_id=_CALL,
        result=SyscallResult(value=value),
        value_ref=result_value_ref("web.request", value),
    )
    store = await open_context_store(path)
    try:
        await _commit(
            store,
            SYSCALL_REQUESTED,
            SyscallRequested(
                host_handle_source_operation_id=None,
                operation_id=_CALL,
                context_id=CONTEXT,
                run_id=None,
                origin=CodeRunOperationOrigin(claim_message_id=MessageId("claim")),
                request=SyscallRequest(
                    name=SyscallName("web.request"),
                    result_authority=MessageAuthority.EXTERNAL,
                    arguments={"url": "https://example.test/ledger"},
                ),
                deadline_at=OccurredAt(30),
            ),
            message_id=_REQUEST,
            at=1,
        )
        await _commit(
            store,
            SYSCALL_EXECUTION_STARTED,
            SyscallExecutionStarted(operation_id=_CALL),
            message_id=MessageId("started"),
            at=2,
        )
        assert not list((tmp_path / "resources").rglob("*"))
        await _commit(
            store, SYSCALL_SUCCEEDED, settled, message_id=MessageId("settled"), at=3
        )
        row = await store.read(lambda rows: rows.get(OPERATION, str(_CALL)))
        logged = await store.log.get(MessageId("settled"))
    finally:
        await store.log.close()

    assert row is not None and row.result == settled.result
    assert logged is not None and logged[2].data == settled

    (body,) = (item for item in (tmp_path / "resources").rglob("*") if item.is_file())
    whole = body.stat().st_size
    with closing(sqlite3.connect(path)) as connection:
        (row_size,) = connection.execute(
            "SELECT length(body) FROM object WHERE kind = 'operation'"
        ).fetchone()
        (fact_size,) = connection.execute(
            "SELECT length(data_json) FROM message_log WHERE message_id = 'settled'"
        ).fetchone()
    assert row_size < whole / 8
    assert fact_size < whole / 8
