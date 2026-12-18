from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from types import MappingProxyType
from typing import Protocol, runtime_checkable

from perdura.abi.execution.context_operations import ContextHostOperation
from perdura.abi.execution.current_context import get_sandbox_ctx
from perdura.abi.execution.file_write_capture import (
    GroundedWriteGrant,
)
from perdura.abi.execution.python_value import PythonReturnContract
from perdura.abi.json import JsonObject, JsonValue
from perdura.abi.notice.message_transform import (
    AgentVisibleMessage,
    AgentVisibleMessageMemoryHit,
)
from perdura.abi.tool.handle import BaseHandle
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
    EndpointId,
    MessageId,
    OccurredAt,
    RunId,
    StepId,
    StepSeq,
)
from pydantic import BaseModel, ConfigDict, model_validator


class MailboxSnapshotMissingError(KeyError):
    """A requested Step has no prepared mailbox snapshot."""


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


class RuntimeMailboxItem(Protocol):
    """Agent-facing immutable mailbox fact without implied capabilities.

    `meta` is a JSON object (`item.meta["at"]`). `gist` is the payload: the
    inner tool-result value on a tool row, or the message body on any other
    row. `tool` and `error` are sibling fields on tool rows and None
    otherwise. There is no Agent-facing `data` property.
    """

    @property
    def meta(self) -> JsonObject: ...

    @property
    def gist(self) -> JsonValue: ...

    @property
    def tool(self) -> str | None: ...

    @property
    def error(self) -> str | None: ...

    @property
    def guide(self) -> tuple[str, ...]: ...

    @property
    def memory(self) -> tuple[AgentVisibleMessageMemoryHit, ...]: ...


class RuntimeMailboxMessage(RuntimeMailboxItem, Protocol):
    """Agent-facing communication fact with one explicit reply Handle."""

    @property
    def handle(self) -> RuntimeMailboxReplyHandle: ...


@dataclass(frozen=True, slots=True)
class MailboxTimeline:
    """Read-only Step-indexed views over canonical visible Messages."""

    current_step: StepSeq
    snapshots: Mapping[StepSeq, tuple[RuntimeMailboxItem, ...]]

    def __getitem__(self, step: int) -> tuple[RuntimeMailboxItem, ...]:
        requested = StepSeq(step)
        if requested > self.current_step:
            raise KeyError(
                "MailboxTimeline.__getitem__: Step is in the future; "
                f"requested={int(requested)} current={int(self.current_step)}; "
                f"Step {int(requested)} has not started and cannot start until "
                "this block ends, so its mailbox holds nothing yet: end the "
                f"block, then read or cite the item from Step {int(requested)} on"
            )
        snapshot = self.snapshots.get(requested)
        if snapshot is None:
            raise MailboxSnapshotMissingError(
                "MailboxTimeline.__getitem__: canonical mailbox snapshot is missing; "
                f"requested={int(requested)} current={int(self.current_step)}"
            )
        return snapshot


@dataclass(frozen=True, slots=True)
class StepRuntimeBinding:
    """Typed non-durable current-Step object injected under the reserved name me."""

    endpoint_id: str
    goal: str
    step: StepSeq
    workspace: Path
    agentdir: Path
    userdir: Path
    settings: StepSettingsBinding
    started_at: str
    opened_message_id: MessageId | None
    context: StepAgentHandle
    mailbox: MailboxTimeline
    dashboard: StepDashboardHandle
    # me.packages: the PackagesHandle over this Context's Python environment.
    packages: BaseHandle | None = None
    parent: StepParentChannelHandle | None = None
    # Each restored Handle whose container did not survive a runtime
    # replacement, keyed by its original rendered path, until the Agent binds
    # it under a durable name.
    detached_handles: Mapping[str, BaseHandle] = field(
        default_factory=lambda: MappingProxyType({})
    )

    async def capabilities(self) -> object:
        """The Plugins, configuration and tool documentation in effect for this Agent."""

        return await get_sandbox_ctx().sys_call(
            ContextHostOperation.CAPABILITIES.value,
            {"context_id": str(self.context.context_id)},
        )

    def visible_message(
        self, message_id: str
    ) -> StepAgentHandle | RuntimeMailboxItem | None:
        """The object this Step binds for one committed Message id.

        ``me.context`` for its own committed opening record, else the
        Mailbox item under ``me.mailbox`` that first carried the id -- the
        same object its ``me.mailbox[step][index]`` coordinate reads. None
        when no view bound in this Step holds it.
        """

        definition = self.opened_message_id
        if definition is not None and str(definition) == message_id:
            return self.context
        for step in sorted(self.mailbox.snapshots):
            for item in self.mailbox.snapshots[step]:
                if item.meta.get("message_id") == message_id:
                    return item
        return None


