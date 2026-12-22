"""End-to-end Function provenance across the real sandbox namespace-generation
machinery: ``AgentDataPlaneFunction.created_step_id`` /
``last_modified_step_id`` must be stamped incrementally by the real
``TaskExecutionNamespace.observe_data_plane`` / ``dump_current_task_namespace``
path, and must survive a real Python-runtime replacement through the real
``restore_current_task_namespace`` path -- not just a unit test of the pure
``stamp_function_provenance`` helper in isolation.
"""

from __future__ import annotations

import asyncio
import builtins
import json
from hashlib import sha256
from pathlib import Path

import pytest
from helpers.long_context_history import long_context
from helpers.resource_authorities import NO_RESOURCE_AUTHORITIES
from helpers.run_canonical_code import CanonicalStateReader
from perdura.infra.runtime.execution.live_step_execution import LiveAgentStepExecution
from perdura.infra.runtime.sandbox.blob_store import SharedBlobStore
from perdura.infra.runtime.sandbox.bootstrap import TaskExecutionNamespace
from perdura.infra.runtime.sandbox.bootstrap_commands import dispatch_command
from perdura.infra.runtime.sandbox.function_provenance import ToolMaps
from perdura.infra.runtime.sandbox.namespace_generation_store import (
    FilesystemNamespaceGenerationStore,
)
from perdura.infra.runtime.sandbox.process_state import SandboxProcessContext
from perdura.kernel.context.permissions import HostApprovalGrants
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.handle_recovery import (
    context_state_durable_control_authorities,
)
from perdura.kernel.execution.handle_registry import HandleClassRegistry
from perdura.kernel.execution.namespace_generation import (
    AvailableNamespaceValueGraph,
    NamespaceGenerationAvailability,
    NamespaceGenerationManifest,
    NamespaceGenerationPayload,
    NamespacePayloadChecksum,
    NamespaceValueGraphUnavailableReason,
    UnavailableNamespaceValueGraph,
)
from perdura.kernel.execution.namespace_transport import (
    decode_generation,
    encode_generation,
)
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    MessageId,
    OccurredAt,
    RunId,
    StepId,
    StepSeq,
)
from perdura.primitive.operation_identity import FIRST_SANDBOX_OPERATION_ORDINAL

_CONTEXT_ID = ContextId("long-context")
_RUN_ID = RunId("run-0")
_ANCHOR_MESSAGE_ID = MessageId("message-function-provenance")
_ANCHOR_COMMAND_ID = CommandId("command-function-provenance")


class _RecordingChannel:
    """Host end of the sandbox event channel; records every emitted message."""

    def __init__(self) -> None:
        self.messages: list[dict[str, object]] = []

    def send_multipart(self, parts: list[bytes]) -> None:
        self.messages.append(json.loads(parts[1].decode("utf-8")))

    def reply_of(self, message_type: str) -> dict[str, object]:
        replies = [
            message for message in self.messages if message.get("type") == message_type
        ]
        if len(replies) != 1:
            raise AssertionError(
                f"expected exactly one {message_type!r} message; "
                f"got {len(replies)} in {[m.get('type') for m in self.messages]!r}"
            )
        return replies[0]


def _runtime(
    workdir: Path,
    *,
    step_id: StepId,
    step_index: StepSeq,
) -> tuple[SandboxProcessContext, _RecordingChannel, TaskExecutionNamespace]:
    """Build independent Python residency for the same Context and Run."""

    workdir.mkdir(parents=True, exist_ok=True)
    channel = _RecordingChannel()
    context = SandboxProcessContext(
        patch={
            "max_var_value_len": 400,
            "variable_memory_hard_limit_bytes": 20_000_000,
            "variable_memory_top_n": 5,
        },
        workdir=str(workdir),
        context_id=_CONTEXT_ID,
        run_id=_RUN_ID,
        runtime_identity=workdir.name,
        pub_socket=channel,
    )
    context.begin_step_identity(
        step_id=step_id,
        step_index=step_index,
        first_operation_ordinal=FIRST_SANDBOX_OPERATION_ORDINAL,
    )
    namespace = TaskExecutionNamespace(
        context,
        kernel_ns={"__builtins__": builtins},
    )
    context.namespace_ref = namespace
    return context, channel, namespace


