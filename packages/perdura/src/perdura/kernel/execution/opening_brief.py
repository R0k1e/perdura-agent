"""What the runtime owes a Task at its start, minted once when it starts.

A Task's opening context had no carrier. An owner-task opening fact is minted
for the Task when the Message is reduced; `task.created` and the rest of the
Task/Step trace are deliberately not mailbox input; and a bootstrap Task's
description and arguments are prompt sections rather than Mailbox items. This
module is that carrier: canonical `run.opening_brief` Messages addressed to
one Task, committed in the same atomic batch as that Task's first
`task.started`. One is always minted -- a Task with nothing to list still
holds a RUNTIME-authority observation `work.create` cites.

What they say is assembled from registered contributors rather than fixed by
one payload, and each contributor's statement is its own Message and so its
own Mailbox item, bounded on its own: the inputs the Task was created with,
every path already in `me.workspace`, the Skills that are effective and not
yet active, the MCP servers that
are effective, and the item reserved for the tools of the ones the first Step
connects. The next opening fact registers a contributor.

A path that was present is stated as present. Only what was passed to the Task
is stated as an input.

Nothing here reads the filesystem or a package. Every fact is resolved by the
impure caller and arrives on `StartRun` as `RunOpeningFacts`; this module turns
that resolved value into statements and nothing more.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING

from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.notice.message import (
    Message,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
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
from perdura.kernel.messaging.idempotency import derive_message_id
from perdura.kernel.run.commands import StartRun
from perdura.primitive.text import MAILBOX_ITEM_TEXT_CHAR_LIMIT

if TYPE_CHECKING:
    from perdura.kernel.context.state import ContextState
from perdura.abi.notice.message import MessageAuthority
from perdura.kernel.execution.opening_facts import RunOpeningFacts
from perdura.kernel.execution.opening_statement import (
    RunOpeningBriefStatement,
    RunOpeningBriefStatements,
    fit_opening_brief_statements,
)
from perdura.primitive.identities import (
    CommandId,
    MessageId,
    OccurredAt,
    ResourceId,
    RunId,
    RuntimeComponentId,
    SchemaVersion,
)
from pydantic import BaseModel, ConfigDict, Field

RUN_OPENING_BRIEF = parse_message_name("run.opening_brief")

DECLARED_INPUTS_CONTRIBUTOR_ID = "declared-inputs"
WORKDIR_CONTRIBUTOR_ID = "workdir"
SKILLS_CONTRIBUTOR_ID = "skills"
MCP_CONTRIBUTOR_ID = "mcp"
MCP_TOOLS_CONTRIBUTOR_ID = "mcp-tools"

_WORKDIR_NONE_LISTED = "me.workspace currently has no listed paths."
_WORKDIR_LISTED = (
    "These paths are currently in me.workspace. A listing does not say "
    "whether their content has been observed."
)
_NO_MCP_SERVER_CONNECTED = "No MCP server is connected to this Context yet."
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


class RunOpeningBriefContext(BaseModel):
    """Everything a contributor may read: resolved facts, never the world."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    run_id: RunId
    facts: RunOpeningFacts


RunOpeningBriefContributor = Callable[
    [RunOpeningBriefContext],
    RunOpeningBriefStatement | None,
]


def _declared_inputs_statement(
    context: RunOpeningBriefContext,
) -> RunOpeningBriefStatement | None:
    """Retain creation input identities for the private attachment projection.

    A workspace directory declares no input. Resource identities remain
    location-independent here; presentation derives their capability paths.
    """

    resources = context.facts.inputs.input_resource_ids
    if not resources:
        return None
    return RunOpeningBriefStatement(
        contributor_id=DECLARED_INPUTS_CONTRIBUTOR_ID,
        statement=(
            f"{len(resources)} registered input Resource(s) were declared for "
            "this Context. Read their attachment paths; further files are under "
            "me.agentdir / 'attachments'."
        ),
        subjects=resources,
    )


