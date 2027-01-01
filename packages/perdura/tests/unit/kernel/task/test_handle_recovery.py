"""Handle recovery is governed by lifecycle kind, and never leaves a prefix."""

from __future__ import annotations

import sys
from collections.abc import Awaitable, Callable, Mapping
from hashlib import sha256
from pathlib import Path

import pytest
from helpers.handle_classes import hold_handle_class
from helpers.held_contexts import HeldContext, HeldContexts
from helpers.im_delivery import prepared_im_delivery_binding
from helpers.lived_context import LivedContext, open_lived_context
from helpers.outbound_sends import outbound_send
from helpers.resource_authorities import (
    NO_RESOURCE_AUTHORITIES,
    HandleTypeResourceAuthorities,
)
from hypothesis import given, settings
from hypothesis import strategies as st
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.syscall import (
    OperationOutcome,
    OperationPhase,
    StepOperationOrigin,
    SyscallError,
    SyscallErrorCategory,
    SyscallErrorCode,
    SyscallName,
    SyscallRequest,
    SyscallResult,
)
from perdura.abi.json import JsonValue
from perdura.abi.notice.agent_context import AgentHandleRecoveryOutcome
from perdura.abi.notice.message import MessageAuthority
from perdura.abi.plugin.channel import CommunicationOrigin
from perdura.abi.plugin.delivery import DeliveryErrorCategory
from perdura.abi.plugin.endpoint import (
    context_endpoint_id,
    dashboard_endpoint_id,
)
from perdura.abi.plugin.events import (
    EventSourceKind,
    EventSubscriptionOrigin,
    SubscriptionId,
    TimerEverySource,
)
from perdura.abi.plugin.gateway import IMAccountPermissionIdentity
from perdura.abi.plugin.gateway_profile_generation import GatewayProfileId
from perdura.abi.plugin.interaction_protocol import (
    ConfirmationRequest,
    ConfirmationResponse,
    InteractionIntent,
)
from perdura.abi.plugin.module_reference import PluginModulePackage
from perdura.abi.plugin.ownership import IMProfileOwner, contribution_owner_chain
from perdura.abi.plugin.sandbox_bindings import ClassBindingSpec
from perdura.abi.tool.agent_handle import AgentHandle
from perdura.abi.tool.async_result import result_state_for_operation_outcome
from perdura.abi.tool.availability import AgentRole
from perdura.abi.tool.communication_message import CommunicationMessageHandle
from perdura.abi.tool.handle_status import (
    HandleStates,
    ReferenceState,
    ResultState,
    SessionState,
)
from perdura.abi.tool.specification import HandleLifecycleKind
from perdura.abi.tool.visible_handles import (
    ApprovalRequestHandle,
    ConfirmationRequestHandle,
)
from perdura.infra.plugin.module_loader import PLUGIN_MODULE_LOADER
from perdura.kernel.communication.messages import (
    DeliveryTargetKind,
    ImDeliveryTarget,
)
from perdura.kernel.communication.models import (
    InteractionRequestContent,
    InteractionResponseContent,
    MessageContentKind,
    PostedCommunicationMessage,
)
from perdura.kernel.context.code_run_state import CodeRunOutcome
from perdura.kernel.context.events.models import (
    EventSubscriptionRecord,
    HeldSubscription,
)
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.context.reads import ContextReads, ContextRows
from perdura.kernel.context.rows import context_of
from perdura.kernel.context.work.models import (
    WorkItemId,
    WorkItemRecord,
    WorkPhase,
)
from perdura.kernel.delivery.models import (
    DeliveryError,
    ProviderReceipt,
)
from perdura.kernel.execution.handle_recovery import (
    DurableControlAuthority,
    DurableControlObservation,
    context_state_durable_control_authorities,
    plan_handle_recovery,
)
from perdura.kernel.execution.handle_registry import HandleClassRegistry
from perdura.kernel.execution.namespace_generation import NamespaceHandleBinding
from perdura.kernel.operation.records import NativeOperationRecord
from perdura.kernel.operation.records import (
    NativeOperationRecord as OperationRecord,
)
from perdura.plugins.builtin.email.connect_handle import EmailConnectHandle
from perdura.plugins.builtin.events.events import EventSubscriptionHandle
from perdura.plugins.builtin.shell.driver import ShellSessionHandle
from perdura.plugins.builtin.work.tools.work_handle import WorkItemHandle
from perdura.primitive.identities import (
    ChannelId,
    ContextId,
    EndpointId,
    MessageId,
    OccurredAt,
    OperationId,
    PluginContentDigest,
    PluginName,
    RunId,
    StepId,
)
from pydantic import BaseModel

_HANDLE_CLASSES = HandleClassRegistry()

