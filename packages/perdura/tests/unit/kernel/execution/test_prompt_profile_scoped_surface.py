"""Profile-scoped Agent surface behavior.

Covers AGENT-PROMPT-SALVAGE-012 against the current public Agent Context
assembly and Prompt boundaries.
"""

from __future__ import annotations

from helpers.long_context_history import long_context
from perdura.abi.notice.agent_context import (
    AgentCapability,
    AgentContext,
    AgentDataPlane,
    AgentDataPlaneContext,
    AgentDataPlaneNamespaceObservation,
    AgentDefinition,
    AgentPromptWindowPolicy,
    TimezonePolicy,
)
from perdura.abi.notice.message import (
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_name import parse_message_name
from perdura.abi.notice.message_transform import (
    AgentVisibleMessage,
    AgentVisibleMessageMeta,
)
from perdura.abi.notice.retained_turn_window import RetainedTurnWindowMode
from perdura.kernel.execution.agent_prompt import render_agent_prompt
from perdura.kernel.run.models import RunRecord
from perdura.primitive.identities import (
    MessageId,
    OccurredAt,
    RuntimeComponentId,
    StepSeq,
)
from pydantic import BaseModel, ConfigDict


class _MailboxPayload(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    text: str


def _run() -> RunRecord:
    return long_context(
        runs=1,
        steps_per_run=1,
        messages_per_run=0,
    ).state.runs[-1]


def _tool_capability(name: str, signature: str) -> AgentCapability:
    """One probe first-hop Tool capability carrying its own complete signature."""
    return AgentCapability(
        kind="primitive",
        name=name,
        description="Probe tool.",
        signature=signature,
    )


def _profile_context(
    *, capabilities: tuple[AgentCapability, ...], note: str
) -> AgentContext:
    message = AgentVisibleMessage(
        meta=AgentVisibleMessageMeta(
            message_id=MessageId("profile-mailbox"),
            name=parse_message_name("communication.message_posted"),
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("test:profile"),
            ),
            authority=MessageAuthority.RUNTIME,
            at="1970-01-01T00:00:01+00:00",
        ),
        data=_MailboxPayload(text=note),
    )
    return AgentContext(
        definition=AgentDefinition(
            base_instructions=("Follow the profile.",),
            capabilities=capabilities,
        ),
        data_plane=AgentDataPlane(
            context=_context_plane(),
            skills=(),
            timezone_policy=TimezonePolicy(),
        ),
        visible_messages=(message,),
    )


def test_profile_preparation_does_not_broaden_the_agent_tool_surface() -> None:
    window = AgentPromptWindowPolicy(
        observation_window=10,
        code_context_keep_steps=1,
        retained_turn_window_mode=RetainedTurnWindowMode.BOUNDED,
        replay_retained_calls=False,
    )
    first = render_agent_prompt(
        run_started_at=OccurredAt(100.0),
        context=_profile_context(
            capabilities=(_tool_capability("shell.exec", "shell.exec(command: str)"),),
            note="first",
        ),
        run=_run(),
        step_index=StepSeq(0),
        prior_turns=(),
        window_policy=window,
        namespace=AgentDataPlaneNamespaceObservation(
            functions=(),
            handles=(),
            variables=(),
            variable_memory_total_bytes=0,
        ),
    )
    later = render_agent_prompt(
        run_started_at=OccurredAt(100.0),
        context=_profile_context(
            capabilities=(_tool_capability("shell.exec", "shell.exec(command: str)"),),
            note="changed data plane",
        ),
        run=_run(),
        step_index=StepSeq(1),
        prior_turns=(),
        window_policy=window,
        namespace=AgentDataPlaneNamespaceObservation(
            functions=(),
            handles=(),
            variables=(),
            variable_memory_total_bytes=0,
        ),
    )

    assert first.static_prompt_content == later.static_prompt_content
    assert "shell.exec(command: str)" in later.static_prompt_content
    assert (
        first.capabilities
        == later.capabilities
        == (_tool_capability("shell.exec", "shell.exec(command: str)"),)
    )


def _context_plane() -> AgentDataPlaneContext:
    record = long_context(
        runs=1,
        steps_per_run=1,
        messages_per_run=0,
    ).state.record
    return AgentDataPlaneContext(
        context_id=record.context_id, instructions=record.instructions
    )
