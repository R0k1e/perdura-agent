"""What a Run's first start says, and what a later start does not.

Every assertion here goes through the registered `run.start` decision that
mints the opening message, and reads the return value of the registered presentation --
never a source string and never a private helper. The brief exists to be read,
so what it says is asserted on the rendered projection.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import pytest
from helpers.context_definitions import context_commands, context_message_registry
from helpers.context_execution import bind_responsible, read_responsible
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.json import JsonValue
from perdura.abi.notice.message import (
    Message,
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_definition import MessageScope
from perdura.abi.notice.message_transform import (
    AgentViewContext,
    AgentVisibleMessageProjection,
)
from perdura.abi.tool.availability import AgentRole
from perdura.kernel.communication.models import resolve_message_source_authority
from perdura.kernel.config import StepExecutionConfig
from perdura.kernel.context.admission import admit_run
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.context.resolution import ContextLineage, resolve_context
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.agent_prompt_mailbox_fold import mailbox_gist_characters
from perdura.kernel.execution.capability_listing import (
    BoundMcpServer,
    BoundSkill,
    RunBoundCapabilityListing,
)
from perdura.kernel.execution.input_listing import RunInputListing
from perdura.kernel.execution.models import ErrorCategory
from perdura.kernel.execution.opening_brief import (
    RUN_OPENING_BRIEF,
    RunOpeningBriefPresentation,
    opening_brief_message_ids,
    run_opening_brief_guide,
)
from perdura.kernel.execution.opening_facts import RunOpeningFacts
from perdura.kernel.execution.workdir_listing import (
    WorkdirListing,
    WorkdirListingEntry,
)
from perdura.kernel.run.commands import StartRun
from perdura.kernel.run.definitions import START_RUN
from perdura.kernel.run.failure import RunFailure, RunFailureClaimOrigin
from perdura.kernel.run.messages import RUN_STARTED
from perdura.kernel.run.models import RunInvocation
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
    RuntimeComponentId,
)
from perdura.primitive.text import MAILBOX_ITEM_TEXT_CHAR_LIMIT
from pydantic import ValidationError

CONTEXT = ContextId("context-brief")
RUN = RunId("run-brief")

_RUNTIME_SOURCE = RuntimeMessageSource(
    kind=MessageSourceKind.RUNTIME,
    content_authority=MessageAuthority.RUNTIME,
    component_id=RuntimeComponentId("actor:context:run"),
)


def _admitted_state() -> ContextState:
    state = bind_responsible(
        ContextState(
            record=ContextRecord(
                context_id=CONTEXT,
                parent_context_id=None,
                layer=AgentRole.PERSONAL,
                title="Opening brief",
                instructions="Preserve the resolved inputs",
            ),
        )
    )
    lineage = ContextLineage(nodes=(state.record,))
    return admit_run(
        state,
        RunInvocation(
            context_id=CONTEXT,
            run_id=RUN,
            operation_id=OperationId("opening-brief-invocation"),
        ),
        lineage,
        configuration=resolve_context(lineage),
        responsible=read_responsible(state),
        system_recovery_ceiling=3,
    )


def _recovery_state() -> ContextState:
    state = _admitted_state()
    failed = state.run(RUN).model_copy(
        update={
            "phase": RunPhase.FAILED,
            "attempt": 1,
            "error": RunFailure(
                category=ErrorCategory.SANDBOX_FAILED,
                developer=DeveloperDiagnostic(summary="sandbox stopped"),
                agent_sentence="sandbox stopped",
                exit_code=1,
            ),
            "failure_claim_origin": RunFailureClaimOrigin.SYSTEM_TERMINAL,
            "settled_at": OccurredAt(3.0),
        }
    )
    return state.with_execution(failed)


def _entry(path: str) -> WorkdirListingEntry:
    return WorkdirListingEntry(path=path)


def _start(*, facts: RunOpeningFacts | None = None) -> StartRun:
    return StartRun(
        context_id=CONTEXT,
        run_id=RUN,
        message_id=MessageId("started-1"),
        occurred_at=OccurredAt(2.0),
        source=_RUNTIME_SOURCE,
        opening_brief_message_ids=opening_brief_message_ids(CommandId("start-1")),
        opening_facts=RunOpeningFacts() if facts is None else facts,
    )


def _decide_start(
    command: StartRun, state: ContextState | None = None
) -> tuple[Message, ...]:
    definition = next(
        item
        for item in context_commands(
            StepExecutionConfig(runtime_operation_timeout_seconds=5)
        )
        if item.name == START_RUN
    )
    return definition.decision(command, _admitted_state() if state is None else state)


def _briefs(messages: tuple[Message, ...]) -> tuple[Message, ...]:
    return tuple(item for item in messages if item.meta.name == RUN_OPENING_BRIEF)


def _brief(messages: tuple[Message, ...], contributor_id: str = "workdir") -> Message:
    """The one opening item that holds this contributor's statement."""

    holding = tuple(
        item
        for item in _briefs(messages)
        if tuple(statement.contributor_id for statement in item.data.statements)
        == (contributor_id,)
    )
    assert len(holding) == 1
    return holding[0]