_CONTEXT_ID = ContextId("context-recovery")
_INSTRUCTIONS = "Write the long report"
_RUN_ID = RunId("run-0")
_CHAIN = contribution_owner_chain(context_lineage=(_CONTEXT_ID,))
_WORK_ITEM_ID = WorkItemId("work-item-recovery")
_CONNECT_OPERATION_ID = OperationId("handle:email:job-recovery:connect-1")


def _declare(*handle_classes: type) -> None:
    for handle_class in handle_classes:
        hold_handle_class(_HANDLE_CLASSES, handle_class)


@pytest.fixture(autouse=True)
def _declared_handles() -> None:
    _declare(
        ShellSessionHandle,
        CommunicationMessageHandle,
        WorkItemHandle,
        EventSubscriptionHandle,
        ApprovalRequestHandle,
        ConfirmationRequestHandle,
        AgentHandle,
    )


def _binding(
    public_path: str,
    handle_type: str,
    identity: Mapping[str, JsonValue],
) -> NamespaceHandleBinding:
    return NamespaceHandleBinding(
        public_path=public_path,
        handle_type=handle_type,
        identity=tuple(sorted(identity.items())),
    )


class _Held(HeldContexts):
    """Refuses a Context it does not hold as a malformed identity."""

    async def read[AnswerT](
        self, context_id: ContextId, question: Callable[[ContextRows], AnswerT]
    ) -> AnswerT:
        if context_id != _CONTEXT_ID:
            raise ValueError("Unknown Context")
        return await super().read(context_id, question)


def _rows(*rows: BaseModel) -> HeldContexts:
    """The Context whose Handles are restored, holding these rows."""

    held = HeldContext(
        ContextRecord(
            context_id=_CONTEXT_ID,
            parent_context_id=None,
            layer=AgentRole.PERSONAL,
            instructions=_INSTRUCTIONS,
        )
    )
    if rows:
        held.write(lambda tx: tx.put(*rows))
    return _Held((held,))


def _work(*, phase: WorkPhase, goal: str) -> HeldContexts:
    return _rows(
        WorkItemRecord(
            work_item_id=_WORK_ITEM_ID,
            context_id=_CONTEXT_ID,
            created_by_run_id=_RUN_ID,
            created_from_step_id=StepId("run-0:step-0"),
            goal=goal,
            phase=phase,
        )
    )


def _card(message_id: MessageId) -> PostedCommunicationMessage:
    return PostedCommunicationMessage(
        message_id=message_id,
        channel_id=ChannelId("channel-interaction-recovery"),
        sender_endpoint_id=context_endpoint_id(_CONTEXT_ID),
        content=InteractionRequestContent(
            kind=MessageContentKind.INTERACTION_REQUEST,
            context_id=_CONTEXT_ID,
            run_id=_RUN_ID,
            request=ConfirmationRequest(
                intent=InteractionIntent.CONFIRMATION,
                title="Confirm",
                body="Continue?",
            ),
        ),
        attachments=(),
        reply_to=None,
        occurred_at=OccurredAt(1.0),
        origin=CommunicationOrigin(
            context_id=_CONTEXT_ID,
            run_id=_RUN_ID,
            step_id=StepId("run-0:step-0"),
        ),
    )


_SLACK = ImDeliveryTarget(
    kind=DeliveryTargetKind.IM,
    provider="slack",
    chat_id="operator",
    profile_id=GatewayProfileId("main"),
    profile_owner=IMProfileOwner.instance(),
    binding=prepared_im_delivery_binding(
        owner=IMProfileOwner.instance(),
        platform="slack",
        name="main",
        identity=IMAccountPermissionIdentity(
            principal="synthetic-sdk-sender",
            service="https://synthetic-im.example.test",
        ),
    ),
)


_REFUSED = DeliveryError(
    category=DeliveryErrorCategory.PROVIDER_REJECTION, detail="the chat is closed"
)


def _sent(
    message_id: MessageId,
    *,
    delivered: bool,
    name: str = "send-1",
    error: DeliveryError | None = None,
) -> NativeOperationRecord:
    return outbound_send(
        context_id=_CONTEXT_ID,
        message_id=message_id,
        endpoint_id=EndpointId("im:slack:main:operator"),
        target=_SLACK,
        operation_id=name,
        receipt=ProviderReceipt(receipt_id="receipt-1") if delivered else None,
        error=error,
    )


class _NoMessages:
    """None of these Contexts has a result kept only as a Message."""

    async def get_message(self, context_id: ContextId, message_id: MessageId) -> None:
        del context_id, message_id


def _authorities(contexts: ContextReads) -> dict[str, DurableControlAuthority]:
    return context_state_durable_control_authorities(
        contexts, _CONTEXT_ID, messages=_NoMessages()
    )


