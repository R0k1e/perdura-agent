"""Native frozen Step inputs, stored Prompt recovery and immutable namespace IO.

Actual ContextActor/SQLite commands and current-state reopen own persistence;
request-only matrices retain the real renderer and canonical record producer.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from hashlib import sha256
from pathlib import Path

import pytest
from helpers.actor_deadline import actor_test_deadline
from helpers.context_execution import read_responsible
from helpers.historical_step_commands import (
    START_RUN,
    START_STEP,
    RunOpeningFacts,
    StartRun,
    StartStep,
    opening_brief_message_ids,
)
from helpers.native_external_runs import (
    NativeExternalRuns,
    historical_external_runs,
    native_external_runs,
)
from perdura.abi.execution.step_mode import StepMode
from perdura.abi.notice.agent_context import (
    AgentDataPlaneNamespaceObservation,
)
from perdura.abi.notice.message import (
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.retained_turn_window import (
    RetainedTurnWindow,
)
from perdura.abi.plugin.endpoint import dashboard_endpoint_id
from perdura.infra.runtime.sandbox.namespace_generation_store import (
    FilesystemNamespaceGenerationStore,
)
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.communication.message_commands import (
    POST_MESSAGE,
    PostCommunicationMessage,
)
from perdura.kernel.communication.models import MessageContentKind, TextMessageContent
from perdura.kernel.context.commands import AdmitRun
from perdura.kernel.context.definitions import ADMIT_RUN
from perdura.kernel.execution.namespace_generation import (
    AvailableNamespaceValueGraph,
    NamespaceGenerationManifest,
    NamespaceGenerationPayload,
    NamespaceGenerationRead,
    NamespacePayloadChecksum,
)
from perdura.kernel.execution.namespace_transport import decode_generation
from perdura.kernel.legacy.runs import run_by_id
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.command_registry import CommandDefinitionNotFoundError
from perdura.kernel.run.inbox_lane import (
    next_step_wake_message_ids,
    pending_inbox_ids_for_mode,
    pending_lane_from,
)
from perdura.kernel.run.models import RunInvocation
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
    RuntimeComponentId,
    StepId,
)

_SOURCE = RuntimeMessageSource(
    kind=MessageSourceKind.RUNTIME,
    content_authority=MessageAuthority.RUNTIME,
    component_id=RuntimeComponentId("test:native-prompt"),
)


@asynccontextmanager
async def _running(
    root: Path,
) -> AsyncIterator[tuple[NativeExternalRuns, ContextId, RunId]]:
    async with historical_external_runs(root) as opened:
        response = await opened.client.post(
            "/api/v1/contexts",
            headers={"Idempotency-Key": "native-prompt"},
            json={
                "instructions": "Verify native prompt persistence",
                "spec": {
                    "model_id": "model",
                    "mcp_servers": [],
                    "sandbox": "workspace-write",
                },
            },
        )
        assert response.status_code == 200, response.text
        context_id = ContextId(response.json()["context_id"])
        # Native work admits no Run; seed the retained Run whose frozen Step
        # inputs this file reads back after a restart.
        run_id = RunId("prompt-run")
        async with opened.coordinator.hold():
            state = await opened.contexts.snapshot(context_id)
            await opened.commands.submit_held(
                context_id,
                Command(
                    command_id=CommandId("prompt-run-admit"),
                    name=ADMIT_RUN,
                    data=AdmitRun(
                        invocation=RunInvocation(
                            context_id=context_id,
                            run_id=run_id,
                            operation_id=OperationId("prompt-run-invocation"),
                        ),
                        lineage=await opened.configurations.lineage_for_held(state),
                        configuration=await opened.configurations.configuration_for_admission_held(
                            state
                        ),
                        responsible=read_responsible(state),
                        message_id=MessageId("run-admitted"),
                        occurred_at=OccurredAt(3),
                        source=_SOURCE,
                        system_recovery_ceiling=3,
                    ),
                ),
                deadline=actor_test_deadline(),
            )
        command_id = CommandId("prompt-run-start")
        await opened.commands.submit(
            context_id,
            Command(
                command_id=command_id,
                name=START_RUN,
                data=StartRun(
                    context_id=context_id,
                    run_id=run_id,
                    message_id=MessageId("run-started"),
                    occurred_at=OccurredAt(4),
                    source=_SOURCE,
                    opening_facts=RunOpeningFacts(),
                    opening_brief_message_ids=opening_brief_message_ids(command_id),
                ),
            ),
            deadline=actor_test_deadline(),
        )
        yield opened, context_id, run_id


async def _post(
    opened: NativeExternalRuns, context_id: ContextId, run_id: RunId, name: str
) -> None:
    await opened.commands.submit(
        context_id,
        Command(
            command_id=CommandId(f"post:{name}"),
            name=POST_MESSAGE,
            data=PostCommunicationMessage(
                channel_id=operator_channel_id(context_id),
                sender_endpoint_id=dashboard_endpoint_id(context_id),
                content=TextMessageContent(
                    kind=MessageContentKind.TEXT, text=f"body:{name}"
                ),
                attachments=(),
                message_id=MessageId(name),
                occurred_at=OccurredAt(10),
                reply_to=None,
                origin=None,
            ),
        ),
        deadline=actor_test_deadline(),
    )
    state = await opened.contexts.snapshot(context_id)
    assigned = next(
        item for item in state.conversation_inputs if item.message_id == MessageId(name)
    )
    assert assigned.assigned_run_id == run_id


async def _start_command(
    opened: NativeExternalRuns,
    context_id: ContextId,
    run_id: RunId,
    *,
    window: int = 10,
) -> Command:
    state = await opened.contexts.snapshot(context_id)
    run = run_by_id(state, run_id)
    index = state.next_step_seq()
    lane = pending_lane_from(
        opened.contexts.artifacts_for(context_id).message_definitions
    )
    return Command(
        command_id=CommandId(f"start-step:{index}"),
        name=START_STEP,
        data=StartStep(
            context_id=context_id,
            run_id=run_id,
            step_id=StepId(f"step-{index}"),
            seq=index,
            attempt=run.attempt,
            inbox_message_ids=pending_inbox_ids_for_mode(
                state, run, StepMode.NORMAL, lane
            ),
            wake_message_ids=next_step_wake_message_ids(
                state,
                run,
                lane,
                opened.contexts.artifacts_for(context_id).message_definitions,
            ),
            retained_turn_window=RetainedTurnWindow.bounded(window),
            message_id=MessageId(f"started:{index}"),
            occurred_at=OccurredAt(20 + int(index)),
            source=_SOURCE,
        ),
    )


async def _start(
    opened: NativeExternalRuns,
    context_id: ContextId,
    run_id: RunId,
    *,
    window: int = 10,
) -> Command:
    command = await _start_command(opened, context_id, run_id, window=window)
    await opened.commands.submit(context_id, command, deadline=actor_test_deadline())
    return command


def _stored_value_graph(generation_read: NamespaceGenerationRead) -> bytes:
    generation = decode_generation(generation_read.payload)
    if not isinstance(generation, NamespaceGenerationPayload):
        raise AssertionError(
            "stored envelope must decode to a generation payload; "
            f"decoded={type(generation).__name__}"
        )
    payload = generation.value_graph
    if payload is None:
        raise AssertionError("stored generation must carry an available value graph")
    return payload


def _value_graph(value_graph_payload: bytes) -> AvailableNamespaceValueGraph:
    return AvailableNamespaceValueGraph(
        payload_size=len(value_graph_payload),
        checksum=NamespacePayloadChecksum(sha256(value_graph_payload).hexdigest()),
        payload=value_graph_payload,
    )


def _observation() -> AgentDataPlaneNamespaceObservation:
    return AgentDataPlaneNamespaceObservation(
        functions=(), handles=(), variables=(), variable_memory_total_bytes=0
    )


def _manifest(
    run_id: RunId, anchor: str, payload: bytes
) -> NamespaceGenerationManifest:
    return NamespaceGenerationManifest(
        step_terminal_message_id=MessageId(
            anchor,
        ),
        committed_command_id=CommandId(f"{run_id}:{anchor}:command"),
        value_graph=_value_graph(payload),
        handle_bindings=(),
        observation=_observation(),
    )


def test_fork_boundary_lets_parent_and_child_context_evolve_independently(
    tmp_path: Path,
) -> None:
    parent, child = ContextId("parent-context"), ContextId("child-context")
    run_id = RunId("same-run")
    store = FilesystemNamespaceGenerationStore(tmp_path)
    anchor = store.write_generation(
        parent, run_id, _manifest(run_id, "anchor-1", b"parent-state-1")
    )
    source = store.read(parent, run_id, (anchor,))
    assert source is not None and _stored_value_graph(source) == b"parent-state-1"
    current_parent = store.write_generation(
        parent, run_id, _manifest(run_id, "anchor-2", b"parent-state-2")
    )
    reopened = FilesystemNamespaceGenerationStore(tmp_path)
    original = reopened.read(parent, run_id, (anchor,))
    assert original is not None and _stored_value_graph(original) == b"parent-state-1"
    assert reopened.read(child, run_id, (anchor,)) is None
    child_current = reopened.write_generation(
        child, run_id, _manifest(run_id, "anchor-3", b"child-only")
    )
    parent_read = reopened.read(parent, run_id, (current_parent,))
    child_read = reopened.read(child, run_id, (child_current,))
    assert (
        parent_read is not None
        and _stored_value_graph(parent_read) == b"parent-state-2"
    )
    assert child_read is not None and _stored_value_graph(child_read) == b"child-only"
    assert reopened.read(parent, run_id, (child_current,)) is None


async def test_restart_preserves_each_frozen_message_identity_exactly_once(
    tmp_path: Path,
) -> None:
    async with _running(tmp_path) as (opened, context_id, run_id):
        await _post(opened, context_id, run_id, "inbox-a")
        await _post(opened, context_id, run_id, "inbox-b")
        command = await _start(opened, context_id, run_id)
        assert isinstance(command.data, StartStep)
        before = await opened.contexts.snapshot(context_id)
        receipt = await opened.contexts.read_command_receipt(
            context_id, command.command_id
        )
    async with native_external_runs(tmp_path, recover=True) as reopened:
        recovered = await reopened.contexts.snapshot(context_id)
        assert recovered.step(command.data.step_id) == before.step(command.data.step_id)
        assert (
            await reopened.contexts.read_command_receipt(context_id, command.command_id)
            == receipt
        )
        # The actual registry of the reopened owner can read the old records
        # without offering the retired writer for either a retry or a new Step.
        with pytest.raises(CommandDefinitionNotFoundError):
            reopened.contexts.artifacts_for(context_id).commands.resolve(command.name)
        assert await reopened.contexts.snapshot(context_id) == recovered
        frozen = recovered.step(command.data.step_id).inbox_message_ids
        assert len(frozen) == len(set(frozen))
        assert {MessageId("inbox-a"), MessageId("inbox-b")} <= set(frozen)


pytestmark = [
    pytest.mark.contract_family("runtime.mailbox"),
    pytest.mark.no_dashboard_release_input,
]
