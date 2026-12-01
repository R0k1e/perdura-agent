"""Native egress admission retains cards and refuses effects at their source."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest
from helpers.actor_deadline import actor_test_deadline
from helpers.native_run_communication import (
    FamilyContext,
    NoExternalInteraction,
    NoIMSessions,
    families,
)
from helpers.requester_approval import UnexpectedRequesterApprovalTargets
from perdura.abi.context import ContextControlAction
from perdura.abi.execution.interaction_mode import RunInteractionMode
from perdura.abi.execution.network import (
    NetworkDestinationRequirement,
    NetworkHttpRequestHead,
    TaskEgressUpstreamProxy,
    network_body,
)
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.execution.sandbox_policy import ApprovalPolicy
from perdura.abi.execution.syscall import (
    OperationPhase,
    StepOperationOrigin,
    SyscallName,
    SyscallRequest,
)
from perdura.abi.notice.message import MessageAuthority
from perdura.abi.plugin.channel import OperationCommunicationOrigin
from perdura.abi.plugin.host_egress import NetworkEgressDenied
from perdura.abi.plugin.interaction_protocol import ApprovalRequest
from perdura.abi.plugin.network_permission import network_endpoint_requirement
from perdura.abi.plugin.permission import (
    NetworkNamespace,
    PermissionLevel,
    PermissionUnavailableReason,
)
from perdura.abi.plugin.permission_refusal import (
    DeniedPermissionRefusal,
    PendingPermissionRefusal,
    UnavailablePermissionRefusal,
)
from perdura.app.context_actor_access import ContextLogAdvanceSubscription
from perdura.app.context_admission import ContextAdmissionCoordinator
from perdura.app.context_live_permissions import ContextLivePermissions
from perdura.infra.runtime.execution.run_network_admission import RunNetworkAdmission
from perdura.infra.runtime.sandbox.network_egress import TaskEgressAuthority
from perdura.kernel.communication.models import InteractionRequestContent
from perdura.kernel.communication.queries import ChannelHistoryResolution
from perdura.kernel.context.file_permissions import CurrentFilePolicy
from perdura.kernel.context.permissions import GoalApprovalGrants
from perdura.kernel.context.resolution import ContextLineage
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.directives import RunActivation
from perdura.kernel.execution.models import StepOutput, StepTerminal, StepTerminalKind
from perdura.kernel.messaging.command import Command
from perdura.kernel.operation.records import (
    NativeOperationRecord as OperationRecord,
)
from perdura.kernel.operation.records import (
    NativeOperationState as OperationState,
)
from perdura.primitive.identities import (
    ContextId,
    InstanceId,
    LogPosition,
    MessageId,
    OperationId,
)

_INSTANCE = InstanceId("native-network-test")
_EXTERNAL = NetworkDestinationRequirement(host="203.0.113.1", port=34567)


class NoApprovalWait:
    async def receive(self) -> LogPosition:
        raise AssertionError("Atomic admission tests must not wait for an approval")

    async def aclose(self) -> None:
        pass


@dataclass
class NativePorts:
    context: FamilyContext
    coordinator: ContextAdmissionCoordinator
    submitted: list[Command] = field(default_factory=list)

    def resident_state(self, context_id: ContextId) -> ContextState:
        assert context_id == self.context.context_id
        return self.context.state

    def subscribe(self, context_id: ContextId) -> ContextLogAdvanceSubscription:
        assert context_id == self.context.context_id
        return NoApprovalWait()

    async def submit_held(self, context_id, command: Command, *, deadline):
        self.coordinator.require_held()
        assert context_id == self.context.context_id
        self.submitted.append(command)
        return await self.context.submit(command)


def _cards(context: FamilyContext):
    return tuple(
        message
        for message in context.state.communication.messages
        if isinstance(message.content, InteractionRequestContent)
        and isinstance(message.content.request, ApprovalRequest)
    )


def _policy(
    context: FamilyContext,
    *,
    network: bool | None = None,
    approval: ApprovalPolicy | None = None,
) -> None:
    run = context.state.run(context.run_id)
    updates: dict[str, object] = {}
    if network is not None:
        updates["network"] = network
    if approval is not None:
        updates["approval"] = approval
    context.state = context.state.with_execution(
        run.model_copy(
            update={
                "configuration": run.configuration.model_copy(
                    update={
                        "settings": run.configuration.settings.model_copy(
                            update=updates
                        )
                    }
                )
            }
        )
    )


def _suspend_with_operation(context: FamilyContext) -> OperationCommunicationOrigin:
    run = context.state.run(context.run_id)
    step = context.state.step(context.step_id)
    operation = OperationRecord(
        host_handle_source_operation_id=None,
        operation_id=OperationId("held-network-operation"),
        context_id=context.context_id,
        run_id=context.run_id,
        origin=StepOperationOrigin(step_id=context.step_id),
        request=SyscallRequest(
            name=SyscallName("shell.spawn"),
            result_authority=MessageAuthority.RUNTIME,
            arguments={},
        ),
        request_message_id=MessageId("held-network-request"),
        requested_at=context.clock(),
        deadline_at=None,
        phase=OperationPhase.EXECUTING,
    )
    context.state = context.state.with_execution(
        run.model_copy(update={"phase": RunPhase.WAITING}),
        step.model_copy(
            update={
                "terminal_message_id": MessageId("step-ended"),
                "terminal_at": context.clock(),
                "terminal": StepTerminal(
                    kind=StepTerminalKind.COMPLETED,
                    output=StepOutput(value=None),
                    error=None,
                ),
            }
        ),
    ).model_copy(
        update={
            "operations": OperationState(
                operations=(*context.state.operations.operations, operation)
            )
        }
    )
    return OperationCommunicationOrigin(
        context_id=context.context_id,
        run_id=context.run_id,
        step_id=context.step_id,
        operation_id=operation.operation_id,
        goal_epoch=run.permission_goal_epoch,
    )


def _fixture(root: Path, *, durable=False, non_interactive=False):
    context, communication, _interactions = families(root)
    if non_interactive:
        run = context.state.run(context.run_id)
        context.state = context.state.with_execution(
            run.model_copy(
                update={
                    "configuration": run.configuration.model_copy(
                        update={
                            "settings": run.configuration.settings.model_copy(
                                update={
                                    "interaction_mode": RunInteractionMode.NON_INTERACTIVE
                                }
                            )
                        }
                    )
                }
            )
        )
    origin = _suspend_with_operation(context) if durable else None
    run = context.state.run(context.run_id)
    coordinator = ContextAdmissionCoordinator()
    ports = NativePorts(context, coordinator)
    admission = RunNetworkAdmission(
        goal_grants=GoalApprovalGrants(),
        requester_targets=UnexpectedRequesterApprovalTargets(),
        activation=RunActivation(
            file_policy=CurrentFilePolicy(
                instance_id=_INSTANCE,
                context_id=context.state.record.context_id,
                goal_epoch=context.state.record.permission_goal_epoch,
                lineage=ContextLineage(nodes=(context.state.record,)),
            ),
            goal_signature=context.state.record.goal_signature,
            run=run,
            attempt=run.attempt,
            settings=run.configuration.settings,
        ),
        contexts=ports,
        commands=ports,
        coordinator=coordinator,
        clock=context.clock,
        deadline_factory=actor_test_deadline,
        filesystem=communication.filesystem_projection,
        interaction_support=NoExternalInteraction(),
        im_admission=NoIMSessions(),
        channel_history=ChannelHistoryResolution.RETRIEVED,
        live_permissions=ContextLivePermissions(context.context_id, context),
        operation_origin=origin,
    )
    return context, admission


@dataclass
class ObservedProxy:
    port: int
    contacts: list[bytes]


@asynccontextmanager
async def _proxy() -> AsyncIterator[ObservedProxy]:
    contacts = []
    writers = set()
    tasks = set()

    async def handle(reader, writer):
        task = asyncio.current_task()
        tasks.add(task)
        writers.add(writer)
        contacts.append(b"connected")
        try:
            head = await reader.readuntil(b"\r\n\r\n")
            if head.startswith(b"CONNECT "):
                writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                await writer.drain()
                await reader.readuntil(b"\r\n\r\n")
            writer.write(
                b"HTTP/1.1 200 OK\r\nContent-Length: 4\r\nConnection: close\r\n\r\npong"
            )
            await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            writer.close()
            await writer.wait_closed()
            writers.discard(writer)
            tasks.discard(task)

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    try:
        yield ObservedProxy(server.sockets[0].getsockname()[1], contacts)
    finally:
        server.close()
        await server.wait_closed()
        for writer in tuple(writers):
            writer.close()
        if tasks:
            await asyncio.gather(*tuple(tasks))


def _authority(admission, proxy: ObservedProxy):
    return TaskEgressAuthority(
        admission=admission,
        instance_id=_INSTANCE,
        upstream_proxy=TaskEgressUpstreamProxy(
            endpoint=f"http://127.0.0.1:{proxy.port}"
        ),
    )


async def _tcp_refusal(
    authority, destination=_EXTERNAL, *, coordinator: ContextAdmissionCoordinator
):
    async with coordinator.hold():
        with pytest.raises(NetworkEgressDenied) as caught:
            async with authority.open_tcp(destination):
                raise AssertionError("A refused transport must not become usable")
    assert caught.value.refusal is not None
    return caught.value.refusal


async def _missing(root: Path):
    context, admission = _fixture(root)
    _policy(context, network=False, approval=ApprovalPolicy.ON_REQUEST)
    async with _proxy() as proxy:
        authority = _authority(admission, proxy)
        first, second = await asyncio.gather(
            _tcp_refusal(authority, coordinator=admission.coordinator),
            _tcp_refusal(authority, coordinator=admission.coordinator),
        )
        assert isinstance(first, PendingPermissionRefusal)
        assert isinstance(second, PendingPermissionRefusal)
        assert first.pending_approvals == second.pending_approvals
        assert len(_cards(context)) == 1
        assert (
            first.pending_approvals[0].request_message_id
            == _cards(context)[0].message_id
        )
        assert proxy.contacts == []


async def _repeated(root: Path, durable: bool):
    context, admission = _fixture(root, durable=durable)
    _policy(context, network=False, approval=ApprovalPolicy.ON_REQUEST)
    ports = admission.commands
    assert isinstance(ports, NativePorts)
    async with _proxy() as proxy:
        authority = _authority(admission, proxy)
        first = await _tcp_refusal(authority, coordinator=admission.coordinator)
        submitted = len(ports.submitted)
        second = await _tcp_refusal(authority, coordinator=admission.coordinator)
        # The Context log refuses a second admission under the same command
        # identity at a later time, so the later attempt must not submit one.
        assert len(ports.submitted) == submitted
        assert isinstance(first, PendingPermissionRefusal)
        assert isinstance(second, PendingPermissionRefusal)
        assert second.pending_approvals == first.pending_approvals
        assert len(_cards(context)) == 1
        assert proxy.contacts == []


async def _network_off_never(root: Path):
    context, admission = _fixture(root)
    _policy(context, network=False, approval=ApprovalPolicy.NEVER)
    async with _proxy() as proxy:
        destination = NetworkDestinationRequirement(host="localhost", port=proxy.port)
        requirement = network_endpoint_requirement(
            destination,
            instance_id=_INSTANCE,
            namespace=NetworkNamespace.TASK,
            level=PermissionLevel.READ_WRITE,
        )
        refusal = await _tcp_refusal(
            _authority(admission, proxy), destination, coordinator=admission.coordinator
        )
        assert isinstance(refusal, DeniedPermissionRefusal)
        assert refusal.requirements == (requirement,)
        [explanation] = _cards(context)
        assert not explanation.content.request.waits_for_decision
        assert explanation.content.request.permissions[0].requirements == (requirement,)
        assert proxy.contacts == []


async def _source(root: Path, stop: str):
    context, admission = _fixture(root, durable=True)
    _policy(context, network=False, approval=ApprovalPolicy.ON_REQUEST)
    if stop == "raw_no_step":
        admission = replace(admission, operation_origin=None)
    elif stop == "epoch":
        context.state = context.state.model_copy(
            update={
                "record": context.state.record.model_copy(
                    update={
                        "permission_goal_epoch": context.state.record.permission_goal_epoch
                        + 1
                    }
                )
            }
        )
    elif stop == "cancel":
        context.state = context.state.model_copy(
            update={
                "record": context.state.record.model_copy(
                    update={
                        "control_action": ContextControlAction.CANCEL,
                        "control_execution_id": context.run_id,
                    }
                )
            }
        )
    elif stop == "forged":
        assert admission.operation_origin is not None
        admission = replace(
            admission,
            operation_origin=admission.operation_origin.model_copy(
                update={"operation_id": OperationId("unheld-operation")}
            ),
        )
    async with _proxy() as proxy:
        refusal = await _tcp_refusal(
            _authority(admission, proxy), coordinator=admission.coordinator
        )
        if stop == "durable":
            assert isinstance(refusal, PendingPermissionRefusal)
            card = _cards(context)[0]
            assert card.origin == admission.operation_origin
            assert context.state.run(context.run_id).phase is RunPhase.WAITING
            assert context.state.active_step(context.run_id) is None
        else:
            assert isinstance(refusal, UnavailablePermissionRefusal)
            assert refusal.reason is PermissionUnavailableReason.SOURCE_NOT_LIVE
            assert _cards(context) == ()
        assert proxy.contacts == []


async def _non_interactive(root: Path, durable: bool):
    context, admission = _fixture(root, durable=durable, non_interactive=True)
    _policy(context, network=False, approval=ApprovalPolicy.NEVER)
    async with _proxy() as proxy:
        authority = _authority(admission, proxy)
        refusal = await _tcp_refusal(authority, coordinator=admission.coordinator)
        assert isinstance(refusal, DeniedPermissionRefusal)
        [explanation] = _cards(context)
        assert not explanation.content.request.waits_for_decision
        assert (
            explanation.content.request.permissions[0].requirements
            == refusal.requirements
        )
        assert proxy.contacts == []
    context, admission = _fixture(root, durable=durable, non_interactive=True)
    _policy(context, network=True, approval=ApprovalPolicy.NEVER)
    async with _proxy() as proxy:
        authority = _authority(admission, proxy)
        head = NetworkHttpRequestHead(
            method="GET", url="http://203.0.113.1:34567/proof"
        )
        async with authority.open_http(
            head, network_body(b"", block_bytes=authority.policy.block_bytes)
        ) as response:
            assert response.head.status_code == 200
            assert b"".join([block async for block in response.body]) == b"pong"
        assert len(proxy.contacts) == 1
        assert _cards(context) == ()
        assert context.state.record.declarations.permissions.rules == ()


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.mark.anyio
async def test_missing_network_authority_posts_one_atomic_reused_card(tmp_path):
    await _missing(tmp_path)


@pytest.mark.anyio
@pytest.mark.parametrize("durable", (False, True))
async def test_a_later_attempt_reuses_the_pending_card(tmp_path, durable):
    await _repeated(tmp_path, durable)


@pytest.mark.anyio
async def test_network_off_never_refuses_before_connect(tmp_path):
    await _network_off_never(tmp_path)


@pytest.mark.anyio
@pytest.mark.parametrize(
    "stop", ("durable", "raw_no_step", "epoch", "cancel", "forged")
)
async def test_network_card_requires_actual_live_step_or_held_operation(tmp_path, stop):
    await _source(tmp_path, stop)


@pytest.mark.anyio
@pytest.mark.parametrize("durable", (False, True))
async def test_network_policy_decides_without_a_stored_rule(tmp_path, durable):
    await _non_interactive(tmp_path, durable)


async def _diagnostic():
    with TemporaryDirectory(prefix="native-network-admission-") as root:
        path = Path(root)
        await _missing(path)
        await _network_off_never(path)
        for stop in ("durable", "raw_no_step", "epoch", "cancel", "forged"):
            await _source(path, stop)
        for durable in (False, True):
            await _non_interactive(path, durable)
    print(
        "native network admission scenarios passed; no Host runtime or install started"
    )


if __name__ == "__main__":
    asyncio.run(_diagnostic())
