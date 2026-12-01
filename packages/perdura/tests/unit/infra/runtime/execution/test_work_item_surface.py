"""Agent-visible work item wait and cancellation behavior over the real kernel path.

Every call below travels the production route: the declared ``WorkItemHandle``
method, the real visible-tool invoker, the real VFS syscall dispatcher, the real
``RunOwnedOperationExecutor``, and the real Work Command definitions that decide
and reduce the canonical Work facts. The fixture isolates persistence and external providers. Public argument binding,
recorded-source admission and canonical command/reducer behavior stay real;
this component boundary makes no Host or HTTP acceptance claim.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import ClassVar

import pytest
from helpers.context_execution import responsible_descriptor
from helpers.native_run_operation_boundary import (
    NativeProviderContext,
    NativeRunOperationBoundary,
)
from perdura.abi.context import ContextRevision
from perdura.abi.execution.agent_failure import is_developer_text
from perdura.abi.execution.current_context import set_sandbox_ctx
from perdura.abi.execution.syscall import (
    OperationOutcome,
    OperationPhase,
    StepOperationOrigin,
    SyscallName,
    SyscallRequest,
    SyscallResult,
)
from perdura.abi.execution.tool_invocation import set_tool_invoker
from perdura.abi.execution.tool_outcome import ToolOutcomeReport, ToolReturned
from perdura.abi.json import JsonObject, JsonValue
from perdura.abi.notice.message import (
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_name import parse_message_name
from perdura.abi.notice.message_transform import (
    MESSAGE_POSTED,
    AgentVisibleMessage,
    AgentVisibleMessageMeta,
)
from perdura.abi.plugin.endpoint import context_endpoint_id
from perdura.abi.plugin.ownership import contribution_owner_chain
from perdura.abi.tool.agent_handle import AgentHandle
from perdura.abi.tool.availability import AgentRole
from perdura.abi.tool.effect import ToolEffect
from perdura.abi.tool.handle import project_local_handle_state
from perdura.abi.tool.handle_ready import ContextGoalIdentity
from perdura.abi.tool.visible_handles import (
    ChannelReplyHandle,
    ChooseOneRequestHandle,
    ConfirmationRequestHandle,
    InputRequestHandle,
    UserChannelHandle,
)
from perdura.infra.runtime.sandbox.bootstrap import TaskExecutionNamespace
from perdura.infra.runtime.sandbox.bootstrap_builtins import (
    invoke_visible_tool_async,
    tool_contract_payload,
)
from perdura.infra.runtime.sandbox.process_state import SandboxProcessContext
from perdura.kernel.context.change import (
    CONTEXT_CHANGED,
    ContextChanged,
    WorkChangeCause,
    WorkChangeLine,
    WorkChangeTransition,
)
from perdura.kernel.context.goal import ContextGoalCreator, ContextGoalSignature
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.context.scheduling.models import ScheduleState
from perdura.kernel.context.state import ContextState
from perdura.kernel.context.work.messages import (
    WORK_CANCELLED,
    WORK_MESSAGE_PAYLOADS,
)
from perdura.kernel.context.work.models import (
    CancelWorkItem,
    RegisterWorkWait,
    WorkCancellationOutcome,
    WorkCancellationReason,
    WorkCancelled,
    WorkItemRecord,
    WorkPhase,
    WorkState,
)
from perdura.kernel.context.work.wait import (
    DeadlineWorkWait,
    MessageMatch,
    MessageWorkWait,
    OperationWorkWait,
)
from perdura.kernel.execution.handle_registry import HANDLE_CLASS_REGISTRY
from perdura.kernel.execution.namespace_state import (
    RuntimeMailboxHandleType,
    RuntimeMailboxItem,
    StepContextBinding,
    StepDashboardBinding,
    StepRuntimeMailboxHandleBinding,
    StepRuntimePreparation,
)
from perdura.kernel.instance.context_provisioning import (
    ContextDirectory,
    ContextDirectoryEntry,
    ContextProvisioningIntent,
    ContextProvisioningPhase,
)
from perdura.kernel.messaging.definition_installation import (
    EffectiveMessageDefinitionRegistry,
    compose_effective_message_definition_registry,
)
from perdura.kernel.messaging.definition_registry import MessageDefinitionRegistry
from perdura.kernel.operation.records import NativeOperationRecord, NativeOperationState
from perdura.kernel.vfs.dispatcher import VFSDispatcher
from perdura.plugins.builtin.primitives.execution_provider import (
    PrimitiveExecutionProvider,
)
from perdura.plugins.builtin.primitives.package import PackagesHandle
from perdura.plugins.builtin.work.execution_provider import WorkExecutionProvider
from perdura.plugins.builtin.work.tools.work_handle import WorkItemHandle
from perdura.plugins.builtin.work.tools.work_tool_defs import WorkCreateTool
from perdura.primitive.identities import (
    ChannelId,
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
    RuntimeComponentId,
    StepId,
    StepSeq,
    WorkItemId,
)
from pydantic import ValidationError

_CONTEXT_ID = ContextId("long-context")
_RUN_ID = RunId("run-0")
_WORK_ITEM_ID = WorkItemId("work-item-surface")
_STEP_ID = StepId("run-0:step-1")
_MAILBOX_MESSAGE_ID = MessageId("question-posted")
_AWAITED_OPERATION_ID = OperationId("operation-child")
_WORK_MESSAGE_NAMES = frozenset(name for name, _payload in WORK_MESSAGE_PAYLOADS)


@pytest.fixture(autouse=True)
def _sandbox_dispatch() -> Iterator[None]:
    set_sandbox_ctx(None)
    set_tool_invoker(invoke_visible_tool_async)
    yield
    set_sandbox_ctx(None)
    set_tool_invoker(None)


def _select_work(
    state: object,
) -> tuple[WorkState, ScheduleState, NativeOperationState]:
    if not isinstance(state, ContextState):
        raise AssertionError(f"unexpected state type={type(state).__name__!r}")
    return (state.work, state.schedules, state.operations)


def _message_definitions() -> EffectiveMessageDefinitionRegistry:
    """The Job's installed definitions, as this surface's Work commands read them.

    Empty of presentations: every wait this module registers is observed at
    registration, and a Task is shown no Message here, so no `cel_condition`
    is evaluated against a candidate through this registry.
    """

    bootstrap = MessageDefinitionRegistry()
    bootstrap.close()
    definitions, _installer = compose_effective_message_definition_registry(bootstrap)
    return definitions


def _active_work_state(phase: WorkPhase = WorkPhase.ACTIVE) -> WorkState:
    return WorkState(
        items=(
            WorkItemRecord(
                work_item_id=_WORK_ITEM_ID,
                context_id=_CONTEXT_ID,
                created_by_run_id=_RUN_ID,
                created_from_step_id=_STEP_ID,
                goal="await the answer",
                phase=phase,
            ),
        )
    )


def _awaited_handle_operations(
    *, settled: bool = False, include_identity: bool = True, name: str = "agents.create"
) -> NativeOperationState:
    """The source Operation for a AgentHandle, optionally before target admission."""

    return NativeOperationState(
        operations=(
            NativeOperationRecord(
                host_handle_source_operation_id=None,
                operation_id=_AWAITED_OPERATION_ID,
                context_id=_CONTEXT_ID,
                run_id=_RUN_ID,
                origin=StepOperationOrigin(step_id=_STEP_ID),
                request=SyscallRequest(
                    name=SyscallName(name),
                    result_authority=MessageAuthority.RUNTIME,
                    arguments=(
                        {
                            "identity": ContextGoalIdentity(
                                context_id=ContextId("child-context"),
                            ).model_dump(mode="json"),
                        }
                        if include_identity
                        else {}
                    ),
                ),
                request_message_id=MessageId("operation-child:requested"),
                deadline_at=OccurredAt(90.0),
                requested_at=OccurredAt(1.0),
                phase=(OperationPhase.SETTLED if settled else OperationPhase.EXECUTING),
                outcome=(OperationOutcome.SUCCEEDED if settled else None),
                terminal_message_id=(
                    MessageId("operation-child:succeeded") if settled else None
                ),
                terminal_at=OccurredAt(11.0) if settled else None,
                result=SyscallResult(value={}) if settled else None,
            ),
        )
    )


@dataclass(frozen=True)
class ChildSnapshots:
    state: ContextState

    async def current(self, context_id: ContextId) -> ContextState:
        return (await self.snapshot(context_id)).current_view()

    async def snapshot(self, context_id: ContextId) -> ContextState:
        if context_id != self.state.record.context_id:
            raise ValueError("Unknown child")
        return self.state


class _Access(NativeRunOperationBoundary):
    def __init__(
        self,
        root: Path,
        *,
        settled_operation: bool = False,
        include_handle_identity: bool = True,
        operation_name: str = "agents.create",
    ):
        super().__init__(root)
        self.state = self.state.model_copy(
            update={
                "work": _active_work_state(),
                "operations": _awaited_handle_operations(
                    settled=settled_operation,
                    include_identity=include_handle_identity,
                    name=operation_name,
                ),
            }
        )
        # A creator's operation alone is not the child's current goal. Retain
        # the actual provisioning identity and expose the current pending goal,
        # including when the creator's operation settled at an older outcome.
        child_record = ContextRecord(
            context_id=ContextId("child-context"),
            parent_context_id=_CONTEXT_ID,
            layer=AgentRole.WORKSPACE,
            goal="Await the next result",
            opened_message_id=MessageId("child-opened"),
            goal_signature=ContextGoalSignature(
                creator=ContextGoalCreator(
                    context_id=_CONTEXT_ID,
                    execution_id=_RUN_ID,
                    operation_id=_AWAITED_OPERATION_ID,
                )
            ),
        )
        self.peers = ChildSnapshots(ContextState(record=child_record))
        entries = tuple(
            ContextDirectoryEntry(
                intent=ContextProvisioningIntent(
                    context_id=record.context_id,
                    parent_context_id=record.parent_context_id,
                    layer=record.layer,
                    operation_id=operation_id,
                    source_context_id=source_context,
                    source_run_id=source_run,
                    goal=record.goal,
                    goal_signature=record.goal_signature,
                    initial_responsible=responsible_descriptor(record.context_id),
                    initial_declarations=record.declarations,
                    parent_endpoint=responsible_descriptor(_CONTEXT_ID)
                    if source_context
                    else None,
                ),
                provisioning_message_id=MessageId(f"{record.context_id}:provisioned"),
                phase=ContextProvisioningPhase.READY,
                opened_message_id=record.opened_message_id,
            )
            for record, operation_id, source_context, source_run in (
                (self.state.record, OperationId("parent-created"), None, None),
                (child_record, _AWAITED_OPERATION_ID, _CONTEXT_ID, _RUN_ID),
            )
        )
        instance = self.template.services.instance_state().model_copy(
            update={
                "contexts": ContextDirectory(
                    personal_context_id=_CONTEXT_ID, entries=entries
                ),
            }
        )
        self.template = replace(
            self.template,
            services=replace(
                self.template.services,
                instance_state=lambda: instance,
            ),
        )


class _Sandbox:
    """Sandbox surface routing every Tool call through the real kernel dispatcher."""

    context_id = str(_CONTEXT_ID)
    run_id = str(_RUN_ID)
    namespace_ref: ClassVar[dict[str, object]] = {}

    def __init__(self, access: _Access) -> None:
        self._access = access
        self._dispatcher = VFSDispatcher()
        self._dispatcher.register_kernel_ops(
            tuple(PrimitiveExecutionProvider().ops()),
            owner=contribution_owner_chain(context_lineage=(_CONTEXT_ID,))[0],
        )
        self._dispatcher.register_kernel_ops(
            tuple(WorkExecutionProvider().ops()),
            owner=contribution_owner_chain(context_lineage=(_CONTEXT_ID,))[0],
        )
        self.calls: list[tuple[str, JsonObject]] = []
        self.tool_outcome_reports: list[ToolOutcomeReport] = []

    @contextmanager
    def tool_scope(self, tool_name: str, effect: ToolEffect | None) -> Iterator[None]:
        del effect
        del tool_name
        yield None

    def append_tool_call(
        self,
        *,
        invocation: object,
        args: object,
        result: object,
        duration_ms: float,
        error: str | None,
    ) -> None:
        del invocation, args, result, duration_ms, error

    async def report_tool_outcome(self, report: ToolOutcomeReport) -> None:
        self.tool_outcome_reports.append(report)

    def mark_work_item_started(self, item_id: str) -> None:
        del item_id

    def mark_work_item_terminal(self, item_id: str) -> None:
        del item_id

    async def sys_call(self, name: str, arguments: JsonObject) -> JsonValue:
        self.calls.append((name, arguments))
        result = await self._dispatcher.dispatch(
            SyscallRequest(
                name=SyscallName(name),
                result_authority=MessageAuthority.RUNTIME,
                arguments=arguments,
            ),
            NativeProviderContext(
                self._access.executor(
                    name, arguments, operation_id=OperationId(f"op-{len(self.calls)}")
                )
            ),
        )
        return result.value


def _bound_work_item(access: _Access) -> tuple[WorkItemHandle, _Sandbox]:
    sandbox = _Sandbox(access)
    set_sandbox_ctx(sandbox)
    handle = WorkItemHandle(
        work_item_id=str(_WORK_ITEM_ID),
        context_id=str(_CONTEXT_ID),
        goal="await the answer",
        phase=WorkPhase.ACTIVE.value,
    )
    return handle, sandbox


def _mailbox_item(message_id: MessageId = _MAILBOX_MESSAGE_ID) -> RuntimeMailboxItem:
    """Build the real runtime mailbox item shape Agent code actually holds.

    Every Work ref an Agent supplies (``reply_to=``, an output ref, a
    ``resolve`` argument) comes from ``me.mailbox[step][index]``, which
    `_bind_runtime_mailbox_messages` (bootstrap.py) always wraps into a
    `_RuntimeMailboxItem` before Agent code can see it -- a bare
    `AgentVisibleMessage` never crosses that boundary in production, so this
    fixture wraps it the same way instead of imitating the wrapper's shape.
    """

    visible = AgentVisibleMessage(
        meta=AgentVisibleMessageMeta(
            message_id=message_id,
            name=MESSAGE_POSTED,
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("test:work-item-surface"),
            ),
            authority=MessageAuthority.RUNTIME,
            at="1970-01-01T00:00:01+00:00",
        ),
        data={},
    )
    return _prepared_mailbox_item(visible)


def _registered_wait(
    access: _Access,
) -> MessageWorkWait | DeadlineWorkWait | OperationWorkWait:
    return RegisterWorkWait.model_validate(access.commands[-1].data).wait


def _committed_cancellation(access: _Access) -> WorkCancelled:
    """The one ``work.cancelled`` fact the last committed batch carries."""

    return next(
        WorkCancelled.model_validate(message.data)
        for message in access.batches[-1]
        if message.meta.name == WORK_CANCELLED
    )


def _committed_cancel_line(access: _Access) -> WorkChangeLine:
    """The one Work line the last committed batch's ``job.changed`` carries."""

    changed = next(
        ContextChanged.model_validate(message.data)
        for message in access.batches[-1]
        if message.meta.name == CONTEXT_CHANGED
    )
    lines = tuple(line for line in changed.lines if isinstance(line, WorkChangeLine))
    assert len(lines) == 1
    return lines[0]