def _workdir_statement(
    context: RunOpeningBriefContext,
) -> RunOpeningBriefStatement:
    """Every path already in me.workspace, once, as a path.

    A directory carries a trailing slash. No type, no size and no origin is
    shown.
    """

    listing = context.facts.workdir
    subjects = tuple(entry.path for entry in listing.entries)
    if not subjects:
        return RunOpeningBriefStatement(
            contributor_id=WORKDIR_CONTRIBUTOR_ID,
            statement=_WORKDIR_NONE_LISTED,
        )
    statement = _WORKDIR_LISTED
    if listing.truncated:
        statement += (
            " The walk stopped at its entry ceiling, so this listing is incomplete."
        )
    return RunOpeningBriefStatement(
        contributor_id=WORKDIR_CONTRIBUTOR_ID,
        statement=statement,
        subjects=subjects,
        subjects_not_listed=listing.entries_not_listed,
    )


def _one_line(text: str) -> str:
    return " ".join(text.split())


def _skills_statement(
    context: RunOpeningBriefContext,
) -> RunOpeningBriefStatement | None:
    """The effective Skills this Context has not activated, by name and description."""

    listing = context.facts.capabilities
    if not listing.skills:
        return None
    return RunOpeningBriefStatement(
        contributor_id=SKILLS_CONTRIBUTOR_ID,
        statement=(
            "These Skills are effective for this Context and none of them is active "
            "yet. An active Skill's text is in [Instructions]; skill.list() lists "
            "the Skills again after your first Step."
        ),
        subjects=tuple(
            f"{skill.name}: {_one_line(skill.description)}"
            if skill.description
            else skill.name
            for skill in listing.skills
        ),
        subjects_not_listed=listing.skills_not_listed,
    )


def _mcp_statement(
    context: RunOpeningBriefContext,
) -> RunOpeningBriefStatement | None:
    """The effective MCP servers, each by connect id and whether it can be called."""

    listing = context.facts.capabilities
    if not listing.mcp_servers:
        return None
    return RunOpeningBriefStatement(
        contributor_id=MCP_CONTRIBUTOR_ID,
        statement=(
            "These MCP servers are effective for this Context. A server marked not "
            "callable needs authorization from the user and cannot be called yet; "
            "mcp.list() lists the servers again after your first Step."
        ),
        subjects=tuple(
            _mcp_subject(
                server.connect_id,
                server.description,
                can_be_called=server.can_be_called,
            )
            for server in listing.mcp_servers
        ),
        subjects_not_listed=listing.mcp_servers_not_listed,
    )


def _mcp_tools_statement(
    context: RunOpeningBriefContext,
) -> RunOpeningBriefStatement | None:
    """The item reserved for the tools of connected MCP servers.

    A server is connected inside the first Step, after that Step's Mailbox was
    fixed, so the admission that lists a server commits the item its tools
    will be stated in. This statement is what the item shows when the first
    Step connects none.
    """

    if not context.facts.capabilities.mcp_servers:
        return None
    return RunOpeningBriefStatement(
        contributor_id=MCP_TOOLS_CONTRIBUTOR_ID,
        statement=_NO_MCP_SERVER_CONNECTED,
    )


def _mcp_subject(connect_id: str, description: str, *, can_be_called: bool) -> str:
    described = f"{connect_id}: {_one_line(description)}" if description else connect_id
    return described if can_be_called else f"{described} (not callable)"


_CONTRIBUTORS: tuple[RunOpeningBriefContributor, ...] = (
    _declared_inputs_statement,
    _workdir_statement,
    _skills_statement,
    _mcp_statement,
    _mcp_tools_statement,
)


def opening_brief_message_ids(command_id: CommandId) -> tuple[MessageId, ...]:
    """The MessageIds one `task.start` reserves for its opening brief.

    One per registered contributor, after the batch's own `task.started` at
    index 0. A first admission uses as many as it has statements.
    """

    return tuple(
        derive_message_id(command_id, index)
        for index in range(1, len(_CONTRIBUTORS) + 1)
    )


