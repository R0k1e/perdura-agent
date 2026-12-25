"""Native IM component owners over real HTTP admission and Actor/SQLite receipts."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass

from perdura.abi.execution.context_operations import ContextCaller
from perdura.abi.execution.filesystem_identity import FilesystemNamespace
from perdura.abi.execution.syscall import (
    CodeRunOperationOrigin,
    SyscallName,
    SyscallRequest,
)
from perdura.abi.execution.workdir import FileAccess
from perdura.abi.json import JsonObject
from perdura.abi.notice.message import (
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.plugin.endpoint import im_session_endpoint_id
from perdura.abi.plugin.gateway import (
    GatewaySession,
    GatewaySessionId,
)
from perdura.abi.plugin.permission import (
    PUBLIC_PERMISSION_DISCLOSURE,
    PermissionRulesDraft,
)
from perdura.app.context_live_permissions import ContextLivePermissions
from perdura.app.context_permission_rules import materialize_permission_rules
from perdura.app.gateway_session_use_cases import GatewaySessionUseCases
from perdura.infra.runtime.context_execution_access import LocalContextExecutionAccess
from perdura.infra.runtime.context_resources import ContextResourceServices
from perdura.infra.runtime.execution.operation_executor import (
    RunOperationServices,
    RunOwnedOperationExecutor,
)
from perdura.infra.runtime.execution.run_gateway_session_admission import (
    GatewaySessionAdmission,
)
from perdura.kernel.actor.ref import ActorFaultedError
from perdura.kernel.context.code_run_state import CodeRunClaim, InferenceAdmission
from perdura.kernel.context.filesystem import ContextFilesystemProjection
from perdura.kernel.context.reads import ContextRows
from perdura.kernel.context.rows import OPERATION
from perdura.kernel.context.security_commands import ChangeContextPermissions
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID
from perdura.kernel.messaging.command import Command
from perdura.kernel.syscall.commands import (
    RECORD_OPERATION,
    RecordOperation,
    RecordSyscallExecutionStarted,
    RecordSyscallRequest,
)
from perdura.primitive.identities import (
    CommandId,
    CommandName,
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
    RuntimeComponentId,
)

from helpers.actor_deadline import actor_test_deadline
from helpers.context_view import ContextView, view_context
from helpers.interaction_support import AcceptingInteractionSupport
from helpers.native_active_run import native_active_run, start_native_code


@dataclass(frozen=True)
class _RunSessions(GatewaySessionUseCases):
    context_id: ContextId
    run_id: RunId | None


class _Unused:
    """A collaborator an IM call does not reach."""

    def __init__(self, name: str) -> None:
        self._name = name

    def __getattr__(self, member: str) -> object:
        raise AssertionError(f"Unexpected use of {self._name}.{member}")


class _NoWorkspaceMessages:
    """No workspace exists beside this Context to restore or deliver to."""

    def workspace_sender(self, caller: ContextCaller) -> None:
        del caller

    async def send_channel(self, caller: ContextCaller, intent, **sent) -> None:
        del caller, intent, sent


class NativeCallPorts:
    """What a Plugin operation is handed for one recorded call of code."""

    run_id = None
    step_id = None
    pending_signals = frozenset()
    instance_id = LOCAL_INSTANCE_ID

    def __init__(self, executor: RunOwnedOperationExecutor) -> None:
        self.run_owned_operations = executor
        self.context_id = executor.context_id
        self.operation_id = executor.operation_id

    @property
    def request(self) -> SyscallRequest:
        identity = str(self.operation_id)
        return self.run_owned_operations.read_at_once(
            lambda rows: rows.get(OPERATION, identity)
        ).request

    @property
    def live_permissions(self) -> object:
        return self.run_owned_operations.services.live_permissions

    async def require_permissions(
        self,
        requirements,
        *,
        reason: str = "Permission required for this effect",
        ownership=(),
        disclosure=PUBLIC_PERMISSION_DISCLOSURE,
        refusal_aliases=(),
        display=None,
    ) -> None:
        del display
        await self.run_owned_operations.require_permissions(
            requirements,
            reason=reason,
            ownership=ownership,
            disclosure=disclosure,
            refusal_aliases=refusal_aliases,
        )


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

    async def view(self) -> ContextView:
        """Every row of this Context as its log stands now."""

        return await view_context(self.opened.contexts, self.context_id)

    def context_ids(self):
        return tuple(entry.intent.context_id for entry in self.state.contexts.entries)

    async def read[AnswerT](
        self, context_id: ContextId, question: Callable[[ContextRows], AnswerT]
    ) -> AnswerT:
        return await self.opened.contexts.read(context_id, question)

    async def now(self, context_id: ContextId):
        return await self.opened.contexts.now(context_id)

    async def snapshot(self, context_id: ContextId):
        return await self.opened.contexts.now(context_id)

    def command_time(self):
        return OccurredAt(self._time)

    def new_deadline(self):
        return actor_test_deadline()

    async def read_instance_command_receipt(self, command_id):
        return await self.opened.instance.read_instance_command_receipt(command_id)

    async def read_command_receipt(self, context_id, command_id):
        return await self.opened.contexts.read_command_receipt(context_id, command_id)

    async def get_message(self, context_id, message_id):
        return await self.opened.contexts.get_message(context_id, message_id)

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

    async def permit(self, *targets, key: str = "native-im-authority") -> None:
        """The operator allows these objects, continuing, by the product Command."""

        command_id = CommandId(key)
        record = (await self.view()).record
        rules = [
            {
                "object": target.model_dump(mode="json"),
                "level": "read_write",
                "lifetime": "continuing",
            }
            for target in targets
        ]
        await self.submit(
            self.context_id,
            Command(
                command_id=command_id,
                name=CommandName("context.change_permissions"),
                data=ChangeContextPermissions(
                    context_id=self.context_id,
                    expected_revision=record.revision,
                    permissions=materialize_permission_rules(
                        PermissionRulesDraft.model_validate({"rules": rules}),
                        context_id=self.context_id,
                        goal_epoch=record.permission_goal_epoch,
                        command_id=command_id,
                    ),
                    edit_intent_digest=None,
                    message_id=MessageId(f"{key}-changed"),
                    occurred_at=OccurredAt(9),
                    source=RuntimeMessageSource(
                        kind=MessageSourceKind.RUNTIME,
                        content_authority=MessageAuthority.RUNTIME,
                        component_id=RuntimeComponentId("native-im-fixture-operator"),
                    ),
                ),
            ),
            deadline=actor_test_deadline(),
        )

    async def start_later_code(self, label: str) -> None:
        """Claim a later CodeRun of the same Inference; its calls are the Context's."""

        self.claim = await start_native_code(
            self.opened, self.context_id, self.admission, started_at=31, label=label
        )
        self._time = 50

    async def executor(
        self,
        name: str,
        arguments: JsonObject,
        suffix: str,
        *,
        request: SyscallRequest | None = None,
        **collaborators: object,
    ):
        """The product's executor of one call the running code makes.

        Naming a call again reaches the call already recorded.
        """

        operation_id = OperationId(f"native:{suffix}")
        origin = CodeRunOperationOrigin(claim_message_id=self.claim.claim_id)
        recorded = await self.opened.contexts.read(
            self.context_id, lambda rows: rows.get(OPERATION, str(operation_id))
        )
        if recorded is None:
            requested_at = OccurredAt(self._time - 2)
            started_at = OccurredAt(self._time - 1)
            payload = RecordOperation(
                operation_id=operation_id,
                occurred_at=started_at,
                request=RecordSyscallRequest(
                    host_handle_source_operation_id=None,
                    context_id=self.context_id,
                    run_id=None,
                    operation_id=operation_id,
                    origin=origin,
                    request=request
                    or SyscallRequest(
                        name=SyscallName(name),
                        result_authority=MessageAuthority.RUNTIME,
                        arguments=arguments,
                    ),
                    message_id=MessageId(f"{operation_id}:requested"),
                    occurred_at=requested_at,
                    deadline_at=None,
                ),
                started=RecordSyscallExecutionStarted(
                    operation_id=operation_id,
                    message_id=MessageId(f"{operation_id}:executing"),
                    occurred_at=started_at,
                ),
            )
            await self.opened.commands.submit(
                self.context_id,
                Command(
                    command_id=CommandId(f"{operation_id}:recorded"),
                    name=RECORD_OPERATION,
                    data=payload,
                ),
                deadline=actor_test_deadline(),
            )
        stated = {
            "interaction_support": AcceptingInteractionSupport(),
            "context_messages": _NoWorkspaceMessages(),
            "live_permissions": ContextLivePermissions(
                self.context_id, self.opened.configurations
            ),
            "im_admission": GatewaySessionAdmission(
                context_id=self.context_id, run_id=None, sessions=self.sessions
            ),
            "configurations": self.opened.configurations,
            "instance_state": lambda: self.state,
            "filesystem_projection": ContextFilesystemProjection(
                context_id=self.context_id,
                run_id=None,
                workdir=self.root,
                workspace_access=FileAccess.READ_WRITE,
                shared_root=self.root / "shared",
                user_root=self.root,
                workspace_namespace=FilesystemNamespace.HOST,
                user_namespace=FilesystemNamespace.HOST,
            ),
        }
        stated.update(collaborators)
        return RunOwnedOperationExecutor(
            contexts=self.opened.contexts,
            access=self.access,
            commands=self.opened.commands,
            coordinator=self.opened.coordinator,
            context_id=self.context_id,
            operation_id=operation_id,
            operation_origin=origin,
            instance_root=self.root,
            clock=self.command_time,
            deadline_factory=actor_test_deadline,
            user_timezone="UTC",
            secret_backend=self.opened.secret_backend,
            services=RunOperationServices(
                **{
                    field: stated.get(field, _Unused(field))
                    for field in RunOperationServices.__dataclass_fields__
                    if field not in ("cancel_handle_work", "cancel_delegated")
                }
            ),
        )


@asynccontextmanager
async def native_im_run(tmp_path):
    async with native_active_run(tmp_path) as (
        opened,
        context_id,
        admission,
        claim,
    ):
        yield NativeIMRuntime(opened, tmp_path, context_id, admission, claim)
