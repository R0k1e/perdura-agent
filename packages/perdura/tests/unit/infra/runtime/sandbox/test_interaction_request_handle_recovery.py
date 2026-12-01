"""Host/runtime integration for canonical interaction request Handle recovery."""

from __future__ import annotations

from pathlib import Path

import pytest
from helpers.long_context_history import LONG_CONTEXT_ID, long_context
from helpers.resource_authorities import NO_RESOURCE_AUTHORITIES
from helpers.run_canonical_code import CanonicalStateReader
from perdura.abi.notice.agent_context import (
    AgentDataPlaneNamespaceObservation,
)
from perdura.abi.notice.message_definition import MessageScope
from perdura.abi.plugin.channel import CommunicationOrigin
from perdura.abi.plugin.endpoint import context_endpoint_id
from perdura.abi.plugin.interaction_protocol import (
    ConfirmationRequest,
    InteractionIntent,
)
from perdura.abi.tool.agent_handle import AgentHandle
from perdura.abi.tool.handle_status import HandleStates, ReferenceState, ResultState
from perdura.abi.tool.visible_handles import ConfirmationRequestHandle
from perdura.infra.persistence.message_log.sqlite import SQLiteMessageLog
from perdura.infra.runtime.execution.live_step_execution import LiveAgentStepExecution
from perdura.infra.runtime.sandbox.bootstrap import TaskExecutionNamespace
from perdura.infra.runtime.sandbox.process_state import SandboxProcessContext
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.communication.models import (
    InteractionRequestContent,
    MessageContentKind,
    PostedCommunicationMessage,
)
from perdura.kernel.communication.reducer import CommunicationState
from perdura.kernel.context.current_state import (
    assemble_context_state,
    plan_initial_context_state,
)
from perdura.kernel.context.definitions import context_message_definitions
from perdura.kernel.context.permissions import GoalApprovalGrants
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.execution_identity import derive_run_runtime_identity
from perdura.kernel.execution.handle_recovery import (
    context_state_durable_control_authorities,
)
from perdura.kernel.execution.handle_registry import HANDLE_CLASS_REGISTRY
from perdura.kernel.execution.namespace_generation import (
    NamespaceGenerationAvailability,
    NamespaceGenerationPayload,
    NamespaceHandleBinding,
    NamespaceRestorePayload,
    dump_namespace,
    load_namespace,
)
from perdura.kernel.execution.namespace_transport import encode_generation
from perdura.kernel.execution.namespace_value_graph import load_value_graph
from perdura.kernel.messaging.actor_current_state import ActorStateOwnerId
from perdura.kernel.messaging.definition_installation import (
    compose_effective_message_definition_registry,
)
from perdura.kernel.messaging.definition_registry import MessageDefinitionRegistry
from perdura.plugins.builtin.shell.driver import ShellSessionHandle
from perdura.primitive.identities import (
    LogPosition,
    MessageId,
    OccurredAt,
    RunId,
    StepId,
)

_CONTEXT_ID = LONG_CONTEXT_ID
_RUN_ID = RunId("run-0")
_REQUEST_ID = MessageId("request-interaction-recovery")


class _Sandbox:
    def __init__(self, root: Path) -> None:
        self.restored: NamespaceRestorePayload | None = None
        self.namespace = TaskExecutionNamespace(
            SandboxProcessContext(
                patch={},
                workdir=str(root),
                context_id=_CONTEXT_ID,
                run_id=_RUN_ID,
                runtime_identity=derive_run_runtime_identity(_CONTEXT_ID, _RUN_ID, 1),
            ),
        )

    async def start(self) -> None:
        return None

    async def restore_namespace(self, payload: bytes) -> None:
        decoded = load_namespace(payload)
        if not isinstance(decoded, NamespaceRestorePayload):
            raise AssertionError(f"unexpected restore payload={type(decoded)!r}")
        self.restored = decoded
        handles = self.namespace.build_restored_handles(decoded.handles)
        restored = load_value_graph(
            decoded.value_graph or dump_namespace({}),
            current_namespace=self.namespace,
            restored_handles=dict(handles),
        )
        self.namespace.restore_durable_items(restored.items)
        self.namespace.install_restored_handles(
            handles, placed_paths=restored.placed_paths
        )


