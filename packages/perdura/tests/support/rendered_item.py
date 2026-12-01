"""Render one Agent-visible Mailbox item through the real pipeline (MBX-008).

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
from helpers.agent_context import empty_agent_data_plane
from helpers.python_values import encoded_python_value
from helpers.runtime_context import runtime_context
from perdura.abi.notice.agent_context import AgentContext, AgentDefinition
from perdura.abi.notice.message import Message
from perdura.abi.notice.message_definition import MessageDefinition
from perdura.abi.notice.message_transform import (
    AgentViewContext,
    MessageGuideContribution,
    MessagePresentation,
)
from perdura.abi.notice.message_visibility import MessageVisibility
from perdura.abi.tool.agent_handle import AgentHandle
from perdura.abi.tool.visible_handles import UserChannelHandle
from perdura.infra.runtime.sandbox.bootstrap import TaskExecutionNamespace
from perdura.infra.runtime.sandbox.process_state import SandboxProcessContext
from perdura.kernel.agent.notice.message_transform_pipeline import (
    run_message_presentation_pipeline,
)
from perdura.kernel.execution.agent_prompt_rendering import render_mailbox
from perdura.kernel.execution.execution_identity import derive_run_runtime_identity
from perdura.kernel.execution.handle_registry import HandleClassRegistry
from perdura.kernel.execution.namespace_state import (
    StepRuntimePreparation,
)
from perdura.kernel.messaging.definition_installation import (
    compose_effective_message_definition_registry,
)
from perdura.kernel.messaging.definition_registry import MessageDefinitionRegistry
from perdura.kernel.messaging.presentation_registry import (
    MessageGuideContributionRegistry,
)
from perdura.plugins.builtin.primitives.package import PackagesHandle
from perdura.primitive.endpoint_identity import EndpointKind, parse_endpoint_id
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    OccurredAt,
    SchemaVersion,
    StepSeq,
)

_DEFAULT_STEP_INDEX = StepSeq(1)


def render_one_item(
    *,
    definition: MessageDefinition,
    presentation: MessagePresentation,
    visibility: MessageVisibility,
    message: Message,
    context: AgentViewContext,
    guide_contributions: tuple[tuple[MessageGuideContribution, str], ...] = (),
    schema_version: SchemaVersion | None = None,
    step_index: StepSeq = _DEFAULT_STEP_INDEX,
    message_index: int = 0,
) -> str:
    """Render one Mailbox item exactly as a real Step would see it.

    ``definition`` and ``presentation`` are the real production objects for
    the message name under test (a real ``MessageDefinition``, the real
    ``MessagePresentation`` a kernel or Plugin module builds). ``guide_contributions``
    pairs each real production ``MessageGuideContribution`` with the owner
    name its production registration uses. The registries built here hold
    only what this one message name needs to project and guide -- a
    deliberately narrow bootstrap, not a stand-in for the full instance
    catalog, matching the pattern `test_agent_prompt_context.py` already
    uses for whole-prompt integration tests.
    """

    bootstrap = MessageDefinitionRegistry()
    bootstrap.register(definition)
    bootstrap.register_presentation(
        definition.name,
        presentation,
        owner="rendered-item-test",
        visibility=visibility,
    )
    bootstrap.close()
    definitions, _installer = compose_effective_message_definition_registry(bootstrap)
    guide_registry = MessageGuideContributionRegistry()
    for contribution, owner in guide_contributions:
        guide_registry.register(contribution, owner=owner)
    resolved_schema_version = (
        schema_version
        if schema_version is not None
        else SchemaVersion(definition.schema_version)
    )
    visible = run_message_presentation_pipeline(
        ((resolved_schema_version, message),),
        definitions=definitions,
        guide_registry=guide_registry,
        context=context,
    )
    if len(visible) != 1:
        raise AssertionError(
            "render_one_item: expected exactly one projected AgentVisibleMessage; "
            f"actual_count={len(visible)} name={message.meta.name!r}"
        )
    if message_index != 0:
        raise ValueError("A single-item mailbox starts at index zero")
    # The viewing Context comes from the same endpoint as prompt assembly.
    viewer = (
        parse_endpoint_id(str(context.viewer_endpoint_id))
        if context.viewer_endpoint_id is not None
        else None
    )
    rendered = render_mailbox(
        AgentContext(
            definition=AgentDefinition(base_instructions=()),
            data_plane=empty_agent_data_plane(),
            visible_messages=visible,
        ),
        step_index=step_index,
        viewer_context_id=(
            ContextId(viewer.context_id)
            if viewer is not None and viewer.kind is EndpointKind.CONTEXT
            else None
        ),
    )
    return rendered.text.split("\n\n", 1)[1]


def prepare_mailbox_binding(
    visible, *, context_id, run_id, step_id, step=3, goal="Do it", arguments=None
):
    """Prepare a real sandbox mailbox through its public Step installation API."""

    portable = runtime_context(
        context_id=context_id, run_id=run_id, step_id=step_id, step_index=step
    ).decode()
    portable = portable.model_copy(
        update={
            "started_at": OccurredAt(9),
            "context": portable.context.model_copy(
                update={"goal": goal, "opened_message_id": MessageId("context-opened")}
            ),
            "mailbox": visible,
        }
    )
    preparation = StepRuntimePreparation.from_context(
        portable,
        user_root=Path("/context/workspace"),
        workdir=Path("/context/workspace"),
        shared=Path("/context/shared"),
        arguments=encoded_python_value(arguments or {}),
        return_contract=None,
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
    for handle in (AgentHandle, UserChannelHandle, PackagesHandle):
        classes.register_class(handle)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(
            "perdura.kernel.execution.handle_registry.HANDLE_CLASS_REGISTRY", classes
        )
        return namespace.prepare_step_runtime(preparation)


__all__ = ["prepare_mailbox_binding", "render_one_item"]
