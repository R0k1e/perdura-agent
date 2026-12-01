"""Native IM component owners over real HTTP admission and Actor/SQLite receipts."""

from __future__ import annotations

from contextlib import asynccontextmanager
from dataclasses import dataclass, replace

from perdura.abi.execution.syscall import (
    StepOperationOrigin,
    SyscallName,
    SyscallRequest,
)
from perdura.abi.notice.message import (
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.plugin.endpoint import context_endpoint_id, im_session_endpoint_id
from perdura.abi.plugin.gateway import (
    GatewaySession,
    GatewaySessionId,
)
from perdura.app.context_live_permissions import ContextLivePermissions
from perdura.app.gateway_session_use_cases import GatewaySessionUseCases
from perdura.infra.runtime.context_execution_access import LocalContextExecutionAccess
from perdura.infra.runtime.context_resources import ContextResourceServices
from perdura.infra.runtime.execution.run_gateway_session_admission import (
    RunGatewaySessionAdmission,
)
from perdura.kernel.actor.ref import ActorFaultedError
from perdura.kernel.context.commands import AdmitRun
from perdura.kernel.context.definitions import ADMIT_RUN
from perdura.kernel.context.resolution import resolve_context
from perdura.kernel.execution.directives import RunActivation
from perdura.kernel.execution.models import CancellationMode
from perdura.kernel.messaging.command import Command
from perdura.kernel.run.commands import CancelRun
from perdura.kernel.run.definitions import CANCEL_RUN
from perdura.kernel.run.models import RunInvocation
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
    RuntimeComponentId,
)

from helpers.actor_deadline import actor_test_deadline
from helpers.context_definitions import fixture_delivery_policy
from helpers.interaction_support import AcceptingInteractionSupport
from helpers.native_active_run import native_active_run, start_native_run
from helpers.native_run_operation_boundary import NativeRunOperationBoundary


@dataclass(frozen=True)
class _RunSessions(GatewaySessionUseCases):
    context_id: ContextId
    run_id: RunId


class NativeIMRuntime:
    def __init__(self, opened, root, context_id, run_id, step_id):
        self.opened = opened
        self.root = root
        self.context_id = context_id
        self.run_id = run_id
        self.step_id = step_id
        self.context_commands = []
        self.instance_commands = []
        self._time = 10
        self.fail_submissions = False
        self.template = NativeRunOperationBoundary(root / "isolated-ports").template
        self.sessions = _RunSessions(self, context_id, run_id)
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

    async def start_later_run(self, run_id):
        source = RuntimeMessageSource(
            kind=MessageSourceKind.RUNTIME,
            content_authority=MessageAuthority.RUNTIME,
            component_id=RuntimeComponentId("test:native-im-owner"),
        )
        await self.opened.commands.submit(
            self.context_id,
            Command(
                command_id=CommandId(f"{self.run_id}:cancel"),
                name=CANCEL_RUN,
                data=CancelRun(
                    context_id=self.context_id,
                    run_id=self.run_id,
                    message_id=MessageId(f"{self.run_id}:cancelled"),
                    occurred_at=OccurredAt(30),
                    source=source,
                    mode=CancellationMode.HARD,
                ),
            ),
            deadline=actor_test_deadline(),
        )
        async with self.opened.coordinator.hold():
            current = await self.opened.contexts.snapshot(self.context_id)
            lineage = await self.opened.configurations.lineage_for_held(current)
            configuration = resolve_context(lineage)
        responsible = current.communication.endpoint(
            context_endpoint_id(self.context_id)
        ).endpoint.descriptor
        await self.opened.commands.submit(
            self.context_id,
            Command(
                command_id=CommandId(f"{run_id}:admit"),
                name=ADMIT_RUN,
                data=AdmitRun(
                    invocation=RunInvocation(
                        context_id=self.context_id,
                        run_id=run_id,
                        operation_id=OperationId(f"{run_id}:invoked"),
                    ),
                    lineage=lineage,
                    configuration=configuration,
                    responsible=responsible,
                    message_id=MessageId(f"{run_id}:admitted"),
                    occurred_at=OccurredAt(31),
                    source=source,
                    system_recovery_ceiling=3,
                ),
            ),
            deadline=actor_test_deadline(),
        )
        self.run_id = run_id
        self.step_id = await start_native_run(self.opened, self.context_id, run_id)
        self.sessions = _RunSessions(self, self.context_id, run_id)
        self._time = 50

    async def executor(self, name, arguments, suffix):
        operation_id = OperationId(f"native:{suffix}")
        origin = StepOperationOrigin(step_id=self.step_id)
        for command_name, payload in (
            (
                RECORD_SYSCALL_REQUEST,
                RecordSyscallRequest(
                    host_handle_source_operation_id=None,
                    context_id=self.context_id,
                    run_id=self.run_id,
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
        run = self.context.run(self.run_id)
        services = replace(
            self.template.services,
            interaction_support=AcceptingInteractionSupport(),
            live_permissions=ContextLivePermissions(
                self.context_id,
                self.opened.configurations,
            ),
            im_admission=RunGatewaySessionAdmission(
                RunActivation(
                    goal_signature=self.context.record.goal_signature,
                    run=run,
                    attempt=run.attempt,
                    settings=run.configuration.settings,
                    file_policy=await self.opened.configurations.runtime_file_policy(
                        self.context
                    ),
                ),
                self.sessions,
            ),
        )
        return replace(
            self.template,
            contexts=self.opened.contexts,
            access=self.access,
            commands=self.opened.commands,
            coordinator=self.opened.coordinator,
            context_id=self.context_id,
            run_id=self.run_id,
            step_id=self.step_id,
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
        run_id,
        step_id,
    ):
        yield NativeIMRuntime(opened, tmp_path, context_id, run_id, step_id)