def _dump(
    context: SandboxProcessContext,
    channel: _RecordingChannel,
    namespace: TaskExecutionNamespace,
) -> NamespaceGenerationPayload:
    channel.messages.clear()
    store = SharedBlobStore(namespace=context.blob_namespace)
    store.prepare()
    try:
        dispatch_command(
            {"type": "dump_current_task_namespace", "_seq": "dump"},
            context,
            namespace,
            ToolMaps(),
            asyncio.new_event_loop(),
        )
        reply = channel.reply_of("dump_current_task_namespace_ok")
        uid = str(reply["namespace_shm_uid"])
        store.track(uid)
        payload = store.get(uid)
    finally:
        store.cleanup()
    if not isinstance(payload, bytes):
        raise AssertionError(f"namespace payload must be bytes; got {type(payload)!r}")
    return NamespaceGenerationPayload.model_validate(decode_generation(payload))


def _publish_and_read(
    store_root: Path, generation: NamespaceGenerationPayload
) -> bytes:
    """Round-trip the generation through the real durable generation store."""

    if generation.value_graph is None:
        raise AssertionError("dumped generation carries no value graph")
    store = FilesystemNamespaceGenerationStore(store_root)
    reference = store.write_generation(
        _CONTEXT_ID,
        _RUN_ID,
        NamespaceGenerationManifest(
            step_terminal_message_id=_ANCHOR_MESSAGE_ID,
            committed_command_id=_ANCHOR_COMMAND_ID,
            value_graph=AvailableNamespaceValueGraph(
                payload_size=len(generation.value_graph),
                checksum=NamespacePayloadChecksum(
                    sha256(generation.value_graph).hexdigest()
                ),
                payload=generation.value_graph,
            ),
            handle_bindings=generation.handle_bindings,
            observation=generation.observation,
        ),
    )
    restored = store.read(_CONTEXT_ID, _RUN_ID, (reference,))
    if restored is None:
        raise AssertionError("published generation is not readable")
    return restored.payload


class _ReplacementSandboxPort:
    """The replaced Python runtime, driven through the real restore command."""

    def __init__(
        self,
        context: SandboxProcessContext,
        channel: _RecordingChannel,
        namespace: TaskExecutionNamespace,
    ) -> None:
        self._context = context
        self._channel = channel
        self._namespace = namespace
        self._store = SharedBlobStore(namespace=context.blob_namespace)

    async def start(self) -> None:
        return None

    async def restore_namespace(self, payload: bytes) -> None:
        uid = self._store.put(payload)
        dispatch_command(
            {
                "type": "restore_current_task_namespace",
                "_seq": "restore",
                "namespace_shm_uid": uid,
            },
            self._context,
            self._namespace,
            ToolMaps(),
            asyncio.new_event_loop(),
        )
        self._store.delete(uid)
        self._store.cleanup()
        self._channel.reply_of("restore_current_task_namespace_ok")


class _UnusedInputResolver:
    async def resolve(self, execution, snapshot, deadline):
        raise AssertionError("restore must not resolve a Step input")

    async def prepare(self, execution: object) -> None:
        del execution

    async def resolve_recorded_if_present(self, execution):
        raise AssertionError("restore must not resolve a Step input")


class _UnusedPreparationResolver:
    async def resolve(self, execution):
        raise AssertionError("restore must not prepare a Step runtime")


async def _unused_syscall_handler(request):
    raise AssertionError("restore must not issue a syscall")


async def _restore_into(
    replacement: _ReplacementSandboxPort,
    payload: bytes,
    state: ContextState,
) -> LiveAgentStepExecution:
    reader = CanonicalStateReader(state)
    runtime = LiveAgentStepExecution(
        approval_grants=HostApprovalGrants(),
        run=state.run(_RUN_ID),
        handle_classes=HandleClassRegistry(),
        input_resolver=_UnusedInputResolver(),
        sandbox=replacement,
        syscall_handler=_unused_syscall_handler,
        step_runtime_preparation=_UnusedPreparationResolver(),
        context_state=reader,
        handle_authorities=context_state_durable_control_authorities(
            reader, _CONTEXT_ID, messages=reader
        ),
        resource_authority_index=NO_RESOURCE_AUTHORITIES,
        clock=lambda: OccurredAt(1.0),
        decision_operation_timeout_seconds=60.0,
        compute_operation_timeout_seconds=60.0,
    )
    await runtime.restore_namespace(
        payload,
        _ANCHOR_MESSAGE_ID,
        expected_step_terminal_message_id=_ANCHOR_MESSAGE_ID,
        environment_replaced=False,
    )
    return runtime


