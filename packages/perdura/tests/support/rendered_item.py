"""Bind the Handles one rendered Mailbox item names (MBX-008).

Every rendered-item test built on this helper feeds a real, production
`MessagePresentation` and real, production `MessageGuideContribution`
objects -- the classes and functions builtin plugins and kernel modules
register in production, imported directly from their owning module -- into
the real `run_message_presentation_pipeline` and the real
`render_mailbox` renderer. What a test constructs is only the input: a
`Message`, an `AgentViewContext`, and (only where the real registration
needs one) a minimal `MessageDefinition`. In this harness no test in this package
asserts against a hand-rolled stand-in projector or a source string.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from helpers.runtime_context import runtime_context
from perdura.abi.tool.agent_handle import AgentHandle
from perdura.abi.tool.visible_handles import ChannelHandle
from perdura.infra.runtime.sandbox.bootstrap import TaskExecutionNamespace
from perdura.infra.runtime.sandbox.process_state import SandboxProcessContext
from perdura.kernel.execution.execution_identity import derive_run_runtime_identity
from perdura.kernel.execution.handle_registry import HandleClassRegistry
from perdura.kernel.execution.namespace_state import (
    StepRuntimePreparation,
)
from perdura.plugins.builtin.primitives.package import PackagesHandle
from perdura.primitive.identities import (
    MessageId,
    OccurredAt,
    StepSeq,
)

_DEFAULT_STEP_INDEX = StepSeq(1)


def prepare_mailbox_binding(
    visible, *, context_id, run_id, step_id, step=3, instructions="Do it"
):
    """Prepare a real sandbox mailbox through its public Step installation API."""

    portable = runtime_context(
        context_id=context_id, run_id=run_id, step_id=step_id, step_index=step
    ).decode()
    portable = portable.model_copy(
        update={
            "started_at": OccurredAt(9),
            "context": portable.context.model_copy(
                update={
                    "instructions": instructions,
                    "opened_message_id": MessageId("context-opened"),
                }
            ),
            "mailbox": visible,
        }
    )
    preparation = StepRuntimePreparation.from_context(
        portable,
        user_root=Path("/context/workspace"),
        workdir=Path("/context/workspace"),
        shared=Path("/context/shared"),
    )
    process = SandboxProcessContext(
        patch={},
        workdir="/context/workspace",
        context_id=context_id,
        run_id=run_id,
        runtime_identity=derive_run_runtime_identity(context_id, run_id, 1),
    )
    namespace = TaskExecutionNamespace(
        process, kernel_ns={"__builtins__": __builtins__}
    )
    classes = HandleClassRegistry()
    for handle in (AgentHandle, ChannelHandle, PackagesHandle):
        classes.register_class(handle)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(
            "perdura.kernel.execution.handle_registry.HANDLE_CLASS_REGISTRY", classes
        )
        return namespace.prepare_step_runtime(preparation)


__all__ = ["prepare_mailbox_binding"]
