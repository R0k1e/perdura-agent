"""The Host operations of one recorded call of code, on a stored Context.

The executor is the product's own; its Context ports are one real store. Every
collaborator a test does not state fails on first use.
"""

from collections.abc import Awaitable, Callable, Mapping
from pathlib import Path
from typing import cast

import anyio
from perdura.abi.execution.context import ExecutionSettings
from perdura.abi.execution.filesystem_identity import FilesystemNamespace
from perdura.abi.execution.interaction_mode import RunInteractionMode
from perdura.abi.execution.process_boundary import SandboxMode
from perdura.abi.execution.sandbox_policy import ApprovalPolicy
from perdura.abi.execution.syscall import OperationPhase, SyscallRequest
from perdura.abi.execution.workdir import FileAccess
from perdura.abi.json import JsonObject
from perdura.abi.plugin.channel import ChannelOperation
from perdura.app.context_admission import ContextAdmissionCoordinator
from perdura.app.context_live_permissions import ContextLivePermissions
from perdura.infra.persistence.message_log.context_row_reads import read_context_rows
from perdura.infra.persistence.security.secrets.backend import LocalSecretBackend
from perdura.infra.persistence.security.secrets.operation_backend import (
    SecretOperationBackend,
)
from perdura.infra.runtime.execution.operation_executor import (
    RunOperationServices,
    RunOwnedOperationExecutor,
)
from perdura.kernel.context.code_run_state import CodeRunClaim, InferenceAdmission
from perdura.kernel.context.filesystem import ContextFilesystemProjection
from perdura.kernel.context.now import ContextNow, context_now
from perdura.kernel.context.reads import ContextRows
from perdura.kernel.context.resolution import ContextLineage
from perdura.kernel.context.rows import context_record
from perdura.kernel.context.settings_commands import (
    CHANGE_CONTEXT_SETTINGS,
    ChangeContextSettings,
)
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.message_log import AppendReceipt
from perdura.kernel.operation.records import NativeOperationRecord
from perdura.primitive.identities import (
    ContextId,
    LogPosition,
    MessageId,
    OccurredAt,
    OperationId,
)

from helpers.actor_deadline import actor_test_deadline
from helpers.context_store import SOURCE
from helpers.held_code_call import NoExternalInteraction, NoIMSessions
from helpers.lived_context import LivedContext, open_lived_context
from helpers.permission_call import CallLineage
from helpers.requester_approval import UnexpectedRequesterApprovalTargets
from helpers.stored_context import StoredContext


class _Unused:
    """A collaborator the test does not reach."""

    def __init__(self, name: str) -> None:
        self._name = name

    def __getattr__(self, member: str) -> object:
        raise AssertionError(f"Unexpected use of {self._name}.{member}")


class _NoAdvance:
    """Nothing else writes here, so a wait ends only when its own code does."""

    async def receive(self) -> LogPosition:
        await anyio.sleep_forever()
        raise AssertionError("A wait without an advance cannot resume")

    async def aclose(self) -> None:
        pass