def _function(generation: NamespaceGenerationPayload, public_path: str):
    return next(
        function
        for function in generation.observation.functions
        if function.public_path == public_path
    )


def test_function_with_unchanged_signature_keeps_its_created_and_last_modified_step(
    tmp_path: Path,
) -> None:
    context, channel, namespace = _runtime(
        tmp_path / "runtime", step_id=StepId("step-0"), step_index=StepSeq(0)
    )
    namespace["greet"] = lambda name: f"hi {name}"

    first = _dump(context, channel, namespace)
    first_function = _function(first, "greet")
    assert first_function.created_step_id == "step-0"
    assert first_function.last_modified_step_id == "step-0"

    # Next Step runs without redefining "greet" at all.
    context.begin_step_identity(
        step_id=StepId("step-1"),
        step_index=StepSeq(1),
        first_operation_ordinal=FIRST_SANDBOX_OPERATION_ORDINAL,
    )
    second = _dump(context, channel, namespace)
    second_function = _function(second, "greet")
    assert second_function.created_step_id == "step-0"
    assert second_function.last_modified_step_id == "step-0"


def test_function_redefined_with_a_new_signature_advances_last_modified_only(
    tmp_path: Path,
) -> None:
    context, channel, namespace = _runtime(
        tmp_path / "runtime", step_id=StepId("step-0"), step_index=StepSeq(0)
    )
    namespace["greet"] = lambda name: f"hi {name}"
    first = _dump(context, channel, namespace)
    assert _function(first, "greet").last_modified_step_id == "step-0"

    # Next Step redefines "greet" with a different signature.
    context.begin_step_identity(
        step_id=StepId("step-1"),
        step_index=StepSeq(1),
        first_operation_ordinal=FIRST_SANDBOX_OPERATION_ORDINAL,
    )
    namespace["greet"] = lambda name, greeting="hi": f"{greeting} {name}"
    second = _dump(context, channel, namespace)
    second_function = _function(second, "greet")
    assert second_function.created_step_id == "step-0"
    assert second_function.last_modified_step_id == "step-1"


def test_function_rewritten_under_an_unchanged_signature_advances_last_modified(
    tmp_path: Path,
) -> None:
    """The Step reference must open the body the function actually has now."""

    context, channel, namespace = _runtime(
        tmp_path / "runtime", step_id=StepId("step-0"), step_index=StepSeq(0)
    )
    namespace["greet"] = lambda name: f"hi {name}"
    first = _dump(context, channel, namespace)
    first_function = _function(first, "greet")
    assert first_function.last_modified_step_id == "step-0"

    # Next Step rewrites the body; the signature string is character-identical.
    context.begin_step_identity(
        step_id=StepId("step-1"),
        step_index=StepSeq(1),
        first_operation_ordinal=FIRST_SANDBOX_OPERATION_ORDINAL,
    )
    namespace["greet"] = lambda name: f"hi {name.upper()}"
    second = _dump(context, channel, namespace)
    second_function = _function(second, "greet")
    assert second_function.signature == first_function.signature
    assert second_function.created_step_id == "step-0"
    assert second_function.last_modified_step_id == "step-1"