async def test_foreign_context_work_handle_cannot_cancel_a_colliding_local_identity(
    tmp_path,
):
    access = _Access(tmp_path)
    work, _ = _bound_work_item(access)
    foreign = work.model_copy(update={"context_id": "foreign-context"})
    with pytest.raises(PermissionError, match="another Context"):
        await foreign.cancel()
    assert access.commands == []
    assert access.state.work.require(_WORK_ITEM_ID).phase is WorkPhase.ACTIVE


@pytest.mark.parametrize("receiver", ["", 42])
async def test_work_mutation_refuses_a_malformed_explicit_context_receiver(
    tmp_path, receiver
):
    access = _Access(tmp_path)
    _, sandbox = _bound_work_item(access)
    with pytest.raises(ValidationError):
        await sandbox.sys_call(
            "work.cancel", {"context_id": receiver, "work_item_id": _WORK_ITEM_ID}
        )
    assert access.commands == []


@pytest.mark.anyio
async def test_a_mailbox_item_registers_one_reply_constrained_message_wait(
    tmp_path,
) -> None:
    access = _Access(tmp_path)
    work_item, _sandbox = _bound_work_item(access)

    await work_item.wait(_mailbox_item())

    assert _registered_wait(access) == MessageWorkWait(
        matches=(MessageMatch(reply_to=_MAILBOX_MESSAGE_ID),)
    )
    assert len(access.commands) == 1
    item = access.state.work.require(_WORK_ITEM_ID)
    assert item.phase is WorkPhase.ACTIVE
    assert item.active_wait is not None


