"""A Context's exact syscall reads share a verified, retained result body."""

from pathlib import Path

import pytest
from helpers.active_code_run import active_code_run
from helpers.actor_deadline import actor_test_deadline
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
from perdura.abi.notice.message_definition import MessageScope
from perdura.infra.persistence.context.layout import (
    context_resources_root,
    context_store_path,
)
from perdura.infra.persistence.message_log.codec import (
    decode_stored_message,
    stored_row,
)
from perdura.kernel.context.value_index import ResultBodyValue
from perdura.kernel.messaging.command import Command
from perdura.kernel.operation.result_storage import ResultValueRef
from perdura.kernel.resource.models import canonical_resource_locator
from perdura.kernel.syscall.commands import (
    RECORD_SYSCALL_EXECUTION_STARTED,
    RECORD_SYSCALL_REQUEST,
    RECORD_SYSCALL_SUCCESS,
    RecordSyscallExecutionStarted,
    RecordSyscallRequest,
    RecordSyscallSuccess,
)
from perdura.kernel.syscall.messages import SyscallSucceeded
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    LogPosition,
    MessageId,
    OccurredAt,
    OperationId,
)
from perdura.primitive.json import canonical_json

pytestmark = pytest.mark.contract_family("runtime.storage")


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
    commands = (
        Command(
            command_id=CommandId(f"{identity}:request"),
            name=RECORD_SYSCALL_REQUEST,
            data=RecordSyscallRequest(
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
            ),
        ),
        Command(
            command_id=CommandId(f"{identity}:start"),
            name=RECORD_SYSCALL_EXECUTION_STARTED,
            data=RecordSyscallExecutionStarted(
                operation_id=operation_id,
                message_id=MessageId(f"{identity}:start"),
                occurred_at=OccurredAt(7.0),
            ),
        ),
        Command(
            command_id=CommandId(f"{identity}:terminal"),
            name=RECORD_SYSCALL_SUCCESS,
            data=RecordSyscallSuccess(
                operation_id=operation_id,
                result=SyscallResult(value=value),
                message_id=terminal,
                occurred_at=OccurredAt(8.0),
            ),
        ),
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
        definitions = opened.contexts.artifacts_for(context_id).message_definitions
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
        raw = await opened.contexts.read_history(
            context_id, after=LogPosition(0), limit=100
        )
        terminal_ids = tuple(terminal for _, terminal in recorded)
        refs: list[ResultValueRef] = []
        for fact in raw.records:
            if fact.message_id in terminal_ids:
                assert is_string_object_dict(fact.data)
                assert is_string_object_dict(fact.data["result"])
                assert fact.data["result"]["value"] is None
                refs.append(ResultValueRef.model_validate(fact.data["value_ref"]))
        assert len(refs) == len(values)
        assert {ref.blob for ref in refs} == {refs[0].blob}
        resources = context_resources_root(tmp_path, context_id)
        body = resources / canonical_resource_locator(refs[0].blob.sha256)
        assert body.read_bytes() == canonical_json(fetched).encode("utf-8")
        assert body in tuple(resources.glob("sha256/*/*"))
        state = await opened.contexts.snapshot(context_id)
        assert tuple(
            entry
            for entry in state.value_index.entries
            if isinstance(entry, ResultBodyValue)
        ) == (ResultBodyValue.of(refs[0].blob),)

        path = context_store_path(tmp_path, context_id)
        with sqlite_transaction(path) as database:
            for (_, terminal), value in zip(recorded, values, strict=True):
                row = database.execute(
                    "SELECT * FROM message_log WHERE message_id = ?", (terminal,)
                ).fetchone()
                assert row is not None
                decoded = decode_stored_message(
                    stored_row(row, path=path, scope=MessageScope.CONTEXT),
                    path=path,
                    owner_database=path,
                    scope=MessageScope.CONTEXT,
                    definitions=definitions,
                )
                assert isinstance(decoded.data, SyscallSucceeded)
                assert decoded.data.result.value == value

    async with native_external_runs(tmp_path, recover=True) as reopened:
        state = await reopened.contexts.snapshot(context_id)
        assert (
            tuple(
                state.operations.require(operation).succeeded_result.value
                for operation, _ in recorded
            )
            == values
        )
        for (_, terminal), value in zip(recorded, values, strict=True):
            decoded = await reopened.contexts.message(context_id, terminal)
            assert isinstance(decoded.data, SyscallSucceeded)
            assert decoded.data.result.value == value
    assert body.read_bytes() == canonical_json(fetched).encode("utf-8")
