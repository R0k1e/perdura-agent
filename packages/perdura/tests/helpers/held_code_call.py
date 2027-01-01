"""One Context of a held Plugin harness while its code runs and makes calls.

The harness writes rows by the product's Command table. What happened in a
Context is told as a lived Context tells it, and the ports are those the
executor and the execution access ask.
"""

import anyio
from perdura.kernel.context.admission_commands import (
    AdmitConversationInference,
    AdmitInference,
)
from perdura.kernel.context.commands import OPEN_CONTEXT, OpenContext
from perdura.kernel.context.resolution import ContextLineage
from perdura.kernel.messaging.command import Command
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    LogPosition,
    MessageId,
    OccurredAt,
)
from pydantic import BaseModel

from helpers.context_execution import responsible_descriptor
from helpers.context_plugin_services import _Runtime
from helpers.context_store import SOURCE
from helpers.lived_context import LivedContext


class _HeldStore:
    def __init__(self, runtime: _Runtime, context_id: ContextId) -> None:
        self._runtime, self.context_id = runtime, context_id

    async def read(self, question):
        return self._runtime.contexts.at(self.context_id).ask(question)


class HeldLivedContext(LivedContext):
    """What happens in one Context of a harness, told by the product's Commands."""

    def __init__(
        self, runtime: _Runtime, context_id: ContextId, *, model_id: str | None = None
    ) -> None:
        self.runtime, self.model_id = runtime, model_id
        self.store = _HeldStore(runtime, context_id)
        # A second teller of one Context counts on, so identities stay its own.
        told = len(runtime.commands)
        self.time, self._sent = 1.0 + told, told

    async def happens(self, name, data: BaseModel) -> None:
        self._sent += 1
        self.time += 1.0
        if isinstance(data, AdmitInference | AdmitConversationInference):
            data = data.model_copy(
                update={"responsible": self._responsible(self.store.context_id)}
            )
        async with self.runtime.hold():
            await self.runtime.commit(
                self.store.context_id,
                _command(f"{self.store.context_id}:lived-{self._sent}", name, data),
            )

    def _responsible(self, context_id):
        """Who answers in the Context, with the model the test states."""

        stated = responsible_descriptor(context_id)
        driver = stated.driver.model_copy(update={"model_id": self.model_id})
        return stated.model_copy(update={"driver": driver})

    async def opens(self) -> None:
        """The provisioned Context opens, with the endpoints it talks by."""

        context_id = self.store.context_id
        record = self.runtime.states[context_id].record
        parent = record.parent_context_id
        await self.happens(
            OPEN_CONTEXT,
            OpenContext(
                context_id=context_id,
                provisioning_message_id=record.provisioning_message_id,
                initial_responsible=self._responsible(context_id),
                parent_endpoint=None
                if parent is None
                else responsible_descriptor(parent),
                message_id=MessageId(f"{context_id}:opened"),
                occurred_at=OccurredAt(self.time),
                source=SOURCE,
            ),
        )

    async def _lineage(self):
        record = self.runtime.states[self.store.context_id].record
        parent = record.parent_context_id
        if parent is None:
            return ContextLineage(nodes=(record,))
        return ContextLineage(nodes=(self.runtime.states[parent].record, record))


def _command(command_id, name, data):
    return Command(command_id=CommandId(command_id), name=name, data=data)


class _NoAdvance:
    async def receive(self) -> LogPosition:
        await anyio.sleep_forever()
        raise AssertionError("A wait without an advance cannot resume")

    async def aclose(self) -> None:
        pass


class HeldPorts:
    """The Context ports of the executor over a harness."""

    def __init__(self, runtime: _Runtime) -> None:
        self.runtime = runtime

    async def read(self, context_id, question):
        return self.runtime.contexts.at(context_id).ask(question)

    def read_at_once(self, context_id, question):
        return self.runtime.contexts.at(context_id).ask(question)

    async def now(self, context_id):
        return self.runtime.states[context_id]

    def require_available(self, context_id) -> None:
        self.runtime.contexts.at(context_id)

    async def read_command_receipt(self, context_id, command_id):
        return self.runtime.receipts.get(command_id)

    async def get_message(self, context_id, message_id):
        return await self.runtime.get_message(context_id, message_id)

    async def submit_held(self, context_id, command, *, deadline):
        self.runtime.coordinator.require_held()
        return await self.runtime.commit(context_id, command)

    def subscribe(self, context_id):
        return _NoAdvance()

    async def lineage(self, context_id):
        self.runtime.coordinator.require_held()
        assert self.runtime.queries is not None
        return await self.runtime.queries.lineage_for_held(
            self.runtime.states[context_id]
        )


class NoIMSessions:
    def bound_account_permission_identity(self, *, profile_id, owner):
        raise PermissionError("No exact provider account identity is admitted")

    def session_descriptor(self, *, platform, name, chat_id):
        raise PermissionError("No provider session is admitted")


class NoExternalInteraction:
    def require_interaction_supported(self, *, endpoint_id, interaction):
        raise PermissionError("No external provider is installed")
