"""A call that ends with a large result stores the result once, as a file.

The command that settles the call writes its row and appends its fact in one
commit. Both keep a reference to the file, and both read the whole result back.
"""

import sqlite3
from contextlib import closing
from hashlib import sha256
from pathlib import Path

import pytest
from helpers.lived_context import open_lived_context
from perdura.abi.execution.syscall import OperationOutcome, SyscallResult
from perdura.abi.json import JsonValue
from perdura.kernel.operation.result_storage import result_value_ref
from perdura.kernel.syscall.commands import (
    RECORD_OPERATION,
    OperationEnd,
    RecordOperation,
)
from perdura.primitive.identities import MessageId, OccurredAt

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.persistence")]


async def test_the_row_and_the_fact_of_a_settled_call_refer_to_one_file(
    tmp_path: Path,
) -> None:
    path = tmp_path / "domain.db"
    # Digests hardly compress, so a copy left in the store shows in its size.
    value: JsonValue = {
        "status": 200,
        "text": "".join(sha256(bytes([n])).hexdigest() for n in range(200)),
    }
    held = await open_lived_context(path)
    try:
        claim = await held.runs(
            "code", await held.answers(await held.hears("Fetch the ledger"))
        )
        call = await held.calls(
            claim, "web.request", {"url": "https://example.test/ledger"}
        )
        assert not list((tmp_path / "resources").rglob("*"))
        await held.happens(
            RECORD_OPERATION,
            RecordOperation(
                operation_id=call.operation_id,
                occurred_at=OccurredAt(held.time),
                end=OperationEnd(
                    outcome=OperationOutcome.SUCCEEDED,
                    result=SyscallResult(value=value),
                ),
                end_message_id=MessageId("settled"),
            ),
        )
        row = await held.call(call.operation_id)
        logged = await held.store.log.get(MessageId("settled"))
    finally:
        await held.close()

    assert row.result == SyscallResult(value=value)
    assert logged is not None
    assert logged[2].data.result == SyscallResult(value=value)
    assert logged[2].data.value_ref == result_value_ref("web.request", value)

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
