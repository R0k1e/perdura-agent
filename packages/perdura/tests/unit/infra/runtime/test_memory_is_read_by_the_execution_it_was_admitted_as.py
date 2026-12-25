"""Memory is open to an admitted Inference or a call its code still waits for."""

from dataclasses import replace
from pathlib import Path

import pytest
from helpers.context_store import CONTEXT, open_context_store
from helpers.conversation_rows import code_call, running_code
from perdura.abi.execution.sandbox_policy import RequestFlags
from perdura.abi.plugin.endpoint import context_endpoint_id
from perdura.app.context_actor_access import ContextAccessDenied
from perdura.app.context_memory_access import NativeMemoryCaller
from perdura.infra.runtime.memory_caller_question import admitted_memory_caller
from perdura.kernel.context.code_run_state import (
    ContextInferenceOrigin,
    InferenceAdmission,
    InferenceLifecycle,
)
from perdura.kernel.context.configuration_reference import RunConfigurationRef
from perdura.kernel.context.unread_configuration import UnreadRunConfiguration
from perdura.primitive.identities import MessageId, OccurredAt, OperationId

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("permission.admission")]

_ADMITTED = InferenceAdmission(
    context_id=CONTEXT,
    origin=ContextInferenceOrigin(
        operation_id=OperationId("inference"), input_message_id=MessageId("input")
    ),
    admission_message_id=MessageId("admitted"),
    admitted_at=OccurredAt(1.0),
    request_message_id=MessageId("input"),
    configuration_ref=RunConfigurationRef(sha256="0" * 64, size=1),
    request_flags=RequestFlags(),
    permission_goal_epoch=0,
    goal_revision=0,
    responsible_endpoint_id=context_endpoint_id(CONTEXT),
    lifecycle=InferenceLifecycle(),
)
_SUBMITTED, _CLAIM, _RECORD = running_code("a")
_CALL = code_call("a", "files.read", {"path": "note.md"})
_ROWS = (
    _ADMITTED,
    _SUBMITTED.model_copy(update={"inference_origin": _ADMITTED.origin}),
    _CLAIM,
    _RECORD,
    _CALL,
)
_INFERENCE = NativeMemoryCaller(
    context_id=CONTEXT,
    configuration=UnreadRunConfiguration.named("0" * 64),
    permission_goal_epoch=0,
    security=RequestFlags(),
    inference=_ADMITTED.model_copy(update={"lifecycle": None}),
)
_CODE = replace(_INFERENCE, operation_id=_CALL.operation_id, claim_id=_CLAIM.claim_id)


@pytest.mark.parametrize("caller", [_INFERENCE, _CODE])
async def test_the_admitted_execution_reads(
    tmp_path: Path, caller: NativeMemoryCaller
) -> None:
    store = await open_context_store(tmp_path / "domain.db", *_ROWS)
    now = await store.read(lambda rows: admitted_memory_caller(rows, caller))
    assert now.record.context_id == CONTEXT
    await store.log.close()


@pytest.mark.parametrize(
    ("caller", "reason"),
    [
        (replace(_INFERENCE, permission_goal_epoch=1), "another goal"),
        (
            replace(_INFERENCE, configuration=UnreadRunConfiguration.named("1" * 64)),
            "its admitted Inference",
        ),
        (
            replace(
                _INFERENCE, inference=_ADMITTED.model_copy(update={"goal_revision": 1})
            ),
            "its admitted Inference",
        ),
        (replace(_CODE, claim_id=MessageId("claim-b")), "its CodeRun claim"),
        (replace(_CODE, operation_id=OperationId("gone")), "its CodeRun claim"),
        (replace(_CODE, inference=None), "another originating Inference"),
        (replace(_INFERENCE, inference=None), "no admitted execution"),
    ],
)
async def test_any_other_caller_is_refused(
    tmp_path: Path, caller: NativeMemoryCaller, reason: str
) -> None:
    store = await open_context_store(tmp_path / "domain.db", *_ROWS)
    with pytest.raises(ContextAccessDenied, match=reason):
        await store.read(lambda rows: admitted_memory_caller(rows, caller))
    await store.log.close()
