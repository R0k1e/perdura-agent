"""The Host an outside message enters: an Instance and its stored Contexts."""

from collections.abc import Callable
from hashlib import sha256
from pathlib import Path

from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.notice.message_name import MessageName
from perdura.abi.plugin.endpoint import context_endpoint_id
from perdura.abi.plugin.resource import MediaType, ResourceDigest
from perdura.app.resource_use_cases import ResourceApplicationService
from perdura.kernel.communication.channel_rows import CHANNEL_COMMANDS
from perdura.kernel.communication.interaction_rows import INTERACTION_COMMANDS
from perdura.kernel.communication.message_commands import POST_MESSAGE
from perdura.kernel.communication.message_rows import MESSAGE_COMMANDS
from perdura.kernel.communication.models import CommunicationEndpoint
from perdura.kernel.context.declaration_commands import DECLARATION_COMMANDS
from perdura.kernel.context.events.firing_rows import FIRING_COMMANDS
from perdura.kernel.context.events.subscription_rows import SUBSCRIPTION_COMMANDS
from perdura.kernel.context.now import ContextNow
from perdura.kernel.context.reads import ContextRows
from perdura.kernel.instance.gateways import GatewayProfile, InstanceGatewayState
from perdura.kernel.instance.rows import InstanceRows
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.message_log import (
    AppendReceipt,
    CommandCommitReceipt,
    MessageLogPage,
    PositionedMessage,
)
from perdura.kernel.resource.models import (
    ByteCount,
    ResourceRecord,
    canonical_resource_locator,
)
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import (
    ChannelId,
    CommandId,
    ContextId,
    EndpointId,
    LogPosition,
    MessageId,
    OccurredAt,
    ResourceId,
)
from pydantic import BaseModel

from helpers.actor_deadline import actor_test_deadline
from helpers.context_store import open_context_store
from helpers.conversation_rows import agent_endpoint, channel_rows, endpoint_row, post
from helpers.instance_rows import instance_rows
from helpers.instance_state import build_empty_instance_settings
from helpers.message_sends import message_send
from helpers.stored_context import StoredContext

INGRESS_COMMANDS = {
    **CHANNEL_COMMANDS,
    **MESSAGE_COMMANDS,
    **INTERACTION_COMMANDS,
    **DECLARATION_COMMANDS,
    **SUBSCRIPTION_COMMANDS,
    **FIRING_COMMANDS,
}


class _Resources(ResourceApplicationService):
    """Registers what an event attached as a row of its Context."""

    def __init__(self, context: StoredContext) -> None:
        self._context = context

    async def register(
        self,
        *,
        idempotency_key: IdempotencyKey,
        data: bytes,
        media_type: MediaType,
        occurred_at: OccurredAt,
    ) -> ResourceId:
        del occurred_at
        digest = ResourceDigest(sha256(data).hexdigest())
        record = ResourceRecord(
            resource_id=ResourceId(str(idempotency_key)),
            digest=digest,
            size=ByteCount(len(data)),
            media_type=media_type,
            locator=canonical_resource_locator(digest),
        )
        await self._context.store.step(lambda tx: tx.put(record))
        return record.resource_id