def _full_facts() -> RunOpeningFacts:
    return RunOpeningFacts(
        inputs=RunInputListing(input_resource_ids=("res-a",)),
        capabilities=RunBoundCapabilityListing(
            skills=(BoundSkill(name="s"),),
            mcp_servers=(BoundMcpServer(connect_id="m", can_be_called=True),),
        ),
    )


@dataclass(frozen=True)
class _Statement:
    """One contributor's rendered answer, narrowed from the projection."""

    contributor_id: str
    statement: str
    subjects: tuple[str, ...]
    subjects_not_listed: int


def _narrow(rendered: JsonValue) -> _Statement:
    assert isinstance(rendered, dict)
    contributor_id = rendered["contributor_id"]
    statement = rendered["statement"]
    subjects = rendered["subjects"]
    not_listed = rendered["subjects_not_listed"]
    assert isinstance(contributor_id, str)
    assert isinstance(statement, str)
    assert isinstance(subjects, list)
    assert isinstance(not_listed, int)
    narrowed: list[str] = []
    for subject in subjects:
        assert isinstance(subject, str)
        narrowed.append(subject)
    return _Statement(
        contributor_id=contributor_id,
        statement=statement,
        subjects=tuple(narrowed),
        subjects_not_listed=not_listed,
    )


def _rendered_statements(
    projection: AgentVisibleMessageProjection,
) -> tuple[_Statement, ...]:
    statements = projection.data["statements"]
    assert isinstance(statements, list)
    return tuple(_narrow(item) for item in statements)


def _statements(facts: RunOpeningFacts) -> dict[str, _Statement]:
    return {
        item.contributor_id: item
        for message in _briefs(_decide_start(_start(facts=facts)))
        for item in _rendered_statements(
            RunOpeningBriefPresentation()(message, AgentViewContext())
        )
    }


def _declared_inputs(*resource_ids: str) -> _Statement:
    return _statements(
        RunOpeningFacts(inputs=RunInputListing(input_resource_ids=resource_ids))
    )["declared-inputs"]


def test_a_first_admission_commits_one_opening_message_per_statement() -> None:
    """BRIEF-ITEM-001: each contributor's statement is its own Message."""

    messages = _decide_start(_start(facts=_full_facts()))

    assert tuple(item.meta.name for item in messages) == (
        RUN_STARTED,
        *(RUN_OPENING_BRIEF,) * 5,
    )
    briefs = _briefs(messages)
    assert tuple(
        tuple(statement.contributor_id for statement in item.data.statements)
        for item in briefs
    ) == (
        ("declared-inputs",),
        ("workdir",),
        ("skills",),
        ("mcp",),
        ("mcp-tools",),
    )
    assert len({item.meta.id for item in messages}) == len(messages)
    assert {item.data.run_id for item in briefs} == {RUN}


def test_an_admission_listing_a_server_reserves_the_tools_item_after_it() -> None:
    """MCP-TOOLS-ITEM-001: the tools of connected servers have their own Message."""

    facts = RunOpeningFacts(
        capabilities=RunBoundCapabilityListing(
            mcp_servers=(BoundMcpServer(connect_id="m", can_be_called=False),),
        )
    )
    messages = _decide_start(_start(facts=facts))

    briefs = _briefs(messages)
    assert tuple(
        tuple(statement.contributor_id for statement in item.data.statements)
        for item in briefs
    ) == (("workdir",), ("mcp",), ("mcp-tools",))
    assert (
        tuple(item.meta.id for item in briefs)
        == (opening_brief_message_ids(CommandId("start-1"))[: len(briefs)])
    )
    assert len({item.meta.id for item in messages}) == len(messages)