async def test_lifecycle_kind_decides_each_outcome() -> None:
    plan = await plan_handle_recovery(
        (
            _binding("session", "ShellSessionHandle", {"session_id": "s-1"}),
            _binding(
                "item",
                "WorkItemHandle",
                {"context_id": str(_CONTEXT_ID), "work_item_id": str(_WORK_ITEM_ID)},
            ),
            _binding("view", "CommunicationMessageHandle", {"message_id": "m-1"}),
        ),
        handle_classes=_HANDLE_CLASSES,
        authorities=_authorities(_work(phase=WorkPhase.ACTIVE, goal="kernel goal")),
        resource_authority_index=NO_RESOURCE_AUTHORITIES,
        context_id=_CONTEXT_ID,
        chain=_CHAIN,
    )

    outcomes = {entry.public_path: entry.outcome for entry in plan.report}
    assert outcomes == {
        "session": AgentHandleRecoveryOutcome.UNRECONCILED,
        "item": AgentHandleRecoveryOutcome.RECONCILED,
        "view": AgentHandleRecoveryOutcome.DROPPED,
    }
    installed = {handle.public_path: handle for handle in plan.handles}
    assert set(installed) == {"session", "item"}
    assert installed["session"].states == HandleStates(reference=ReferenceState.UNKNOWN)
    assert installed["item"].states == HandleStates()
    assert dict(installed["item"].data)["goal"] == "kernel goal"
    assert dict(installed["item"].data)["phase"] == WorkPhase.ACTIVE.value


async def test_durable_control_reports_kernel_fields_not_snapshot_fields() -> None:
    plan = await plan_handle_recovery(
        (
            _binding(
                "item",
                "WorkItemHandle",
                {"context_id": str(_CONTEXT_ID), "work_item_id": str(_WORK_ITEM_ID)},
            ),
        ),
        handle_classes=_HANDLE_CLASSES,
        authorities=_authorities(
            _work(phase=WorkPhase.COMPLETED, goal="the kernel's goal")
        ),
        resource_authority_index=NO_RESOURCE_AUTHORITIES,
        context_id=_CONTEXT_ID,
        chain=_CHAIN,
    )

    restored = plan.handles[0]
    assert dict(restored.data)["goal"] == "the kernel's goal"
    # A WorkItem's own phase is the WorkItem's fact; the reference to it neither
    # mirrors it nor gains a state the Handle does not declare.
    assert restored.states == HandleStates()
    assert dict(restored.data)["phase"] == WorkPhase.COMPLETED.value


def _connect_operation(outcome: OperationOutcome | None) -> HeldContexts:
    """A Context holding one email connect operation, settled or still executing."""

    settled: dict[str, object] = (
        {"phase": OperationPhase.EXECUTING}
        if outcome is None
        else {
            "phase": OperationPhase.SETTLED,
            "outcome": outcome,
            "terminal_message_id": MessageId("terminal-connect-recovery"),
            "terminal_at": OccurredAt(2.0),
            **(
                {
                    "result": SyscallResult(
                        value={
                            "name": "main",
                            "email_address": "ops@example.com",
                            "status": "connected",
                        }
                    )
                }
                if outcome is OperationOutcome.SUCCEEDED
                else {
                    "error": SyscallError(
                        category=SyscallErrorCategory.EXTERNAL,
                        code=SyscallErrorCode("email_connect_cancelled"),
                        developer=DeveloperDiagnostic(
                            summary="Email connection attempt was cancelled"
                        ),
                        agent_sentence="Email connection attempt was cancelled",
                        details={"connect_id": "connect-1", "name": "main"},
                    )
                }
            ),
        }
    )
    record = OperationRecord(
        host_handle_source_operation_id=None,
        operation_id=_CONNECT_OPERATION_ID,
        context_id=_CONTEXT_ID,
        run_id=_RUN_ID,
        origin=StepOperationOrigin(step_id=StepId("step-connect-recovery")),
        request=SyscallRequest(
            name=SyscallName("email.connect"),
            result_authority=MessageAuthority.RUNTIME,
            arguments={"connect_id": "connect-1", "name": "main"},
        ),
        request_message_id=MessageId("request-connect-recovery"),
        deadline_at=OccurredAt(30.0),
        requested_at=OccurredAt(1.0),
        **settled,
    )
    return _rows(record)


@pytest.mark.parametrize(
    ("outcome", "expected"),
    [
        (None, ResultState.PENDING),
        (OperationOutcome.SUCCEEDED, ResultState.COMPLETED),
        (OperationOutcome.OUTCOME_UNKNOWN, ResultState.COMPLETED),
        (OperationOutcome.CANCELLED, ResultState.CANCELLED),
    ],
)
async def test_an_email_connect_handle_restores_its_result_state_from_the_ledger(
    outcome: OperationOutcome | None, expected: ResultState
) -> None:
    """The Handle name comes back with the operation's real state, not a guess."""

    _declare(EmailConnectHandle)
    plan = await plan_handle_recovery(
        (
            _binding(
                "connecting",
                "EmailConnectHandle",
                {
                    "operation_id": str(_CONNECT_OPERATION_ID),
                    "connect_id": "connect-1",
                    "name": "main",
                },
            ),
        ),
        handle_classes=_HANDLE_CLASSES,
        authorities=_authorities(_connect_operation(outcome)),
        resource_authority_index=NO_RESOURCE_AUTHORITIES,
        context_id=_CONTEXT_ID,
        chain=_CHAIN,
    )

    assert [entry.outcome for entry in plan.report] == [
        AgentHandleRecoveryOutcome.RECONCILED
    ]
    restored = plan.handles[0]
    assert restored.states == HandleStates(result=expected)
    assert dict(restored.data)["name"] == "main"


