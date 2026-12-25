"""Code is traced to its Inference through its submission, its record, or its Run."""

from pathlib import Path

import pytest
from helpers.context_store import CONTEXT, open_context_store
from helpers.conversation_rows import running_code
from perdura.abi.execution.sandbox_policy import RequestFlags
from perdura.abi.plugin.endpoint import context_endpoint_id
from perdura.kernel.context.code_inference import inference_of_code
from perdura.kernel.context.code_run_state import (
    CodeRunId,
    CodeRunRecord,
    CodeRunSubmission,
    ContextInferenceOrigin,
    InferenceAdmission,
    InferenceTurnRecord,
)
from perdura.kernel.context.configuration_reference import RunConfigurationRef
from perdura.primitive.identities import MessageId, OccurredAt, OperationId, RunId

pytestmark = [
    pytest.mark.anyio,
    pytest.mark.contract_family("runtime.execution"),
]


def _admitted(name: str, run_id: str | None = None) -> InferenceAdmission:
    return InferenceAdmission(
        context_id=CONTEXT,
        origin=ContextInferenceOrigin(
            operation_id=OperationId(name),
            input_message_id=MessageId(f"{name}-input"),
            run_id=None if run_id is None else RunId(run_id),
        ),
        admission_message_id=MessageId(f"{name}-admitted"),
        admitted_at=OccurredAt(1.0),
        request_message_id=MessageId(f"{name}-input"),
        configuration_ref=RunConfigurationRef(sha256="0" * 64, size=1),
        request_flags=RequestFlags(),
        permission_goal_epoch=0,
        goal_revision=0,
        responsible_endpoint_id=context_endpoint_id(CONTEXT),
    )


_SUBMITTED, _CLAIM, _RECORD = running_code("a")
_TURN = InferenceTurnRecord(
    seq=1,
    message_id=MessageId("turn"),
    inference_id=OperationId("direct"),
    turn=0,
    completed_at=OccurredAt(1.0),
    finish_reason="stop",
    usages=(),
)


def _sent(name: str, run_id: str | None = None) -> CodeRunSubmission:
    return _SUBMITTED.model_copy(
        update={"inference_origin": _admitted(name, run_id).origin}
    )


def _recorded(**fields: object) -> CodeRunRecord:
    return _RECORD.model_copy(update=fields)


@pytest.mark.parametrize(
    ("rows", "found"),
    [
        ((_sent("direct"), _RECORD), "direct"),
        # The submission decides, whatever the record says.
        ((_sent("direct"), _recorded(inference_id=OperationId("released"))), "direct"),
        ((_sent("gone", "run"), _RECORD), "released"),
        ((_recorded(inference_id=OperationId("direct")),), "direct"),
        ((_TURN, _recorded(turn_message_id=MessageId("turn"))), "direct"),
        ((_recorded(run_id=RunId("run")),), "released"),
        ((_recorded(run_id=RunId("another")),), None),
        # A subscription's code has no Inference.
        ((_SUBMITTED, _RECORD), None),
        ((), None),
    ],
)
async def test_the_inference_of_code(tmp_path: Path, rows, found: str | None) -> None:
    store = await open_context_store(
        tmp_path / "domain.db", _admitted("direct"), _admitted("released", "run"), *rows
    )
    answer = await store.read(
        lambda reader: inference_of_code(reader, _RECORD.code_run_id)
    )
    assert (None if answer is None else str(answer.origin.operation_id)) == found
    await store.log.close()


@pytest.mark.parametrize(
    "row", [_sent("gone"), _recorded(inference_id=OperationId("gone"))]
)
async def test_a_named_inference_must_exist(tmp_path: Path, row) -> None:
    store = await open_context_store(tmp_path / "domain.db", row)
    with pytest.raises(ValueError, match="requires its recorded Inference"):
        await store.read(lambda rows: inference_of_code(rows, CodeRunId("run-a")))
    await store.log.close()
