"""Host/runtime integration for canonical interaction request Handle recovery."""

from __future__ import annotations

from pathlib import Path

import pytest
from helpers.context_store import CONTEXT
from helpers.handle_classes import hold_handle_class
from helpers.lived_context import LivedContext, open_lived_context
from helpers.resource_authorities import NO_RESOURCE_AUTHORITIES
from perdura.abi.notice.agent_context import (
    AgentDataPlaneNamespaceObservation,
)
from perdura.abi.plugin.endpoint import context_endpoint_id
from perdura.abi.plugin.interaction_protocol import (
    ConfirmationRequest,
    InteractionIntent,
)
from perdura.abi.plugin.ownership import contribution_owner_chain
from perdura.abi.tool.agent_handle import AgentHandle
from perdura.abi.tool.handle_status import HandleStates, ReferenceState, ResultState
from perdura.abi.tool.visible_handles import ConfirmationRequestHandle
from perdura.infra.runtime.sandbox.bootstrap import TaskExecutionNamespace
from perdura.infra.runtime.sandbox.process_state import SandboxProcessContext
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.communication.message_commands import (
    POST_MESSAGE,
    PostCommunicationMessage,
)
from perdura.kernel.communication.models import (
    InteractionRequestContent,
    MessageContentKind,
)
from perdura.kernel.context.rows import MESSAGE
from perdura.kernel.execution.handle_recovery import (
    context_state_durable_control_authorities,
    plan_handle_recovery,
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
from perdura.kernel.execution.namespace_transport import (
    decode_generation,
    encode_generation,
    encode_namespace_restore,
)
from perdura.kernel.execution.namespace_value_graph import load_value_graph
from perdura.plugins.builtin.shell.driver import ShellSessionHandle
from perdura.primitive.identities import MessageId, OccurredAt

_REQUEST_ID = MessageId("request-interaction-recovery")


class _Sandbox:
    def __init__(self, root: Path) -> None:
        self.restored: NamespaceRestorePayload | None = None
        self.namespace = TaskExecutionNamespace(
            SandboxProcessContext(
                patch={},
                workdir=str(root),
                context_id=CONTEXT,
                run_id=None,
                runtime_identity="interaction-recovery",
            ),
        )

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


async def _restore_recorded_generation(
    context: LivedContext, sandbox: _Sandbox, payload: bytes
) -> None:
    generation = decode_generation(payload)
    owner = context.store.context_id
    recovery = await plan_handle_recovery(
        generation.handle_bindings,
        handle_classes=HANDLE_CLASS_REGISTRY,
        authorities=context_state_durable_control_authorities(
            context, owner, messages=context
        ),
        resource_authority_index=NO_RESOURCE_AUTHORITIES,
        chain=contribution_owner_chain(context_lineage=(owner,)),
        context_id=owner,
    )
    await sandbox.restore_namespace(
        encode_namespace_restore(generation, handles=recovery.handles)
    )


async def _asked(path: Path, cancel_label: str | None = None) -> LivedContext:
    """A Context whose own code asked the person to confirm."""

    context = await open_lived_context(path)
    context_id = context.store.context_id
    await context.happens(
        POST_MESSAGE,
        PostCommunicationMessage(
            message_id=_REQUEST_ID,
            channel_id=operator_channel_id(context_id),
            sender_endpoint_id=context_endpoint_id(context_id),
            content=InteractionRequestContent(
                kind=MessageContentKind.INTERACTION_REQUEST,
                context_id=context_id,
                run_id=None,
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
            origin=None,
        ),
    )
    return context


@pytest.mark.anyio
@pytest.mark.parametrize("cancel_label", [None, "Cancel", "Keep editing", ""])
async def test_replacement_restores_the_intents_handle_without_dropping_values(
    tmp_path: Path,
    cancel_label: str | None,
) -> None:
    hold_handle_class(HANDLE_CLASS_REGISTRY, ConfirmationRequestHandle)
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
    path = tmp_path / "interaction.db"
    context = await (await _asked(path, cancel_label)).reopened(path)
    try:
        posted = await context.read(lambda rows: rows.get(MESSAGE, str(_REQUEST_ID)))
        assert isinstance(posted.content, InteractionRequestContent)
        assert isinstance(posted.content.request, ConfirmationRequest)
        assert posted.content.request.cancel_label == cancel_label

        await _restore_recorded_generation(
            context, sandbox, encode_generation(generation)
        )
    finally:
        await context.close()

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


@pytest.mark.anyio
async def test_replacement_retains_context_identity_and_unrelated_values(
    tmp_path: Path,
) -> None:
    for handle_class in (AgentHandle, ShellSessionHandle):
        hold_handle_class(HANDLE_CLASS_REGISTRY, handle_class)
    context = await _asked(tmp_path / "interaction.db")
    context_id = str(context.store.context_id)
    generation = NamespaceGenerationPayload(
        availability=NamespaceGenerationAvailability.AVAILABLE,
        value_graph=dump_namespace({"proposal": {"path": "draft.html"}}),
        handle_bindings=(
            NamespaceHandleBinding(
                public_path="child",
                handle_type="AgentHandle",
                identity=(("context_id", context_id),),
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
    try:
        await _restore_recorded_generation(
            context, sandbox, encode_generation(generation)
        )
    finally:
        await context.close()
    assert sandbox.restored is not None
    assert load_namespace(sandbox.restored.value_graph or b"") == {
        "proposal": {"path": "draft.html"}
    }
    restored = {handle.public_path: handle for handle in sandbox.restored.handles}
    assert set(restored) == {"child", "session"}
    assert restored["child"].states == HandleStates()
    assert dict(restored["child"].data)["context_id"] == context_id
    assert restored["session"].states == HandleStates(reference=ReferenceState.UNKNOWN)
    child = sandbox.namespace["child"]
    assert isinstance(child, AgentHandle)
    assert child.reference is ReferenceState.PRESENT
    session = sandbox.namespace["session"]
    assert isinstance(session, ShellSessionHandle)
    assert session.reference is ReferenceState.UNKNOWN
    assert sandbox.namespace["proposal"] == {"path": "draft.html"}