@pytest.mark.anyio
async def test_confirmation_handle_registers_one_reply_constrained_message_wait(
    tmp_path,
) -> None:
    access = _Access(tmp_path)
    work_item, _sandbox = _bound_work_item(access)
    request = ConfirmationRequestHandle(message_id=str(_MAILBOX_MESSAGE_ID))

    await work_item.wait(request)

    assert _registered_wait(access) == MessageWorkWait(
        matches=(MessageMatch(reply_to=_MAILBOX_MESSAGE_ID),)
    )
    assert len(access.commands) == 1


@pytest.mark.anyio
async def test_choice_request_handle_registers_one_reply_constrained_message_wait(
    tmp_path,
) -> None:
    access = _Access(tmp_path)
    work_item, _sandbox = _bound_work_item(access)
    request = ChooseOneRequestHandle(message_id=str(_MAILBOX_MESSAGE_ID))

    await work_item.wait(request)

    assert _registered_wait(access) == MessageWorkWait(
        matches=(MessageMatch(reply_to=_MAILBOX_MESSAGE_ID),)
    )
    assert len(access.commands) == 1


@pytest.mark.anyio
async def test_interaction_request_handle_is_a_generic_reply_anchor(tmp_path) -> None:
    access = _Access(tmp_path)
    work_item, _sandbox = _bound_work_item(access)
    request = InputRequestHandle(message_id=str(_MAILBOX_MESSAGE_ID))

    await work_item.wait(request)

    assert _registered_wait(access) == MessageWorkWait(
        matches=(MessageMatch(reply_to=_MAILBOX_MESSAGE_ID),)
    )
    assert len(access.commands) == 1