class CodeCallContext:
    """One Context whose code is running, and the ports its calls act through."""

    def __init__(
        self,
        root: Path,
        held: LivedContext,
        inference: InferenceAdmission,
        claim: CodeRunClaim,
    ) -> None:
        self.root, self.held = root, held
        self.inference, self.claim = inference, claim
        self.coordinator = ContextAdmissionCoordinator()
        self.commands: list[Command] = []
        self.sandbox = SandboxMode.WORKSPACE_WRITE
        self.approval = ApprovalPolicy.ON_REQUEST
        self.network = True
        self.before_commit: Callable[[Command], Awaitable[object]] | None = None
        self.backend = SecretOperationBackend(LocalSecretBackend(root / "secrets.json"))

    @property
    def context_id(self) -> ContextId:
        return self.held.store.context_id

    async def rows[AnswerT](
        self, question: Callable[[ContextRows], AnswerT]
    ) -> AnswerT:
        return await self.held.store.read(question)

    # The ports of the executor.

    async def lineage(self, context_id: ContextId) -> ContextLineage:
        """The stored Context under the switches as the test last set them."""

        return await CallLineage(
            self.held, self.sandbox, self.approval, self.network
        ).lineage(context_id)

    async def read[AnswerT](
        self, context_id: ContextId, question: Callable[[ContextRows], AnswerT]
    ) -> AnswerT:
        return await self.held.read(context_id, question)

    async def now(self, context_id: ContextId) -> ContextNow:
        return await self.held.now(context_id)

    def now_at_once(self, context_id: ContextId) -> ContextNow:
        assert context_id == self.context_id
        path = self.held.store.log.path
        return read_context_rows(path, context_id, context_now)

    def read_at_once[AnswerT](
        self, context_id: ContextId, question: Callable[[ContextRows], AnswerT]
    ) -> AnswerT:
        assert context_id == self.context_id
        return read_context_rows(self.held.store.log.path, context_id, question)

    async def read_command_receipt(self, *asked: object) -> object:
        return await self.held.read_command_receipt(*asked)

    async def get_message(self, *asked: object) -> object:
        return await self.held.get_message(*asked)

    async def preparation_state(self, caller) -> ContextNow:
        return await self.held.now(caller.context_id)

    async def snapshot(self, caller) -> ContextNow:
        self.coordinator.require_held()
        return await self.held.now(caller.context_id)

    async def submit(self, caller, command: Command) -> AppendReceipt:
        self.coordinator.require_held()
        if self.before_commit is not None:
            await self.before_commit(command)
        self.commands.append(command)
        return await StoredContext.submit(self.held, caller.context_id, command)

    async def submit_held(
        self, context_id: ContextId, command: Command, **_deadline: object
    ) -> AppendReceipt:
        self.coordinator.require_held()
        return await StoredContext.submit(self.held, context_id, command)

    def subscribe(self, context_id: ContextId) -> "_NoAdvance":
        assert context_id == self.context_id
        return _NoAdvance()

    async def records_call(
        self,
        name: str,
        arguments: JsonObject | None = None,
        *,
        phase: OperationPhase = OperationPhase.REQUEST_COMMITTED,
        claim: CodeRunClaim | None = None,
    ) -> NativeOperationRecord:
        return await self.held.calls(
            claim or self.claim, name, arguments or {}, phase=phase
        )

    def executor(
        self,
        call: NativeOperationRecord,
        *,
        services: Mapping[str, object] | None = None,
    ) -> RunOwnedOperationExecutor:
        stated = dict(services or {})
        collaborators = {
            name: stated.get(name, _Unused(name))
            for name in RunOperationServices.__dataclass_fields__
        }
        collaborators["configurations"] = stated.get("configurations")
        collaborators["live_permissions"] = stated.get(
            "live_permissions",
            ContextLivePermissions(self.context_id, self),
        )
        return RunOwnedOperationExecutor(
            contexts=self,
            access=self,
            commands=self,
            coordinator=self.coordinator,
            context_id=self.context_id,
            operation_id=call.operation_id,
            operation_origin=call.origin,
            instance_root=self.root,
            clock=lambda: OccurredAt(self.held.time),
            deadline_factory=actor_test_deadline,
            user_timezone="UTC",
            secret_backend=self.backend,
            services=RunOperationServices(**cast("dict[str, object]", collaborators)),
        )


async def open_code_call_context(
    root: Path,
) -> CodeCallContext:
    """A Context in which the person asked and the Agent's code started."""

    held = await open_lived_context(root / "domain.db")
    inference = await held.answers(await held.hears("Do it"))
    claim = await held.runs("code", inference)
    return CodeCallContext(root, held, inference, claim)


class _NoReclaimedWorkspaces:
    def workspace_sender(self, caller: object) -> None:
        """No Channel here belongs to a workspace Perdura could have reclaimed."""

        del caller