class _UnusedResolver:
    async def resolve(self, execution, snapshot, deadline):
        raise AssertionError("restore must not resolve a Step input")

    async def prepare(self, execution: object) -> None:
        del execution

    async def resolve_recorded_if_present(self, execution):
        raise AssertionError("restore must not resolve a Step input")


class _UnusedPreparation:
    async def resolve(self, execution):
        raise AssertionError("restore must not prepare a Step runtime")


async def _unused_syscall(request):
    raise AssertionError("restore must not issue a syscall")


def _state(cancel_label: str | None = None) -> ContextState:
    state = long_context(runs=1, steps_per_run=1, messages_per_run=0).state
    return state.model_copy(
        update={
            "communication": CommunicationState(
                endpoints=state.communication.endpoints,
                channels=state.communication.channels,
                memberships=state.communication.memberships,
                messages=(
                    PostedCommunicationMessage(
                        message_id=_REQUEST_ID,
                        channel_id=operator_channel_id(_CONTEXT_ID),
                        sender_endpoint_id=context_endpoint_id(_CONTEXT_ID),
                        content=InteractionRequestContent(
                            kind=MessageContentKind.INTERACTION_REQUEST,
                            context_id=_CONTEXT_ID,
                            run_id=_RUN_ID,
                            request=ConfirmationRequest(
                                intent=InteractionIntent.CONFIRMATION,
                                title="Confirm",
                                body="Continue?",
                                cancel_label=cancel_label,
                            ),
                        ),
                        attachments=(),
                        reply_to=None,
                        occurred_at=OccurredAt(1.0),
                        origin=CommunicationOrigin(
                            context_id=_CONTEXT_ID,
                            run_id=_RUN_ID,
                            step_id=StepId("run-0:step-0"),
                        ),
                    ),
                ),
            )
        }
    )


@pytest.mark.anyio
@pytest.mark.parametrize("cancel_label", [None, "Cancel", "Keep editing", ""])
async def test_replacement_restores_the_intents_handle_without_dropping_values(
    tmp_path: Path,
    cancel_label: str | None,
) -> None:
    HANDLE_CLASS_REGISTRY.register_class(ConfirmationRequestHandle)
    value_graph = dump_namespace({"proposal": {"path": "draft.html"}})
    generation = NamespaceGenerationPayload(
        availability=NamespaceGenerationAvailability.AVAILABLE,
        value_graph=value_graph,
        handle_bindings=(
            NamespaceHandleBinding(
                public_path="approval",
                handle_type="ConfirmationRequestHandle",
                identity=(("message_id", str(_REQUEST_ID)),),
            ),
            NamespaceHandleBinding(
                public_path="broken_approval",
                handle_type="ConfirmationRequestHandle",
                identity=(("message_id", "missing-request"),),
            ),
        ),
        observation=AgentDataPlaneNamespaceObservation(
            functions=(),
            handles=(),
            variables=(),
            variable_memory_total_bytes=0,
        ),
    )
    sandbox = _Sandbox(tmp_path)
    initial = _state(cancel_label).model_copy(update={"log_position": LogPosition(0)})
    registry = MessageDefinitionRegistry()
    for definition in context_message_definitions():
        registry.register(definition)
    registry.close()
    definitions, _installer = compose_effective_message_definition_registry(registry)
    path = tmp_path / "interaction.db"
    created = await SQLiteMessageLog.create_exclusive(
        path,
        definitions=definitions,
        scope=MessageScope.CONTEXT,
        owner_id=ActorStateOwnerId(str(_CONTEXT_ID)),
        initial_plan=plan_initial_context_state(initial),
    )
    await created.close()
    reopened = await SQLiteMessageLog.open(
        path,
        definitions=definitions,
        scope=MessageScope.CONTEXT,
        owner_id=ActorStateOwnerId(str(_CONTEXT_ID)),
    )
    try:
        recovered = assemble_context_state(await reopened.read_complete_state())
    finally:
        await reopened.close()
    posted = recovered.communication.posted_message(_REQUEST_ID)
    assert isinstance(posted.content, InteractionRequestContent)
    assert isinstance(posted.content.request, ConfirmationRequest)
    assert posted.content.request.cancel_label == cancel_label
    assert recovered == initial
    runtime = _runtime(recovered, sandbox)

    await runtime.restore_namespace(
        encode_generation(generation),
        MessageId("terminal"),
        expected_step_terminal_message_id=MessageId("terminal"),
        environment_replaced=False,
    )

    assert sandbox.restored is not None
    assert load_namespace(sandbox.restored.value_graph or b"") == {
        "proposal": {"path": "draft.html"}
    }
    restored_by_path = {
        handle.public_path: handle for handle in sandbox.restored.handles
    }
    assert restored_by_path["broken_approval"].states == HandleStates(
        reference=ReferenceState.GONE
    )
    restored = restored_by_path["approval"]
    assert restored.states == HandleStates(result=ResultState.PENDING)
    assert restored.handle_type == ConfirmationRequestHandle.contract.handle_type
    assert dict(restored.data) == {"message_id": str(_REQUEST_ID)}


