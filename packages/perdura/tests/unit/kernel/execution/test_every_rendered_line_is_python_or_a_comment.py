"""The two guards over a fully assembled Agent request.

RENDER-GRAMMAR-001 is a property of every rendered line, so its guard is a
classifier run over one real assembled snapshot rather than a per-section
string comparison. IDENTIFIER-POLICY-001 is an absence stated as a relation
between two named observations: the identifiers the fixture holds against
the ones the rendering prints.
"""

from __future__ import annotations

import ast
import re

from helpers.long_context_history import long_context
from helpers.python_values import python_value_ref
from perdura.abi.execution.driver_spec import LlmDriverSpec
from perdura.abi.notice.agent_context import (
    AgentContext,
    AgentDataPlane,
    AgentDataPlaneContext,
    AgentDataPlaneContribution,
    AgentDataPlaneFilesystem,
    AgentDataPlaneFunction,
    AgentDataPlaneHandleObservation,
    AgentDataPlaneNamespaceObservation,
    AgentDataPlaneSectionKind,
    AgentDataPlaneSkill,
    AgentDataPlaneVariable,
    AgentPromptWindowPolicy,
    TimezonePolicy,
)
from perdura.abi.notice.message import MessageAuthority
from perdura.abi.notice.message_transform import (
    AgentVisibleMessage,
    AgentVisibleMessageMemoryHit,
    AgentVisibleMessageMeta,
)
from perdura.abi.notice.retained_turn_window import RetainedTurnWindowMode
from perdura.abi.tool.handle_status import ReferenceState
from perdura.abi.tool.specification import HandleLifecycleKind, HandleStateResult
from perdura.kernel.execution.agent_projection import load_agent_definition
from perdura.kernel.execution.agent_prompt import (
    AgentPromptSnapshot,
    render_agent_prompt,
)
from perdura.kernel.run.models import RunRecord
from perdura.primitive.identities import (
    MessageId,
    OccurredAt,
    RuntimeComponentId,
    StepSeq,
)

# Every identifier value the fixture below holds. The rendering must print
# none of them; each is reachable from Agent code through the structured
# projection, and each has a better rendered address -- a coordinate, a
# public name, or a Step (IDENTIFIER-POLICY-001/002/003).
_FIXTURE_IDENTIFIERS = frozenset(
    {
        "run-0",
        "long-context",
        "msg-grammar-0001",
        "msg-grammar-0002",
        "work-grammar-0001",
        "step-grammar-0001",
        "operation-grammar-0001",
    }
)

# The section kinds whose body is verbatim text from a declared source. Form 3
# of the grammar: the section is introduced by a comment naming its source (or,
# for a contributed section, by its own declared title), and the text under it
# is that source's own, which this repository does not rewrite.
_VERBATIM_SECTION_KINDS = frozenset(
    {
        AgentDataPlaneSectionKind.INSTRUCTIONS.value,
        AgentDataPlaneSectionKind.MEMORY_INDEX.value,
        AgentDataPlaneSectionKind.CODE_HISTORY.value,
    }
)

# `name = <text>` marks a bounded excerpt rather than a value
# (observation_render._excerpt). Angle brackets are not a Python value by
# construction, which is what makes them readable as "not the value".
_EXCERPT_VALUE = re.compile(r"^(?P<target>.+?) = <.*>$")
_SECTION_HEADING = re.compile(r"^\[[^\[\]]+\]( Step=\d+)?$")
# `name(params) -> Return` with an optional trailing comment: a rendered
# callable contract, in the notation Python declares one with.
_CALLABLE_SIGNATURE = re.compile(r"^(await )?[A-Za-z_][A-Za-z0-9_.]*\(.*\)( -> .+)?$")
# The renderer separates a trailing comment from its line with two spaces.
_TRAILING_COMMENT = re.compile(r"  #.*$")