def communication_services(context: CodeCallContext) -> dict[str, object]:
    """The collaborators a call that talks in the Context's own Channels reaches."""

    return {
        "context_messages": _NoReclaimedWorkspaces(),
        "filesystem_projection": ContextFilesystemProjection(
            context_id=context.context_id,
            run_id=None,
            workdir=context.root,
            workspace_access=FileAccess.READ_WRITE,
            shared_root=context.root / "shared",
            user_root=context.root,
            workspace_namespace=FilesystemNamespace.HOST,
            user_namespace=FilesystemNamespace.HOST,
        ),
        "im_admission": NoIMSessions(),
        "interaction_support": NoExternalInteraction(),
        "requester_targets": UnexpectedRequesterApprovalTargets(),
    }


class CodeCallProviderContext:
    """What a Channel or provider effect reads of the call that runs it."""

    instance_id = LOCAL_INSTANCE_ID

    workdir = None

    def __init__(
        self,
        executor: RunOwnedOperationExecutor,
        request: SyscallRequest | None = None,
    ) -> None:
        self.run_owned_operations, self.request = executor, request

    @property
    def context_id(self) -> ContextId:
        return self.run_owned_operations.context_id

    pending_signals = frozenset()
    settings = ExecutionSettings()

    @property
    def deadline(self) -> object:
        return self.run_owned_operations.deadline_factory()

    @property
    def context_lineage(self) -> tuple[ContextId, ...]:
        return (self.context_id,)

    @property
    def operation_id(self) -> OperationId:
        return self.run_owned_operations.operation_id

    @property
    def im_operations(self) -> object:
        return self.run_owned_operations.services.im_admission

    @property
    def live_permissions(self) -> object:
        return self.run_owned_operations.services.live_permissions

    async def require_permissions(self, requirements: object, **asked: object) -> None:
        asked.setdefault("reason", "Permission required for this effect")
        asked.pop("display", None)
        await self.run_owned_operations.require_permissions(requirements, **asked)


async def call_channel(
    context: CodeCallContext, operation: str, arguments: JsonObject
) -> object:
    """Running code makes one Channel call, prepared and run as the Host does."""

    call = await context.records_call(
        operation, arguments, phase=OperationPhase.EXECUTING
    )
    executor = context.executor(call, services=communication_services(context))
    ctx = CodeCallProviderContext(executor)
    prepared = await executor.prepare_channel(
        ChannelOperation(operation), arguments, ctx
    )
    try:
        await ctx.require_permissions(
            prepared.requirements,
            ownership=prepared.ownership,
            refusal_aliases=prepared.refusal_aliases,
        )
        return await prepared.invoke(ctx)
    finally:
        prepared.close()


async def open_code_call_context_in_mode(
    root: Path, mode: RunInteractionMode
) -> CodeCallContext:
    """A Context set to this interaction mode, whose code then started."""

    held = await open_lived_context(root / "domain.db")
    record = await held.store.read(context_record)
    await held.happens(
        CHANGE_CONTEXT_SETTINGS,
        ChangeContextSettings(
            context_id=held.store.context_id,
            expected_revision=record.revision,
            settings=ExecutionSettings(interaction_mode=mode),
            message_id=MessageId("interaction-mode"),
            occurred_at=OccurredAt(held.time),
            source=SOURCE,
        ),
    )
    inference = await held.answers(await held.hears("Do it"))
    claim = await held.runs("code", inference)
    return CodeCallContext(root, held, inference, claim)


async def open_unattended_code_call_context(root: Path) -> CodeCallContext:
    """A Context set to ask nobody, whose code then started."""

    return await open_code_call_context_in_mode(
        root, RunInteractionMode.NON_INTERACTIVE
    )


async def run_interaction(
    executor: RunOwnedOperationExecutor, operation: object, arguments: JsonObject
) -> object:
    """Prepare one interaction of code and run it as the Host does."""

    ctx = CodeCallProviderContext(executor)
    prepared = await executor.prepare_interaction(operation, arguments, ctx)
    try:
        await ctx.require_permissions(
            prepared.requirements,
            ownership=prepared.ownership,
            refusal_aliases=prepared.refusal_aliases,
        )
        return await prepared.invoke(ctx)
    finally:
        prepared.close()