async def test_durable_control_absent_from_the_kernel_is_gone_not_dropped() -> None:
    plan = await plan_handle_recovery(
        (
            _binding(
                "item",
                "WorkItemHandle",
                {"context_id": str(_CONTEXT_ID), "work_item_id": str(_WORK_ITEM_ID)},
            ),
        ),
        handle_classes=_HANDLE_CLASSES,
        authorities=_authorities(_rows()),
        resource_authority_index=NO_RESOURCE_AUTHORITIES,
        context_id=_CONTEXT_ID,
        chain=_CHAIN,
    )

    assert [entry.outcome for entry in plan.report] == [
        AgentHandleRecoveryOutcome.UNRECONCILED
    ]
    assert plan.handles[0].states == HandleStates(reference=ReferenceState.GONE)


class _RecordingHeldAuthority:
    """A Context driver records table reads without rebinding an execution."""

    def __init__(self, *, alive: bool) -> None:
        self._alive = alive
        self.calls: list[tuple[dict[str, JsonValue], ContextId]] = []

    def holds(
        self,
        identity: Mapping[str, JsonValue],
        *,
        context_id: ContextId,
    ) -> bool:
        self.calls.append((dict(identity), context_id))
        return self._alive

    @property
    def held_handle_types(self) -> frozenset[str]:
        return frozenset({"ShellSessionHandle"})

    def recorded_end(
        self, identity: Mapping[str, JsonValue], *, context_id: ContextId
    ) -> SessionState | None:
        del identity, context_id
        return None


async def test_resource_held_by_its_context_driver_is_reconciled() -> None:
    authority = _RecordingHeldAuthority(alive=True)

    plan = await plan_handle_recovery(
        (_binding("session", "ShellSessionHandle", {"session_id": "s-1"}),),
        handle_classes=_HANDLE_CLASSES,
        authorities={},
        resource_authority_index=HandleTypeResourceAuthorities(
            {"ShellSessionHandle": authority}
        ),
        context_id=_CONTEXT_ID,
        chain=_CHAIN,
    )

    assert [entry.outcome for entry in plan.report] == [
        AgentHandleRecoveryOutcome.RECONCILED
    ]
    assert plan.handles[0].states == HandleStates()
    assert dict(plan.handles[0].data) == {"session_id": "s-1"}
    assert authority.calls == [({"session_id": "s-1"}, _CONTEXT_ID)]


async def test_resource_authority_reporting_gone_comes_back_crashed() -> None:
    authority = _RecordingHeldAuthority(alive=False)

    plan = await plan_handle_recovery(
        (_binding("session", "ShellSessionHandle", {"session_id": "s-1"}),),
        handle_classes=_HANDLE_CLASSES,
        authorities={},
        resource_authority_index=HandleTypeResourceAuthorities(
            {"ShellSessionHandle": authority}
        ),
        context_id=_CONTEXT_ID,
        chain=_CHAIN,
    )

    assert [entry.outcome for entry in plan.report] == [
        AgentHandleRecoveryOutcome.UNRECONCILED
    ]
    assert plan.handles[0].states == HandleStates(session=SessionState.CRASHED)


class _EndedResourceAuthority:
    """A driver that no longer holds the object and recorded why."""

    def __init__(self, ended: SessionState) -> None:
        self._ended = ended

    @property
    def held_handle_types(self) -> frozenset[str]:
        return frozenset({"ShellSessionHandle"})

    def holds(
        self, identity: Mapping[str, JsonValue], *, context_id: ContextId
    ) -> bool:
        del identity, context_id
        return False

    def recorded_end(
        self, identity: Mapping[str, JsonValue], *, context_id: ContextId
    ) -> SessionState | None:
        del identity, context_id
        return self._ended


async def test_resource_authority_reporting_a_close_record_comes_back_closed() -> None:
    authority = _EndedResourceAuthority(SessionState.CLOSED)

    plan = await plan_handle_recovery(
        (_binding("session", "ShellSessionHandle", {"session_id": "s-1"}),),
        handle_classes=_HANDLE_CLASSES,
        authorities={},
        resource_authority_index=HandleTypeResourceAuthorities(
            {"ShellSessionHandle": authority}
        ),
        context_id=_CONTEXT_ID,
        chain=_CHAIN,
    )

    assert [entry.outcome for entry in plan.report] == [
        AgentHandleRecoveryOutcome.UNRECONCILED
    ]
    assert plan.handles[0].states == HandleStates(session=SessionState.CLOSED)