def test_the_reserved_item_is_committed_with_one_statement_and_no_subject() -> None:
    """MCP-TOOLS-ITEM-003: what the item shows when no Handle is bound."""

    reserved = _statements(_full_facts())["mcp-tools"]

    assert reserved.statement
    assert reserved.subjects == ()
    assert reserved.subjects_not_listed == 0


def test_a_task_with_nothing_to_list_opens_with_one_item() -> None:
    messages = _decide_start(_start(facts=RunOpeningFacts()))

    assert tuple(item.meta.name for item in messages) == (
        RUN_STARTED,
        RUN_OPENING_BRIEF,
    )


def test_an_admission_reserving_too_few_message_ids_is_refused() -> None:
    short = _start(facts=_full_facts()).model_copy(
        update={"opening_brief_message_ids": (MessageId("only-one"),)}
    )

    with pytest.raises(ValueError, match="one MessageId per opening statement"):
        _decide_start(short)


def test_the_message_resolves_to_runtime_authority_without_declaring_it() -> None:
    """Authority is a resolution over the source, never a payload field."""

    brief = _brief(_decide_start(_start()))

    assert (
        resolve_message_source_authority(brief.meta.source, ())
        is MessageAuthority.RUNTIME
    )


def test_a_first_admission_with_nothing_resolved_is_refused() -> None:
    """An unresolved brief would state a completeness it never established."""

    unresolved = StartRun(
        context_id=CONTEXT,
        run_id=RUN,
        message_id=MessageId("started-1"),
        occurred_at=OccurredAt(2.0),
        source=_RUNTIME_SOURCE,
    )

    with pytest.raises(ValueError, match="caller-resolved"):
        _decide_start(unresolved)


def test_a_half_resolved_brief_never_reaches_a_decision() -> None:
    """The Command refuses the pair, so no path can mint a brief with no id."""

    with pytest.raises(ValueError, match="caller-resolved"):
        _decide_start(
            StartRun(
                context_id=CONTEXT,
                run_id=RUN,
                message_id=MessageId("started-1"),
                occurred_at=OccurredAt(2.0),
                source=_RUNTIME_SOURCE,
                opening_facts=RunOpeningFacts(),
            )
        )


def test_a_workspace_file_is_stated_by_the_workspace_statement_alone() -> None:
    """INPUT-DECL-002: what the workspace holds declares no input."""

    statements = _statements(
        RunOpeningFacts(workdir=WorkdirListing(entries=(_entry("a.pdf"),)))
    )

    assert set(statements) == {"workdir"}
    assert statements["workdir"].subjects == ("a.pdf",)


def test_a_task_created_without_inputs_carries_no_declared_inputs_statement() -> None:
    """INPUT-DECL-004: neither a workspace nor a mount makes the statement exist."""

    statements = _statements(
        RunOpeningFacts(
            workdir=WorkdirListing(entries=(_entry("a.pdf"),)),
        )
    )

    assert set(statements) == {"workdir"}


def test_a_task_created_with_inputs_states_them_and_no_present_file() -> None:
    """INPUT-DECL-004: the statement reflects the input Resources and nothing else."""

    statements = _statements(
        RunOpeningFacts(
            inputs=RunInputListing(input_resource_ids=("res-a", "res-b")),
            workdir=WorkdirListing(entries=(_entry("a.pdf"),)),
        )
    )

    assert set(statements) == {"declared-inputs", "workdir"}
    assert statements["declared-inputs"].subjects == ()
    assert statements["declared-inputs"].subjects_not_listed == 0
    assert statements["workdir"].subjects == ("a.pdf",)
    assert (
        _declared_inputs("res-a", "res-b").statement
        != _declared_inputs("res-a", "res-b", "res-c").statement
    )


