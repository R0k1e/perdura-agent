"""Rows of one Context's conversations, for tests of the Commands on them."""

from perdura.abi.execution.context import ExecutionSettings
from perdura.abi.execution.driver_spec import LlmDriverSpec
from perdura.abi.execution.syscall import (
    CodeRunOperationOrigin,
    OperationPhase,
    SyscallName,
    SyscallRequest,
)
from perdura.abi.notice.message import MessageAuthority
from perdura.abi.plugin.endpoint import (
    EndpointKind,
    context_endpoint_id,
    dashboard_endpoint_id,
    im_session_endpoint_id,
)
from perdura.kernel.communication.channel_records import (
    ChannelMembership,
    ChannelProjection,
    EndpointProjection,
)
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.communication.message_commands import PostCommunicationMessage
from perdura.kernel.communication.models import (
    ChannelDefinition,
    ChannelName,
    CommunicationEndpoint,
    ContextEndpointDescriptor,
    ImEndpointDescriptor,
    MessageContentKind,
    PostedCommunicationMessage,
    TextMessageContent,
)
from perdura.kernel.context.code_run_state import (
    CodeRunClaim,
    CodeRunId,
    CodeRunOrigin,
    CodeRunRecord,
    CodeRunSubmission,
)
from perdura.kernel.context.settings_commands import (
    CONTEXT_SETTINGS_CHANGED,
    ContextSettingsChanged,
)
from perdura.kernel.execution.namespace_state import CodeRuntimePreparation
from perdura.kernel.operation.records import NativeOperationRecord
from perdura.primitive.identities import (
    ChannelId,
    ContextId,
    EndpointId,
    MessageId,
    OccurredAt,
    OperationId,
)

from helpers.context_store import CONTEXT, SOURCE, ContextStore
from helpers.python_values import encoded_python_value

AGENT = context_endpoint_id(CONTEXT)
PERSON = dashboard_endpoint_id(CONTEXT)
CONVERSATION = operator_channel_id(CONTEXT)
CHAT = im_session_endpoint_id("slack", "team", "room")


def agent_endpoint(context_id: ContextId) -> CommunicationEndpoint:
    return CommunicationEndpoint(
        endpoint_id=context_endpoint_id(context_id),
        descriptor=ContextEndpointDescriptor(
            kind=EndpointKind.CONTEXT,
            context_id=context_id,
            display_name="Agent",
            role="agent",
            driver=LlmDriverSpec(description="Agent"),
        ),
    )


def im_endpoint(endpoint_id: EndpointId, platform: str, connection: str, session: str):
    return CommunicationEndpoint(
        endpoint_id=endpoint_id,
        descriptor=ImEndpointDescriptor(
            kind=EndpointKind.IM,
            platform=platform,
            connection=connection,
            session=session,
            name="Person",
            owner_context_id=CONTEXT,
            profile_id=None,
            profile_owner=None,
        ),
    )


def endpoint_row(endpoint: CommunicationEndpoint) -> EndpointProjection:
    return EndpointProjection(endpoint=endpoint, registered_at=OccurredAt(0.5))


def channel_rows(channel_id: ChannelId, *members: EndpointId):
    return (
        ChannelProjection(
            definition=ChannelDefinition(
                channel_id=channel_id, name=ChannelName("Conversation")
            ),
            created_at=OccurredAt(0.5),
        ),
        *(
            ChannelMembership(channel_id=channel_id, endpoint_id=member)
            for member in members
        ),
    )


CONVERSATION_ROWS = (
    endpoint_row(agent_endpoint(CONTEXT)),
    endpoint_row(im_endpoint(PERSON, "dashboard", "default", str(CONTEXT))),
    *channel_rows(CONVERSATION, AGENT, PERSON),
)


def post(
    name: str,
    *,
    sender: EndpointId = PERSON,
    at: float = 2.0,
    reply_to: str | None = None,
    **fields: object,
) -> PostCommunicationMessage:
    """A post of `name`; a field that is no part of the Message is the Command's."""

    delivery = {
        key: fields.pop(key)
        for key in tuple(fields)
        if key not in PostedCommunicationMessage.model_fields
    }
    message = {
        "channel_id": CONVERSATION,
        "sender_endpoint_id": sender,
        "content": TextMessageContent(kind=MessageContentKind.TEXT, text=name),
        "message_id": MessageId(name),
        "occurred_at": OccurredAt(at),
        "reply_to": reply_to,
        "attachments": (),
        "origin": None,
        **fields,
    }
    return PostCommunicationMessage.model_validate({"message": message, **delivery})


def code_claim(name: str) -> CodeRunClaim:
    return CodeRunClaim(
        code_run_id=CodeRunId(f"run-{name}"),
        context_id=CONTEXT,
        claim_id=MessageId(f"claim-{name}"),
    )


def code_call(
    name: str,
    operation: str,
    arguments: dict[str, object],
    *,
    phase: OperationPhase = OperationPhase.EXECUTING,
) -> NativeOperationRecord:
    """One open call of the code that holds the claim `name`."""

    return NativeOperationRecord.model_validate(
        {
            "operation_id": OperationId(f"call-{name}"),
            "context_id": CONTEXT,
            "run_id": None,
            "origin": CodeRunOperationOrigin(
                claim_message_id=MessageId(f"claim-{name}")
            ),
            "request": SyscallRequest.model_validate(
                {
                    "name": SyscallName(operation),
                    "result_authority": MessageAuthority.RUNTIME,
                    "arguments": arguments,
                }
            ),
            "request_message_id": MessageId(f"call-{name}:requested"),
            "requested_at": OccurredAt(1.0),
            "deadline_at": None,
            "phase": phase,
            "host_handle_source_operation_id": None,
        }
    )


async def state_facts(store: ContextStore, *names: str) -> None:
    """Put facts with these ids in the log, for rows that name them as a cause."""

    for name in names:
        await store.step(
            lambda tx, name=name: tx.fact(
                MessageId(name),
                CONTEXT_SETTINGS_CHANGED,
                ContextSettingsChanged(
                    context_id=CONTEXT,
                    expected_revision=0,
                    settings=ExecutionSettings(),
                ),
                at=OccurredAt(1.0),
                source=SOURCE,
            )
        )


def running_code(name: str) -> tuple[CodeRunSubmission, CodeRunClaim, CodeRunRecord]:
    """One CodeRun whose code runs now, as its three rows."""

    claim = code_claim(name)
    submitted = MessageId(f"submitted-{name}")
    return (
        CodeRunSubmission(
            code_run_id=claim.code_run_id,
            context_id=CONTEXT,
            canonical_code="pass",
            inputs=CodeRuntimePreparation(args=encoded_python_value({})),
        ),
        claim,
        CodeRunRecord(
            seq=1,
            code_run_id=claim.code_run_id,
            submitted_message_id=submitted,
            submitted_at=OccurredAt(1.0),
            origin=CodeRunOrigin.INFERENCE,
            claim_id=claim.claim_id,
            started_at=OccurredAt(1.0),
        ),
    )