async def test_resource_with_no_host_authority_reachable_comes_back_unknown() -> None:
    plan = await plan_handle_recovery(
        (_binding("session", "ShellSessionHandle", {"session_id": "s-1"}),),
        handle_classes=_HANDLE_CLASSES,
        authorities={},
        resource_authority_index=NO_RESOURCE_AUTHORITIES,
        context_id=_CONTEXT_ID,
        chain=_CHAIN,
    )

    assert [entry.outcome for entry in plan.report] == [
        AgentHandleRecoveryOutcome.UNRECONCILED
    ]
    # Nobody could be asked, which is not the same answer as "it is not there".
    assert plan.handles[0].states == HandleStates(reference=ReferenceState.UNKNOWN)


async def test_durable_control_with_no_kernel_authority_reachable_comes_back_unknown() -> (
    None
):
    plan = await plan_handle_recovery(
        (
            _binding(
                "item",
                "WorkItemHandle",
                {"context_id": str(_CONTEXT_ID), "work_item_id": str(_WORK_ITEM_ID)},
            ),
        ),
        handle_classes=_HANDLE_CLASSES,
        authorities={},
        resource_authority_index=NO_RESOURCE_AUTHORITIES,
        context_id=_CONTEXT_ID,
        chain=_CHAIN,
    )

    assert [entry.outcome for entry in plan.report] == [
        AgentHandleRecoveryOutcome.UNRECONCILED
    ]
    assert plan.handles[0].states == HandleStates(reference=ReferenceState.UNKNOWN)


async def test_an_interaction_request_is_restored_from_its_canonical_message() -> None:
    request_message_id = MessageId("interaction-request-recovery")
    plan = await plan_handle_recovery(
        (
            _binding(
                "approval",
                "ConfirmationRequestHandle",
                {"message_id": str(request_message_id)},
            ),
        ),
        handle_classes=_HANDLE_CLASSES,
        authorities=_authorities(_rows(_card(request_message_id))),
        resource_authority_index=NO_RESOURCE_AUTHORITIES,
        context_id=_CONTEXT_ID,
        chain=_CHAIN,
    )

    assert (
        ConfirmationRequestHandle.contract.lifecycle_kind
        is HandleLifecycleKind.DURABLE_CONTROL
    )
    assert [entry.outcome for entry in plan.report] == [
        AgentHandleRecoveryOutcome.RECONCILED
    ]
    assert plan.handles[0].states == HandleStates(result=ResultState.PENDING)
    assert dict(plan.handles[0].data) == {"message_id": str(request_message_id)}


async def test_an_interaction_binding_of_another_intent_is_not_that_handle() -> None:
    """Recovery is keyed by the request Message's intent, not the name alone."""

    request_message_id = MessageId("interaction-request-other-intent")
    plan = await plan_handle_recovery(
        (
            _binding(
                "approval",
                "ApprovalRequestHandle",
                {"message_id": str(request_message_id)},
            ),
        ),
        handle_classes=_HANDLE_CLASSES,
        authorities=_authorities(_rows(_card(request_message_id))),
        resource_authority_index=NO_RESOURCE_AUTHORITIES,
        context_id=_CONTEXT_ID,
        chain=_CHAIN,
    )

    assert [entry.outcome for entry in plan.report] == [
        AgentHandleRecoveryOutcome.UNRECONCILED
    ]
    assert plan.handles[0].states == HandleStates(reference=ReferenceState.GONE)


async def test_a_gone_interaction_request_does_not_block_other_handles() -> None:
    plan = await plan_handle_recovery(
        (
            _binding(
                "approval",
                "ConfirmationRequestHandle",
                {"message_id": "missing-request"},
            ),
            _binding("session", "ShellSessionHandle", {"session_id": "s-1"}),
        ),
        handle_classes=_HANDLE_CLASSES,
        authorities=_authorities(_rows()),
        resource_authority_index=NO_RESOURCE_AUTHORITIES,
        context_id=_CONTEXT_ID,
        chain=_CHAIN,
    )

    states = {handle.public_path: handle.states for handle in plan.handles}
    assert states["approval"] == HandleStates(reference=ReferenceState.GONE)
    outcomes = {entry.public_path: entry.outcome for entry in plan.report}
    assert outcomes == {
        "approval": AgentHandleRecoveryOutcome.UNRECONCILED,
        "session": AgentHandleRecoveryOutcome.UNRECONCILED,
    }


