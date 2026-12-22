"""Native IM component owners over real HTTP admission and Actor/SQLite receipts."""

from __future__ import annotations

from contextlib import asynccontextmanager
from dataclasses import dataclass, replace

from perdura.abi.execution.syscall import (
    CodeRunOperationOrigin,
    SyscallName,
    SyscallRequest,
)
from perdura.abi.notice.message import MessageAuthority
from perdura.abi.plugin.endpoint import im_session_endpoint_id
from perdura.abi.plugin.gateway import (
    GatewaySession,
    GatewaySessionId,
)
from perdura.app.context_live_permissions import ContextLivePermissions
from perdura.app.gateway_session_use_cases import GatewaySessionUseCases
from perdura.infra.runtime.context_execution_access import LocalContextExecutionAccess
from perdura.infra.runtime.context_resources import ContextResourceServices
from perdura.infra.runtime.execution.run_gateway_session_admission import (
    GatewaySessionAdmission,
)
from perdura.kernel.actor.ref import ActorFaultedError
from perdura.kernel.context.code_run_state import CodeRunClaim, InferenceAdmission
from perdura.kernel.messaging.command import Command
from perdura.kernel.syscall.commands import (
    RECORD_SYSCALL_EXECUTION_STARTED,
    RECORD_SYSCALL_REQUEST,
    RecordSyscallExecutionStarted,
    RecordSyscallRequest,
)
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
)

from helpers.actor_deadline import actor_test_deadline
from helpers.context_definitions import fixture_delivery_policy
from helpers.interaction_support import AcceptingInteractionSupport
from helpers.native_active_run import native_active_run, start_native_code
from helpers.native_run_operation_boundary import NativeRunOperationBoundary


@dataclass(frozen=True)
class _RunSessions(GatewaySessionUseCases):
    context_id: ContextId
    run_id: RunId | None


class NativeIMRuntime:
    def __init__(
        self,
        opened,
        root,
        context_id: ContextId,
        admission: InferenceAdmission,
        claim: CodeRunClaim,
    ):
        self.opened = opened
        self.root = root
        self.context_id = context_id
        self.admission = admission
        self.claim = claim
        # A CodeRun's calls name no Run: its Context owns their sessions.
        self.run_id = None
        self.context_commands = []
        self.instance_commands = []
        self._time = 10
        self.fail_submissions = False
        self.template = NativeRunOperationBoundary(root / "isolated-ports").template
        self.sessions = _RunSessions(self, context_id, None)
        self.access = LocalContextExecutionAccess(
            instance_root=root,
            contexts=opened.contexts,
            commands=opened.commands,
            configurations=opened.configurations,
            coordinator=opened.coordinator,
            deadline=actor_test_deadline,
        )

    @property
    def state(self):
        return self.opened.instance.state

    @property
    def context(self):
        return self.opened.contexts.resident_state(self.context_id)

    def context_ids(self):
        return tuple(entry.intent.context_id for entry in self.state.contexts.entries)

    async def current(self, context_id):
        return (await self.snapshot(context_id)).current_view()

    async def snapshot(self, context_id):
        return await self.opened.contexts.snapshot(context_id)

    def command_time(self):
        return OccurredAt(self._time)

    def new_deadline(self):
        return actor_test_deadline()

    async def read_instance_command_receipt(self, command_id):
        return await self.opened.instance.read_instance_command_receipt(command_id)

    async def submit_instance(self, command):
        receipt = await self.opened.instance.submit_instance(command)
        self.instance_commands.append(command)
        return receipt

    async def submit(self, context_id, command, *, deadline):
        if self.fail_submissions:
            raise ActorFaultedError("Context command port faulted")
        receipt = await self.opened.contexts.submit(
            context_id, command, deadline=deadline
        )
        self.context_commands.append((context_id, command))
        return receipt

    async def submit_if_operation_pending(
        self, context_id, operation_id, command, *, deadline
    ):
        if self.fail_submissions:
            raise ActorFaultedError("Context command port faulted")
        receipt = await self.opened.commands.submit_if_operation_pending(
            context_id, operation_id, command, deadline=deadline
        )
        if receipt is not None:
            self.context_commands.append((context_id, command))
        return receipt

    def context_resource_service(self, context_id):
        return ContextResourceServices(
            self.root, self.opened.contexts, actor_test_deadline
        )(context_id)

    async def configure(self, profile, *, chat_id, title="", display_name=""):
        await self.sessions.register_profile(
            profile, operation_id=OperationId("profile-configured")
        )
        await self.sessions.register(
            GatewaySession(
                session_id=GatewaySessionId(
                    str(
                        im_session_endpoint_id(
                            profile.platform, profile.connection_name, chat_id
                        )
                    )
                ),
                profile_id=profile.profile_id,
                platform=profile.platform,
                connection_name=profile.connection_name,
                title=title,
                display_name=display_name,
            ),
            operation_id=OperationId("session-discovered"),
        )

    async def start_later_code(self, label: str) -> None:
        """Claim a later CodeRun of the same Inference; its calls are the Context's."""

        self.claim = await start_native_code(
            self.opened, self.context_id, self.admission, started_at=31, label=label
        )
        self._time = 50

    async def executor(self, name, arguments, suffix):
        operation_id = OperationId(f"native:{suffix}")
        origin = CodeRunOperationOrigin(claim_message_id=self.claim.claim_id)
        for command_name, payload in (
            (
                RECORD_SYSCALL_REQUEST,
                RecordSyscallRequest(
                    host_handle_source_operation_id=None,
                    context_id=self.context_id,
                    run_id=None,
                    operation_id=operation_id,
                    origin=origin,
                    request=SyscallRequest(
                        name=SyscallName(name),
                        result_authority=MessageAuthority.RUNTIME,
                        arguments=arguments,
                    ),
                    message_id=MessageId(f"{operation_id}:requested"),
                    occurred_at=OccurredAt(self._time - 2),
                    deadline_at=None,
                ),
            ),
            (
                RECORD_SYSCALL_EXECUTION_STARTED,
                RecordSyscallExecutionStarted(
                    operation_id=operation_id,
                    message_id=MessageId(f"{operation_id}:executing"),
                    occurred_at=OccurredAt(self._time - 1),
                ),
            ),
        ):
            await self.opened.commands.submit(
                self.context_id,
                Command(
                    command_id=CommandId(str(payload.message_id)),
                    name=command_name,
                    data=payload,
                ),
                deadline=actor_test_deadline(),
            )
        services = replace(
            self.template.services,
            interaction_support=AcceptingInteractionSupport(),
            live_permissions=ContextLivePermissions(
                self.context_id,
                self.opened.configurations,
            ),
            im_admission=GatewaySessionAdmission(
                context_id=self.context_id, run_id=None, sessions=self.sessions
            ),
        )
        return replace(
            self.template,
            contexts=self.opened.contexts,
            access=self.access,
            commands=self.opened.commands,
            coordinator=self.opened.coordinator,
            context_id=self.context_id,
            origin_run_id=None,
            origin_step_id=None,
            operation_id=operation_id,
            operation_origin=origin,
            instance_root=self.root,
            clock=self.command_time,
            services=services,
        )


@asynccontextmanager
async def native_im_run(tmp_path, *, delivery_policies=fixture_delivery_policy):
    async with native_active_run(tmp_path, delivery_policies=delivery_policies) as (
        opened,
        context_id,
        admission,
        claim,
    ):
        yield NativeIMRuntime(opened, tmp_path, context_id, admission, claim)