@pytest.mark.anyio
async def test_condition_registers_one_agent_visible_message_cel_predicate(
    tmp_path,
) -> None:
    access = _Access(tmp_path)
    work_item, _sandbox = _bound_work_item(access)
    expression = (
        f'message.meta.name == "{MESSAGE_POSTED}" && '
        'message.gist.content.kind == "interaction_response" && '
        'message.gist.content.response.intent == "collect_input" && '
        "size(message.gist.content.response.answers) > 0"
    )

    await work_item.wait(
        _mailbox_item(),
        cel_condition=expression,
    )

    assert _registered_wait(access).model_dump(mode="json") == {
        "kind": "message",
        "matches": [
            {
                "reply_to": str(_MAILBOX_MESSAGE_ID),
                "cel_condition": {"expression": expression},
                "awaited_identity": None,
            }
        ],
        "deadline_at": None,
    }
    assert len(access.commands) == 1


@pytest.mark.anyio
async def test_the_old_condition_keyword_is_rejected_not_silently_accepted(
    tmp_path,
) -> None:
    """CEL-CONDITION-RENAME-001: the public tool surface has one keyword.

    `condition=` is not a permanent dual-name alias; a caller (or a stale
    historical example) that still passes it gets an ordinary Python
    TypeError for an unexpected keyword argument, exactly like any other
    rename, never a silent acceptance under the old name.
    """

    access = _Access(tmp_path)
    work_item, _sandbox = _bound_work_item(access)

    with pytest.raises(TypeError, match="condition"):
        await work_item.wait(
            _mailbox_item(),
            condition='message.meta.name == "custom.ready"',
        )

    assert access.commands == []
    assert access.state.work.require(_WORK_ITEM_ID).active_wait is None


@pytest.mark.anyio
async def test_condition_must_read_the_message_binding(tmp_path) -> None:
    access = _Access(tmp_path)
    work_item, _sandbox = _bound_work_item(access)

    with pytest.raises(ValueError, match="does not read the message binding"):
        await work_item.wait(
            _mailbox_item(),
            cel_condition='data.content.kind == "interaction_response"',
        )

    assert access.commands == []
    assert access.state.work.require(_WORK_ITEM_ID).active_wait is None


@pytest.mark.anyio
async def test_wait_for_async_handle_registers_its_exact_ready_message(
    tmp_path,
) -> None:
    access = _Access(tmp_path)
    work_item, sandbox = _bound_work_item(access)
    child = AgentHandle(
        operation_id=_AWAITED_OPERATION_ID,
        context_id=ContextId("child-context"),
    )

    await work_item.wait(child)

    registered = _registered_wait(access)
    assert isinstance(registered, MessageWorkWait)
    assert len(registered.matches) == 1
    assert registered.matches[0].awaited_identity == ContextGoalIdentity(
        context_id=child.context_id
    )
    # The Tool names the awaited Handle; the matching text is the kernel's.
    _name, arguments = sandbox.calls[-1]
    assert arguments == {
        "context_id": str(_CONTEXT_ID),
        "work_item_id": str(_WORK_ITEM_ID),
        "awaited_operation_ids": [str(_AWAITED_OPERATION_ID)],
    }
    item = access.state.work.require(_WORK_ITEM_ID)
    assert item.phase is WorkPhase.ACTIVE
    assert item.active_wait is not None
    assert item.active_wait.wait == registered


@pytest.mark.anyio
async def test_wait_refuses_a_context_reference_without_a_creator_result(
    tmp_path,
) -> None:
    access = _Access(tmp_path)
    work_item, _sandbox = _bound_work_item(access)
    child = AgentHandle(context_id=ContextId("child-context"))

    with pytest.raises(ValueError):
        await work_item.wait(child)

    assert access.commands == []
    assert access.state.work.require(_WORK_ITEM_ID).active_wait is None


@pytest.mark.anyio
async def test_wait_for_context_goal_before_target_identity_is_known(
    tmp_path,
) -> None:
    """A agents.create source Operation is a Handle before its target settles."""

    access = _Access(tmp_path, include_handle_identity=False)
    work_item, _sandbox = _bound_work_item(access)
    child = AgentHandle(
        operation_id=_AWAITED_OPERATION_ID,
        context_id=ContextId("child-context"),
    )

    await work_item.wait(child)

    registered = _registered_wait(access)
    assert isinstance(registered, MessageWorkWait)
    assert registered.matches[0].awaited_identity == ContextGoalIdentity(
        context_id=child.context_id
    )


@pytest.mark.anyio
async def test_wait_refuses_an_operation_that_is_not_a_handle(tmp_path) -> None:
    access = _Access(
        tmp_path,
        include_handle_identity=False,
        operation_name="ordinary.tool",
    )
    work_item, _sandbox = _bound_work_item(access)

    with pytest.raises(ValueError) as refused:
        await work_item.wait(
            AgentHandle(
                operation_id=_AWAITED_OPERATION_ID,
                context_id=ContextId("child-context"),
            )
        )

    assert not is_developer_text(str(refused.value))
    assert access.commands == []
    assert access.state.work.require(_WORK_ITEM_ID).active_wait is None


@pytest.mark.anyio
async def test_wait_for_settled_handle_stays_registered_until_step_admission(
    tmp_path,
) -> None:
    access = _Access(tmp_path, settled_operation=True)
    work_item, sandbox = _bound_work_item(access)
    child = AgentHandle(
        operation_id=_AWAITED_OPERATION_ID,
        context_id=ContextId("child-context"),
    )

    await work_item.wait(child)

    assert sandbox.calls[-1][1]["awaited_operation_ids"] == [str(_AWAITED_OPERATION_ID)]
    item = access.state.work.require(_WORK_ITEM_ID)
    assert item.phase is WorkPhase.ACTIVE
    assert item.active_wait is not None
    assert isinstance(item.active_wait.wait, MessageWorkWait)
    assert item.active_wait.wait.matches[0].awaited_identity == ContextGoalIdentity(
        context_id=child.context_id
    )