async def test_interaction_request_status_comes_from_response_and_delivery_folds() -> (
    None
):
    request_message_id = MessageId("interaction-request-answered")
    response = PostedCommunicationMessage(
        message_id=MessageId("interaction-response-answered"),
        channel_id=ChannelId("channel-interaction-recovery"),
        sender_endpoint_id=dashboard_endpoint_id(str(_CONTEXT_ID)),
        content=InteractionResponseContent(
            kind=MessageContentKind.INTERACTION_RESPONSE,
            response=ConfirmationResponse(
                intent=InteractionIntent.CONFIRMATION,
                confirmed=True,
            ),
        ),
        attachments=(),
        reply_to=request_message_id,
        occurred_at=OccurredAt(2.0),
        origin=CommunicationOrigin(
            context_id=_CONTEXT_ID, run_id=_RUN_ID, step_id=StepId("run-0:step-0")
        ),
    )
    answered_plan = await plan_handle_recovery(
        (
            _binding(
                "approval",
                "ConfirmationRequestHandle",
                {"message_id": str(request_message_id)},
            ),
        ),
        handle_classes=_HANDLE_CLASSES,
        authorities=_authorities(_rows(_card(request_message_id), response)),
        resource_authority_index=NO_RESOURCE_AUTHORITIES,
        context_id=_CONTEXT_ID,
        chain=_CHAIN,
    )
    assert answered_plan.handles[0].states == HandleStates(result=ResultState.COMPLETED)

    delivery_pending = _rows(
        _card(request_message_id), _sent(request_message_id, delivered=False)
    )
    pending_plan = await plan_handle_recovery(
        (
            _binding(
                "approval",
                "ConfirmationRequestHandle",
                {"message_id": str(request_message_id)},
            ),
        ),
        handle_classes=_HANDLE_CLASSES,
        authorities=_authorities(delivery_pending),
        resource_authority_index=NO_RESOURCE_AUTHORITIES,
        context_id=_CONTEXT_ID,
        chain=_CHAIN,
    )
    assert pending_plan.handles[0].states == HandleStates(result=ResultState.PENDING)


_RESOLVABLE = st.sampled_from(
    (
        ("ShellSessionHandle", {"session_id": "s"}),
        ("CommunicationMessageHandle", {"message_id": "m-1"}),
    )
)


@settings(max_examples=40)
@given(
    resolvable=st.lists(_RESOLVABLE, min_size=1, max_size=5),
    failing_index=st.integers(min_value=0, max_value=5),
)
async def test_one_unresolvable_binding_never_leaves_a_prefix(
    resolvable: list[tuple[str, dict[str, JsonValue]]],
    failing_index: int,
) -> None:
    _declare(ShellSessionHandle, CommunicationMessageHandle)
    bindings = [
        _binding(f"name_{index:02d}", handle_type, identity)
        for index, (handle_type, identity) in enumerate(resolvable)
    ]
    position = failing_index % (len(bindings) + 1)
    bindings.insert(
        position,
        _binding("name_unresolvable", "NoSuchHandleTypeAnywhere", {"id": "x"}),
    )

    plan = await plan_handle_recovery(
        tuple(bindings),
        handle_classes=_HANDLE_CLASSES,
        authorities={},
        resource_authority_index=NO_RESOURCE_AUTHORITIES,
        context_id=_CONTEXT_ID,
        chain=_CHAIN,
    )

    installed = {handle.public_path for handle in plan.handles}
    restorable = {
        binding.public_path
        for binding in bindings
        if binding.handle_type == "ShellSessionHandle"
    }
    # One malformed binding is isolated; every independently restorable
    # binding remains available regardless of where the failure sorts.
    assert installed == restorable
    assert {entry.public_path for entry in plan.report} == {
        binding.public_path for binding in bindings
    }
    expected_outcomes = {AgentHandleRecoveryOutcome.DROPPED}
    if any(handle_type == "ShellSessionHandle" for handle_type, _ in resolvable):
        expected_outcomes.add(AgentHandleRecoveryOutcome.UNRECONCILED)
    assert {entry.outcome for entry in plan.report} == expected_outcomes


async def test_retired_tool_handle_is_isolated_from_current_runtime_composition() -> (
    None
):
    binding = _binding(
        "retired_tool_result",
        "RetiredToolHandle",
        {"resource_id": "retired-1"},
    )

    plan = await plan_handle_recovery(
        (binding,),
        handle_classes=_HANDLE_CLASSES,
        authorities={},
        resource_authority_index=NO_RESOURCE_AUTHORITIES,
        context_id=_CONTEXT_ID,
        chain=_CHAIN,
    )

    assert plan.handles == ()
    assert len(plan.report) == 1
    assert plan.report[0].public_path == "retired_tool_result"
    assert plan.report[0].outcome is AgentHandleRecoveryOutcome.DROPPED


