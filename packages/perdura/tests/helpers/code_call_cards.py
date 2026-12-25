"""Cards a call of running code asks, reads and has answered on stored rows."""

from itertools import count

from perdura.abi.execution.run_owned_operations import InteractionOperation
from perdura.abi.execution.syscall import OperationPhase
from perdura.abi.json import JsonObject, JsonValue
from perdura.abi.plugin.endpoint import dashboard_endpoint_id
from perdura.abi.plugin.interaction_protocol import ApprovalRequest, ApprovalResponse
from perdura.abi.plugin.permission import (
    ObjectPermissionRule,
    PermissionConfiguration,
    PermissionRequirement,
)
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.communication.interaction_commands import (
    RESOLVE_INTERACTION,
    ResolveInteraction,
)
from perdura.kernel.communication.message_rows import response_to
from perdura.kernel.communication.models import (
    InteractionRequestContent,
    InteractionResponseContent,
)
from perdura.kernel.context.rows import MESSAGE, context_record
from perdura.kernel.context.security_commands import (
    CHANGE_CONTEXT_PERMISSIONS,
    ChangeContextPermissions,
)
from perdura.kernel.messaging.idempotency import derive_intent_digest
from perdura.primitive.identities import MessageId, OccurredAt

from helpers.code_call_operations import (
    CodeCallContext,
    communication_services,
    run_interaction,
)
from helpers.context_store import SOURCE


async def configure(context: CodeCallContext, *rules: ObjectPermissionRule) -> None:
    record = await context.rows(context_record)
    edit = f"rules-{len(context.commands)}-{record.revision}"
    await context.held.happens(
        CHANGE_CONTEXT_PERMISSIONS,
        ChangeContextPermissions(
            context_id=context.context_id,
            expected_revision=record.revision,
            permissions=PermissionConfiguration(rules=rules),
            edit_intent_digest=derive_intent_digest(edit),
            message_id=MessageId(edit),
            occurred_at=OccurredAt(context.held.time),
            source=SOURCE,
        ),
    )


_ids = count()


def fresh(name: str) -> MessageId:
    return MessageId(f"{name}-{next(_ids)}")


async def call_of(
    context: CodeCallContext,
    name: str,
    arguments: JsonObject | None = None,
    **services: object,
):
    """Running code records one call; its executor reaches these collaborators."""

    call = await context.records_call(name, arguments, phase=OperationPhase.EXECUTING)
    return context.executor(
        call, services={**communication_services(context), **services}
    )


async def interact(
    context: CodeCallContext,
    operation: InteractionOperation,
    arguments: JsonObject,
    **services: object,
) -> JsonValue:
    executor = await call_of(context, operation.value, arguments, **services)
    return await run_interaction(executor, operation, arguments)


async def require(
    context: CodeCallContext,
    *requirements: PermissionRequirement,
    reason: str,
    **services: object,
) -> None:
    executor = await call_of(context, "deployment.start", **services)
    async with context.coordinator.hold():
        await executor.require_permissions(requirements, reason=reason)


async def messages(context: CodeCallContext):
    return await context.rows(lambda rows: rows.all(MESSAGE))


async def posted(context: CodeCallContext, message_id):
    message = await context.rows(lambda rows: rows.get(MESSAGE, str(message_id)))
    assert message is not None
    return message


async def response(context: CodeCallContext, request_message_id):
    return await context.rows(
        lambda rows: response_to(rows, MessageId(request_message_id))
    )


async def requests(context: CodeCallContext):
    return {
        item.message_id: item.content.request
        for item in await messages(context)
        if isinstance(item.content, InteractionRequestContent)
        and isinstance(item.content.request, ApprovalRequest)
    }


async def answers(context: CodeCallContext):
    return [
        item.content.response.decision
        for item in await messages(context)
        if isinstance(item.content, InteractionResponseContent)
        and isinstance(item.content.response, ApprovalResponse)
    ]


async def answer(context: CodeCallContext, request_message_id, response) -> MessageId:
    """The person answers a card."""

    message_id = fresh("answer")
    await context.held.happens(
        RESOLVE_INTERACTION,
        ResolveInteraction(
            context_id=context.context_id,
            run_id=None,
            channel_id=operator_channel_id(context.context_id),
            sender_endpoint_id=dashboard_endpoint_id(context.context_id),
            request_message_id=request_message_id,
            response_message_id=message_id,
            response=response,
            policy_message_ids=(MessageId(f"{message_id}:policy"),)
            if isinstance(response, ApprovalResponse)
            else (),
            secret_bindings=(),
            occurred_at=OccurredAt(context.held.time),
        ),
    )
    return message_id
