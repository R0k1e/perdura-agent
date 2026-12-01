"""Recorded Step origins identify the actual Context, Run and Step."""

import pytest
from helpers.python_values import encoded_python_value
from perdura.abi.context import ContextRevision
from perdura.kernel.execution.namespace_state import StepRuntimePreparation
from perdura.kernel.execution.runtime_context import (
    RecordedStepRuntimeContext,
    StepContextBinding,
    StepDashboardBinding,
    StepParentBinding,
    StepRuntimeContext,
)
from perdura.primitive.identities import (
    ChannelId,
    ContextId,
    EndpointId,
    OccurredAt,
    RunId,
    StepId,
    StepSeq,
)
from pydantic import ValidationError


def test_recorded_step_context_roundtrips_exact_native_origin(tmp_path):
    context_id = ContextId("context/opaque")
    run_id = RunId("invocation/opaque")
    context = StepRuntimeContext(
        context_id=context_id,
        run_id=run_id,
        step_id=StepId("opaque-step"),
        endpoint_id=EndpointId("context:context/opaque"),
        step=StepSeq(3),
        context=StepContextBinding(
            revision=ContextRevision(context_id=context_id, revision=7),
            goal="Goal",
        ),
        started_at=OccurredAt(1),
        dashboard=StepDashboardBinding(
            session_id="session",
            channel_id="channel",
            context_id=context_id,
            owner_context_id=context_id,
            status="active",
            display_name="Operator",
        ),
    )
    recorded = RecordedStepRuntimeContext.record(context)
    assert isinstance(recorded.data, dict)
    decoded = recorded.decode()
    assert decoded == context
    assert decoded.context_id == context_id
    assert decoded.run_id == run_id
    assert decoded.step_id == StepId("opaque-step")
    prepared = StepRuntimePreparation.from_context(
        decoded,
        user_root=tmp_path,
        workdir=tmp_path,
        shared=tmp_path / "shared",
        arguments=encoded_python_value({}),
        return_contract=None,
    )
    assert prepared.portable_context() == decoded
    parent_binding = StepParentBinding(
        channel_id=ChannelId("parent-channel"),
        owner_context_id=context_id,
    )
    child_context = context.model_copy(update={"parent": parent_binding})
    child_recorded = RecordedStepRuntimeContext.record(child_context)
    assert child_recorded.decode() == child_context
    assert child_recorded.data["parent"] == {
        "channel_id": "parent-channel",
        "owner_context_id": str(context_id),
    }
    prepared_child = StepRuntimePreparation.from_context(
        child_recorded.decode(),
        user_root=tmp_path,
        workdir=tmp_path,
        shared=tmp_path / "shared",
        arguments=encoded_python_value({}),
        return_contract=None,
    )
    assert prepared_child.parent == parent_binding
    assert prepared_child.portable_context() == child_context
    foreign = context.model_dump(mode="python")
    foreign["context_id"] = ContextId("foreign")
    with pytest.raises(ValidationError, match="another Context or Run"):
        StepRuntimeContext.model_validate(foreign)
    foreign_dashboard = context.model_dump(mode="python")
    foreign_dashboard["dashboard"]["owner_context_id"] = ContextId("foreign")
    with pytest.raises(ValidationError, match="another Context or Run"):
        StepRuntimeContext.model_validate(foreign_dashboard)