@pytest.mark.anyio
async def test_restart_restore_carries_forward_function_provenance(
    tmp_path: Path,
) -> None:
    """The reported gap: a restart must not reset every function to 'new'."""

    context_a, channel_a, namespace_a = _runtime(
        tmp_path / "runtime-a", step_id=StepId("step-0"), step_index=StepSeq(0)
    )
    namespace_a["greet"] = lambda name: f"hi {name}"
    dumped = _dump(context_a, channel_a, namespace_a)
    stored = _publish_and_read(tmp_path / "store", dumped)

    context_b, channel_b, namespace_b = _runtime(
        tmp_path / "runtime-b", step_id=StepId("step-1"), step_index=StepSeq(1)
    )
    replacement = _ReplacementSandboxPort(context_b, channel_b, namespace_b)
    state = long_context(runs=1, steps_per_run=2, messages_per_run=0).state
    await _restore_into(replacement, stored, state)

    # The live function object itself survived the restore.
    assert namespace_b["greet"]("world") == "hi world"

    second = _dump(context_b, channel_b, namespace_b)
    restored_function = _function(second, "greet")
    assert restored_function.created_step_id == "step-0"
    assert restored_function.last_modified_step_id == "step-0"


@pytest.mark.anyio
async def test_a_body_rewritten_after_a_restore_advances_last_modified(
    tmp_path: Path,
) -> None:
    """The baseline a restore seeds must be comparable, not merely reproduced."""

    context_a, channel_a, namespace_a = _runtime(
        tmp_path / "runtime-a", step_id=StepId("step-0"), step_index=StepSeq(0)
    )
    namespace_a["greet"] = lambda name: f"hi {name}"
    dumped = _dump(context_a, channel_a, namespace_a)
    stored = _publish_and_read(tmp_path / "store", dumped)

    context_b, channel_b, namespace_b = _runtime(
        tmp_path / "runtime-b", step_id=StepId("step-1"), step_index=StepSeq(1)
    )
    replacement = _ReplacementSandboxPort(context_b, channel_b, namespace_b)
    state = long_context(runs=1, steps_per_run=2, messages_per_run=0).state
    await _restore_into(replacement, stored, state)

    # The Step after the restart rewrites the body under the same signature.
    namespace_b["greet"] = lambda name: f"hi {name.upper()}"
    rewritten = _function(_dump(context_b, channel_b, namespace_b), "greet")
    assert rewritten.created_step_id == "step-0"
    assert rewritten.last_modified_step_id == "step-1"


@pytest.mark.anyio
async def test_a_lost_value_graph_makes_a_redefined_function_newly_created(
    tmp_path: Path,
) -> None:
    """A generation whose value graph is gone restores no function objects.

    The provenance the observation still records describes bindings that did
    not come back, so it does not seed the baseline: a name the Agent defines
    again afterwards is introduced by that Step, which is the same rule the
    stamping already applies to a function absent from the previous
    observation.
    """

    context_a, channel_a, namespace_a = _runtime(
        tmp_path / "runtime-a", step_id=StepId("step-0"), step_index=StepSeq(0)
    )
    namespace_a["greet"] = lambda name: f"hi {name}"
    dumped = _dump(context_a, channel_a, namespace_a)
    assert _function(dumped, "greet").created_step_id == "step-0"

    degraded = encode_generation(
        NamespaceGenerationPayload(
            availability=NamespaceGenerationAvailability.UNAVAILABLE,
            unavailable=UnavailableNamespaceValueGraph(
                reason=NamespaceValueGraphUnavailableReason.MISSING,
                summary="value graph deliberately lost for this test",
            ),
            value_graph=None,
            handle_bindings=dumped.handle_bindings,
            observation=dumped.observation,
        )
    )

    context_b, channel_b, namespace_b = _runtime(
        tmp_path / "runtime-b", step_id=StepId("step-1"), step_index=StepSeq(1)
    )
    replacement = _ReplacementSandboxPort(context_b, channel_b, namespace_b)
    state = long_context(runs=1, steps_per_run=2, messages_per_run=0).state
    await _restore_into(replacement, degraded, state)

    lost_function_name = "greet"
    assert lost_function_name not in namespace_b

    # The Agent defines the name again, with the very body Step 0 had.
    namespace_b["greet"] = lambda name: f"hi {name}"
    redefined = _function(_dump(context_b, channel_b, namespace_b), "greet")
    assert redefined.created_step_id == "step-1"
    assert redefined.last_modified_step_id == "step-1"


pytestmark = pytest.mark.contract_family("runtime.namespace")
