"""Native Context projections preserve owner identity and evidence meaning."""

from __future__ import annotations

import pytest
from perdura.abi.context import ContextRevision
from perdura.abi.execution.context import ExecutionSettings
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.plugin.permission import PermissionConfiguration
from perdura.contracts.dashboard.context_permissions import (
    ContextPermissionsPatchRequest,
)
from perdura.contracts.dashboard.contexts import (
    DashboardContextPlanCountsView,
    DashboardContextResourceRefView,
    DashboardContextResultListView,
    DashboardContextResultView,
)
from perdura.contracts.dashboard.inference_configuration import (
    DashboardInferenceConfigurationView,
    DashboardInferencePermissionSnapshotView,
    DashboardInferenceSettingOriginView,
)
from perdura.contracts.dashboard.inferences import (
    DashboardCodeRunRef,
    DashboardInferenceDetailView,
    DashboardInferenceSummaryView,
)
from perdura.contracts.messaging.cursor import MessageLogCursor
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    OccurredAt,
    ResourceId,
    RunId,
    StepId,
    WorkItemId,
)
from pydantic import ValidationError


def configuration() -> DashboardInferenceConfigurationView:
    origin = ContextRevision(context_id=ContextId("research"), revision=0)
    return DashboardInferenceConfigurationView(
        lineage=(origin,),
        settings=ExecutionSettings(),
        setting_origins=tuple(
            DashboardInferenceSettingOriginView(name=name, scope=None, origin=None)
            for name in ExecutionSettings.model_fields
        ),
        plugins=(),
        secrets=(),
        permission_scopes=(
            DashboardInferencePermissionSnapshotView(
                origin=origin,
                permissions=PermissionConfiguration(),
            ),
        ),
    )


def result(context: str = "research") -> DashboardContextResultView:
    return DashboardContextResultView(
        context_id=ContextId(context),
        result_id=MessageId("submission"),
        source_context_id=None,
        source_run_id=None,
        title="Brief",
        resources=(
            DashboardContextResourceRefView(
                resource_id=ResourceId("brief"),
                name="brief.md",
                media_type="text/markdown",
            ),
        ),
        primary_resource_id=ResourceId("brief"),
        work_item_id=WorkItemId("result-work"),
        version=1,
        committed_at=OccurredAt(1),
    )


def test_result_projection_keeps_canonical_message_and_has_no_inferred_verification() -> (
    None
):
    view = result()
    assert view.result_id == MessageId("submission")
    assert view.version == 1
    assert view.model_dump(mode="json")["primary_resource_id"] == "brief"


def test_result_list_refuses_content_from_another_context() -> None:
    with pytest.raises(ValueError):
        DashboardContextResultListView(
            context_id=ContextId("research"),
            cursor=MessageLogCursor("ml1.MQ"),
            observed_at=OccurredAt(1),
            items=(result("travel"),),
        )


def test_run_evidence_cannot_silently_point_to_another_run() -> None:
    run = DashboardInferenceSummaryView(
        context_id=ContextId("research"),
        run_id=RunId("one"),
        name="Read",
        phase=RunPhase.RUNNING,
        admitted_at=OccurredAt(1),
    )
    with pytest.raises(ValueError):
        DashboardInferenceDetailView(
            context_id=ContextId("research"),
            run_id=RunId("one"),
            cursor=MessageLogCursor("ml1.MQ"),
            observed_at=OccurredAt(1),
            run=run,
            configuration=configuration(),
            observed_namespace_step=None,
            step_count=1,
            steps=(
                DashboardCodeRunRef(
                    context_id=ContextId("research"),
                    run_id=RunId("two"),
                    step_id=StepId("step"),
                ),
            ),
        )


def test_no_plan_cannot_be_presented_as_zero_over_zero() -> None:
    with pytest.raises(ValueError):
        DashboardContextPlanCountsView(total=0, completed=0)
    with pytest.raises(ValueError):
        DashboardContextPlanCountsView(total=1, completed=2)


def test_a_permission_patch_states_a_revision_and_the_rules() -> None:
    assert set(ContextPermissionsPatchRequest.model_fields) == {
        "expected_revision",
        "permissions",
    }
    second_layer = PermissionConfiguration().model_dump(mode="json")
    with pytest.raises(ValidationError):
        ContextPermissionsPatchRequest.model_validate(
            {
                "expected_revision": 1,
                "permissions": PermissionConfiguration().model_dump(mode="json"),
                "second_layer": second_layer,
            }
        )