@pytest.mark.anyio
async def test_wait_for_settled_handle_with_deadline_keeps_its_schedule_until_admission(
    tmp_path,
) -> None:
    """A terminal operation consumes a bounded wait without a stale schedule id."""

    access = _Access(tmp_path, settled_operation=True)
    work_item, sandbox = _bound_work_item(access)
    child = AgentHandle(
        operation_id=_AWAITED_OPERATION_ID,
        context_id=ContextId("child-context"),
    )

    await work_item.wait(child, timeout=300)

    assert sandbox.calls[-1][1]["awaited_operation_ids"] == [str(_AWAITED_OPERATION_ID)]
    item = access.state.work.require(_WORK_ITEM_ID)
    assert item.phase is WorkPhase.ACTIVE
    assert item.active_wait is not None
    assert len(access.state.schedules.schedules) == 1


@pytest.mark.anyio
async def test_cel_condition_alone_is_refused_without_a_reply_anchor_target(
    tmp_path,
) -> None:
    access = _Access(tmp_path)
    work_item, _sandbox = _bound_work_item(access)

    with pytest.raises(ValueError):
        await work_item.wait(cel_condition='message.meta.name == "custom.ready"')

    assert access.commands == []
    assert access.state.work.require(_WORK_ITEM_ID).active_wait is None


@pytest.mark.anyio
async def test_a_message_wait_names_no_awaited_handle(tmp_path) -> None:
    access = _Access(tmp_path)
    work_item, _sandbox = _bound_work_item(access)

    await work_item.wait(
        _mailbox_item(),
        cel_condition='message.meta.name == "custom.ready"',
    )

    item = access.state.work.require(_WORK_ITEM_ID)
    assert item.active_wait is not None
    assert all(
        match.awaited_identity is None for match in item.active_wait.wait.matches
    )


@pytest.mark.anyio
async def test_wait_for_refuses_a_handle_this_context_never_submitted(tmp_path) -> None:
    access = _Access(tmp_path)
    work_item, _sandbox = _bound_work_item(access)
    stranger = AgentHandle(
        operation_id=OperationId("operation-stranger"),
        context_id=ContextId("foreign-context"),
    )

    with pytest.raises(ValueError) as refused:
        await work_item.wait(stranger)

    assert not is_developer_text(str(refused.value))
    assert access.commands == []
    assert access.state.work.require(_WORK_ITEM_ID).active_wait is None


@pytest.mark.anyio
async def test_wait_refuses_a_bare_string(tmp_path) -> None:
    access = _Access(tmp_path)
    work_item, _sandbox = _bound_work_item(access)

    with pytest.raises(ValueError):
        await work_item.wait(str(_MAILBOX_MESSAGE_ID))

    assert access.commands == []
    assert access.state.work.require(_WORK_ITEM_ID).active_wait is None


@pytest.mark.anyio
async def test_wait_refuses_a_runtime_opening_brief_naming_the_record(tmp_path) -> None:
    access = _Access(tmp_path)
    work_item, _sandbox = _bound_work_item(access)
    brief = _prepared_mailbox_item(
        AgentVisibleMessage(
            meta=AgentVisibleMessageMeta(
                message_id=MessageId("opening-brief"),
                name=parse_message_name("task.opening_brief"),
                source=RuntimeMessageSource(
                    kind=MessageSourceKind.RUNTIME,
                    content_authority=MessageAuthority.RUNTIME,
                    component_id=RuntimeComponentId("test:work-item-surface"),
                ),
                authority=MessageAuthority.RUNTIME,
                at="1970-01-01T00:00:01+00:00",
            ),
            data={},
        )
    )

    with pytest.raises(ValueError, match=r"task\.opening_brief"):
        await work_item.wait(brief)

    assert access.commands == []
    assert access.state.work.require(_WORK_ITEM_ID).active_wait is None


@pytest.mark.anyio
async def test_a_wait_with_no_constraint_is_refused_at_registration(tmp_path) -> None:
    """A `wait()` call with neither a target nor timeout is refused."""

    access = _Access(tmp_path)
    work_item, _sandbox = _bound_work_item(access)

    with pytest.raises(ValueError):
        await work_item.wait()

    assert access.commands == []
    assert access.state.work.require(_WORK_ITEM_ID).active_wait is None


@pytest.mark.anyio
async def test_wait_reply_to_keyword_is_gone(tmp_path) -> None:
    access = _Access(tmp_path)
    work_item, _sandbox = _bound_work_item(access)

    with pytest.raises(TypeError, match="reply_to"):
        await work_item.wait(reply_to=_mailbox_item())

    assert access.commands == []
    assert access.state.work.require(_WORK_ITEM_ID).active_wait is None


@pytest.mark.anyio
async def test_wait_surface_has_message_deadline_and_async_handle_forms() -> None:
    wait_methods = frozenset(
        method.name
        for method in WorkItemHandle.contract.methods
        if method.name.startswith("wait")
    )

    assert wait_methods == frozenset({"wait"})


@pytest.mark.anyio
async def test_wait_until_keyword_is_gone(tmp_path) -> None:
    access = _Access(tmp_path)
    work_item, _sandbox = _bound_work_item(access)

    with pytest.raises(TypeError, match="until"):
        await work_item.wait(until=4102444800.0)

    assert access.commands == []
    assert access.state.work.require(_WORK_ITEM_ID).active_wait is None


@pytest.mark.anyio
async def test_complete_no_longer_accepts_an_output_refs_keyword(tmp_path) -> None:
    """COMPLETE-NO-LONGER-ACCEPTS-OUTPUT-REFS (output-refs-deletion.toml).

    ``output_refs`` is deleted outright from ``complete()``'s signature, not
    merged into ``evidence``. Passing it is a TypeError
    at the tool-call boundary, the same shape any other removed keyword
    produces -- never a kernel-level refusal, because the kernel command no
    longer has anywhere to put the value at all.
    """

    access = _Access(tmp_path)
    work_item, _sandbox = _bound_work_item(access)
    mailbox_item = _mailbox_item()

    with pytest.raises(TypeError, match="output_refs"):
        await work_item.complete(  # type: ignore[call-arg]
            output_refs=[{"message": mailbox_item, "kind": "file"}]
        )

    assert access.commands == []
    assert access.state.work.require(_WORK_ITEM_ID).phase is WorkPhase.ACTIVE