def _runtime(state: ContextState, sandbox: _Sandbox) -> LiveAgentStepExecution:
    reader = CanonicalStateReader(state)
    return LiveAgentStepExecution(
        goal_grants=GoalApprovalGrants(),
        run=state.run(_RUN_ID),
        handle_classes=HANDLE_CLASS_REGISTRY,
        input_resolver=_UnusedResolver(),
        sandbox=sandbox,
        syscall_handler=_unused_syscall,
        step_runtime_preparation=_UnusedPreparation(),
        context_state=reader,
        handle_authorities=context_state_durable_control_authorities(
            reader, _CONTEXT_ID, _RUN_ID, messages=reader
        ),
        resource_authority_index=NO_RESOURCE_AUTHORITIES,
        clock=lambda: OccurredAt(1),
        decision_operation_timeout_seconds=60,
        compute_operation_timeout_seconds=60,
    )


@pytest.mark.anyio
async def test_replacement_retains_context_identity_and_unrelated_values(
    tmp_path: Path,
) -> None:
    for handle_class in (AgentHandle, ShellSessionHandle):
        HANDLE_CLASS_REGISTRY.register_class(handle_class)
    state = _state()
    generation = NamespaceGenerationPayload(
        availability=NamespaceGenerationAvailability.AVAILABLE,
        value_graph=dump_namespace({"proposal": {"path": "draft.html"}}),
        handle_bindings=(
            NamespaceHandleBinding(
                public_path="child",
                handle_type="AgentHandle",
                identity=(("context_id", str(_CONTEXT_ID)),),
            ),
            NamespaceHandleBinding(
                public_path="session",
                handle_type="ShellSessionHandle",
                identity=(("session_id", "session-1"),),
            ),
        ),
        observation=AgentDataPlaneNamespaceObservation(
            functions=(), handles=(), variables=(), variable_memory_total_bytes=0
        ),
    )
    sandbox = _Sandbox(tmp_path)
    runtime = _runtime(state, sandbox)
    await runtime.restore_namespace(
        encode_generation(generation),
        MessageId("terminal"),
        expected_step_terminal_message_id=MessageId("terminal"),
        environment_replaced=False,
    )
    assert sandbox.restored is not None
    assert load_namespace(sandbox.restored.value_graph or b"") == {
        "proposal": {"path": "draft.html"}
    }
    restored = {handle.public_path: handle for handle in sandbox.restored.handles}
    assert set(restored) == {"child", "session"}
    assert restored["child"].states == HandleStates(result=ResultState.PENDING)
    assert dict(restored["child"].data)["context_id"] == str(_CONTEXT_ID)
    assert restored["session"].states == HandleStates(reference=ReferenceState.UNKNOWN)
    child = sandbox.namespace["child"]
    assert isinstance(child, AgentHandle)
    assert child.reference is ReferenceState.PRESENT
    assert child.result_state is ResultState.PENDING
    session = sandbox.namespace["session"]
    assert isinstance(session, ShellSessionHandle)
    assert session.reference is ReferenceState.UNKNOWN
    assert sandbox.namespace["proposal"] == {"path": "draft.html"}
