"""Version 1 Context facts still read after the waits and event actions went.

`fixtures/persisted/context_messages_1` keeps one payload of every Message
whose first version could state a retired mechanism, and the facts that have no
current form.
"""

from __future__ import annotations

import json
import sqlite3
import zlib
from base64 import b64encode
from hashlib import sha256
from pathlib import Path
from typing import TypedDict

import pytest
from helpers.context_definitions import context_message_registry
from helpers.context_store import CONTEXT, open_context_store
from helpers.conversation_rows import state_facts
from perdura.abi.json import JsonObject
from perdura.abi.notice.message_definition import MessageScope
from perdura.abi.notice.message_name import parse_message_name
from perdura.infra.persistence.message_log.codec import persisted_message_payload
from perdura.infra.persistence.message_log.payload_bytes import (
    decode_payload_bytes,
    encode_payload_bytes,
)
from perdura.infra.persistence.message_log.sqlite import SQLiteMessageLog
from perdura.kernel.context.definitions import context_message_definitions
from perdura.kernel.context.message_migrations import (
    CONTEXT_MESSAGE_MIGRATIONS,
    is_retired_fact,
    may_be_retired_fact,
)
from perdura.kernel.execution.runtime_context import StepContextBinding
from perdura.kernel.messaging.log_owner import LogOwnerId
from perdura.kernel.operation.result_storage import (
    HistoryBlob,
    ResultValueCodec,
    ResultValueRef,
)
from perdura.primitive.identities import LogPosition, SchemaVersion
from pydantic import TypeAdapter

_FIXTURE = (
    Path(__file__).parents[3]
    / "fixtures"
    / "persisted"
    / "context_messages_1"
    / "payloads.json"
)


class _Payloads(TypedDict):
    current: dict[str, JsonObject]
    retired: dict[str, JsonObject]


_PAYLOADS = TypeAdapter(_Payloads).validate_json(_FIXTURE.read_bytes())
_FIRST = SchemaVersion(1)


def test_every_migrated_message_has_a_retained_first_version() -> None:
    assert {parse_message_name(name) for name in _PAYLOADS["current"]} == set(
        CONTEXT_MESSAGE_MIGRATIONS
    )


@pytest.mark.parametrize("name", sorted(_PAYLOADS["current"]))
def test_a_first_version_payload_reads_in_the_current_shape(name: str) -> None:
    payload = _PAYLOADS["current"][name]
    definition = next(
        item for item in context_message_definitions() if str(item.name) == name
    )
    stored = persisted_message_payload(definition.name, definition.payload_model())
    assert not is_retired_fact(name, payload)
    with pytest.raises(ValueError):
        stored.model_validate(payload)

    current = definition.current_json(payload, from_version=_FIRST)

    assert stored.model_validate(current)
    assert definition.current_json(current, from_version=definition.schema_version) == (
        current
    )


def test_a_ready_handle_keeps_what_the_error_of_its_call_said() -> None:
    failed = _PAYLOADS["current"]["syscall.failed"]
    ready: JsonObject = {
        "context_id": "context-1",
        "owner_run_id": "run-1",
        "operation": "shell",
        "content_authority": "runtime",
    }
    definition = next(
        item
        for item in context_message_definitions()
        if str(item.name) == "syscall.failed"
    )
    current = definition.current_json(
        {**failed, "handle_ready": ready}, from_version=_FIRST
    )
    error = failed["error"]
    assert isinstance(error, dict)
    assert current == {
        "operation_id": failed["operation_id"],
        "handle_ready": {**ready, "error_summary": error["agent_sentence"]},
    }


@pytest.mark.parametrize("name", sorted(_PAYLOADS["retired"]))
def test_a_fact_about_a_retired_mechanism_is_recognized(name: str) -> None:
    assert may_be_retired_fact(name)
    assert is_retired_fact(name, _PAYLOADS["retired"][name])


@pytest.mark.parametrize("compressed", [False, True])
def test_the_payload_of_a_step_that_settled_a_wait_stays_readable(
    compressed: bool,
) -> None:
    text = json.dumps({"name": "value " * 20})
    frame = (
        b"\x03" + zlib.compress(text.encode())
        if compressed
        else b"\x02" + text.encode()
    )
    assert decode_payload_bytes(frame) == text
    assert encode_payload_bytes(text)[:1] in (b"\x00", b"\x01")


def test_a_step_recorded_under_a_goal_reads_it_as_the_instructions() -> None:
    binding = StepContextBinding.model_validate(
        {
            "revision": {"context_id": "context-1", "revision": 1},
            "goal": "Prepare the weekly report",
            "arguments_ref": None,
            "return_contract_ref": None,
            "return_contract_excerpt": None,
        }
    )
    assert binding.instructions == "Prepare the weekly report"


def test_a_result_stored_as_random_bytes_reads_as_its_operation_returned_it() -> None:
    body = bytes(range(256)) * 8
    stored = ResultValueRef(
        blob=HistoryBlob(sha256=sha256(body).hexdigest(), size=len(body)),
        codec=ResultValueCodec.ENTROPY_BASE64,
    )
    assert stored.decode(body) == {"data_b64": b64encode(body).decode("ascii")}


@pytest.mark.anyio
async def test_typed_pages_pass_over_retired_facts_and_raw_history_keeps_them(
    tmp_path: Path,
) -> None:
    store = await open_context_store(tmp_path / "written.db")
    await state_facts(store, "before", "retired", "after")
    await store.log.close()
    database = tmp_path / "written.db"
    with sqlite3.connect(database) as connection:
        (retired,) = connection.execute(
            "SELECT seq FROM message_log WHERE message_id = 'retired'"
        ).fetchone()
        connection.execute(
            "UPDATE message_log SET name = 'work.wait.registered', "
            "schema_version = 1, data_json = ? WHERE seq = ?",
            (
                encode_payload_bytes(
                    json.dumps(_PAYLOADS["retired"]["work.wait.registered"])
                ),
                retired,
            ),
        )
    log = await SQLiteMessageLog.open_read_only(
        database,
        definitions=context_message_registry(),
        scope=MessageScope.CONTEXT,
        owner_id=LogOwnerId(str(CONTEXT)),
    )
    try:
        high_water = int(await log.high_water())
        typed = await log.read_after(LogPosition(retired - 2), limit=2)
        raw = await log.read_history(after=LogPosition(0), limit=high_water)
    finally:
        await log.close()
    assert [int(position) for position, _, _ in typed] == [retired - 1, retired + 1]
    assert "work.wait.registered" in {record.message_name for record in raw.records}