@pytest.mark.anyio
async def test_cancel_with_no_argument_commits_the_abandoned_outcome(tmp_path) -> None:
    """CANCEL-OUTCOME-003: the default is exactly today's cancel.

    The outcome dimension is orthogonal, so the no-argument call is asserted
    field for field against what it committed before the dimension existed: the
    same reason, the same phase, the same job.changed line, and the same
    after-state. `abandoned` is a genuine default, not a compatibility shim.
    """

    access = _Access(tmp_path)
    work_item, sandbox = _bound_work_item(access)

    await work_item.cancel()

    cancelled = CancelWorkItem.model_validate(access.commands[-1].data)
    assert cancelled.reason is WorkCancellationReason.REQUESTED
    assert cancelled.result is WorkCancellationOutcome.ABANDONED
    assert cancelled.note is None
    committed = _committed_cancellation(access)
    assert committed.result is WorkCancellationOutcome.ABANDONED
    assert committed.note is None
    assert committed.reason is WorkCancellationReason.REQUESTED
    line = _committed_cancel_line(access)
    assert line.transition is WorkChangeTransition.CANCELLED
    assert line.cause is WorkChangeCause.OWNER_CALL
    assert line.goal == "await the answer"
    assert access.state.work.require(_WORK_ITEM_ID).phase is WorkPhase.CANCELLED
    assert work_item.phase == WorkPhase.CANCELLED.value
    # No Agent-authored string travels the syscall path to the committed reason.
    assert [name for name, _arguments in sandbox.calls] == ["work.cancel"]
    assert all("reason" not in arguments for _name, arguments in sandbox.calls)


@pytest.mark.anyio
async def test_a_failed_cancel_travels_from_the_call_to_the_row_and_the_line(
    tmp_path,
) -> None:
    """CANCEL-OUTCOME-007: one Agent call, one Command, one fact, one line.

    The whole chain is production: the declared WorkItemHandle method, the
    real visible-tool invoker, the real VFS dispatcher, the real
    RunOwnedOperationExecutor, the real Work Command definitions and their
    reducers. Nothing between the Agent call and the committed facts is
    replaced.
    """

    access = _Access(tmp_path)
    work_item, sandbox = _bound_work_item(access)
    note = "tried both documented paths; each returned 404 with no alternate route"

    after = await work_item.cancel(result="failed", note=note)

    # The submitted Command.
    submitted = CancelWorkItem.model_validate(access.commands[-1].data)
    assert submitted.work_item_id == _WORK_ITEM_ID
    assert submitted.result is WorkCancellationOutcome.FAILED
    assert submitted.note == note
    assert submitted.reason is WorkCancellationReason.REQUESTED

    # The committed work.cancelled fact.
    committed = _committed_cancellation(access)
    assert committed.work_item_id == _WORK_ITEM_ID
    assert committed.result is WorkCancellationOutcome.FAILED
    assert committed.note == note
    assert committed.reason is WorkCancellationReason.REQUESTED

    # The committed job.changed Work line, in the same batch.
    line = _committed_cancel_line(access)
    assert line.transition is WorkChangeTransition.CANCELLED
    assert line.cause is WorkChangeCause.OWNER_CALL
    assert line.goal == "await the answer"
    assert line.owner_context_id == _CONTEXT_ID

    # The item's own state and its Handle.
    assert access.state.work.require(_WORK_ITEM_ID).phase is WorkPhase.CANCELLED
    assert work_item.phase == WorkPhase.CANCELLED.value

    # The call's own Mailbox row: the after-state, unchanged by the outcome.
    # Stated as a relation between two observations rather than as an equality
    # on one projection's key set: the same call with the default outcome
    # produces the same after-state, so the outcome reaches no handle field.
    abandoned_access = _Access(tmp_path)
    abandoned_item, _abandoned_sandbox = _bound_work_item(abandoned_access)
    abandoned_after = await abandoned_item.cancel()

    assert after == abandoned_after
    assert after == {
        **project_local_handle_state(work_item).details,
        "active_subscriptions": [],
    }
    assert after["phase"] == WorkPhase.CANCELLED.value
    reported = sandbox.tool_outcome_reports[-1]
    assert isinstance(reported, ToolReturned)
    assert reported.value == after

    # One operation, and the Agent's account never becomes the reason.
    assert [name for name, _arguments in sandbox.calls] == ["work.cancel"]
    assert all("reason" not in arguments for _name, arguments in sandbox.calls)


@pytest.mark.anyio
@pytest.mark.parametrize(
    "kwargs",
    [
        {"result": "failed"},
        {"result": "failed", "note": None},
        {"result": "failed", "note": "   "},
    ],
    ids=["omitted", "none", "blank"],
)
async def test_a_failed_cancel_without_a_note_is_refused(
    tmp_path,
    kwargs: dict[str, object],
) -> None:
    """CANCEL-OUTCOME-002: the negative contract, refused at the call.

    The WorkItem is untouched and no Operation exists: this is a refusal of the
    call, not an outcome the kernel recorded and then took back.
    """

    access = _Access(tmp_path)
    work_item, _sandbox = _bound_work_item(access)

    with pytest.raises(ValueError):
        await work_item.cancel(**kwargs)  # type: ignore[arg-type]

    assert access.commands == []
    assert access.batches == []
    assert access.state.work.require(_WORK_ITEM_ID).phase is WorkPhase.ACTIVE
    assert work_item.phase == WorkPhase.ACTIVE.value


@pytest.mark.anyio
async def test_a_cancel_result_outside_the_closed_set_is_a_binding_refusal(
    tmp_path,
) -> None:
    """CANCEL-OUTCOME-002: a value outside the set is shape, not domain.

    The Agent is shown the tool's own signature, exactly as an out-of-set
    `work.list(phase=...)` already is, and no Operation exists.
    """

    access = _Access(tmp_path)
    work_item, _sandbox = _bound_work_item(access)

    with pytest.raises(TypeError):
        await work_item.cancel(result="cancelled")  # type: ignore[arg-type]

    assert access.commands == []
    assert access.state.work.require(_WORK_ITEM_ID).phase is WorkPhase.ACTIVE


async def _call_create(sandbox: _Sandbox, *args: object, **kwargs: object) -> object:
    """Call the real `work.create` tool the way a Module binds it.

    The tool instance, its declared contract, and the visible-tool invoker are
    the production ones; only the sandbox behind `sys_call` is the harness.
    """

    contract = WorkCreateTool.contract
    tool = WorkCreateTool()
    tool.setup(sandbox)
    return await invoke_visible_tool_async(
        sandbox,
        tool_name="work.create",
        signature=contract.signature,
        description=contract.description,
        contract_payload=tool_contract_payload(contract),
        fn=tool,
        call_args=args,
        call_kwargs=kwargs,
    )