def test_a_recorded_brief_requires_one_contributor_statement() -> None:
    recorded = {
        "run_id": str(RUN),
        "statements": [
            {
                "contributor_id": "declared-inputs",
                "statement": "Recorded sentence.",
                "subjects": ["me.workspace/papers/a.pdf"],
                "subjects_not_listed": 0,
            },
            {
                "contributor_id": "workdir",
                "statement": "Recorded sentence.",
                "subjects": ["input.pdf (declared input)", "notes/"],
                "subjects_not_listed": 1,
            },
        ],
    }
    definition = context_message_registry().resolve_current(RUN_OPENING_BRIEF)

    with pytest.raises(ValidationError) as refused:
        definition.payload.model_validate(recorded)

    assert refused.value.errors()[0]["loc"] == ("statements",)
    assert refused.value.errors()[0]["type"] == "too_long"


def test_an_empty_workdir_still_opens_with_the_message() -> None:
    """The Task must hold the one RUNTIME-authority observation work.create cites."""

    messages = _decide_start(_start(facts=RunOpeningFacts()))
    workdir = _statements(RunOpeningFacts())["workdir"]

    assert RUN_OPENING_BRIEF in tuple(item.meta.name for item in messages)
    assert workdir.subjects == ()


def test_the_workdir_is_listed_as_its_entries_paths() -> None:
    """INPUT-DECL-001: a top-level file and a nested file are both a path."""

    entries = (_entry("input.pdf"), _entry("notes/"), _entry("notes/a.md"))

    workdir = _statements(
        RunOpeningFacts(workdir=WorkdirListing(entries=entries, entries_not_listed=3))
    )["workdir"]

    assert workdir.subjects == tuple(entry.path for entry in entries)
    assert workdir.subjects_not_listed == 3


def test_a_truncated_walk_is_not_rendered_as_a_complete_one() -> None:
    def _workdir(*, truncated: bool) -> _Statement:
        return _statements(
            RunOpeningFacts(
                workdir=WorkdirListing(entries=(_entry("a"),), truncated=truncated)
            )
        )["workdir"]

    assert _workdir(truncated=True).subjects == _workdir(truncated=False).subjects
    assert _workdir(truncated=True).statement != _workdir(truncated=False).statement


def test_the_effective_skills_are_listed_by_name_and_description() -> None:
    skills = _statements(
        RunOpeningFacts(
            capabilities=RunBoundCapabilityListing(
                skills=(
                    BoundSkill(name="llm-wiki", description="Keep a wiki.\nOne line."),
                    BoundSkill(name="bare"),
                ),
                skills_not_listed=2,
            )
        )
    )["skills"]

    assert skills.subjects == ("llm-wiki: Keep a wiki. One line.", "bare")
    assert skills.subjects_not_listed == 2


def test_the_effective_mcp_servers_say_whether_they_can_be_called() -> None:
    servers = _statements(
        RunOpeningFacts(
            capabilities=RunBoundCapabilityListing(
                mcp_servers=(
                    BoundMcpServer(
                        connect_id="notes", description="Notes.", can_be_called=True
                    ),
                    BoundMcpServer(connect_id="crm", can_be_called=False),
                ),
            )
        )
    )["mcp"]

    assert servers.subjects == ("notes: Notes.", "crm (not callable)")


def test_a_run_with_no_skill_and_no_mcp_server_carries_neither_statement() -> None:
    statements = _statements(RunOpeningFacts())

    assert set(statements) == {"workdir"}


def test_the_statements_come_in_a_fixed_order() -> None:
    statements = _statements(_full_facts())

    assert tuple(statements) == (
        "declared-inputs",
        "workdir",
        "skills",
        "mcp",
        "mcp-tools",
    )


def test_the_guide_accompanies_the_brief_once() -> None:
    """BRIEF-ITEM-003: the guide rides one item, not every item."""

    briefs = _briefs(_decide_start(_start(facts=_full_facts())))
    guides = {
        item.data.statements[0].contributor_id: run_opening_brief_guide(
            item, AgentViewContext()
        )
        for item in briefs
    }

    assert len(guides) == 5
    assert [contributor for contributor, guide in guides.items() if guide] == ["skills"]


