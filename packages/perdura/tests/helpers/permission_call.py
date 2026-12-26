"""Check what one call of running code needs of a Context's stored rows."""

from collections.abc import Callable

from perdura.abi.execution.process_boundary import SandboxMode
from perdura.abi.execution.sandbox_policy import ApprovalPolicy
from perdura.abi.plugin.permission import PermissionRequirement
from perdura.app.context_live_permissions import ContextLivePermissions
from perdura.infra.runtime.execution.run_interaction_operations import (
    RunInteractionOperations,
)
from perdura.kernel.communication.card_queries import allowed_once_for_call
from perdura.kernel.context.now import context_now
from perdura.kernel.context.operation_source import CodeRunOperationSource
from perdura.kernel.context.permissions import (
    HostApprovalGrants,
    bind_approval_grants,
    note_allow_once,
)
from perdura.kernel.context.reads import ContextRows
from perdura.kernel.context.resolution import ContextLineage
from perdura.kernel.context.rows import context_record
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.message_log import AppendReceipt
from perdura.kernel.operation.records import NativeOperationRecord
from perdura.primitive.identities import CommandId, ContextId, OccurredAt

from helpers.lived_context import LivedContext
from helpers.stored_context import StoredContext


class _Call:
    """What one call of running code reaches of its Context."""

    user_timezone = "UTC"
    needs_its_code = False

    def __init__(self, held: LivedContext, call: NativeOperationRecord) -> None:
        self._held, self._call = held, call
        self.context_id = held.store.context_id

    async def read[AnswerT](
        self, question: Callable[[ContextRows], AnswerT]
    ) -> AnswerT:
        return await self._held.store.read(question)

    def read_at_once[AnswerT](
        self, question: Callable[[ContextRows], AnswerT]
    ) -> AnswerT:
        raise AssertionError("A permission is decided where the call can wait")

    def clock(self) -> OccurredAt:
        return OccurredAt(self._held.time)

    def command_id(self, operation: str) -> CommandId:
        return CommandId(f"{self._call.operation_id}:{operation}")

    async def submit(self, command: Command) -> AppendReceipt:
        return await StoredContext.submit(self._held, command)


class CallLineage:
    def __init__(
        self,
        held: LivedContext,
        sandbox: SandboxMode,
        approval: ApprovalPolicy,
        network: bool,
    ) -> None:
        self._held = held
        self._sandbox, self._approval, self._network = sandbox, approval, network

    async def lineage(self, context_id: ContextId) -> ContextLineage:
        assert context_id == self._held.store.context_id
        now = await self._held.store.read(context_now)
        return ContextLineage(
            nodes=(now.record,),
            sandbox=self._sandbox,
            approval=self._approval,
            network=self._network,
            workspace_grants=now.workspace_grants,
        )


class _Unused:
    """A seam no permission of a Dashboard conversation reaches."""

    def __getattr__(self, name: str) -> object:
        raise AssertionError(f"Unexpected use of {name}")


async def check_call_permissions(
    context: LivedContext,
    call: NativeOperationRecord,
    *requirements: PermissionRequirement,
    ownership: tuple[PermissionRequirement, ...] = (),
    sandbox: SandboxMode = SandboxMode.WORKSPACE_WRITE,
    approval: ApprovalPolicy = ApprovalPolicy.ON_REQUEST,
    network: bool = True,
) -> None:
    """Check what one attempt of a call needs, with the answers it already has."""

    held, once = await context.store.read(
        lambda rows: (
            context_record(rows),
            allowed_once_for_call(rows, call.operation_id),
        )
    )
    operations = RunInteractionOperations(
        context=_Call(context, call),
        source=CodeRunOperationSource(
            context_id=held.context_id,
            claim_message_id=call.origin.claim_message_id,
            operation_id=call.operation_id,
            goal_epoch=held.permission_goal_epoch,
        ),
        communication=_Unused(),
        interaction_support=_Unused(),
        live_permissions=ContextLivePermissions(
            held.context_id, CallLineage(context, sandbox, approval, network)
        ),
        requester_targets=_Unused(),
    )
    with bind_approval_grants(
        HostApprovalGrants(), str(held.context_id), held.permission_goal_epoch
    ):
        note_allow_once(once)
        await operations.require_permissions(
            requirements, reason="Write the release", ownership=ownership
        )