def _run() -> RunRecord:
    run = long_context(
        runs=1,
        steps_per_run=1,
        messages_per_run=0,
    ).state.runs[-1]
    return run.model_copy(
        update={
            "invocation": run.invocation.model_copy(
                update={
                    "name": "Grammar Run",
                    "arguments_excerpt": "{'since': '2026-09-04'}",
                    "return_contract": python_value_ref("grammar-run", "return"),
                }
            ),
            "driver": LlmDriverSpec(
                model_id="provider/model",
                description="Prove every rendered line satisfies the grammar.",
            ),
        }
    )


def _visible(
    message_id: str,
    *,
    reply_to: str | None,
    memory: bool,
) -> AgentVisibleMessage:
    return AgentVisibleMessage(
        meta=AgentVisibleMessageMeta(
            message_id=MessageId(message_id),
            name="communication.message_posted",
            source={
                "kind": "runtime",
                "component_id": RuntimeComponentId("test:grammar"),
                "content_authority": "runtime",
            },
            authority=MessageAuthority.RUNTIME,
            at="2026-09-05T21:14:03+08:00",
            reply_to=None if reply_to is None else MessageId(reply_to),
            caused_by=MessageId("operation-grammar-0001"),
        ),
        data={
            "content": {"kind": "text", "text": "把摘要发到运维频道"},
            "attachments": [],
            "parent_preview": None,
        },
        guide=("Reply through this item's own Handle.",),
        memory=(
            (
                AgentVisibleMessageMemoryHit(
                    context_id=_run().invocation.context_id,
                    path="work/projects/perdura/digest",
                    title="The ops digest is posted daily",
                    excerpt="A digest that misses a day is reported, not skipped.",
                    score=0.81,
                    tags=("ops", "digest"),
                ),
            )
            if memory
            else ()
        ),
    )


def _data_plane() -> AgentDataPlane:
    return AgentDataPlane(
        context=_context_plane(),
        filesystem=AgentDataPlaneFilesystem(
            user_root="/instance/job/task/workdir",
            workdir="/instance/job/task/workdir",
            shared="/instance/job/shared",
        ),
        contributions=(
            AgentDataPlaneContribution(
                kind=AgentDataPlaneSectionKind.INSTRUCTIONS,
                title="Instructions",
                owner="perdura.host",
                body="Always answer in the channel's language.",
                source="context:AGENTS.md",
                scope="context",
            ),
            AgentDataPlaneContribution(
                kind=AgentDataPlaneSectionKind.MEMORY_INDEX,
                title="Memory Index",
                owner="perdura.host",
                body="ops\n  digest  1\n\nwork/projects/perdura/digest",
            ),
        ),
        skills=(
            AgentDataPlaneSkill(
                name="digest-authoring",
                content="---\nname: digest-authoring\n---\nWrite it up.",
                source="skills/digest-authoring/SKILL.md",
            ),
        ),
        code_history=(
            "# Step 7  completed  | Agent-authored: fetched the traffic\n"
            "rows = await ops.read()"
        ),
        timezone_policy=TimezonePolicy(user_timezone="Asia/Shanghai"),
    )


def _namespace() -> AgentDataPlaneNamespaceObservation:
    return AgentDataPlaneNamespaceObservation(
        functions=(
            AgentDataPlaneFunction(
                public_path="parse_rows",
                signature="(raw: str) -> list[dict]",
                documentation_summary="Parse the raw ops rows.",
                is_coroutine=False,
                created_step_id="step-grammar-0001",
                last_modified_step_id="step-grammar-0001",
            ),
        ),
        handles=(
            AgentDataPlaneHandleObservation(
                public_path="digest_work",
                handle_type="WorkItemHandle",
                lifecycle_kind=HandleLifecycleKind.DURABLE_CONTROL,
                state=HandleStateResult(
                    kind="work_item",
                    identity={"work_item_id": "work-grammar-0001"},
                    reference=ReferenceState.PRESENT,
                    summary="work_item handle is present",
                    details={
                        "phase": "ready",
                        "availability": "blocked",
                        "goal": "Publish the digest",
                        "wait": "deadline due_at=2026-09-06T09:00:00+08:00",
                        "blocked_by": "Collect the traffic",
                        "blocked_by_count": 1,
                    },
                ),
            ),
        ),
        variables=(
            AgentDataPlaneVariable(
                public_path="rows",
                value_type="list",
                bounded_value_excerpt="[{'id': 1}]",
                estimated_bytes=64,
            ),
            AgentDataPlaneVariable(
                public_path="report_text",
                value_type="str",
                bounded_value_excerpt="<'the digest so f…>",
                estimated_bytes=4_000_000,
            ),
        ),
        variable_memory_total_bytes=4_000_064,
    )


