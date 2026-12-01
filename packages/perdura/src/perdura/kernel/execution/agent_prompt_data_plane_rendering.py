"""Data Plane section rendering, split from ``agent_prompt_rendering.py``.

The Mailbox item family stays in ``agent_prompt_rendering.py``
and the Data Plane section family -- rendering the live namespace as `me`
bindings and structured sections -- moves here. Both are re-exported from
``agent_prompt_rendering`` unchanged, so no existing importer needed to
change its import path.
"""

from __future__ import annotations

from perdura.abi.context_observation import (
    ContextSubscriptionObservation,
    subscription_line,
)
from perdura.abi.execution.reference_input import StepReferenceAvailable
from perdura.abi.notice.agent_context import (
    AgentDataPlane,
    AgentDataPlaneContribution,
    AgentDataPlaneNamespaceObservation,
    AgentDataPlaneNamespaceRecovery,
    AgentDataPlaneSection,
    AgentDataPlaneSectionKind,
    AgentDataPlaneSectionKindValue,
    AgentInterruptedCall,
    AgentInterruptedCallOutcome,
    SectionPlacement,
    TranscriptPresentation,
)
from perdura.abi.plugin.data_plane import DataPlaneContentRoot
from perdura.abi.plugin.events import (
    FileEventSource,
    FilesystemWatchSource,
)
from perdura.kernel.execution.agent_prompt_instruction_entries import (
    InstructionEntry,
    declared_instruction_entry,
    render_instruction_entries,
    skill_instruction_entry,
)
from perdura.kernel.execution.agent_prompt_namespace_rendering import (
    handle_container_tallies,
    python_literal,
    render_functions_section,
    render_handles_section,
    render_variables_section,
)
from perdura.kernel.execution.agent_prompt_sections import me_binding, section_notation
from perdura.kernel.execution.invocation_boundary import InvocationBoundary
from perdura.kernel.execution.transcript_presentation import present_sections
from perdura.kernel.run.models import RunRecord
from perdura.primitive.identities import OccurredAt
from pydantic import JsonValue, TypeAdapter, ValidationError


def render_data_plane_sections(
    sections: tuple[AgentDataPlaneSection, ...],
    *,
    describe: bool = True,
) -> str:
    """Render ordered structured Data Plane sections for the Provider."""

    return "\n\n".join(
        f"[{section.title}]\n"
        + (f"# {section_notation(section)}\n" if describe else "")
        + section.body
        for section in sections
    )