@runtime_checkable
class StepAgentHandle(Protocol):
    """Identity of the actual AgentHandle installed by the sandbox bootstrap."""

    @property
    def context_id(self) -> ContextId: ...

    def _bind_goal(
        self,
        arguments: dict[str, object],
        returns: PythonReturnContract | None,
        opened_message_id: MessageId | None,
    ) -> None: ...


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


class StepMailboxSnapshotBinding(BaseModel):
    """One immutable prior-Step mailbox snapshot transported to the sandbox."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    step: StepSeq
    mailbox: tuple[AgentVisibleMessage, ...]


class StepMailboxBodyBinding(BaseModel):
    """Ephemeral exact text reachable through an existing mailbox item."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    step: StepSeq
    message_id: MessageId
    text: str


class RuntimeMailboxHandleType(StrEnum):
    CHANNEL_REPLY = "channel_reply"
    USER_CHANNEL_REPLY = "user_channel_reply"


class StepRuntimeMailboxHandleBinding(BaseModel):
    """Private non-durable capability inputs keyed by canonical MessageId."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    step: StepSeq
    message_id: MessageId
    handle_type: RuntimeMailboxHandleType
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
    goal: str
    workspace: Path
    agentdir: Path
    userdir: Path
    settings: StepSettingsBinding = StepSettingsBinding()
    dashboard_channel_id: ChannelId
    parent: StepParentBinding | None = None


class StepRuntimePreparation(BaseModel):
    """Typed host-to-sandbox payload for one exact Step runtime context."""

    model_config = ConfigDict(frozen=True, extra="forbid", arbitrary_types_allowed=True)

    context_id: ContextId
    run_id: RunId
    step_id: StepId
    endpoint_id: EndpointId
    step: StepSeq
    workdir: Path
    shared: Path
    user_root: Path
    started_at: OccurredAt
    arguments: PythonValueGraph | None
    return_contract: PythonValueGraph | None
    signature_return_contract: PythonValueGraph | None = None
    goal_return: bool = True
    context: StepContextBinding
    settings: StepSettingsBinding = StepSettingsBinding()
    mailbox: tuple[AgentVisibleMessage, ...]
    mailbox_handle_bindings: tuple[StepRuntimeMailboxHandleBinding, ...] = ()
    historical_mailbox_snapshots: tuple[StepMailboxSnapshotBinding, ...] = ()
    mailbox_body_bindings: tuple[StepMailboxBodyBinding, ...] = ()
    dashboard: StepDashboardBinding
    parent: StepParentBinding | None = None
    work_item_bindings: tuple[StepRuntimeWorkItemBinding, ...] = ()
    grounded_write_grants: tuple[GroundedWriteGrant, ...] = ()
    # WorkItem identities that are ACTIVE when the Step runtime is prepared.
    # The sandbox updates this set from successful work.start/complete/cancel
    # outcomes.
    active_work_item_ids: tuple[str, ...] = ()
    # Whether this Step's namespace answers a live function's recorded Step
    # provenance. `man(<function>)` is its only reader, and the one thing it
    # does with the answer is fetch that Step's code through
    # `task.canonical_code`. A run that cannot read its past back binds no
    # provenance, so `man()` renders the function's contract and stops --
    # the same rendering a function whose provenance was never recorded gets,
    # rather than a Step reference pointing at code this run cannot reach
    # (RETRIEVAL-001).
    function_provenance_bound: bool = True
    # Eager MCP activation (MCP-EAGER-001/002): populated only for the run's root Task's first
    # Step, only when ContextCreateSpec.mcp_eager_activation is true. Unlike
    # work_item_bindings (rebuilt fresh into the kernel layer on every Step),
    # these bind into the durable agent-layer namespace exactly once -- as if
    # the model itself had called mcp.connect() + .list() -- so the resulting
    # MCPHandle persists across later Steps like any model-constructed Handle.
    mcp_eager_handle_bindings: tuple[StepRuntimeWorkItemBinding, ...] = ()

    @model_validator(mode="after")
    def _require_ordered_prior_mailbox_snapshots(self) -> StepRuntimePreparation:
        indexes = tuple(
            int(binding.step) for binding in self.historical_mailbox_snapshots
        )
        if indexes != tuple(sorted(set(indexes))):
            raise ValueError(
                "StepRuntimePreparation.historical_mailbox_snapshots requires "
                f"strictly increasing StepSeq values; indexes={indexes!r}"
            )
        if indexes and indexes[-1] >= int(self.step):
            raise ValueError(
                "StepRuntimePreparation.historical_mailbox_snapshots requires "
                "only prior Steps; "
                f"latest={indexes[-1]!r} current={int(self.step)!r}"
            )
        binding_keys = tuple(
            (int(binding.step), binding.message_id)
            for binding in self.mailbox_handle_bindings
        )
        if len(binding_keys) != len(set(binding_keys)):
            raise ValueError(
                "StepRuntimePreparation.mailbox_handle_bindings requires unique "
                f"(step, message_id) keys; keys={binding_keys!r}"
            )
        body_keys = tuple(
            (int(binding.step), binding.message_id)
            for binding in self.mailbox_body_bindings
        )
        if len(body_keys) != len(set(body_keys)):
            raise ValueError(
                "StepRuntimePreparation.mailbox_body_bindings requires unique "
                f"(step, message_id) keys; keys={body_keys!r}"
            )
        self.portable_context()
        return self

    def portable_context(self) -> StepRuntimeContext:
        return StepRuntimeContext(
            context_id=self.context_id,
            run_id=self.run_id,
            step_id=self.step_id,
            endpoint_id=self.endpoint_id,
            step=self.step,
            started_at=self.started_at,
            context=self.context,
            mailbox=self.mailbox,
            dashboard=self.dashboard,
            parent=self.parent,
            work_item_bindings=self.work_item_bindings,
        )

    @classmethod
    def from_context(
        cls,
        context: StepRuntimeContext,
        *,
        workdir: Path,
        shared: Path,
        user_root: Path,
        arguments: PythonValueGraph | None,
        return_contract: PythonValueGraph | None,
    ) -> StepRuntimePreparation:
        return cls(
            context_id=context.context_id,
            run_id=context.run_id,
            step_id=context.step_id,
            endpoint_id=context.endpoint_id,
            step=context.step,
            workdir=workdir,
            shared=shared,
            user_root=user_root,
            started_at=context.started_at,
            arguments=arguments,
            return_contract=return_contract,
            context=context.context,
            mailbox=context.mailbox,
            dashboard=context.dashboard,
            parent=context.parent,
            work_item_bindings=context.work_item_bindings,
        )


__all__ = [
    "CodeRunContextBinding",
    "CodeRuntimePreparation",
    "MailboxSnapshotMissingError",
    "MailboxTimeline",
    "RuntimeMailboxHandleType",
    "RuntimeMailboxItem",
    "RuntimeMailboxMessage",
    "RuntimeMailboxReplyHandle",
    "RuntimeUserMailboxReplyHandle",
    "StepAgentHandle",
    "StepContextBinding",
    "StepDashboardBinding",
    "StepDashboardHandle",
    "StepMailboxSnapshotBinding",
    "StepParentBinding",
    "StepParentChannelHandle",
    "StepRuntimeBinding",
    "StepRuntimeContext",
    "StepRuntimeMailboxHandleBinding",
    "StepRuntimePreparation",
    "StepRuntimeWorkItemBinding",
]
