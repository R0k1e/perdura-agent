"""The Operation of an outbound send in a chosen stage, and a Host that makes sends."""

from __future__ import annotations

from collections.abc import Awaitable, Callable

import anyio
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.execution.syscall import (
    MessageOperationOrigin,
    OperationOutcome,
    OperationPhase,
    SyscallRequest,
    SyscallResult,
)
from perdura.abi.notice.message import MessageAuthority
from perdura.abi.plugin.channel import CommunicationOrigin
from perdura.abi.plugin.delivery import DeliveryPolicy
from perdura.abi.plugin.endpoint import context_endpoint_id
from perdura.abi.plugin.gateway import IMAccountPermissionIdentity, gateway_profile_id
from perdura.abi.plugin.ownership import IMProfileOwner
from perdura.abi.plugin.security import SecretResolverPort
from perdura.abi.tool.availability import AgentRole
from perdura.app.provider_request import (
    FailedAttempt,
    ProviderSendPort,
    ProviderSendRequest,
    ProviderSendResult,
    SecretResolvers,
)
from perdura.infra.runtime.outbound_sends import OutboundSends
from perdura.kernel.communication.messages import (
    DeliveryTargetKind,
    ImDeliveryTarget,
    ProviderTarget,
)
from perdura.kernel.communication.models import (
    CommunicationEndpoint,
    PostedCommunicationMessage,
)
from perdura.kernel.communication.reducer import EndpointProjection
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.context.state import ContextState
from perdura.kernel.delivery.models import (
    DELIVER_MESSAGE,
    DeliveryError,
    OutboundDelivery,
    ProviderReceipt,
)
from perdura.kernel.delivery.sends import Send, sends
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.message_log import AppendReceipt
from perdura.kernel.operation.records import NativeOperationRecord, NativeOperationState
from perdura.kernel.resource.models import (
    ResourceRecord,
    ResourceScope,
    ResourceState,
)
from perdura.kernel.syscall.commands import RecordOperation, decide_record_operation
from perdura.kernel.syscall.messages import reduce_syscall_message
from perdura.primitive.identities import (
    ContextId,
    EndpointId,
    LogPosition,
    MessageId,
    OccurredAt,
    OperationId,
)

from helpers.communication_state import complete_communication
from helpers.context_execution import responsible_descriptor
from helpers.im_delivery import prepared_im_delivery_binding

SENDING_CONTEXT = ContextId("context-1")
_SLACK_OWNER = IMProfileOwner.context(SENDING_CONTEXT)
SLACK_THREAD = EndpointId("im:slack:work:thread")
SLACK_TARGET = ImDeliveryTarget(
    kind=DeliveryTargetKind.IM,
    provider="slack",
    chat_id="thread",
    profile_id=gateway_profile_id(_SLACK_OWNER, "slack", "work"),
    profile_owner=_SLACK_OWNER,
    binding=prepared_im_delivery_binding(
        owner=_SLACK_OWNER,
        platform="slack",
        name="work",
        identity=IMAccountPermissionIdentity(
            principal="synthetic-sender", service="https://im.example.test"
        ),
    ),
)
# product-budget: the delivery policy the stand-in gateway declares to the product
ONE_TRY = DeliveryPolicy(timeout_seconds=5.0, max_attempts=1, backoff_seconds=())


def outbound_send(
    *,
    context_id: ContextId,
    message_id: MessageId,
    endpoint_id: EndpointId,
    target: ProviderTarget,
    operation_id: str = "send-1",
    receipt: ProviderReceipt | None = None,
    error: DeliveryError | None = None,
) -> NativeOperationRecord:
    """A send still to make, or ended with this receipt or this error."""

    outcome = (
        OperationOutcome.SUCCEEDED
        if receipt is not None
        else None
        if error is None
        else OperationOutcome.OUTCOME_UNKNOWN
        if error.possibly_delivered
        else OperationOutcome.FAILED
    )
    ended = outcome is not None
    return NativeOperationRecord(
        operation_id=OperationId(operation_id),
        context_id=context_id,
        run_id=None,
        origin=MessageOperationOrigin(message_id=message_id),
        request=SyscallRequest(
            name=DELIVER_MESSAGE,
            arguments={},
            result_authority=MessageAuthority.RUNTIME,
        ),
        request_message_id=MessageId(f"{operation_id}-requested"),
        deadline_at=None,
        requested_at=OccurredAt(1.0),
        phase=OperationPhase.SETTLED if ended else OperationPhase.REQUEST_COMMITTED,
        outcome=outcome,
        terminal_message_id=MessageId(f"{operation_id}-ended") if ended else None,
        terminal_at=OccurredAt(2.0) if ended else None,
        result=None
        if receipt is None
        else SyscallResult(value=receipt.model_dump(mode="json")),
        error=None if error is None else error.recorded(),
        host_handle_source_operation_id=None,
        delivery=OutboundDelivery(
            endpoint_id=endpoint_id,
            provider_target=target,
            attempts=1 if ended else 0,
            last_error=error,
        ),
    )


def outbound_sends(*sends: NativeOperationRecord) -> NativeOperationState:
    return NativeOperationState(operations=sends)


class AnsweringGateway:
    """A gateway that answers each send in turn and keeps what it was sent."""

    def __init__(
        self, *answers: ProviderSendResult | Callable[[], Awaitable[ProviderSendResult]]
    ) -> None:
        self._answers = list(answers)
        self.sent: list[tuple[ProviderSendRequest, str]] = []

    async def send(
        self, request: ProviderSendRequest, *, idempotency_key: str
    ) -> ProviderSendResult:
        self.sent.append((request, idempotency_key))
        answer = self._answers.pop(0)
        if isinstance(answer, ProviderReceipt | FailedAttempt):
            return answer
        return await answer()