@pytest.mark.anyio
async def test_work_create_without_refs_records_no_citations(tmp_path) -> None:
    access = _Access(tmp_path)
    _work_item, sandbox = _bound_work_item(access)
    handle = await _call_create(
        sandbox, "Book the confirmed hotel stay", done_when=["the stay is booked"]
    )
    assert isinstance(handle, WorkItemHandle)
    assert access.state.work.require(WorkItemId(handle.work_item_id)).refs == ()
    assert len(access.commands) == 1


@pytest.mark.anyio
async def test_work_create_accepts_an_empty_ref_list(tmp_path) -> None:
    """Both an explicit empty list and omission record no citations."""

    access = _Access(tmp_path)
    _work_item, sandbox = _bound_work_item(access)

    handle = await _call_create(
        sandbox, "Book the hotel", refs=[], done_when=["the stay is booked"]
    )

    assert isinstance(handle, WorkItemHandle)
    assert len(access.commands) == 1


@pytest.mark.anyio
@pytest.mark.parametrize(
    "refs",
    [(), None, "me.task"],
    ids=["empty-tuple", "none", "bare-string"],
)
async def test_work_create_refuses_a_non_list_refs_as_a_type_error(
    tmp_path,
    refs: object,
) -> None:
    """A non-list is a type error, with no remedy essay, and no Operation."""

    access = _Access(tmp_path)
    _work_item, sandbox = _bound_work_item(access)

    with pytest.raises(TypeError):
        await _call_create(
            sandbox, "Book the hotel", refs=refs, done_when=["the stay is booked"]
        )

    assert access.commands == []


@pytest.mark.anyio
async def test_work_create_without_done_when_fails_at_the_call(tmp_path) -> None:
    access = _Access(tmp_path)
    _work_item, sandbox = _bound_work_item(access)
    cited = _mailbox_item()

    with pytest.raises(TypeError):
        await _call_create(sandbox, "Book the hotel", refs=[cited])

    assert access.commands == []


@pytest.mark.anyio
@pytest.mark.parametrize(
    "done_when",
    [None, [], "", {"source": "return True"}],
    ids=["none", "empty-list", "blank", "legacy-mapping"],
)
async def test_work_create_refuses_ill_shaped_done_when_before_any_operation(
    tmp_path,
    done_when: object,
) -> None:
    access = _Access(tmp_path)
    _work_item, sandbox = _bound_work_item(access)
    cited = _mailbox_item()

    with pytest.raises((ValueError, TypeError)):
        await _call_create(sandbox, "Book the hotel", refs=[cited], done_when=done_when)

    assert access.commands == []


_EXECUTOR_CLOCK = 10.0


@pytest.mark.anyio
async def test_a_work_create_operation_with_no_initial_refs_is_refused_at_the_host(
    tmp_path,
) -> None:
    """WCR-PATH-001: the Host executor reads `initial_refs` as required."""

    access = _Access(tmp_path)
    _work_item, sandbox = _bound_work_item(access)

    with pytest.raises(ValueError, match="initial_refs"):
        await sandbox.sys_call("work.create", {"goal": "Book the hotel"})

    assert access.commands == []


@pytest.mark.anyio
async def test_wait_timeout_alone_registers_a_deadline_relative_to_registration(
    tmp_path,
) -> None:
    access = _Access(tmp_path)
    work_item, _sandbox = _bound_work_item(access)

    await work_item.wait(timeout=30)

    assert _registered_wait(access) == DeadlineWorkWait(
        due_at=OccurredAt(_EXECUTOR_CLOCK + 30.0)
    )
    assert access.state.work.require(_WORK_ITEM_ID).phase is WorkPhase.ACTIVE
    assert len(access.state.schedules.schedules) == 1


@pytest.mark.anyio
async def test_wait_handle_with_a_timeout_registers_the_or_deadline_beside_the_handle(
    tmp_path,
) -> None:
    access = _Access(tmp_path)
    work_item, _sandbox = _bound_work_item(access)
    child = AgentHandle(
        operation_id=_AWAITED_OPERATION_ID,
        context_id=ContextId("child-context"),
    )

    await work_item.wait(child, timeout=300)

    registered = _registered_wait(access)
    assert isinstance(registered, MessageWorkWait)
    assert registered.matches[0].awaited_identity == ContextGoalIdentity(
        context_id=child.context_id
    )
    assert registered.deadline_at == OccurredAt(_EXECUTOR_CLOCK + 300.0)
    assert len(access.state.schedules.schedules) == 1


@pytest.mark.anyio
async def test_wait_reply_to_with_a_timeout_registers_the_deadline_on_the_message_wait(
    tmp_path,
) -> None:
    access = _Access(tmp_path)
    work_item, _sandbox = _bound_work_item(access)

    await work_item.wait(_mailbox_item(), timeout=30)

    assert _registered_wait(access) == MessageWorkWait(
        matches=(MessageMatch(reply_to=_MAILBOX_MESSAGE_ID),),
        deadline_at=OccurredAt(_EXECUTOR_CLOCK + 30.0),
    )


@pytest.mark.anyio
async def test_wait_cel_condition_with_a_timeout_registers_the_deadline(
    tmp_path,
) -> None:
    access = _Access(tmp_path)
    work_item, _sandbox = _bound_work_item(access)

    await work_item.wait(
        _mailbox_item(),
        cel_condition='message.meta.name == "custom.ready"',
        timeout=45.5,
    )

    registered = _registered_wait(access)
    assert isinstance(registered, MessageWorkWait)
    assert registered.deadline_at == OccurredAt(_EXECUTOR_CLOCK + 45.5)


@pytest.mark.anyio
async def test_the_recorded_wait_carries_the_absolute_deadline_not_the_relative_number(
    tmp_path,
) -> None:
    access = _Access(tmp_path)
    work_item, _sandbox = _bound_work_item(access)

    await work_item.wait(timeout=30)

    command_data = access.commands[-1].data
    assert isinstance(command_data, RegisterWorkWait)
    assert command_data.wait == DeadlineWorkWait(due_at=OccurredAt(40.0))
    assert command_data.occurred_at == OccurredAt(_EXECUTOR_CLOCK)