def build_data_plane_sections(
    *,
    plane: AgentDataPlane,
    run: RunRecord,
    namespace: AgentDataPlaneNamespaceObservation,
    run_started_at: OccurredAt,
    namespace_recovery: AgentDataPlaneNamespaceRecovery | None = None,
    invocation: InvocationBoundary | None = None,
    presentation: TranscriptPresentation = TranscriptPresentation.STATE_PROJECTING,
) -> tuple[AgentDataPlaneSection, ...]:
    """Render the Data Plane as the Agent's live namespace: each entry's label is
    its code access path, and the notation matches the entry's nature (namespace
    names, records, or text) rather than a uniform JSON dump.

    The tuple is ordered definition sections first (Me, Code History), state
    sections after (Instructions leading them), which is the one ordering both
    provider-message branches lay out. Placement is stamped here because this is
    where a section is made; nothing downstream re-derives it from a kind.

    Me carries the creation signature and current bindings. Model changes
    and actual namespace loss are state facts; input provenance stays with
    the Mailbox item that carries it. ``presentation`` admits sections by
    kind after they are built, and an ordinary recovery omits the name
    inventory while the lines are still typed facts. One producer still owns
    the order.
    """

    definition: list[AgentDataPlaneSection] = []
    state: list[AgentDataPlaneSection] = []

    def append(
        kind: AgentDataPlaneSectionKindValue,
        title: str,
        body: str,
        placement: SectionPlacement,
    ) -> None:
        target = definition if placement is SectionPlacement.DEFINITION else state
        target.append(
            AgentDataPlaneSection(
                kind=kind, title=title, body=body, placement=placement
            )
        )

    append(
        AgentDataPlaneSectionKind.CONTEXT,
        "Me",
        _render_me_section(plane),
        SectionPlacement.DEFINITION,
    )
    # Instructions is a state section, the first of the state segment: a Skill
    # activated or an entry contributed on a Step must reach the next Step, and
    # the definition segment is frozen between jumps. Declared AGENTS.md content
    # precedes activated Skill bodies: the first is standing instruction for
    # every Task in its scope, the second is a procedure activated for this one,
    # and a reader meets the frame before the procedure. Each entry is one
    # comment naming its source followed by that source's text verbatim
    # (`agent_prompt_instruction_entries`); the attributes the bracketed header
    # used to carry were constants nothing acted on.
    declared_entries: list[InstructionEntry] = []
    remaining_contributions: list[AgentDataPlaneContribution] = []
    for contribution in plane.contributions:
        kind = (
            contribution.kind.value
            if isinstance(contribution.kind, AgentDataPlaneSectionKind)
            else contribution.kind
        )
        if kind == AgentDataPlaneSectionKind.INSTRUCTIONS.value:
            declared_entries.append(
                declared_instruction_entry(
                    source=contribution.source, body=contribution.body
                )
            )
        else:
            remaining_contributions.append(contribution)
    instruction_entries = (
        *declared_entries,
        *(
            skill_instruction_entry(name=item.name, content=item.content)
            for item in plane.skills
        ),
    )
    if instruction_entries:
        append(
            AgentDataPlaneSectionKind.INSTRUCTIONS,
            "Instructions",
            render_instruction_entries(instruction_entries),
            SectionPlacement.STATE,
        )
    if plane.active_subscriptions:
        append(
            AgentDataPlaneSectionKind.SUBSCRIPTIONS,
            "Subscriptions",
            "\n".join(
                _subscription_line(row, plane, namespace)
                for row in plane.active_subscriptions
            ),
            SectionPlacement.STATE,
        )
    append(
        "goal_state",
        "Goal",
        f"# status: {plane.context.goal_status.value}",
        SectionPlacement.STATE,
    )
    if (
        invocation is not None
        and invocation.model is not None
        and invocation.previous_model is not None
    ):
        append(
            "model_change",
            "Model Change",
            f"# model: {invocation.previous_model} → {invocation.model}",
            SectionPlacement.STATE,
        )
    for contribution in remaining_contributions:
        if contribution.kind == "execution_boundary":
            continue
        # A section title is a name, not an attribution: the contribution's
        # owner is a registration fact answered by the Plugin detail page,
        # not composed into what the Agent reads as the section's heading.
        append(
            contribution.kind,
            contribution.title,
            contribution.body,
            contribution.placement,
        )
    # What the Agent's own conversation prefix was replaced by, on a run that
    # summarizes the transcript instead of indexing Code History. It sits
    # exactly where the turns it replaced sat: at the head of the first user
    # message, ahead of the turns that survived.
    if plane.compacted_transcript:
        append(
            AgentDataPlaneSectionKind.COMPACTED_TRANSCRIPT,
            "Compacted Transcript",
            plane.compacted_transcript,
            SectionPlacement.DEFINITION,
        )
    # Code History grows only by appending, so every rendering of it is a
    # byte-identical prefix of the next: it is a definition section, and the
    # extended cache boundary that ends after it depends on it being one.
    if plane.code_history:
        append(
            AgentDataPlaneSectionKind.CODE_HISTORY,
            "Code History",
            plane.code_history,
            SectionPlacement.DEFINITION,
        )
    if namespace.handles:
        append(
            AgentDataPlaneSectionKind.HANDLES,
            "Handles",
            render_handles_section(
                namespace.handles,
                flat_handle_container_public_paths=(
                    namespace.flat_handle_container_public_paths
                ),
                container_tallies=handle_container_tallies(
                    namespace.handles,
                    namespace.flat_handle_container_public_paths,
                ),
            ),
            SectionPlacement.STATE,
        )
    if namespace.functions:
        append(
            AgentDataPlaneSectionKind.FUNCTIONS,
            "Functions",
            render_functions_section(namespace.functions),
            SectionPlacement.STATE,
        )
    variables = render_variables_section(namespace)
    if variables:
        append(
            AgentDataPlaneSectionKind.VARIABLES,
            "Variables",
            variables,
            SectionPlacement.STATE,
        )
    if namespace_recovery is not None:
        include_inventory = presentation is TranscriptPresentation.STATE_PROJECTING
        recovery_body = render_namespace_recovery_section(
            namespace_recovery,
            include_inventory=include_inventory,
        )
        # A projecting recovery that states nothing still reaches section
        # validation, as it did when every fact was rendered. An ordinary
        # recovery whose only fact was the name inventory is omitted.
        if include_inventory or recovery_body:
            append(
                AgentDataPlaneSectionKind.NAMESPACE_RECOVERY,
                "Namespace Recovery",
                recovery_body,
                SectionPlacement.STATE,
            )
    return present_sections((*definition, *state), presentation)