class SendingContexts:
    """The Contexts of a Host, each changed only by the commands it commits."""

    def __init__(self, *states: ContextState) -> None:
        self.states = {state.record.context_id: state for state in states}
        self.now = OccurredAt(10.0)
        self.lose_the_next_end = False
        self._current: dict[ContextId, tuple[ContextState, ContextState]] = {}

    def resident_state(self, context_id: ContextId) -> ContextState:
        return self.states[context_id]

    async def snapshot(self, context_id: ContextId) -> ContextState:
        return self.states[context_id]

    async def current(self, context_id: ContextId) -> ContextState:
        state = self.states[context_id]
        held = self._current.get(context_id)
        if held is None or held[0] is not state:
            held = self._current[context_id] = (state, state.current_view())
        return held[1]

    def new_deadline(self) -> LocalDeadline:
        return LocalDeadline(anyio.current_time() + 5)

    def command_time(self) -> OccurredAt:
        return self.now

    async def submit(
        self, context_id: ContextId, command: Command, *, deadline: LocalDeadline
    ) -> AppendReceipt:
        del deadline
        write = command.data
        assert isinstance(write, RecordOperation)
        if write.end is not None and self.lose_the_next_end:
            self.lose_the_next_end = False
            raise ConnectionError("the store went away")
        state = self.states[context_id]
        operations = state.operations
        messages = decide_record_operation(write, operations, origin_is_active=True)
        for message in messages:
            operations = reduce_syscall_message(operations, message)
        self.states[context_id] = state.model_copy(update={"operations": operations})
        return AppendReceipt(
            first_position=LogPosition(1),
            last_position=LogPosition(1),
            message_ids=tuple(message.meta.id for message in messages),
        )

    async def submit_if_operation_pending(
        self,
        context_id: ContextId,
        operation_id: OperationId,
        command: Command,
        *,
        deadline: LocalDeadline,
    ) -> AppendReceipt | None:
        raise AssertionError("No activation waits in these Contexts")

    def send(self, name: str = "1") -> Send:
        return next(
            send
            for state in self.states.values()
            for send in sends(state.operations).values()
            if send.operation.operation_id == f"send-{name}"
        )


class SentFiles:
    async def read(self, context_id: ContextId, record: ResourceRecord) -> bytes:
        del context_id
        if record.resource_id == "gone":
            raise FileNotFoundError("gone.txt")
        return b"data"


class OnePolicy:
    def __init__(self, policy: DeliveryPolicy) -> None:
        self._policy = policy

    async def prepare(self, state: ContextState, target: object) -> None:
        del state, target

    def __call__(
        self, provider: str, *, state: ContextState, target: object
    ) -> DeliveryPolicy:
        del provider, state, target
        return self._policy


async def no_secrets(state: ContextState) -> SecretResolverPort:
    del state
    raise AssertionError("These sends carry no secret references")


def sending_host(
    runtime: SendingContexts,
    gateway: ProviderSendPort,
    policy: DeliveryPolicy = ONE_TRY,
    *,
    secrets: SecretResolvers = no_secrets,
) -> OutboundSends:
    return OutboundSends(
        runtime=runtime,
        providers=lambda _target: gateway,
        resources=SentFiles(),
        transports=OnePolicy(policy),
        secret_resolvers=secrets,
    )


def requested_send(
    name: str,
    context_id: ContextId = SENDING_CONTEXT,
    target: ImDeliveryTarget = SLACK_TARGET,
    endpoint_id: EndpointId = SLACK_THREAD,
) -> NativeOperationRecord:
    return NativeOperationRecord(
        operation_id=OperationId(f"send-{name}"),
        context_id=context_id,
        run_id=None,
        origin=MessageOperationOrigin(message_id=MessageId(f"message-{name}")),
        request=SyscallRequest(
            name=DELIVER_MESSAGE,
            arguments={},
            result_authority=MessageAuthority.RUNTIME,
        ),
        request_message_id=MessageId(f"requested-{name}"),
        deadline_at=None,
        requested_at=OccurredAt(1.0),
        phase=OperationPhase.REQUEST_COMMITTED,
        host_handle_source_operation_id=None,
        delivery=OutboundDelivery(endpoint_id=endpoint_id, provider_target=target),
    )


def sending_context(
    *operations: NativeOperationRecord,
    context_id: ContextId = SENDING_CONTEXT,
    attachments: tuple[dict[str, str], ...] = (),
    resources: tuple[ResourceRecord, ...] = (),
    text: str = "hello",
    origin: CommunicationOrigin | None = None,
) -> ContextState:
    return ContextState(
        record=ContextRecord(
            context_id=context_id,
            parent_context_id=None,
            layer=AgentRole.PERSONAL,
            title="A Context that sends",
            instructions="Send committed Messages",
        ),
        communication=complete_communication(
            endpoints=(
                EndpointProjection(
                    endpoint=CommunicationEndpoint(
                        endpoint_id=context_endpoint_id(str(context_id)),
                        descriptor=responsible_descriptor(context_id),
                    ),
                    registered_at=OccurredAt(0.0),
                ),
            ),
            messages=tuple(
                PostedCommunicationMessage.model_validate(
                    {
                        "message_id": operation.origin.message_id,
                        "channel_id": "channel-1",
                        "sender_endpoint_id": str(context_endpoint_id(str(context_id))),
                        "content": {"kind": "text", "text": text},
                        "attachments": attachments,
                        "reply_to": None,
                        "occurred_at": 1.0,
                        "origin": origin,
                    }
                )
                for operation in operations
                if isinstance(operation.origin, MessageOperationOrigin)
            ),
        ),
        operations=NativeOperationState(operations=operations),
        resources=ResourceState(scope=ResourceScope.CONTEXT, records=resources),
    )