async def test_handle_class_resolution_does_not_depend_on_incidental_imports(
    tmp_path: Path,
) -> None:
    source = (
        Path(__file__).resolve().parents[3] / "helpers" / "deferred_handle_module.py"
    ).read_bytes()
    (tmp_path / "runtime.py").write_bytes(source)
    digest = PluginContentDigest(sha256(source).hexdigest())
    unresolved_module = f"_perdura_plugin_{digest}.runtime"
    assert unresolved_module not in sys.modules
    _HANDLE_CLASSES.bind_resolver(PLUGIN_MODULE_LOADER.resolve)
    _HANDLE_CLASSES.declare(
        ClassBindingSpec(
            module="runtime",
            cls="DeferredHandle",
            package=PluginModulePackage(
                name=PluginName("deferred"), content_digest=digest, root=tmp_path
            ),
        )
    )
    plan = await plan_handle_recovery(
        (_binding("deferred", "DeferredHandle", {"deferred_id": "d-1"}),),
        handle_classes=_HANDLE_CLASSES,
        authorities={},
        resource_authority_index=NO_RESOURCE_AUTHORITIES,
        context_id=_CONTEXT_ID,
        chain=_CHAIN,
    )

    assert [entry.outcome for entry in plan.report] == [
        AgentHandleRecoveryOutcome.UNRECONCILED
    ]
    assert plan.handles[0].handle_type == "DeferredHandle"


def test_event_subscription_identity_is_the_subscription_id_alone() -> None:
    handle = EventSubscriptionHandle(
        subscription_id="sub-1",
        source={"kind": "timer", "schedule": "every", "seconds": 5, "max_fires": 3},
    )
    assert handle.identity_data() == {"subscription_id": "sub-1"}


def _subscribed(subscription_id: str) -> HeldContexts:
    return _rows(
        EventSubscriptionRecord(
            subscription=HeldSubscription(
                filesystem_source=None,
                origin=EventSubscriptionOrigin.AGENT,
                subscription_id=SubscriptionId(subscription_id),
                owner_context_id=_CONTEXT_ID,
                registered_by_run_id=_RUN_ID,
                source=TimerEverySource(seconds=30.0, max_fires=3),
            ),
            registered_message_id=MessageId("message-recovery"),
            registered_at=OccurredAt(1.0),
        )
    )


async def test_event_subscription_source_and_kind_come_from_the_subscription_record() -> (
    None
):
    plan = await plan_handle_recovery(
        (_binding("timer", "EventSubscriptionHandle", {"subscription_id": "sub-1"}),),
        handle_classes=_HANDLE_CLASSES,
        authorities=_authorities(_subscribed("sub-1")),
        resource_authority_index=NO_RESOURCE_AUTHORITIES,
        context_id=_CONTEXT_ID,
        chain=_CHAIN,
    )

    assert [entry.outcome for entry in plan.report] == [
        AgentHandleRecoveryOutcome.RECONCILED
    ]
    restored = dict(plan.handles[0].data)
    assert restored["source"]["kind"] == EventSourceKind.TIMER.value
    assert restored["source"]["seconds"] == 30.0
    assert plan.handles[0].states == HandleStates()


def test_phase_to_result_state_mapping_keeps_pending_non_terminal() -> None:
    assert result_state_for_operation_outcome(None) is ResultState.PENDING


def test_a_task_that_ended_carrying_a_value_is_complete_however_it_ended() -> None:
    assert (
        result_state_for_operation_outcome(OperationOutcome.SUCCEEDED)
        is ResultState.COMPLETED
    )
    assert (
        result_state_for_operation_outcome(OperationOutcome.FAILED)
        is ResultState.COMPLETED
    )
    assert {
        result_state_for_operation_outcome(outcome) for outcome in OperationOutcome
    } == {
        ResultState.COMPLETED,
        ResultState.CANCELLED,
    }


async def test_the_result_vocabulary_does_not_mirror_a_referent_lifecycle() -> None:
    assert set(ResultState) == {
        ResultState.PENDING,
        ResultState.COMPLETED,
        ResultState.CANCELLED,
    }
    # A vocabulary that mirrored RunPhase would need a distinct member per
    # phase; this one collapses instead, which is what makes the two machines
    # independent.
    assert len(
        {result_state_for_operation_outcome(outcome) for outcome in OperationOutcome}
    ) < len(set(OperationOutcome))
    request_message_id = MessageId("interaction-delivery-collapse")
    delivery_states: set[HandleStates] = set()
    for delivered in (False, True):
        observation = await _authorities(
            _rows(
                _card(request_message_id),
                _sent(request_message_id, delivered=delivered),
            )
        )["ConfirmationRequestHandle"].observe({"message_id": str(request_message_id)})
        assert isinstance(observation, DurableControlObservation)
        delivery_states.add(observation.states)
    assert delivery_states == {HandleStates(result=ResultState.PENDING)}