def render_namespace_recovery_section(
    recovery: AgentDataPlaneNamespaceRecovery,
    *,
    include_inventory: bool = True,
) -> str:
    """State the restore facts selected before any line is joined.

    One comment line per typed fact. ``include_inventory`` adds the names the
    restore did not bind. Callers that keep the projecting presentation leave
    it on, which is what an existing full-mode line list is. An ordinary
    transcript passes false and still keeps the source and expected Step, an
    unsaved interrupted Step, effect uncertainty, a replaced environment, and
    a handle outcome that was not reconciled.
    """

    return "\n".join(
        _namespace_recovery_lines(recovery, include_inventory=include_inventory)
    )


def _namespace_recovery_lines(
    recovery: AgentDataPlaneNamespaceRecovery,
    *,
    include_inventory: bool,
) -> list[str]:
    lines: list[str] = []
    if recovery.source_step_index is not None:
        lines.append(
            f"# Restored names saved after Step {int(recovery.source_step_index)}."
        )
        if (
            recovery.expected_step_index is not None
            and recovery.expected_step_index > recovery.source_step_index
        ):
            lines.append(
                f"# Changes from Step {int(recovery.source_step_index) + 1} through Step {int(recovery.expected_step_index)} were lost."
            )
    elif recovery.unrestored is not None:
        lines.append("# No saved Python names could be restored.")
    elif recovery.interrupted_step_unsaved:
        lines.append("# No saved user namespace exists.")
    if recovery.interrupted_step_unsaved:
        lines.append("# Memory changes from the interrupted Step were not retained.")
        lines.append("# Side effects and committed operations may remain.")
        lines.extend(_interrupted_call_lines(recovery.interrupted_calls))
    if recovery.environment_replaced:
        lines.append("# The Python environment was rebuilt.")
    lost = recovery.lost_value_graph
    lost_names = tuple(
        dict.fromkeys(
            (
                *recovery.omitted_names,
                *(
                    (item.public_path for item in lost.observation.variables)
                    if lost is not None
                    else ()
                ),
            )
        )
    )
    if include_inventory and lost_names:
        lines.append(f"# Names not restored: {', '.join(lost_names)}.")
    for entry in recovery.handles:
        if entry.outcome.value == "reconciled":
            continue
        lines.append(f"# {entry.public_path} ({entry.handle_type}): {entry.detail}")
    return lines


_MAX_INTERRUPTED_CALL_LINES = 20


