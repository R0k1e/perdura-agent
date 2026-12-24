"""Canonical admitted Step access consumed by native Context application services."""

from typing import Protocol

from perdura.abi.execution.context_operations import ContextCaller, ContextHostOperation
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.execution.workdir import FileAccess
from perdura.abi.json import JsonObject
from perdura.abi.plugin.channel import ChannelOperation, ChannelSendIntent
from perdura.abi.resource_attachment import ResourceAttachment
from perdura.kernel.context.now import ContextNow
from perdura.kernel.context.reads import ContextReads
from perdura.kernel.context.resolution import ContextLineage
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.message_log import (
    AppendReceipt,
    CommandCommitReceipt,
    PositionedMessage,
)
from perdura.primitive.identities import CommandId, ContextId, MessageId


class ContextExecutionMessages(Protocol):
    async def get_message(
        self, context_id: ContextId, message_id: MessageId
    ) -> PositionedMessage | None: ...


class ContextExecutionReceipts(ContextExecutionMessages, Protocol):
    async def read_command_receipt(
        self, context_id: ContextId, command_id: CommandId
    ) -> CommandCommitReceipt | None: ...


class ContextExecutionCommands(Protocol):
    async def submit_held(
        self, context_id: ContextId, command: Command, *, deadline: LocalDeadline
    ) -> AppendReceipt: ...


class ContextExecutionAccess(ContextReads, Protocol):
    """Admits a call to its Context or to a target, under one hold.

    `read` asks the rows of a Context the same hold admitted the caller to.
    """

    async def validate_preparation(
        self,
        caller: ContextCaller,
        operation: ContextHostOperation | ChannelOperation,
        arguments: JsonObject,
    ) -> ContextNow: ...
    async def validate_call(
        self,
        caller: ContextCaller,
        operation: ContextHostOperation | ChannelOperation,
        arguments: JsonObject,
    ) -> ContextNow: ...

    async def validate_channel_send(
        self, caller: ContextCaller, intent: ChannelSendIntent
    ) -> ContextNow: ...
    async def validate_channel_send_preparation(
        self, caller: ContextCaller, intent: ChannelSendIntent
    ) -> ContextNow: ...

    async def snapshot(self, caller: ContextCaller) -> ContextNow: ...
    async def preparation_state(self, caller: ContextCaller) -> ContextNow: ...
    async def result_attachment(
        self, caller: ContextCaller, version_id: MessageId
    ) -> ResourceAttachment: ...
    async def target(
        self, caller: ContextCaller, target_context_id: ContextId, access: FileAccess
    ) -> ContextNow: ...
    async def preparation_target(
        self, caller: ContextCaller, target_context_id: ContextId, access: FileAccess
    ) -> ContextNow: ...
    async def submit_target(
        self, caller: ContextCaller, target_context_id: ContextId, command: Command
    ) -> AppendReceipt: ...
    async def read_target_command_receipt(
        self, caller: ContextCaller, target_context_id: ContextId, command_id: CommandId
    ) -> CommandCommitReceipt | None: ...
    async def lifecycle_target(
        self,
        caller: ContextCaller,
        root_context_id: ContextId,
        target_context_id: ContextId,
        *,
        preparation: bool = False,
    ) -> tuple[ContextNow, ContextLineage]: ...
    async def read_lifecycle_command_receipt(
        self,
        caller: ContextCaller,
        root_context_id: ContextId,
        target_context_id: ContextId,
        command_id: CommandId,
        *,
        preparation: bool = False,
    ) -> CommandCommitReceipt | None: ...
    async def submit_reopen(
        self,
        caller: ContextCaller,
        root_context_id: ContextId,
        target_context_id: ContextId,
        command: Command,
        *,
        preparation: bool = False,
    ) -> AppendReceipt: ...
