from __future__ import annotations

import pytest
from perdura.abi.execution.syscall import OperationOutcome, OperationPhase
from perdura.abi.notice.agent_context import (
    AgentDataPlaneHandleObservation,
    AgentDataPlaneSection,
    AgentDataPlaneSectionKind,
    SectionPlacement,
)
from perdura.abi.notice.message import MessageAuthority
from perdura.abi.tool.handle_status import ReferenceState
from perdura.abi.tool.specification import (
    HandleDisclosureTier,
    HandleLifecycleKind,
    HandleMethodExecutorKind,
    HandleMethodSpec,
    HandleProtocolKind,
    HandleStateResult,
    ToolEffect,
    ToolGist,
    ToolReturnKind,
)
from perdura.contracts.dashboard.steps import (
    DashboardHandleContractView,
    DashboardHandleDiffView,
    DashboardNamespaceCategoryDiffView,
    DashboardNamespaceDiffKind,
    DashboardNamespaceItemDiffView,
    DashboardPromptRole,
    DashboardProviderMessageView,
    DashboardStepContextAvailability,
    DashboardStepContextUnavailableReason,
    DashboardStepEntryState,
    DashboardStepFullContextView,
    DashboardStepWakeTriggerView,
    DashboardWakeCategory,
    DashboardWakeInputView,
)
from perdura.primitive.identities import ContextId, OperationId, RunId, StepId
from pydantic import ValidationError


def test_added_item_requires_current_excerpt_and_forbids_previous() -> None:
    view = DashboardNamespaceItemDiffView(
        public_path="count",
        kind=DashboardNamespaceDiffKind.ADDED,
        type_label="int",
        current_excerpt="15",
    )

    assert view.previous_excerpt is None

    with pytest.raises(ValidationError, match="added item"):
        DashboardNamespaceItemDiffView(
            public_path="count",
            kind=DashboardNamespaceDiffKind.ADDED,
            type_label="int",
            current_excerpt="15",
            previous_excerpt="14",
        )

    with pytest.raises(ValidationError, match="added item"):
        DashboardNamespaceItemDiffView(
            public_path="count",
            kind=DashboardNamespaceDiffKind.ADDED,
            type_label="int",
        )


def test_removed_item_requires_previous_excerpt_and_forbids_current() -> None:
    view = DashboardNamespaceItemDiffView(
        public_path="scratch",
        kind=DashboardNamespaceDiffKind.REMOVED,
        type_label="str",
        previous_excerpt="'tmp'",
    )

    assert view.current_excerpt is None

    with pytest.raises(ValidationError, match="removed item"):
        DashboardNamespaceItemDiffView(
            public_path="scratch",
            kind=DashboardNamespaceDiffKind.REMOVED,
            type_label="str",
        )


def test_changed_item_requires_both_excerpts() -> None:
    view = DashboardNamespaceItemDiffView(
        public_path="raw_path",
        kind=DashboardNamespaceDiffKind.CHANGED,
        type_label="str",
        current_excerpt="'cal/dark_002.fits'",
        previous_excerpt="'cal/dark_001.fits'",
    )

    assert view.current_excerpt != view.previous_excerpt

    with pytest.raises(ValidationError, match="changed item"):
        DashboardNamespaceItemDiffView(
            public_path="raw_path",
            kind=DashboardNamespaceDiffKind.CHANGED,
            type_label="str",
            current_excerpt="'cal/dark_002.fits'",
        )


def test_wake_trigger_preserves_categories_and_inputs() -> None:
    view = DashboardStepWakeTriggerView(
        categories=(DashboardWakeCategory.IM_DASHBOARD,),
        inputs=(
            DashboardWakeInputView(
                message_id="message-1",
                category=DashboardWakeCategory.IM_DASHBOARD,
                sender="user",
                preview="Can you also fix the dark-frame path?",
            ),
        ),
    )

    assert view.categories == (DashboardWakeCategory.IM_DASHBOARD,)
    assert view.inputs[0].sender == "user"

    with pytest.raises(ValidationError, match="unique MessageIds"):
        DashboardStepWakeTriggerView(
            categories=(DashboardWakeCategory.IM_DASHBOARD,),
            inputs=(view.inputs[0], view.inputs[0]),
        )


def test_empty_wake_trigger_requires_entry_state() -> None:
    view = DashboardStepWakeTriggerView(
        entry_state=DashboardStepEntryState.CONTINUATION,
    )

    assert view.entry_state is DashboardStepEntryState.CONTINUATION

    with pytest.raises(ValidationError, match="entry_state"):
        DashboardStepWakeTriggerView(
            categories=(),
            inputs=(),
        )


