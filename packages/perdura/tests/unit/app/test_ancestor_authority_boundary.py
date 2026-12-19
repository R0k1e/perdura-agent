"""Ancestor grants are validated at the public answer boundaries.

Dashboard replies and gateway ingress must prove the operator, the live
goal, and this request's canonical receipt before any ancestor rule changes.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from hashlib import sha256

import pytest
from helpers.actor_deadline import actor_test_deadline
from helpers.context_definitions import context_commands
from helpers.context_plugin_services import _call
from helpers.long_context_history import LONG_CONTEXT_ID, long_context
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.execution.syscall import (
    OperationAuthorization,
    OperationAuthorizationState,
    StepOperationOrigin,
    SyscallName,
    SyscallRequest,
)
from perdura.abi.notice.message import (
    EndpointMessageSource,
    MessageAuthority,
    MessageSourceKind,
)
from perdura.abi.plugin.endpoint import context_endpoint_id, dashboard_endpoint_id
from perdura.abi.plugin.gateway import InboundEventRefused
from perdura.abi.plugin.interaction_protocol import (
    ApprovalDecision,
    ApprovalRequest,
    ApprovalResponse,
    ApprovalRuleChange,
    InteractionIntent,
)
from perdura.abi.plugin.ownership import IMProfileOwner
from perdura.abi.plugin.permission import (
    AuthorizationBlock,
    MessagingAccountPermissionObject,
    ObjectPermissionRule,
    PermissionConfiguration,
    PermissionLevel,
    PermissionRequest,
    PermissionRequirement,
    PermissionRuleLifetime,
    PermissionRuleProvenance,
)
from perdura.abi.tool.availability import AgentRole
from perdura.app.authorization_review import (
    CHANGE_CONTEXT_PERMISSIONS,
    complete_recorded_ancestor_reviews,
)
from perdura.app.context_actor_access import ContextAccessDenied
from perdura.app.context_admission import ContextAdmissionCoordinator
from perdura.app.gateway_ingress_use_cases import CommunicationIngressService
from perdura.app.im_ingress_envelope import NormalizedIngressEnvelope
from perdura.app.interaction_use_cases import InteractionUseCases
from perdura.contracts.public.interaction.responses import InteractionReply
from perdura.kernel.actor.state import LOCAL_INSTANCE_ID
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.communication.models import (
    ImEndpointDescriptor,
    InteractionRequestContent,
    InteractionResponseContent,
    MessageContentKind,
    PostedCommunicationMessage,
)
from perdura.kernel.communication.queries import interaction_response_for
from perdura.kernel.config import StepExecutionConfig
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.definitions import context_message_definitions
from perdura.kernel.context.goal import ContextGoalReturned
from perdura.kernel.context.models import ContextDeclarations, ContextRecord
from perdura.kernel.context.permissions import HostApprovalGrants
from perdura.kernel.context.security_commands import ChangeContextPermissions
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.models import CancellationMode, CancellationReason
from perdura.kernel.instance.gateways import GatewayProfile, GatewayProfileId
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.command_registry import CommandFingerprint
from perdura.kernel.messaging.idempotency import derive_message_id
from perdura.kernel.messaging.message_log import (
    AppendReceipt,
    CommandCommitReceipt,
    CommandIdReuseDetected,
)
from perdura.kernel.syscall.commands import (
    RECORD_SYSCALL_AUTHORIZATION,
    RECORD_SYSCALL_REQUEST,
    RecordSyscallAuthorization,
    RecordSyscallRequest,
)
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    LogPosition,
    MessageId,
    OccurredAt,
    OperationId,
    SchemaVersion,
)
from returns.result import Failure, Success

pytestmark = pytest.mark.anyio

_REQUESTING = LONG_CONTEXT_ID
_CLOCK = OccurredAt(10)


@dataclass(frozen=True)
class _Writer:
    context_id: ContextId
    rule_id: str
    profile: str
    level: PermissionLevel = PermissionLevel.NONE
    live_revision: int = 0
    seen_revision: int = 0
    stored_profile: str | None = None


@dataclass
class _Store:
    states: dict[ContextId, ContextState]
    receipts: dict[tuple[ContextId, str], tuple[str, CommandCommitReceipt]] = field(
        default_factory=dict
    )
    messages: dict[ContextId, list] = field(default_factory=dict)
    submitted: list[tuple[ContextId, Command]] = field(default_factory=list)
    fail_on_permission: int | None = None
    _definitions: tuple | None = None
    _reducers: dict | None = None

    def _command_definition(self, name):
        if self._definitions is None:
            self._definitions = context_commands(
                StepExecutionConfig(runtime_operation_timeout_seconds=30)
            )
            self._reducers = {
                item.name: item.reducer for item in context_message_definitions()
            }
        return next(item for item in self._definitions if item.name == name)

    async def commit(self, context_id: ContextId, command: Command) -> AppendReceipt:
        fingerprint = CommandFingerprint(
            sha256(
                f"{command.name}\n{command.data.model_dump_json()}".encode()
            ).hexdigest()
        )
        key = (context_id, str(command.command_id))
        prior = self.receipts.get(key)
        if prior is not None:
            if prior[0] != fingerprint:
                raise CommandIdReuseDetected(
                    command_id=command.command_id,
                    command_name=command.name,
                    stored_fingerprint=CommandFingerprint(prior[0]),
                    requested_fingerprint=fingerprint,
                )
            return prior[1].receipt
        if (
            command.name == CHANGE_CONTEXT_PERMISSIONS
            and self.fail_on_permission is not None
        ):
            seen = sum(
                1
                for _owner, item in self.submitted
                if item.name == CHANGE_CONTEXT_PERMISSIONS
            )
            if seen + 1 == self.fail_on_permission:
                self.fail_on_permission = None
                raise RuntimeError("ancestor write interrupted before commit")
        state = self.states[context_id]
        definition = self._command_definition(command.name)
        if not definition.authorizer(command.data, state):
            raise ContextCommandRefused(f"{command.name} is not authorized")
        produced = definition.decision(command.data, state)
        reducers = self._reducers
        assert reducers is not None
        for message in produced:
            reduced = reducers[message.meta.name](state, message)
            if not isinstance(reduced, ContextState):
                raise TypeError("Context projection returned another state")
            state = reduced
            self.messages.setdefault(context_id, []).append(message)
        self.states[context_id] = state
        receipt = AppendReceipt(
            first_position=LogPosition(1),
            last_position=LogPosition(len(produced)),
            message_ids=tuple(message.meta.id for message in produced),
        )
        self.receipts[key] = (
            fingerprint,
            CommandCommitReceipt(command_fingerprint=fingerprint, receipt=receipt),
        )
        self.submitted.append((context_id, command))
        return receipt

    async def get_message(self, context_id: ContextId, message_id: MessageId):
        for index, message in enumerate(self.messages.get(context_id, ()), start=1):
            if message.meta.id == message_id:
                return (LogPosition(index), SchemaVersion(1), message)
        return None

    def receipt(self, context_id: ContextId, command_id) -> CommandCommitReceipt | None:
        found = self.receipts.get((context_id, str(command_id)))
        return None if found is None else found[1]


class _DashboardRuntime:
    """Public dashboard runtime. Snapshot does not authenticate the caller."""

    def __init__(self, store: _Store) -> None:
        self._store = store
        self._coordinator = ContextAdmissionCoordinator()

    def hold(self):
        return self._coordinator.hold()

    async def snapshot(self, _call_context, context_id: ContextId) -> ContextState:
        return self._store.states[context_id]

    async def require_context_access_held(self, context_id: ContextId) -> None:
        self._coordinator.require_held()
        if self._store.states[context_id].record.lifecycle.value != "open":
            raise ContextAccessDenied("Context is closed to writes")

    async def submit(self, _call_context, context_id: ContextId, command: Command):
        return await self._store.commit(context_id, command)

    def command_time(self) -> OccurredAt:
        return _CLOCK

    async def read_command_receipt(self, _call_context, context_id, command_id):
        return self._store.receipt(context_id, command_id)

    async def get_message(self, context_id: ContextId, message_id: MessageId):
        return await self._store.get_message(context_id, message_id)


class _GatewayRuntime:
    def __init__(self, store: _Store) -> None:
        self._store = store

    def context_ids(self) -> tuple[ContextId, ...]:
        return tuple(self._store.states)

    async def current(self, context_id: ContextId) -> ContextState:
        return (await self.snapshot(context_id)).current_view()

    async def snapshot(self, context_id: ContextId) -> ContextState:
        return self._store.states[context_id]

    def new_deadline(self):
        return actor_test_deadline()

    async def submit(self, context_id: ContextId, command: Command, *, deadline):
        del deadline
        return await self._store.commit(context_id, command)

    async def read_command_receipt(self, context_id: ContextId, command_id):
        return self._store.receipt(context_id, command_id)

    async def read_instance_command_receipt(self, _command_id):
        return None

    async def get_message(self, context_id: ContextId, message_id: MessageId):
        return await self._store.get_message(context_id, message_id)

    def context_resource_service(self, _context_id):
        raise AssertionError("an approval answer registers no resource")

    def instance_resource_service(self):
        raise AssertionError("an approval answer registers no resource")


def _account(writer: ContextId, profile: str) -> MessagingAccountPermissionObject:
    return MessagingAccountPermissionObject(
        instance_id=LOCAL_INSTANCE_ID,
        owner=IMProfileOwner.context(writer),
        platform="example",
        profile_name=profile,
        account_identity="acct",
        service_identity="https://example.test",
    )


def _rule(
    writer: _Writer, account: MessagingAccountPermissionObject
) -> ObjectPermissionRule:
    return ObjectPermissionRule(
        id=writer.rule_id,
        object=account,
        level=writer.level,
        lifetime=PermissionRuleLifetime.CONTINUING,
        owner_context_id=writer.context_id,
        provenance=PermissionRuleProvenance.OPERATOR_EDIT,
    )


def _ancestor(
    writer: _Writer, account: MessagingAccountPermissionObject
) -> ContextState:
    return ContextState(
        record=ContextRecord(
            context_id=writer.context_id,
            parent_context_id=None,
            layer=AgentRole.PERSONAL,
            title=str(writer.context_id),
            goal="Hold the blocking rule",
            revision=writer.live_revision,
            opened_message_id=MessageId(f"{writer.context_id}-opened"),
            declarations=ContextDeclarations(
                permissions=PermissionConfiguration(rules=(_rule(writer, account),))
            ),
        )
    )


def _requesting(blocks: tuple[AuthorizationBlock, ...]):
    state = long_context(runs=1, steps_per_run=1, messages_per_run=0).state
    run = state.runs[-1]
    record = state.record.model_copy(
        update={"opened_message_id": MessageId("requesting-opened")}
    )
    state = state.model_copy(update={"record": record})
    request_id = MessageId("approval-card")
    channel_id = operator_channel_id(_REQUESTING)
    request = ApprovalRequest(
        intent=InteractionIntent.APPROVAL,
        title="Allow the account",
        goal_epoch=state.record.permission_goal_epoch,
        permissions=(
            PermissionRequest(
                requirements=tuple(
                    PermissionRequirement(
                        object=block.object, level=PermissionLevel.READ
                    )
                    for block in blocks
                ),
                reason="Read the named account",
            ),
        ),
        blocks=blocks,
    )
    posted = PostedCommunicationMessage(
        message_id=request_id,
        channel_id=channel_id,
        sender_endpoint_id=context_endpoint_id(_REQUESTING),
        content=InteractionRequestContent(
            kind=MessageContentKind.INTERACTION_REQUEST,
            context_id=_REQUESTING,
            run_id=run.invocation.run_id,
            request=request,
        ),
        attachments=(),
        reply_to=None,
        occurred_at=_CLOCK,
        origin=None,
    )
    communication = state.communication.model_copy(
        update={"messages": (*state.communication.messages, posted)}
    )
    state = state.model_copy(update={"communication": communication})
    return state, request_id, channel_id, run.invocation.run_id, request


@dataclass
class _World:
    store: _Store
    request_id: MessageId
    channel_id: object
    run_id: object
    response: ApprovalResponse
    writers: tuple[_Writer, ...]


def _world(*writers: _Writer) -> _World:
    blocks = []
    changes = []
    states: dict[ContextId, ContextState] = {}
    for writer in writers:
        shown = _account(writer.context_id, writer.profile)
        stored = _account(writer.context_id, writer.stored_profile or writer.profile)
        blocks.append(
            AuthorizationBlock(
                rule_id=writer.rule_id,
                writer_context_id=writer.context_id,
                writer_revision=writer.seen_revision,
                object=shown,
                level=PermissionLevel.NONE,
                lifetime=PermissionRuleLifetime.CONTINUING,
                broader=True,
                requesting_context_id=_REQUESTING,
            )
        )
        changes.append(
            ApprovalRuleChange(
                rule_id=writer.rule_id,
                writer_context_id=writer.context_id,
                expected_revision=writer.seen_revision,
                level=PermissionLevel.READ,
                lifetime=PermissionRuleLifetime.CONTINUING,
                acknowledged_broader=True,
            )
        )
        states[writer.context_id] = _ancestor(writer, stored)
    block_tuple = tuple(blocks)
    requesting, request_id, channel_id, run_id, _request = _requesting(block_tuple)
    states[_REQUESTING] = requesting
    return _World(
        store=_Store(states=states),
        request_id=request_id,
        channel_id=channel_id,
        run_id=run_id,
        response=ApprovalResponse(
            intent=InteractionIntent.APPROVAL,
            decision=ApprovalDecision.ALWAYS,
            rule_changes=tuple(changes),
        ),
        writers=writers,
    )


def _replace_requesting(world: _World, state: ContextState) -> None:
    world.store.states[_REQUESTING] = state


def _retarget_dashboard_owner(world: _World, owner: ContextId) -> None:
    state = world.store.states[_REQUESTING]
    communication = state.communication
    endpoints = []
    for projection in communication.endpoints:
        descriptor = projection.endpoint.descriptor
        if (
            isinstance(descriptor, ImEndpointDescriptor)
            and descriptor.platform == "dashboard"
        ):
            endpoint = projection.endpoint.model_copy(
                update={
                    "descriptor": descriptor.model_copy(
                        update={"owner_context_id": owner}
                    )
                }
            )
            projection = projection.model_copy(update={"endpoint": endpoint})
        endpoints.append(projection)
    _replace_requesting(
        world,
        state.model_copy(
            update={
                "communication": communication.model_copy(
                    update={"endpoints": tuple(endpoints)}
                )
            }
        ),
    )


def _services(world: _World):
    dashboard = InteractionUseCases(
        _DashboardRuntime(world.store), approval_grants=HostApprovalGrants()
    )
    gateway = CommunicationIngressService(
        _GatewayRuntime(world.store), approval_grants=HostApprovalGrants()
    )
    return dashboard, gateway


def _reply(world: _World) -> InteractionReply:
    return InteractionReply(
        channel_id=world.channel_id,
        reply_to_message_id=world.request_id,
        response=world.response,
    )


async def _respond(world: _World, key: str, *, operator: bool = True):
    dashboard, _gateway = _services(world)
    call = _call(key)
    if not operator:
        call = call.model_copy(
            update={"call": call.call.model_copy(update={"principal_id": None})}
        )
    return await dashboard.respond(_REQUESTING, _reply(world), call_context=call)


def _profile() -> GatewayProfile:
    return GatewayProfile(
        profile_id=GatewayProfileId("telegram:main"),
        owner=IMProfileOwner.instance(),
        platform="telegram",
        connection_name="main",
    )


async def _ingest(world: _World, key: str):
    _dashboard, gateway = _services(world)
    return await gateway.ingest_bound(
        NormalizedIngressEnvelope(
            profile=_profile(),
            endpoint_id=dashboard_endpoint_id(str(_REQUESTING)),
            idempotency_key=IdempotencyKey(key),
            content=InteractionResponseContent(
                kind=MessageContentKind.INTERACTION_RESPONSE,
                response=world.response,
            ),
            interaction_parent=world.request_id,
            occurred_at=_CLOCK,
        ),
        context_id=_REQUESTING,
        channel_id=world.channel_id,
    )


def _state(world: _World, writer: _Writer) -> ContextState:
    return world.store.states[writer.context_id]


def _level(world: _World, writer: _Writer) -> PermissionLevel:
    return _state(world, writer).record.declarations.permissions.rules[0].level


def _object_profile(world: _World, writer: _Writer) -> str:
    rule = _state(world, writer).record.declarations.permissions.rules[0]
    return rule.object.profile_name


def _permission_commands(world: _World) -> list[tuple[ContextId, Command]]:
    return [
        (owner, command)
        for owner, command in world.store.submitted
        if command.name == CHANGE_CONTEXT_PERMISSIONS
    ]


def _one() -> _Writer:
    return _Writer(ContextId("ancestor-a"), "rule-a", "main")


def _two() -> tuple[_Writer, _Writer]:
    return (
        _Writer(ContextId("ancestor-a"), "rule-a", "main"),
        _Writer(ContextId("ancestor-b"), "rule-b", "other"),
    )


def _unchanged(world: _World) -> None:
    assert _permission_commands(world) == []
    for writer in world.writers:
        assert _level(world, writer) is writer.level
        assert _state(world, writer).record.revision == writer.live_revision


async def test_a_nonoperator_principal_writes_no_ancestor() -> None:
    world = _world(_one())
    result = await _respond(world, "nonoperator", operator=False)
    assert isinstance(result, Failure)
    assert result.failure().kind.value == "forbidden"
    _unchanged(world)


async def test_a_different_request_with_the_same_rule_shape_still_writes() -> None:
    planted = _Writer(
        ContextId("ancestor-a"),
        "rule-a",
        "main",
        level=PermissionLevel.READ,
    )
    world = _world(planted)
    result = await _respond(world, "other-request")
    assert isinstance(result, Success)
    (owner, command) = _permission_commands(world)[0]
    assert owner == planted.context_id
    assert command.data.expected_revision == planted.live_revision
    assert _state(world, planted).record.revision == planted.live_revision + 1


async def test_a_changed_object_with_the_same_rule_id_writes_nothing() -> None:
    moved = _Writer(
        ContextId("ancestor-a"),
        "rule-a",
        "main",
        stored_profile="moved",
    )
    world = _world(moved)
    result = await _respond(world, "moved-object")
    assert isinstance(result, Failure)
    assert result.failure().kind.value == "conflict"
    assert "no longer matches" in result.failure().problem.message
    _unchanged(world)
    assert _object_profile(world, moved) == "moved"


async def test_an_expired_goal_writes_no_ancestor() -> None:
    world = _world(_one())
    state = world.store.states[_REQUESTING]
    message = state.communication.messages[-1]
    request = message.content.request.model_copy(
        update={"goal_epoch": state.record.permission_goal_epoch + 1}
    )
    replaced = message.model_copy(
        update={"content": message.content.model_copy(update={"request": request})}
    )
    messages = tuple(
        replaced if item.message_id == world.request_id else item
        for item in state.communication.messages
    )
    _replace_requesting(
        world,
        state.model_copy(
            update={
                "communication": state.communication.model_copy(
                    update={"messages": messages}
                )
            }
        ),
    )
    result = await _respond(world, "expired-goal")
    assert isinstance(result, Failure)
    assert result.failure().kind.value == "conflict"
    assert "expired" in result.failure().problem.message
    _unchanged(world)


async def test_a_paused_context_writes_no_ancestor() -> None:
    world = _world(_one())
    state = world.store.states[_REQUESTING]
    _replace_requesting(
        world,
        state.model_copy(
            update={"record": state.record.model_copy(update={"paused": True})}
        ),
    )
    result = await _respond(world, "paused")
    assert isinstance(result, Failure)
    assert result.failure().kind.value == "conflict"
    assert "no longer current" in result.failure().problem.message
    _unchanged(world)


async def test_a_cancelled_run_writes_no_ancestor() -> None:
    world = _world(_one())
    state = world.store.states[_REQUESTING]
    run = state.run(world.run_id)
    _replace_requesting(
        world,
        state.with_execution(
            run.model_copy(
                update={
                    "phase": RunPhase.CANCELLED,
                    "cancellation_mode": CancellationMode.GRACEFUL,
                    "cancellation_reason": CancellationReason.USER_REQUESTED,
                }
            )
        ),
    )
    result = await _respond(world, "cancelled")
    assert isinstance(result, Failure)
    assert result.failure().kind.value == "conflict"
    assert "no longer current" in result.failure().problem.message
    _unchanged(world)


async def test_a_run_from_another_goal_epoch_writes_no_ancestor() -> None:
    world = _world(_one())
    state = world.store.states[_REQUESTING]
    run = state.run(world.run_id)
    _replace_requesting(
        world,
        state.with_execution(
            run.model_copy(
                update={"permission_goal_epoch": state.record.permission_goal_epoch + 1}
            )
        ),
    )
    result = await _respond(world, "other-epoch")
    assert isinstance(result, Failure)
    assert result.failure().kind.value == "conflict"
    assert "expired" in result.failure().problem.message
    _unchanged(world)


async def test_a_finished_goal_writes_no_ancestor() -> None:
    world = _world(_one())
    state = world.store.states[_REQUESTING]
    run = state.run(world.run_id)
    _replace_requesting(
        world,
        state.model_copy(
            update={
                "record": state.record.model_copy(
                    update={
                        "goal_outcome": ContextGoalReturned(
                            message_id=MessageId("goal-done"),
                            occurred_at=_CLOCK,
                            execution_id=run.invocation.run_id,
                            step_id=run.step_ids[-1],
                        )
                    }
                )
            }
        ),
    )
    result = await _respond(world, "finished-goal")
    assert isinstance(result, Failure)
    assert result.failure().kind.value == "conflict"
    assert "no longer current" in result.failure().problem.message
    _unchanged(world)


async def test_an_exact_retry_uses_the_canonical_receipt_once() -> None:
    writer = _one()
    world = _world(writer)
    first = await _respond(world, "exact")
    assert isinstance(first, Success)
    assert _level(world, writer) is PermissionLevel.READ
    assert _state(world, writer).record.revision == 1
    second = await _respond(world, "exact")
    assert isinstance(second, Success)
    assert second.unwrap().message_id == first.unwrap().message_id
    assert len(_permission_commands(world)) == 1
    assert _permission_commands(world)[0][1].data.expected_revision == 0
    assert _state(world, writer).record.revision == 1


async def test_a_partial_multi_ancestor_retry_finishes_once() -> None:
    first_writer, second_writer = _two()
    world = _world(first_writer, second_writer)
    world.store.fail_on_permission = 2
    interrupted = await _respond(world, "partial")
    assert isinstance(interrupted, Failure)
    applied = [
        writer
        for writer in world.writers
        if _level(world, writer) is PermissionLevel.READ
    ]
    pending = [
        writer
        for writer in world.writers
        if _level(world, writer) is PermissionLevel.NONE
    ]
    assert len(applied) == 1 and len(pending) == 1
    assert _state(world, applied[0]).record.revision == 1
    assert len(_permission_commands(world)) == 1
    finished = await _respond(world, "partial")
    assert isinstance(finished, Success)
    assert _level(world, first_writer) is PermissionLevel.READ
    assert _level(world, second_writer) is PermissionLevel.READ
    commands = _permission_commands(world)
    assert len(commands) == 2
    assert {owner for owner, _command in commands} == {
        first_writer.context_id,
        second_writer.context_id,
    }
    assert {command.data.expected_revision for _owner, command in commands} == {0}
    assert _state(world, first_writer).record.revision == 1
    assert _state(world, second_writer).record.revision == 1
    repeated = await _respond(world, "partial")
    assert isinstance(repeated, Success)
    assert len(_permission_commands(world)) == 2


async def test_an_applied_answer_retry_after_run_completion_writes_nothing():
    world = _world(_one())
    first = await _respond(world, "answered-before-completion")
    assert isinstance(first, Success)
    commands = _permission_commands(world)
    state = world.store.states[_REQUESTING]
    _replace_requesting(
        world,
        state.with_execution(
            state.run(world.run_id).model_copy(update={"phase": RunPhase.SUCCEEDED})
        ),
    )
    repeated = await _respond(world, "answered-before-completion")
    assert isinstance(repeated, Success), repeated
    assert repeated.unwrap().message_id == first.unwrap().message_id
    assert _permission_commands(world) == commands


async def test_an_incomplete_answer_cannot_finish_after_its_run_stops():
    world = _world(*_two())
    world.store.fail_on_permission = 2
    interrupted = await _respond(world, "incomplete-before-completion")
    assert isinstance(interrupted, Failure)
    commands = _permission_commands(world)
    assert len(commands) == 1
    state = world.store.states[_REQUESTING]
    _replace_requesting(
        world,
        state.with_execution(
            state.run(world.run_id).model_copy(update={"phase": RunPhase.SUCCEEDED})
        ),
    )
    repeated = await _respond(world, "incomplete-before-completion")
    assert isinstance(repeated, Failure)
    assert _permission_commands(world) == commands
    assert (
        sum(_level(world, writer) is PermissionLevel.NONE for writer in world.writers)
        == 1
    )


async def test_a_reopened_decision_finishes_without_another_operator_response() -> None:
    writers = _two()
    world = _world(*writers)
    before = world.store.states[_REQUESTING]
    operation_id = OperationId("recorded-authorization-operation")
    await world.store.commit(
        _REQUESTING,
        Command(
            command_id=CommandId("authorization-operation-request"),
            name=RECORD_SYSCALL_REQUEST,
            data=RecordSyscallRequest(
                operation_id=operation_id,
                context_id=_REQUESTING,
                run_id=world.run_id,
                origin=StepOperationOrigin(step_id=before.steps[-1].step_id),
                request=SyscallRequest(
                    name=SyscallName("test.authorized_effect"),
                    arguments={},
                    result_authority=MessageAuthority.RUNTIME,
                ),
                message_id=MessageId("authorization-operation-requested"),
                occurred_at=_CLOCK,
                deadline_at=None,
                host_handle_source_operation_id=None,
            ),
        ),
    )
    await world.store.commit(
        _REQUESTING,
        Command(
            command_id=CommandId("authorization-operation-wait"),
            name=RECORD_SYSCALL_AUTHORIZATION,
            data=RecordSyscallAuthorization(
                operation_id=operation_id,
                authorization=OperationAuthorization(
                    state=OperationAuthorizationState.AWAITING,
                    request_message_ids=(world.request_id,),
                    goal_epoch=before.record.permission_goal_epoch,
                ),
                message_id=MessageId("authorization-operation-waiting"),
                occurred_at=_CLOCK,
            ),
        ),
    )
    world.store.fail_on_permission = 2
    interrupted = await _respond(world, "one-recorded-decision")
    assert isinstance(interrupted, Failure)
    answer = interaction_response_for(
        world.store.states[_REQUESTING].communication, world.request_id
    )
    assert answer is not None
    assert len(_permission_commands(world)) == 1
    reopened = _Store(
        states={
            context_id: ContextState.model_validate_json(state.model_dump_json())
            for context_id, state in world.store.states.items()
        },
        receipts=dict(world.store.receipts),
        messages={key: list(value) for key, value in world.store.messages.items()},
    )

    async def snapshot(context_id):
        return reopened.states[context_id]

    async def receipt(context_id, command_id):
        return reopened.receipt(context_id, command_id)

    async def finish():
        async with ContextAdmissionCoordinator().hold():
            await complete_recorded_ancestor_reviews(
                state=await snapshot(_REQUESTING),
                operation_id=operation_id,
                snapshot=snapshot,
                read_receipt=receipt,
                get_message=reopened.get_message,
                submit=reopened.commit,
                occurred_at=_CLOCK,
            )

    await finish()
    await finish()
    applied = [
        (owner, command)
        for owner, command in reopened.submitted
        if command.name == CHANGE_CONTEXT_PERMISSIONS
    ]
    assert len(applied) == 1
    for writer in writers:
        state = reopened.states[writer.context_id]
        assert state.record.revision == 1
        [rule] = state.record.declarations.permissions.rules
        assert rule.level is PermissionLevel.READ
    assert (
        interaction_response_for(
            reopened.states[_REQUESTING].communication, world.request_id
        ).message_id
        == answer.message_id
    )


async def test_rule_identities_remain_scoped_to_their_actual_writer() -> None:
    writers = (
        _Writer(ContextId("ancestor-a"), "shared-rule", "main"),
        _Writer(ContextId("ancestor-b"), "shared-rule", "other"),
    )
    world = _world(*writers)
    result = await _respond(world, "owner-scoped-rules")
    assert isinstance(result, Success), result
    assert {owner for owner, _command in _permission_commands(world)} == {
        writer.context_id for writer in writers
    }
    for writer in writers:
        assert _level(world, writer) is PermissionLevel.READ


async def test_a_stale_ancestor_revision_is_not_adopted() -> None:
    writer = _Writer(
        ContextId("ancestor-a"),
        "rule-a",
        "main",
        live_revision=4,
        seen_revision=0,
    )
    world = _world(writer)
    result = await _respond(world, "stale")
    assert isinstance(result, Failure)
    assert result.failure().kind.value == "conflict"
    assert "stale" in result.failure().problem.message
    _unchanged(world)
    assert all(
        command.data.expected_revision != 4
        for _owner, command in _permission_commands(world)
    )


async def test_gateway_owner_writes_the_ancestor_and_an_exact_retry_does_not() -> None:
    writer = _one()
    world = _world(writer)
    await _ingest(world, "gateway-owner")
    assert _level(world, writer) is PermissionLevel.READ
    assert _state(world, writer).record.revision == 1
    await _ingest(world, "gateway-owner")
    assert len(_permission_commands(world)) == 1
    assert _permission_commands(world)[0][1].data.expected_revision == 0
    assert _state(world, writer).record.revision == 1


async def test_gateway_nonowner_writes_nothing() -> None:
    writer = _one()
    world = _world(writer)
    _retarget_dashboard_owner(world, ContextId("someone-else"))
    with pytest.raises(InboundEventRefused, match="owner"):
        await _ingest(world, "gateway-nonowner")
    _unchanged(world)


async def test_gateway_different_request_same_rule_still_writes() -> None:
    planted = _Writer(
        ContextId("ancestor-a"),
        "rule-a",
        "main",
        level=PermissionLevel.READ,
    )
    world = _world(planted)
    await _ingest(world, "gateway-other-request")
    assert len(_permission_commands(world)) == 1
    assert _permission_commands(world)[0][1].data.expected_revision == 0
    assert _state(world, planted).record.revision == 1


async def test_gateway_paused_context_writes_nothing() -> None:
    world = _world(_one())
    state = world.store.states[_REQUESTING]
    _replace_requesting(
        world,
        state.model_copy(
            update={"record": state.record.model_copy(update={"paused": True})}
        ),
    )
    with pytest.raises(InboundEventRefused, match="no longer current"):
        await _ingest(world, "gateway-paused")
    _unchanged(world)


async def test_gateway_partial_retry_finishes_once() -> None:
    first_writer, second_writer = _two()
    world = _world(first_writer, second_writer)
    world.store.fail_on_permission = 2
    with pytest.raises(RuntimeError, match="interrupted"):
        await _ingest(world, "gateway-partial")
    assert len(_permission_commands(world)) == 1
    await _ingest(world, "gateway-partial")
    assert _level(world, first_writer) is PermissionLevel.READ
    assert _level(world, second_writer) is PermissionLevel.READ
    commands = _permission_commands(world)
    assert len(commands) == 2
    assert {command.data.expected_revision for _owner, command in commands} == {0}
    await _ingest(world, "gateway-partial")
    assert len(_permission_commands(world)) == 2
    assert _state(world, first_writer).record.revision == 1
    assert _state(world, second_writer).record.revision == 1


async def test_a_fresh_review_revision_can_answer_the_original_card():
    writer = _Writer(
        ContextId("ancestor-a"), "rule-a", "main", live_revision=4, seen_revision=0
    )
    world = _world(writer)
    [change] = world.response.rule_changes
    world.response = world.response.model_copy(
        update={"rule_changes": (change.model_copy(update={"expected_revision": 4}),)}
    )
    result = await _respond(world, "fresh-rule-review")
    assert isinstance(result, Success), result
    assert _level(world, writer) is PermissionLevel.READ
    assert len(_permission_commands(world)) == 1


async def test_retrying_a_recorded_decision_does_not_reapply_over_a_later_revocation():
    writer = _one()
    world = _world(writer)
    first = await _respond(world, "exact-before-revocation")
    assert isinstance(first, Success)
    state = _state(world, writer)
    rules = tuple(
        rule.model_copy(update={"level": PermissionLevel.NONE})
        for rule in state.record.declarations.permissions.rules
    )
    command_id = CommandId("operator-revokes-after-application")
    await world.store.commit(
        writer.context_id,
        Command(
            command_id=command_id,
            name=CHANGE_CONTEXT_PERMISSIONS,
            data=ChangeContextPermissions(
                context_id=writer.context_id,
                edit_intent_digest=None,
                expected_revision=state.record.revision,
                permissions=PermissionConfiguration(rules=rules),
                message_id=derive_message_id(command_id, 0),
                occurred_at=OccurredAt(30),
                source=EndpointMessageSource(
                    kind=MessageSourceKind.ENDPOINT,
                    endpoint_id=dashboard_endpoint_id(_REQUESTING),
                ),
            ),
        ),
    )
    assert _level(world, writer) is PermissionLevel.NONE
    before = len(_permission_commands(world))
    second = await _respond(world, "exact-before-revocation")
    assert isinstance(second, Success), second
    assert len(_permission_commands(world)) == before
    assert _level(world, writer) is PermissionLevel.NONE