@pytest.mark.anyio
@pytest.mark.parametrize(
    "bad_timeout",
    [0, -1, 0.0, float("nan"), float("inf"), True, "30"],
)
async def test_wait_timeout_that_is_not_positive_finite_seconds_registers_nothing(
    tmp_path,
    bad_timeout: object,
) -> None:
    access = _Access(tmp_path)
    work_item, _sandbox = _bound_work_item(access)

    with pytest.raises(ValueError):
        await work_item.wait(_mailbox_item(), timeout=bad_timeout)

    assert access.commands == []


@pytest.mark.anyio
async def test_a_work_mutation_returns_the_items_declared_projection(tmp_path) -> None:
    """The terminal value extends the item projection with live subscriptions."""

    access = _Access(tmp_path, settled_operation=False)
    work_item, sandbox = _bound_work_item(access)

    cancelled = await work_item.cancel()

    projection = project_local_handle_state(work_item).details
    assert cancelled == {**projection, "active_subscriptions": []}
    assert cancelled["phase"] == WorkPhase.CANCELLED.value
    assert cancelled["goal"] == "await the answer"
    reported = sandbox.tool_outcome_reports[-1]
    assert isinstance(reported, ToolReturned)
    assert reported.value == cancelled


@pytest.mark.anyio
async def test_a_wait_and_a_withdraw_state_the_registered_wait(tmp_path) -> None:
    access = _Access(tmp_path)
    work_item, _sandbox = _bound_work_item(access)

    waiting = await work_item.wait(timeout=30)
    resumed = await work_item.withdraw()
    assert isinstance(waiting, dict)
    assert isinstance(resumed, dict)

    assert waiting["phase"] == WorkPhase.ACTIVE.value
    assert "wait" in waiting
    assert resumed["phase"] == WorkPhase.ACTIVE.value


@pytest.mark.anyio
async def test_state_projects_the_same_fields_as_a_mutation(tmp_path) -> None:
    access = _Access(tmp_path)
    work_item, _sandbox = _bound_work_item(access)

    cancelled = await work_item.cancel()
    observed = await work_item.state()

    assert isinstance(cancelled, dict)
    assert cancelled["active_subscriptions"] == []
    state_fields = {
        key: value for key, value in cancelled.items() if key != "active_subscriptions"
    }
    assert {key: observed[key] for key in state_fields} == state_fields
    assert observed["reference"] == "present"


pytestmark = pytest.mark.contract_family("runtime.execution")


@pytest.mark.anyio
async def test_work_create_sends_every_cited_ref_as_a_required_initial_ref(
    tmp_path,
) -> None:
    """WCR-PATH-001: the tool always states `initial_refs`; none is defaulted."""

    access = _Access(tmp_path)
    _work_item, sandbox = _bound_work_item(access)
    cited = _mailbox_item()

    await _call_create(
        sandbox,
        "Book the hotel",
        refs=[cited],
        done_when=["the stay is booked"],
    )

    assert sandbox.calls == [
        (
            "work.create",
            {
                "goal": "Book the hotel",
                "initial_refs": [str(_MAILBOX_MESSAGE_ID)],
                "done_when": ["the stay is booked"],
            },
        )
    ]


@pytest.mark.anyio
async def test_work_create_accepts_a_done_when_sentence(tmp_path) -> None:
    access = _Access(tmp_path)
    _work_item, sandbox = _bound_work_item(access)
    cited = _mailbox_item()

    await _call_create(
        sandbox, "Book the hotel", refs=[cited], done_when="the stay is booked"
    )

    assert sandbox.calls == [
        (
            "work.create",
            {
                "goal": "Book the hotel",
                "initial_refs": [str(_MAILBOX_MESSAGE_ID)],
                "done_when": ["the stay is booked"],
            },
        )
    ]


@pytest.mark.anyio
async def test_a_null_work_receiver_selects_the_current_context(tmp_path):
    access = _Access(tmp_path)
    _, sandbox = _bound_work_item(access)
    await sandbox.sys_call(
        "work.cancel", {"context_id": None, "work_item_id": _WORK_ITEM_ID}
    )
    assert access.state.work.require(_WORK_ITEM_ID).phase is WorkPhase.CANCELLED


def _prepared_mailbox_item(visible: AgentVisibleMessage) -> RuntimeMailboxItem:
    for handle_class in (
        ChannelReplyHandle,
        UserChannelHandle,
        PackagesHandle,
        AgentHandle,
    ):
        HANDLE_CLASS_REGISTRY.register_class(handle_class)
    namespace = TaskExecutionNamespace(
        SandboxProcessContext(
            patch={},
            workdir="/sandbox",
            context_id=_CONTEXT_ID,
            run_id=_RUN_ID,
            runtime_identity="mailbox-test",
        )
    )
    communication = visible.meta.name == MESSAGE_POSTED
    binding = namespace.prepare_step_runtime(
        StepRuntimePreparation(
            context_id=_CONTEXT_ID,
            run_id=_RUN_ID,
            step_id=StepId("mailbox-step"),
            endpoint_id=context_endpoint_id(_CONTEXT_ID),
            step=StepSeq(0),
            workdir=Path("/sandbox"),
            shared=Path("/sandbox/shared"),
            user_root=Path("/sandbox"),
            started_at=OccurredAt(1),
            arguments=None,
            return_contract=None,
            context=StepContextBinding(
                revision=ContextRevision(context_id=_CONTEXT_ID, revision=0),
                goal="Observe work",
            ),
            mailbox=(visible,),
            mailbox_handle_bindings=(
                StepRuntimeMailboxHandleBinding(
                    step=StepSeq(0),
                    message_id=visible.meta.message_id,
                    handle_type=RuntimeMailboxHandleType.CHANNEL_REPLY,
                    channel_id=ChannelId("channel"),
                    owner_context_id=_CONTEXT_ID,
                    reply_to_message_id=visible.meta.message_id,
                ),
            )
            if communication
            else (),
            dashboard=StepDashboardBinding(
                session_id="test",
                channel_id="channel",
                context_id=_CONTEXT_ID,
                owner_context_id=_CONTEXT_ID,
                status="open",
                display_name="Test",
            ),
        )
    )
    return binding.mailbox[0][0]