class StoredIngress:
    """Every Command to a Context commits on its store, in the order `submitted`."""

    def __init__(self, state: InstanceRows, contexts: dict[ContextId, StoredContext]):
        self.state = state
        self.contexts = contexts
        self.submitted: list[tuple[ContextId, Command]] = []
        self.instance_commands: list[Command] = []

    def context_ids(self) -> tuple[ContextId, ...]:
        return tuple(self.contexts)

    async def read[AnswerT](
        self, context_id: ContextId, question: Callable[[ContextRows], AnswerT]
    ) -> AnswerT:
        return await self.contexts[context_id].read(question)

    async def now(self, context_id: ContextId) -> ContextNow:
        return await self.contexts[context_id].now()

    async def submit(
        self, context_id: ContextId, command: Command, *, deadline: LocalDeadline
    ) -> AppendReceipt:
        receipt = await self.contexts[context_id].submit(command, deadline=deadline)
        self.submitted.append((context_id, command))
        return receipt

    async def submit_im_discovery_if_activation_pending(
        self, *_asked: object, **_deadline: object
    ) -> AppendReceipt | None:
        raise AssertionError("No first message of an activation is retained here")

    async def submit_instance(self, command: Command) -> AppendReceipt:
        self.instance_commands.append(command)
        return AppendReceipt(
            first_position=LogPosition(1),
            last_position=LogPosition(1),
            message_ids=(MessageId("instance-message"),),
        )

    async def read_instance_command_receipt(self, _command_id: CommandId) -> None:
        """No IM source was ever reserved here."""

    async def read_command_receipt(
        self, context_id: ContextId, command_id: CommandId
    ) -> CommandCommitReceipt | None:
        return await self.contexts[context_id].read_command_receipt(command_id)

    async def get_message(
        self, context_id: ContextId, message_id: MessageId
    ) -> PositionedMessage | None:
        return await self.contexts[context_id].get_message(message_id)

    async def read_by_name(
        self,
        context_id: ContextId,
        name: MessageName,
        *,
        after: LogPosition,
        limit: int,
    ) -> MessageLogPage:
        return await self.contexts[context_id].read_by_name(
            name, after=after, limit=limit
        )

    def context_resource_service(
        self, context_id: ContextId
    ) -> ResourceApplicationService:
        return _Resources(self.contexts[context_id])

    def instance_resource_service(self) -> ResourceApplicationService:
        raise AssertionError("No event here is retained by the Instance")

    def new_deadline(self) -> LocalDeadline:
        return actor_test_deadline()

    def command_time(self) -> OccurredAt:
        return OccurredAt(10.0)

    async def aclose(self) -> None:
        for context in self.contexts.values():
            await context.store.log.close()


def routed(
    context_id: ContextId, channel_id: ChannelId, *members: CommunicationEndpoint
) -> tuple[BaseModel, ...]:
    """A Channel in which an Agent talks with these endpoints."""

    agent = agent_endpoint(context_id)
    return (
        endpoint_row(agent),
        *(endpoint_row(member) for member in members),
        *channel_rows(
            channel_id, agent.endpoint_id, *(member.endpoint_id for member in members)
        ),
    )


async def open_ingress(
    folder: Path,
    profile: GatewayProfile,
    contexts: dict[ContextId, tuple[BaseModel, ...]],
    *,
    runtime: type[StoredIngress] = StoredIngress,
) -> StoredIngress:
    """An Instance with this connection, and one store for each Context."""

    return runtime(
        instance_rows(
            settings=build_empty_instance_settings(),
            gateways=InstanceGatewayState(profiles=(profile,)),
        ),
        {
            context_id: StoredContext(
                await open_context_store(
                    folder / f"{context_id}.db", *rows, context_id=context_id
                ),
                commands=INGRESS_COMMANDS,
            )
            for context_id, rows in contexts.items()
        },
    )


async def agent_posts(
    runtime: StoredIngress,
    context_id: ContextId,
    channel_id: ChannelId,
    name: str,
    **fields: object,
) -> MessageId:
    """The Agent writes this Message to its Channel."""

    said = post(
        name,
        sender=context_endpoint_id(context_id),
        channel_id=channel_id,
        **fields,
    )
    await runtime.contexts[context_id].store.run(
        MESSAGE_COMMANDS, POST_MESSAGE, said, command_id=name
    )
    return said.message.message_id


async def agent_sent(
    runtime: StoredIngress,
    context_id: ContextId,
    endpoint_id: EndpointId,
    receipt_id: str,
    message_id: MessageId,
) -> None:
    """The provider acknowledged a Message the Agent sent to this endpoint."""

    sent = message_send(
        message_id, context_id=context_id, endpoint_id=endpoint_id, receipt=receipt_id
    )
    await runtime.contexts[context_id].store.step(lambda tx: tx.put(sent))