def _snapshot() -> AgentPromptSnapshot:
    context = AgentContext(
        definition=load_agent_definition(step_compute_seconds=60.0),
        data_plane=_data_plane(),
        visible_messages=(
            _visible("msg-grammar-0001", reply_to=None, memory=False),
            _visible("msg-grammar-0002", reply_to="msg-grammar-0001", memory=True),
        ),
    )
    return render_agent_prompt(
        run_started_at=OccurredAt(100.0),
        context=context,
        run=_run(),
        step_index=StepSeq(8),
        prior_turns=(),
        window_policy=AgentPromptWindowPolicy(
            observation_window=10,
            code_context_keep_steps=1,
            retained_turn_window_mode=RetainedTurnWindowMode.BOUNDED,
            replay_retained_calls=False,
        ),
        namespace=_namespace(),
    )


# A comment that introduces a run of verbatim text rather than standing on its
# own: form 3 of the grammar, inside a mailbox item. The run ends at the blank
# line separating one item from the next.
_VERBATIM_INTRODUCERS = frozenset({"# guide", "# memory"})


def _composed_lines(snapshot: AgentPromptSnapshot) -> tuple[str, ...]:
    """Every rendered line the runtime itself composed.

    A section whose body is a declared source's own text is form 3 of the
    grammar: one comment names where it came from, and the text under it is
    that source's, not this renderer's. Those bodies are excluded here for
    the same reason the grammar admits them -- nothing in this repository
    rewrites a file the operator wrote.
    """

    lines: list[str] = []
    for section in snapshot.data_plane_sections:
        kind = str(section.kind)
        if kind in _VERBATIM_SECTION_KINDS:
            continue
        lines.extend(section.body.splitlines())
    lines.extend(snapshot.current_mailbox_content.splitlines())
    return tuple(lines)


def _parses_as_one_statement(source: str) -> bool:
    try:
        tree = compile(
            source,
            "<rendered>",
            "exec",
            ast.PyCF_ONLY_AST | ast.PyCF_ALLOW_TOP_LEVEL_AWAIT,
        )
    except SyntaxError:
        return False
    body = getattr(tree, "body", ())
    return len(body) == 1 and isinstance(
        body[0], ast.Assign | ast.AnnAssign | ast.Expr | ast.FunctionDef
    )


def _is_python_form(line: str) -> bool:
    """Whether one line is a Python assignment, call, or declaration form.

    Two normalizations, each for a notation this repository already owns. A
    right side wrapped in angle brackets is the excerpt marker rather than a
    value (observation_render._excerpt), so it is read as one. A rendered
    callable line is its own call contract in the notation Python declares
    one with, which is how the capability catalog is read.
    Neither invents a form: both hand the same parser the statement the line
    abbreviates.
    """

    if _parses_as_one_statement(line):
        return True
    code = _TRAILING_COMMENT.sub("", line).rstrip()
    excerpt = _EXCERPT_VALUE.sub(r"\g<target> = None", code)
    if excerpt != code and _parses_as_one_statement(excerpt):
        return True
    if _CALLABLE_SIGNATURE.match(code.strip()) and _parses_as_one_statement(
        f"def {code.strip()}: ..."
    ):
        return True
    return _parses_as_one_statement(code)