def assemble_run_opening_brief(
    *,
    run_id: RunId,
    facts: RunOpeningFacts,
) -> tuple[RunOpeningBrief, ...]:
    """Run every registered contributor over one Task's resolved opening facts.

    One brief per statement, in contributor order, each fitted to one Mailbox
    item on its own. Never empty: the workdir contributor always has a
    statement, so a Task with nothing to list still opens with one.
    """

    context = RunOpeningBriefContext(run_id=run_id, facts=facts)
    return tuple(
        RunOpeningBrief(
            run_id=run_id, statements=fit_opening_brief_statements((statement,))
        )
        for statement in (contributor(context) for contributor in _CONTRIBUTORS)
        if statement is not None
    )


def run_is_first_admission(command: StartRun, state: ContextState) -> bool:
    """Whether this admission is the one that moves the Task out of CREATED.

    The same condition `_reduce_task_started` already uses to distinguish an
    initial start from a `WAITING` resume at the current attempt or a restart
    at the next one, read here rather than defined a second time.
    """

    run = state.run(command.run_id)
    return run.phase is RunPhase.QUEUED and run.attempt is None


def run_opening_brief_messages(
    command: StartRun, state: ContextState
) -> tuple[Message, ...]:
    """Commit opening facts once, then only changed statements on later wakes.

    A continuation of the same execution carries none. A new admission gets
    its facts from the caller and compares them with retained opening facts.
    """

    facts = command.opening_facts
    message_ids = command.opening_brief_message_ids
    if not run_is_first_admission(command, state):
        if facts is not None or message_ids is not None:
            raise ValueError(
                "run_opening_brief_messages: only a first admission carries an "
                f"opening brief; run_id={command.run_id!r} "
                f"run_id={command.run_id!r}"
            )
        return ()
    if facts is None or message_ids is None:
        raise ValueError(
            "run_opening_brief_messages: a first admission requires a "
            f"caller-resolved opening brief; run_id={command.run_id!r}"
        )
    briefs = assemble_run_opening_brief(run_id=command.run_id, facts=facts)
    # A later admission already has durable opening statements to compare.
    # It reports only changed statements and does not relabel existing files
    # or repeat unchanged Skill suggestions at every wake.
    if state.runs and state.runs[0].invocation.run_id != command.run_id:
        earlier = {
            statement.contributor_id: statement
            for frame in state.inbox.frames
            if frame.meta.name == RUN_OPENING_BRIEF
            for brief in (RunOpeningBrief.model_validate(frame.payload),)
            if brief.run_id != command.run_id
            for statement in brief.statements
        }
        briefs = tuple(
            brief
            for brief in briefs
            if earlier.get(brief.statements[0].contributor_id) != brief.statements[0]
        )

    if len(message_ids) < len(briefs):
        raise ValueError(
            "run_opening_brief_messages: a first admission reserves one "
            "MessageId per opening statement; "
            f"run_id={command.run_id!r} statements={len(briefs)} "
            f"message_ids={len(message_ids)}"
        )
    return tuple(
        _task_opening_brief_message(
            message_id=message_id,
            occurred_at=command.occurred_at,
            payload=brief,
        )
        for message_id, brief in zip(message_ids, briefs, strict=False)
    )


def _task_opening_brief_message(
    *,
    message_id: MessageId,
    occurred_at: OccurredAt,
    payload: RunOpeningBrief,
) -> Message:
    """Build one opening message a Task's first admission commits.

    Its authority is `RUNTIME` by resolution --
    `resolve_message_source_authority` answers that for any
    `RuntimeMessageSource` without touching endpoint bindings -- so the
    payload declares no authority field and could not.
    """

    return Message(
        meta=MessageMeta(
            id=message_id,
            name=RUN_OPENING_BRIEF,
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("actor:context:run"),
            ),
            at=occurred_at,
            caused_by=None,
        ),
        data=payload,
    )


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
    "RunOpeningBriefContext",
    "RunOpeningBriefContributor",
    "RunOpeningBriefPresentation",
    "assemble_run_opening_brief",
    "opening_brief_message_ids",
    "run_is_first_admission",
    "run_opening_brief_guide",
    "run_opening_brief_message_definition",
    "run_opening_brief_messages",
]
