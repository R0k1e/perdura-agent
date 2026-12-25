from __future__ import annotations

from pathlib import Path

import pytest
from helpers.lived_context import LivedContext, open_lived_context
from perdura.abi.execution.syscall import (
    CodeRunOperationOrigin,
    SyscallName,
    SyscallRequest,
)
from perdura.abi.notice.message import MessageAuthority
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.rows import OPERATION
from perdura.kernel.syscall.commands import (
    RECORD_OPERATION,
    RecordOperation,
    RecordSyscallRequest,
)
from perdura.primitive.identities import MessageId, OccurredAt, OperationId
from perdura.primitive.object_identity import ObjectKind, is_short_object_id
from perdura.primitive.operation_identity import derive_operation_id


async def _requests(
    context: LivedContext, identity: OperationId, claim_id: MessageId, tool: str
) -> None:
    at = OccurredAt(context.time + 1.0)
    await context.happens(
        RECORD_OPERATION,
        RecordOperation(
            operation_id=identity,
            occurred_at=at,
            request=RecordSyscallRequest(
                operation_id=identity,
                context_id=context.store.context_id,
                run_id=None,
                origin=CodeRunOperationOrigin(claim_message_id=claim_id),
                request=SyscallRequest(
                    name=SyscallName(tool),
                    result_authority=MessageAuthority.RUNTIME,
                    arguments={},
                ),
                message_id=MessageId(f"{tool}:requested"),
                occurred_at=at,
                deadline_at=None,
                host_handle_source_operation_id=None,
            ),
        ),
    )


async def test_a_second_operation_with_a_stored_short_identity_is_refused(
    tmp_path: Path,
) -> None:
    identity = OperationId(derive_operation_id(step_id="step-one", operation_ordinal=2))
    assert is_short_object_id(identity, ObjectKind.OPERATION)
    context = await open_lived_context(tmp_path / "context.db")
    try:
        claim = await context.runs(
            "code", await context.answers(await context.hears("Start"))
        )
        await _requests(context, identity, claim.claim_id, "web.request")

        with pytest.raises(ContextCommandRefused, match="duplicate request"):
            await _requests(context, identity, claim.claim_id, "file.write")

        held = await context.store.read(lambda rows: rows.get(OPERATION, str(identity)))
        assert held is not None
        assert held.request.name == "web.request"
    finally:
        await context.close()