def _grammar_forms(lines: tuple[str, ...]) -> tuple[tuple[str, str], ...]:
    """Classify each rendered line into one of the grammar's three forms.

    A blank line and a `[Name]` heading are structure rather than content and
    carry no form. A comment naming a source opens a verbatim run (form 3)
    that ends at the next blank line; everything else must be a comment (form
    2) or a Python assignment, call, or declaration form (form 1).
    """

    classified: list[tuple[str, str]] = []
    verbatim = False
    for line in lines:
        stripped = line.strip()
        if not stripped:
            verbatim = False
            classified.append((line, "blank"))
            continue
        if verbatim:
            classified.append((line, "verbatim"))
            continue
        if _SECTION_HEADING.match(stripped):
            classified.append((line, "heading"))
            continue
        if stripped in _VERBATIM_INTRODUCERS:
            verbatim = True
            classified.append((line, "comment"))
            continue
        if stripped.startswith("#"):
            classified.append((line, "comment"))
            continue
        classified.append((line, "python" if _is_python_form(line) else "unclassified"))
    return tuple(classified)


def test_every_composed_rendered_line_is_python_or_a_comment() -> None:
    """RENDER-GRAMMAR-001 over one fully assembled real request."""

    snapshot = _snapshot()

    unclassified = tuple(
        line
        for line, form in _grammar_forms(_composed_lines(snapshot))
        if form == "unclassified"
    )

    assert unclassified == ()


def test_every_composed_section_renders_at_least_one_line() -> None:
    """A sanity floor on the fixture: if a section stopped rendering, the
    grammar assertion above would pass over text that no longer exists."""

    snapshot = _snapshot()
    kinds = {str(section.kind) for section in snapshot.data_plane_sections}

    assert kinds >= {
        AgentDataPlaneSectionKind.CONTEXT.value,
        AgentDataPlaneSectionKind.INSTRUCTIONS.value,
        AgentDataPlaneSectionKind.MEMORY_INDEX.value,
        AgentDataPlaneSectionKind.CODE_HISTORY.value,
        AgentDataPlaneSectionKind.HANDLES.value,
        AgentDataPlaneSectionKind.FUNCTIONS.value,
        AgentDataPlaneSectionKind.VARIABLES.value,
    }
    assert len(_composed_lines(snapshot)) > 20


def _rendered_identifiers(text: str) -> frozenset[str]:
    """Every fixture identifier this text states."""

    return frozenset(
        identifier for identifier in _FIXTURE_IDENTIFIERS if identifier in text
    )


def test_runtime_identifiers_stay_in_records_and_coordinates() -> None:
    """The Agent uses held Handles and mailbox coordinates for recorded objects."""

    snapshot = _snapshot()
    rendered = "\n".join(_composed_lines(snapshot))
    recorded = snapshot.current_visible_messages

    assert recorded is not None
    held = frozenset(str(message.meta.message_id) for message in recorded)

    assert held == {"msg-grammar-0001", "msg-grammar-0002"}
    assert recorded[1].memory[0].context_id == _run().invocation.context_id
    assert _rendered_identifiers(rendered) == frozenset()


def test_a_reply_renders_as_the_coordinate_of_the_item_it_answers() -> None:
    """IDENTIFIER-POLICY-002: the second item answers the first, and the
    address it states is the expression that reads the first."""

    snapshot = _snapshot()

    assert "reply_to=me.mailbox[8][0]" in snapshot.current_mailbox_content


def test_me_filesystem_assignments_are_excerpts_not_fixture_host_paths() -> None:
    """ME-PATHS-001 over the grammar fixture's Host capability roots."""

    snapshot = _snapshot()
    me_section = snapshot.data_plane_content.split("[Me]\n")[1].split("\n\n")[0]
    fixture_host_roots = (
        "/instance/job/task/workdir",
        "/instance/job/task/workdir/.perdura",
        "/instance/job/shared",
        "/instance/mounts/repo",
    )
    disclosed_host_roots = {root for root in fixture_host_roots if root in me_section}

    assert disclosed_host_roots == set()


def _context_plane() -> AgentDataPlaneContext:
    record = long_context(
        runs=1,
        steps_per_run=1,
        messages_per_run=0,
    ).state.record
    return AgentDataPlaneContext(
        context_id=record.context_id, instructions=record.instructions
    )
