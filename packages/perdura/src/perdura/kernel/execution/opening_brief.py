"""Decode and present historical Run opening brief Messages."""

from __future__ import annotations

from perdura.abi.notice.message import (
    Message,
    require_closed_frozen_model_instance,
)
from perdura.abi.notice.message_definition import (
    MessageDefinition,
    MessageReducer,
    MessageScope,
)
from perdura.abi.notice.message_name import parse_message_name
from perdura.abi.notice.message_transform import (
    AgentViewContext,
    AgentVisibleMessageProjection,
    normalize_agent_visible_data,
)
from perdura.abi.notice.message_visibility import (
    MessageVisibility,
    OwnRunAudience,
    WakeNever,
)
from perdura.abi.resource_attachment import context_input_attachments
from perdura.kernel.communication.transform import (
    DurableProjectedAttachment,
    durable_attachments,
)
from perdura.kernel.execution.agent_prompt_mailbox_fold import mailbox_gist_characters
from perdura.kernel.execution.opening_statement import (
    RunOpeningBriefStatement,
    RunOpeningBriefStatements,
)
from perdura.primitive.identities import (
    ResourceId,
    RunId,
    SchemaVersion,
)
from perdura.primitive.text import MAILBOX_ITEM_TEXT_CHAR_LIMIT
from pydantic import BaseModel, ConfigDict, Field

RUN_OPENING_BRIEF = parse_message_name("run.opening_brief")

DECLARED_INPUTS_CONTRIBUTOR_ID = "declared-inputs"
WORKDIR_CONTRIBUTOR_ID = "workdir"
SKILLS_CONTRIBUTOR_ID = "skills"
MCP_CONTRIBUTOR_ID = "mcp"
MCP_TOOLS_CONTRIBUTOR_ID = "mcp-tools"

_SKILL_GUIDE = (
    "When a Skill listed at this Context's start has a description that matches what "
    "you were asked to do, skill.activate it, and read its text in "
    "[Instructions] on the next Step before acting on the request."
)


class RunOpeningBrief(BaseModel):
    """The canonical fact: what the runtime owes this Context at its start.

    A first admission mints one per contributor statement, so `statements`
    holds exactly one.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    run_id: RunId
    statements: tuple[RunOpeningBriefStatement, ...] = Field(min_length=1, max_length=1)


class RunOpeningBriefInputProjection(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    statements: tuple[RunOpeningBriefStatement, ...]
    attachments: tuple[DurableProjectedAttachment, ...]


class RunOpeningBriefPresentation:
    def __call__(
        self, message: Message, context: AgentViewContext
    ) -> AgentVisibleMessageProjection:
        payload = require_closed_frozen_model_instance(
            message.data,
            model_type=RunOpeningBrief,
            location="run.opening_brief.projection",
        )
        statement = payload.statements[0]
        if statement.contributor_id != DECLARED_INPUTS_CONTRIBUTOR_ID:
            return AgentVisibleMessageProjection(
                data=normalize_agent_visible_data(
                    RunOpeningBriefStatements(statements=payload.statements)
                )
            )
        attachments = durable_attachments(
            context_input_attachments(
                tuple(ResourceId(subject) for subject in statement.subjects)
            )
        )
        visible_statement = statement.model_copy(update={"subjects": ()})
        while True:
            data = normalize_agent_visible_data(
                RunOpeningBriefInputProjection(
                    statements=(visible_statement,), attachments=attachments
                )
            )
            if mailbox_gist_characters(data) <= MAILBOX_ITEM_TEXT_CHAR_LIMIT:
                return AgentVisibleMessageProjection(data=data)
            if not attachments:
                raise ValueError("Declared input statement exceeds the mailbox bound")
            attachments = attachments[:-1]
            visible_statement = visible_statement.model_copy(
                update={
                    "subjects_not_listed": visible_statement.subjects_not_listed + 1
                }
            )


def run_opening_brief_guide(
    message: Message,
    context: AgentViewContext,
) -> tuple[str, ...]:
    """The two sentences that read the brief: paths are names, Skills are activated.

    They accompany the brief once, on the item every Task opens with: the one
    that states `me.workspace`.
    """

    del context
    payload = require_closed_frozen_model_instance(
        message.data,
        model_type=RunOpeningBrief,
        location="run.opening_brief.guide",
    )
    guides: list[str] = []
    for statement in payload.statements:
        if statement.contributor_id == SKILLS_CONTRIBUTOR_ID and statement.subjects:
            guides.append(_SKILL_GUIDE)
    return tuple(guides)


RUN_OPENING_BRIEF_VISIBILITY = MessageVisibility(
    audience=OwnRunAudience(field="run_id"),
    # The brief rides in the very batch that admits its Task, so the Step that
    # admission produces is already the first mailbox it reaches. Waking on it
    # would mean waking a Task that is starting anyway.
    wake=WakeNever(),
)


def run_opening_brief_message_definition(
    reducer: MessageReducer,
) -> MessageDefinition:
    return MessageDefinition(
        name=RUN_OPENING_BRIEF,
        scope=MessageScope.CONTEXT,
        payload=RunOpeningBrief,
        schema_version=SchemaVersion(1),
        reducer=reducer,
    )


__all__ = [
    "DECLARED_INPUTS_CONTRIBUTOR_ID",
    "MCP_CONTRIBUTOR_ID",
    "MCP_TOOLS_CONTRIBUTOR_ID",
    "RUN_OPENING_BRIEF",
    "RUN_OPENING_BRIEF_VISIBILITY",
    "SKILLS_CONTRIBUTOR_ID",
    "WORKDIR_CONTRIBUTOR_ID",
    "RunOpeningBrief",
    "RunOpeningBriefPresentation",
    "run_opening_brief_guide",
    "run_opening_brief_message_definition",
]