def test_run_admission_stays_queued_until_the_start_decision() -> None:
    """Admission records identity; the first start decision mints its brief."""

    admitted = _admitted_state()

    assert admitted.run(RUN).phase is RunPhase.QUEUED
    assert admitted.run(RUN).started_at is None
    assert RUN_OPENING_BRIEF in tuple(
        item.meta.name for item in _decide_start(_start(), admitted)
    )


def test_a_fresh_recovery_execution_commits_its_own_opening_brief() -> None:
    failed = _recovery_state()
    replacement = RunId("recovery")
    lineage = ContextLineage(nodes=(failed.record,))
    admitted = admit_run(
        failed,
        RunInvocation(
            context_id=CONTEXT,
            run_id=replacement,
            operation_id=OperationId("recovery"),
            recovery_of=RUN,
        ),
        lineage,
        configuration=resolve_context(lineage),
        responsible=read_responsible(failed),
        system_recovery_ceiling=3,
    )
    command = _start().model_copy(update={"run_id": replacement})
    started = _decide_start(command, admitted)
    assert started[0].meta.name == RUN_STARTED
    assert {item.data.run_id for item in _briefs(started)} == {replacement}
    assert admitted.run(RUN) == failed.run(RUN)


def test_the_brief_is_registered_at_context_scope() -> None:
    definition = context_message_registry().resolve_current(RUN_OPENING_BRIEF)

    assert definition.scope is MessageScope.CONTEXT


def test_a_full_listing_of_long_paths_still_fits_one_mailbox_item() -> None:
    """AUTHORED-002: an item names what it shows whole and counts the rest."""

    paths = tuple(f"dir-{index:02d}/" + "p" * 140 for index in range(72))
    facts = RunOpeningFacts(
        workdir=WorkdirListing(
            entries=tuple(WorkdirListingEntry(path=path) for path in paths),
            entries_not_listed=5,
        )
    )
    message = _brief(_decide_start(_start(facts=facts)))
    projection = RunOpeningBriefPresentation()(message, AgentViewContext())

    (workdir,) = _rendered_statements(projection)

    assert mailbox_gist_characters(projection.data) <= MAILBOX_ITEM_TEXT_CHAR_LIMIT
    assert workdir.subjects == paths[: len(workdir.subjects)]
    assert 0 < len(workdir.subjects) < len(paths)
    assert workdir.subjects_not_listed == 5 + len(paths) - len(workdir.subjects)


def test_a_long_listing_takes_nothing_from_another_statement() -> None:
    """BRIEF-ITEM-002: each item is bounded on its own."""

    skills = tuple(
        BoundSkill(name=f"skill-{index:02d}", description="d" * 120)
        for index in range(24)
    )
    paths = tuple(f"dir-{index:02d}/" + "p" * 140 for index in range(72))
    statements = _statements(
        RunOpeningFacts(
            workdir=WorkdirListing(
                entries=tuple(WorkdirListingEntry(path=path) for path in paths)
            ),
            capabilities=RunBoundCapabilityListing(skills=skills),
        )
    )

    assert len(statements["skills"].subjects) == len(skills)
    assert statements["skills"].subjects_not_listed == 0
    assert statements["workdir"].subjects_not_listed > 0


@pytest.mark.parametrize("count", [1, 200])
def test_declared_input_projection_lists_paths_and_counts_every_omission(
    count: int,
) -> None:
    ids = tuple(f"resource-{index}" for index in range(count))
    facts = RunOpeningFacts(inputs=RunInputListing(input_resource_ids=ids))
    briefs = _briefs(_decide_start(_start(facts=facts)))
    projection = RunOpeningBriefPresentation()(briefs[0], AgentViewContext())
    attachments = projection.data["attachments"]
    assert isinstance(attachments, list)
    (statement,) = _rendered_statements(projection)
    assert len(attachments) + statement.subjects_not_listed == count
    assert mailbox_gist_characters(projection.data) <= MAILBOX_ITEM_TEXT_CHAR_LIMIT
    for attachment in attachments:
        assert isinstance(attachment, dict)
        path = attachment["path"]
        assert isinstance(path, str)
        assert not Path(path).is_absolute()
        assert Path(path).parts[0] == "attachments"
    assert statement.subjects == ()