@pytest.mark.parametrize(
    ("other", "shown"),
    [
        ({"delivered": True}, ResultState.PENDING),
        ({"delivered": False}, ResultState.PENDING),
        ({"delivered": False, "error": _REFUSED}, ResultState.COMPLETED),
    ],
    ids=("the-other-shows-it", "the-other-may-still", "it-reached-nobody"),
)
async def test_a_card_waits_while_one_of_its_chats_can_answer_it(
    other: dict[str, object], shown: ResultState
) -> None:
    request_message_id = MessageId("interaction-in-two-chats")
    state = _rows(
        _card(request_message_id),
        _sent(request_message_id, delivered=False, error=_REFUSED),
        _sent(request_message_id, name="send-2", **other),
    )

    plan = await plan_handle_recovery(
        (
            _binding(
                "approval",
                "ConfirmationRequestHandle",
                {"message_id": str(request_message_id)},
            ),
        ),
        handle_classes=_HANDLE_CLASSES,
        authorities=_authorities(state),
        resource_authority_index=NO_RESOURCE_AUTHORITIES,
        context_id=_CONTEXT_ID,
        chain=_CHAIN,
    )

    (handle,) = plan.handles
    assert handle.states == HandleStates(result=shown)
    assert [entry.outcome for entry in plan.report] == [
        AgentHandleRecoveryOutcome.RECONCILED
    ]


async def test_work_item_authority_observes_the_current_record() -> None:
    state = _work(phase=WorkPhase.ACTIVE, goal="wait for reply")
    observation = await _authorities(state)["WorkItemHandle"].observe(
        {"context_id": str(_CONTEXT_ID), "work_item_id": str(_WORK_ITEM_ID)}
    )
    assert isinstance(observation, DurableControlObservation)
    assert observation.data["phase"] == WorkPhase.ACTIVE.value
    assert observation.data["goal"] == "wait for reply"
    assert observation.states == HandleStates()


async def _answering(context: LivedContext) -> None:
    await context.answers(await context.hears("Start"))


async def _running_code(context: LivedContext) -> None:
    await _answering(context)
    await context.runs("code-1")


async def _ended_code(context: LivedContext) -> None:
    await context.ends(await context.runs("code-1"))


async def _failed_code(context: LivedContext) -> None:
    await context.ends(await context.runs("code-1"), outcome=CodeRunOutcome.FAILED)


@pytest.mark.parametrize(
    "execution", (_answering, _running_code, _ended_code, _failed_code)
)
async def test_an_agent_handle_is_restored_whatever_its_execution_phase(
    tmp_path: Path, execution: Callable[[LivedContext], Awaitable[None]]
) -> None:
    context = await open_lived_context(tmp_path / "domain.db")
    await execution(context)
    own = await context.read(context_of)
    identity = {"context_id": str(own.context_id)}
    # An Agent has no result of its own: its Handle comes back as a reference.
    plan = await plan_handle_recovery(
        (_binding("child", "AgentHandle", identity),),
        handle_classes=_HANDLE_CLASSES,
        authorities=context_state_durable_control_authorities(
            _Reads(context), own.context_id, messages=_NoMessages()
        ),
        resource_authority_index=NO_RESOURCE_AUTHORITIES,
        context_id=own.context_id,
        chain=_CHAIN,
    )
    assert [entry.outcome for entry in plan.report] == [
        AgentHandleRecoveryOutcome.RECONCILED
    ]
    (restored,) = plan.handles
    assert {key: dict(restored.data)[key] for key in identity} == identity
    assert dict(restored.data)["instructions"] == own.instructions
    assert restored.states == HandleStates()
    await context.close()


class _Reads:
    """The one Context this test lived, asked as a Host asks it."""

    def __init__(self, context: LivedContext) -> None:
        self._context = context

    async def read[AnswerT](
        self, context_id: ContextId, question: Callable[[ContextRows], AnswerT]
    ) -> AnswerT:
        assert context_id == self._context.store.context_id
        return await self._context.read(question)


async def test_a_malformed_context_does_not_drop_an_unrelated_handle():
    plan = await plan_handle_recovery(
        (
            _binding("child", "AgentHandle", {"context_id": "foreign-context"}),
            _binding("session", "ShellSessionHandle", {"session_id": "live-elsewhere"}),
        ),
        handle_classes=_HANDLE_CLASSES,
        authorities=_authorities(_rows()),
        resource_authority_index=NO_RESOURCE_AUTHORITIES,
        context_id=_CONTEXT_ID,
        chain=_CHAIN,
    )
    assert {entry.public_path: entry.outcome for entry in plan.report} == {
        "child": AgentHandleRecoveryOutcome.DROPPED,
        "session": AgentHandleRecoveryOutcome.UNRECONCILED,
    }
    (session,) = plan.handles
    assert session.states == HandleStates(reference=ReferenceState.UNKNOWN)
