from __future__ import annotations

from pathlib import Path
from typing import Protocol, runtime_checkable

from perdura.abi.execution.file_write_capture import (
    GroundedWriteGrant,
)
from perdura.kernel.execution.python_value import PythonValueGraph
from perdura.kernel.execution.runtime_context import (
    StepContextBinding,
    StepDashboardBinding,
    StepParentBinding,
    StepRuntimeContext,
    StepRuntimeWorkItemBinding,
    StepSettingsBinding,
)
from perdura.primitive.identities import (
    ChannelId,
    ContextId,
    MessageId,
    StepSeq,
)
from pydantic import BaseModel, ConfigDict, Field


@runtime_checkable
class RuntimeMailboxReplyHandle(Protocol):
    """Reply-only capability required by an Agent mailbox message."""

    async def reply(
        self,
        text: str,
        *,
        files: list[str] | None = None,
    ) -> object: ...

    async def messages(self, *, limit: int = 50) -> object: ...

    async def thread(self, *, limit: int = 50) -> object: ...


@runtime_checkable
class RuntimeUserMailboxReplyHandle(RuntimeMailboxReplyHandle, Protocol):
    """A user-channel reply capability: it also asks typed interactions."""

    async def request_approval(self, *args: object, **kwargs: object) -> object: ...

    async def request_confirmation(self, *args: object, **kwargs: object) -> object: ...

    async def request_input(self, *args: object, **kwargs: object) -> object: ...

    async def request_secret(self, *args: object, **kwargs: object) -> object: ...

    async def request_choice(self, *args: object, **kwargs: object) -> object: ...

    async def request_choices(self, *args: object, **kwargs: object) -> object: ...


@runtime_checkable
class StepDashboardHandle(Protocol):
    """Minimum identity contract for the task-owned dashboard reply handle."""

    @property
    def channel_id(self) -> str: ...

    @property
    def owner_context_id(self) -> ContextId: ...


@runtime_checkable
class StepParentChannelHandle(Protocol):
    """Minimum identity contract for the canonical parent Channel Handle."""

    @property
    def channel_id(self) -> str: ...

    @property
    def owner_context_id(self) -> ContextId: ...


class StepRuntimeMailboxHandleBinding(BaseModel):
    """Private non-durable capability inputs keyed by canonical MessageId."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    step: StepSeq
    message_id: MessageId
    # A person sent the message, so its reply Handle also asks typed cards.
    person_present: bool
    channel_id: ChannelId
    owner_context_id: ContextId
    reply_to_message_id: MessageId


class CodeRuntimePreparation(BaseModel):
    """One-shot inputs installed into an isolated Code Resource namespace."""

    model_config = ConfigDict(frozen=True, extra="forbid", arbitrary_types_allowed=True)

    args: PythonValueGraph


class CodeRunContextBinding(BaseModel):
    """The Context that every CodeRun of one resident process reads as ``me``.

    The Host sends it with each CodeRun start, beside that CodeRun's
    preparation, so ``me`` follows the Context's current parent Channel and
    settings. It is never persisted.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    context_id: ContextId
    instructions: str
    workspace: Path
    agentdir: Path
    userdir: Path
    settings: StepSettingsBinding = StepSettingsBinding()
    dashboard_channel_id: ChannelId
    parent: StepParentBinding | None = None
    grounded_write_grants: tuple[GroundedWriteGrant, ...] = ()
    # The Handle names, and the configured MCP servers behind them, that this
    # CodeRun connects before its code runs. Only the Context's first has any.
    connect_mcp: dict[str, str] = Field(default_factory=dict)
    # The CodeRun this start runs: its stdout longer than the reported tail is
    # written whole to `stdout/<code_run_id>.txt` under the agentdir.
    code_run_id: str | None = Field(default=None, min_length=1)


__all__ = [
    "CodeRunContextBinding",
    "CodeRuntimePreparation",
    "RuntimeMailboxReplyHandle",
    "RuntimeUserMailboxReplyHandle",
    "StepContextBinding",
    "StepDashboardBinding",
    "StepDashboardHandle",
    "StepParentBinding",
    "StepParentChannelHandle",
    "StepRuntimeContext",
    "StepRuntimeMailboxHandleBinding",
    "StepRuntimeWorkItemBinding",
]
