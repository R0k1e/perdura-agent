"""A bundle names the executions of a stored Context, with no Host running."""

from pathlib import Path

import pytest
from helpers.context_store import CONTEXT, open_context_store
from helpers.conversation_rows import running_code
from perdura.abi.plugin.endpoint import context_endpoint_id
from perdura.infra.diagnostics.bundle_questions import bundled_context
from perdura.infra.diagnostics.message_log_access import (
    SqliteDiagnosticsMessageLogReader,
)
from perdura.kernel.context.code_run_state import (
    ContextInferenceOrigin,
    InferenceAdmission,
    InferenceLifecycle,
)
from perdura.kernel.context.configuration_reference import RunConfigurationRef
from perdura.primitive.identities import MessageId, OccurredAt, OperationId, RunId

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.context")]


def _admitted(name: str, at: float, run_id: str | None = None) -> InferenceAdmission:
    return InferenceAdmission(
        context_id=CONTEXT,
        origin=ContextInferenceOrigin(
            operation_id=OperationId(name),
            input_message_id=MessageId(f"{name}-input"),
            run_id=None if run_id is None else RunId(run_id),
        ),
        admission_message_id=MessageId(f"{name}-admitted"),
        admitted_at=OccurredAt(at),
        request_message_id=MessageId(f"{name}-input"),
        configuration_ref=RunConfigurationRef(sha256="0" * 64, size=1),
        request_flags={},
        permission_goal_epoch=0,
        goal_revision=0,
        responsible_endpoint_id=context_endpoint_id(CONTEXT),
        lifecycle=InferenceLifecycle(),
    )


async def test_executions_carry_the_address_people_use(tmp_path: Path) -> None:
    path = tmp_path / "domain.db"
    native, released, without = (running_code(name)[2] for name in "abc")
    store = await open_context_store(
        path,
        _admitted("later", 3.0),
        _admitted("converted", 2.0, "run"),
        native.model_copy(update={"inference_id": OperationId("later")}),
        released.model_copy(update={"run_id": RunId("run")}),
        without,
    )
    position = await store.read(lambda rows: rows.position)
    # The Host still holds the store open.
    answer = SqliteDiagnosticsMessageLogReader(path).read(bundled_context)
    await store.log.close()
    assert answer.metadata.context_id == CONTEXT
    assert answer.position == position
    assert list(answer.origins) == ["run", "later"]
    assert answer.execution_of == {"run-a": "later", "run-b": "run"}
    assert SqliteDiagnosticsMessageLogReader(path).read(bundled_context) == answer