def _interrupted_call_lines(
    calls: tuple[AgentInterruptedCall, ...],
) -> list[str]:
    """One line per call in issue order; past the bound, successes collapse."""

    shown = calls
    collapsed = 0
    if len(calls) > _MAX_INTERRUPTED_CALL_LINES:
        shown = tuple(
            call
            for call in calls
            if call.outcome is not AgentInterruptedCallOutcome.SUCCEEDED
        )[:_MAX_INTERRUPTED_CALL_LINES]
        collapsed = len(calls) - len(shown)
    lines = [f"# {call.call} → {call.outcome.value}" for call in shown]
    if collapsed:
        lines.append(f"# {collapsed} more calls succeeded.")
    return lines


def _arguments_literal(excerpt: str) -> str:
    try:
        value = TypeAdapter(JsonValue).validate_json(excerpt)
    except ValidationError:
        return excerpt
    return python_literal(value)


def _render_me_section(plane: AgentDataPlane) -> str:
    """Render each available Me binding with its registered meaning.

    Directory values use the Agent's symbolic roots. Creation arguments and
    return shape remain here; changes to these frozen lines travel as state
    deltas until the definition is rebuilt.
    """

    lines = [
        me_binding("me.goal", python_literal(plane.context.goal)),
    ]
    filesystem = plane.filesystem
    if filesystem.workdir:
        lines.append(me_binding("me.workspace", "<workspace directory and cwd>"))
    if filesystem.shared:
        lines.append(me_binding("me.agentdir", "<Agent scratch directory>"))
    if filesystem.user_root and filesystem.user_root != filesystem.workdir:
        lines.append(me_binding("me.userdir", "<Personal user directory>"))
    elif filesystem.user_root:
        lines.append("# me.userdir is me.workspace.")
    if plane.context.arguments_excerpt is not None:
        lines.append(
            me_binding(
                "me.context.args", _arguments_literal(plane.context.arguments_excerpt)
            )
        )
    if plane.context.return_shape_excerpt is not None:
        lines.append(
            me_binding("me.context.returns", plane.context.return_shape_excerpt)
        )
    for reference in plane.context.reference_inputs:
        if isinstance(reference, StepReferenceAvailable):
            lines.append(
                f"# input {python_literal(reference.label)}: me.agentdir / {python_literal(reference.relative_path)}"
            )
        else:
            lines.append(
                f"# input {python_literal(reference.label)}: {reference.kind.value}"
            )
    for contribution in plane.contributions:
        if contribution.kind == "execution_boundary":
            lines.append(contribution.body)
    policy = plane.timezone_policy
    if policy.user_timezone is not None:
        lines.append(
            me_binding(
                "me.settings.user_timezone", python_literal(policy.user_timezone)
            )
        )
    return "\n".join(lines)


def _subscription_line(
    row: ContextSubscriptionObservation,
    plane: AgentDataPlane,
    namespace: AgentDataPlaneNamespaceObservation,
) -> str:
    names = [
        handle.public_path
        for handle in namespace.handles
        if handle.state.identity.get("subscription_id") == row.subscription_id
    ]
    name = names[0] if names else "subscription"
    source = row.source
    location = ""
    if isinstance(source, FileEventSource):
        directory = source.directory or (
            plane.filesystem.workdir
            if source.root is DataPlaneContentRoot.RUN_WORKDIR
            else plane.filesystem.shared
        )
        location = _agent_path(directory, plane)
    elif isinstance(source, FilesystemWatchSource):
        location = _agent_path(source.requested_identity.path, plane)
    description = subscription_line(
        row, file_location=location, timezone_name=plane.timezone_policy.user_timezone
    )
    return f"# {name}: {description}"


def _agent_path(path: str, plane: AgentDataPlane) -> str:
    roots = (
        (plane.filesystem.workdir, "me.workspace"),
        (plane.filesystem.shared, "me.agentdir"),
        (plane.filesystem.user_root, "me.userdir"),
    )
    for root, binding in sorted(roots, key=lambda entry: len(entry[0]), reverse=True):
        if not root:
            continue
        if path == root:
            return binding
        if path.startswith(root + "/"):
            return f"{binding} / {python_literal(path[len(root) + 1 :])}"
    return python_literal(path)


__all__ = [
    "build_data_plane_sections",
    "render_data_plane_sections",
]
