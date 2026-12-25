"""A Context's exact syscall reads share a verified, retained result body."""

import json
from pathlib import Path

import pytest
from helpers.active_code_run import active_code_run
from helpers.actor_deadline import actor_test_deadline
from helpers.context_view import view_context
from helpers.native_external_runs import native_external_runs
from helpers.sqlite_transaction import sqlite_transaction
from perdura.abi.execution.syscall import (
    CodeRunOperationOrigin,
    SyscallName,
    SyscallRequest,
    SyscallResult,
)
from perdura.abi.json import JsonValue, is_string_object_dict
from perdura.abi.notice.message import MessageAuthority
from perdura.infra.persistence.context.layout import (
    context_resources_root,
    context_store_path,
)
from perdura.infra.persistence.message_log.payload_bytes import decode_payload_bytes
from perdura.kernel.context.value_index import ResultBodyValue
from perdura.kernel.messaging.command import Command
from perdura.kernel.operation.result_storage import ResultValueRef
from perdura.kernel.resource.models import canonical_resource_locator
from perdura.kernel.syscall.commands import (
    RECORD_OPERATION,
    OperationEnd,
    OperationOutcome,
    RecordOperation,
    RecordSyscallExecutionStarted,
    RecordSyscallRequest,
)
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    LogPosition,
    MessageId,
    OccurredAt,
    OperationId,
)
from perdura.primitive.json import canonical_json


async def _settle(
    opened,
    context_id: ContextId,
    claim_id: MessageId,
    *,
    name: SyscallName,
    value: JsonValue,
    identity: str,
) -> tuple[OperationId, MessageId]:
    operation_id = OperationId(identity)
    terminal = MessageId(f"{identity}:terminal")
    request = RecordSyscallRequest(
        operation_id=operation_id,
        context_id=context_id,
        run_id=None,
        origin=CodeRunOperationOrigin(claim_message_id=claim_id),
        request=SyscallRequest(
            name=name, result_authority=MessageAuthority.RUNTIME, arguments={}
        ),
        message_id=MessageId(f"{identity}:request"),
        occurred_at=OccurredAt(6.0),
        deadline_at=None,
        host_handle_source_operation_id=None,
    )
    records = (
        RecordOperation(
            operation_id=operation_id,
            occurred_at=OccurredAt(7.0),
            request=request,
            started=RecordSyscallExecutionStarted(
                operation_id=operation_id,
                message_id=MessageId(f"{identity}:start"),
                occurred_at=OccurredAt(7.0),
            ),
        ),
        RecordOperation(
            operation_id=operation_id,
            occurred_at=OccurredAt(8.0),
            end=OperationEnd(
                outcome=OperationOutcome.SUCCEEDED,
                result=SyscallResult(value=value),
            ),
            end_message_id=terminal,
        ),
    )
    commands = tuple(
        Command(
            command_id=CommandId(f"{identity}:{ordinal}"),
            name=RECORD_OPERATION,
            data=record,
        )
        for ordinal, record in enumerate(records)
    )
    for command in commands:
        await opened.commands.submit(
            context_id, command, deadline=actor_test_deadline()
        )
    return operation_id, terminal


@pytest.mark.anyio
async def test_two_reads_share_exact_fetched_bytes_and_survive_reopen(
    tmp_path: Path,
) -> None:
    fetched: JsonValue = {"status_code": 200, "text": "exact café bytes " * 200}
    wrapped: JsonValue = {
        "kind": "succeeded",
        "result": {"value": fetched, "committed_message_ids": ["web-observation"]},
    }
    values = (fetched, wrapped, wrapped)
    async with active_code_run(tmp_path) as (opened, context_id, claim):
        recorded = []
        for ordinal, value in enumerate(values):
            recorded.append(
                await _settle(
                    opened,
                    context_id,
                    claim.claim_id,
                    name=SyscallName(
                        "web.request" if ordinal == 0 else "operation.result.read"
                    ),
                    value=value,
                    identity=f"shared-result-{ordinal}",
                )
            )
        path = context_store_path(tmp_path, context_id)
        with sqlite_transaction(path) as database:
            stored = {
                key: json.loads(decode_payload_bytes(body))
                for key, body in database.execute(
                    "SELECT key, body FROM object WHERE kind = 'operation'"
                )
            }
        refs: list[ResultValueRef] = []
        for operation, _ in recorded:
            assert stored[operation]["result"]["value"] is None
            refs.append(ResultValueRef.model_validate(stored[operation]["value_ref"]))
        assert len(refs) == len(values)
        assert {ref.blob for ref in refs} == {refs[0].blob}
        resources = context_resources_root(tmp_path, context_id)
        body = resources / canonical_resource_locator(refs[0].blob.sha256)
        assert body.read_bytes() == canonical_json(fetched).encode("utf-8")
        assert body in tuple(resources.glob("sha256/*/*"))
        state = await view_context(opened.contexts, context_id)
        assert tuple(
            entry for entry in state.values if isinstance(entry, ResultBodyValue)
        ) == (ResultBodyValue.of(refs[0].blob),)

        # The log names each call; raw history says what its row holds.
        raw = await opened.contexts.read_history(
            context_id, after=LogPosition(0), limit=100
        )
        ends = {record.message_id: record for record in raw.records}
        for (operation, terminal), value in zip(recorded, values, strict=True):
            asked = ends[MessageId(f"{operation}:request")]
            assert is_string_object_dict(asked.data)
            assert set(asked.data) == {"operation_id", "origin", "name"}
            assert ends[terminal].data == {"operation_id": operation}
            assert asked.named == ends[terminal].named
            named = ends[terminal].named
            assert named is not None and is_string_object_dict(named.stored)
            assert is_string_object_dict(named.stored["result"])
            assert named.stored["result"]["value"] == value

    async with native_external_runs(tmp_path, recover=True) as reopened:
        state = await view_context(reopened.contexts, context_id)
        assert (
            tuple(
                state.operation(operation).succeeded_result.value
                for operation, _ in recorded
            )
            == values
        )
    assert body.read_bytes() == canonical_json(fetched).encode("utf-8")