def _observation(handle_type: str) -> AgentDataPlaneHandleObservation:
    return AgentDataPlaneHandleObservation(
        public_path="page",
        handle_type=handle_type,
        lifecycle_kind=HandleLifecycleKind.RESOURCE,
        state=HandleStateResult(
            kind="browser",
            identity={"browser_id": "browser-1"},
            reference=ReferenceState.PRESENT,
            summary="browser handle is present",
            details={"url": "https://example.com"},
        ),
    )


def _contract(handle_type: str) -> DashboardHandleContractView:
    return DashboardHandleContractView(
        handle_type=handle_type,
        description="Control one durable browser session.",
        resource_type="browser",
        lifecycle_kind=HandleLifecycleKind.RESOURCE,
        identity_fields=("browser_id",),
        protocols=(HandleProtocolKind.SESSION,),
        tier=HandleDisclosureTier.CHAIN,
        methods=(
            HandleMethodSpec(
                name="close",
                description="Close this stateful browser session.",
                signature="async def close() -> None",
                executor_kind=HandleMethodExecutorKind.KERNEL_CALL,
                return_kind=ToolReturnKind.NONE,
                gist=ToolGist.VALUE,
                effect=ToolEffect.OBSERVE,
                kernel_ops=frozenset({"browser.close"}),
                result_authority=MessageAuthority.RUNTIME,
            ),
        ),
    )


def _available_context(
    *,
    live_handles: tuple[AgentDataPlaneHandleObservation, ...] | None,
    handle_contracts: tuple[DashboardHandleContractView, ...] | None,
) -> DashboardStepFullContextView:
    return DashboardStepFullContextView(
        context_id=ContextId("context-1"),
        run_id=RunId("run-1"),
        step_id=StepId("step-1"),
        step_seq=0,
        availability=DashboardStepContextAvailability.AVAILABLE,
        unavailable_reason=None,
        operation_id=OperationId("decision-1"),
        operation_phase=OperationPhase.SETTLED,
        operation_outcome=OperationOutcome.SUCCEEDED,
        model_id=None,
        parser_version="python-tag-v1",
        data_plane_sections=(
            AgentDataPlaneSection(
                kind=AgentDataPlaneSectionKind.CONTEXT,
                title="Task",
                body='{"description":"Work"}',
                placement=SectionPlacement.DEFINITION,
            ),
        ),
        memory_root="shared/memory",
        full_context=(
            DashboardProviderMessageView(
                role=DashboardPromptRole.USER,
                content="hello",
                tool_calls=(),
                tool_call_id=None,
            ),
        ),
        variables_diff=DashboardNamespaceCategoryDiffView(items=()),
        handles_diff=DashboardHandleDiffView(items=()),
        live_handles=live_handles,
        handle_contracts=handle_contracts,
    )


def test_handle_contracts_accompany_observed_resources_exactly() -> None:
    view = _available_context(
        live_handles=(_observation("BrowserSession"),),
        handle_contracts=(_contract("BrowserSession"),),
    )

    assert view.handle_contracts is not None
    assert view.handle_contracts[0].protocols == (HandleProtocolKind.SESSION,)

    empty = _available_context(live_handles=(), handle_contracts=())

    assert empty.handle_contracts == ()

    with pytest.raises(ValidationError, match="handle_contracts"):
        _available_context(
            live_handles=(_observation("BrowserSession"),),
            handle_contracts=None,
        )

    with pytest.raises(ValidationError, match="handle_contracts"):
        _available_context(live_handles=None, handle_contracts=())


def test_handle_contracts_are_unique_and_never_orphaned() -> None:
    with pytest.raises(ValidationError, match="one declaration per Handle type"):
        _available_context(
            live_handles=(_observation("BrowserSession"),),
            handle_contracts=(
                _contract("BrowserSession"),
                _contract("BrowserSession"),
            ),
        )

    with pytest.raises(ValidationError, match="no Resource observed"):
        _available_context(
            live_handles=(_observation("BrowserSession"),),
            handle_contracts=(_contract("EmailHandle"),),
        )


def test_unavailable_context_carries_no_handle_contracts() -> None:
    with pytest.raises(ValidationError, match="snapshot-derived panels"):
        DashboardStepFullContextView(
            context_id=ContextId("context-1"),
            run_id=RunId("run-1"),
            step_id=StepId("step-1"),
            step_seq=0,
            availability=DashboardStepContextAvailability.UNAVAILABLE,
            unavailable_reason=(
                DashboardStepContextUnavailableReason.DECISION_NOT_REQUESTED
            ),
            operation_id=None,
            operation_phase=None,
            operation_outcome=None,
            model_id=None,
            parser_version=None,
            data_plane_sections=None,
            memory_root=None,
            full_context=(),
            handle_contracts=(_contract("BrowserSession"),),
        )
