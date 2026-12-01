"""Build one Step's state segment as FULL or CHANGES (PROMPT-TAIL-007/008/009).

One renderer produces both forms: `build_current_state` always has the full
current facts (`sections`, `namespace`) in hand, and only decides how much of
them to carry forward. FULL carries everything, exactly as
`_render_state_segment` always rendered it. CHANGES carries only the
Functions/Handles/Variables rows, and any other state sections that differ
from the immediately previous retained turn's own recorded facts (APPEND-008,
STATE-DELTA-001) -- never an index of every current public name, which is
deleted along with the cumulative-from-anchor shape it existed to support.
Instructions rows are entries, identified by source name for a declared entry
and by name for a Skill; the section leads the segment in both forms.
Each Memory Index section is restated whole when its text changed. This
module is the sole state-segment content authority.
"""

from __future__ import annotations

from perdura.abi.notice.agent_context import (
    AgentDataPlaneFunction,
    AgentDataPlaneHandleObservation,
    AgentDataPlaneNamespaceObservation,
    AgentDataPlaneNamespaceRecovery,
    AgentDataPlaneSection,
    AgentDataPlaneSectionKind,
    AgentDataPlaneSectionKindValue,
    AgentDataPlaneVariable,
    SectionPlacement,
    TranscriptPresentation,
)
from perdura.kernel.execution.agent_prompt_instruction_entries import (
    REMOVED_MARKER,
    instruction_changes_body,
)
from perdura.kernel.execution.agent_prompt_namespace_rendering import (
    changed_handle_container_tallies,
    render_functions_section,
    render_handles_section,
    render_variables_section,
)
from perdura.kernel.execution.agent_prompt_segments import (
    CurrentState,
    FullStateReason,
    RetainedStateSegment,
    StateSegmentForm,
)
from perdura.kernel.execution.transcript_presentation import present_sections
from perdura.kernel.execution.variable_memory import is_oversized_resident_variable
from perdura.primitive.identities import StepSeq

# The three sections change detection reads from the structured namespace
# observation rather than from rendered text, because only the structured
# facts carry the row-level identity (public_path) a CHANGES segment needs.
_NAMESPACE_SECTION_KINDS = frozenset(
    {
        AgentDataPlaneSectionKind.FUNCTIONS,
        AgentDataPlaneSectionKind.HANDLES,
        AgentDataPlaneSectionKind.VARIABLES,
    }
)

# Sections emitted afresh on each Step rather than suppressed by state deltas.
_STEP_NOTICE_KINDS = frozenset(
    {
        AgentDataPlaneSectionKind.INVOCATION,
        AgentDataPlaneSectionKind.NAMESPACE_RECOVERY,
        "model_change",
    }
)

# Each memory store's listing is its own whole-body section.
MEMORY_INDEX_SECTION_KINDS = frozenset(
    {
        AgentDataPlaneSectionKind.MEMORY_INDEX,
    }
)


def build_current_state(
    *,
    step_index: StepSeq,
    sections: tuple[AgentDataPlaneSection, ...],
    namespace: AgentDataPlaneNamespaceObservation,
    anchor_found: bool,
    previous: RetainedStateSegment | None,
    full_required: FullStateReason | None,
    recovery: AgentDataPlaneNamespaceRecovery | None = None,
    presentation: TranscriptPresentation = TranscriptPresentation.STATE_PROJECTING,
) -> CurrentState:
    """Select and render this Step's state segment.

    ``sections`` and ``namespace`` are this Step's own current facts -- the
    same ones a FULL segment always rendered. ``anchor_found`` is whether
    `render_agent_prompt`'s anchor scan (APPEND-003) found a retained turn
    whose own segment's form is FULL among this Step's window-filtered
    candidates; it decides only ``NO_ANCHOR``. A recovery whose interrupted
    Step did not save its names selects ``INTERRUPTED_NAMESPACE``. ``previous`` is the
    immediately preceding retained turn's own state segment, the unconditional
    diff base a CHANGES segment computes against (APPEND-008) -- a separate
    question from whether an anchor exists at all, decided fresh by
    `render_agent_prompt` on every admission independent of this Step's own
    floor. ``presentation`` withholds the automatic directory from both the
    rendered sections and the complete baseline a later diff would read, so a
    namespace observation kept for audit cannot re-enter the transcript.
    """

    sections = present_sections(sections, presentation)
    if previous is not None:
        previous = previous.model_copy(
            update={"sections": present_sections(previous.sections, presentation)}
        )
    # An interrupted Step that did not publish its generation makes the
    # previous turn's delta a misleading picture of what survived. The
    # recovery fact selects the existing full projection; other recoveries
    # stay on the changes form.
    selected_full = full_required
    if (
        selected_full is None
        and recovery is not None
        and recovery.interrupted_step_unsaved
    ):
        selected_full = FullStateReason.INTERRUPTED_NAMESPACE
    if selected_full is not None:
        return CurrentState(
            sections=sections,
            step_index=step_index,
            form=StateSegmentForm.FULL,
            full_reason=selected_full,
            full_sections=sections,
        )
    if not anchor_found:
        return CurrentState(
            sections=sections,
            step_index=step_index,
            form=StateSegmentForm.FULL,
            full_reason=FullStateReason.NO_ANCHOR,
            full_sections=sections,
        )
    if previous is None:
        raise ValueError(
            "build_current_state: an anchor was found among this Step's "
            "retained turns, but no immediately previous turn carries a "
            "state segment to diff against; step_index="
            f"{int(step_index)!r}"
        )
    # Once an anchor is found and a previous turn exists, the segment is
    # always CHANGES. There is no length comparison.
    changes_sections = _build_changes_sections(
        previous=previous,
        namespace=namespace,
        sections=sections,
        recovery=recovery,
        presentation=presentation,
    )
    return CurrentState(
        sections=present_sections(changes_sections, presentation),
        step_index=step_index,
        form=StateSegmentForm.CHANGES,
        full_sections=sections,
    )


def _build_changes_sections(
    *,
    previous: RetainedStateSegment,
    namespace: AgentDataPlaneNamespaceObservation,
    sections: tuple[AgentDataPlaneSection, ...],
    recovery: AgentDataPlaneNamespaceRecovery | None,
    presentation: TranscriptPresentation,
) -> tuple[AgentDataPlaneSection, ...]:
    result: list[AgentDataPlaneSection] = []
    if presentation is TranscriptPresentation.STATE_PROJECTING:
        result.extend(
            _namespace_change_sections(
                previous=previous, namespace=namespace, recovery=recovery
            )
        )
    other_sections = _changed_other_sections(previous.sections, sections)
    # Instructions leads the segment in CHANGES as it does in FULL: an entry
    # added this Step is met before the other changes of the Step.
    return (
        *(
            section
            for section in other_sections
            if section.kind is AgentDataPlaneSectionKind.INSTRUCTIONS
        ),
        *result,
        *(
            section
            for section in other_sections
            if section.kind is not AgentDataPlaneSectionKind.INSTRUCTIONS
        ),
    )


def _namespace_change_sections(
    *,
    previous: RetainedStateSegment,
    namespace: AgentDataPlaneNamespaceObservation,
    recovery: AgentDataPlaneNamespaceRecovery | None,
) -> tuple[AgentDataPlaneSection, ...]:
    result: list[AgentDataPlaneSection] = []
    changed_functions, removed_functions = _diff_functions(
        previous.namespace_observation.functions, namespace.functions
    )
    result.extend(
        _optional(
            _changed_namespace_section(
                kind=AgentDataPlaneSectionKind.FUNCTIONS,
                title="Functions",
                rendered=(
                    render_functions_section(changed_functions)
                    if changed_functions
                    else ""
                ),
                removed=removed_functions,
            )
        )
    )
    changed_handles, removed_handles = _diff_handles(
        previous.namespace_observation.handles, namespace.handles
    )
    if recovery is not None:
        reported_handles = frozenset(entry.public_path for entry in recovery.handles)
        removed_handles = tuple(
            path for path in removed_handles if path not in reported_handles
        )
    changed_tallies = changed_handle_container_tallies(
        previous.namespace_observation, namespace
    )
    result.extend(
        _optional(
            _changed_namespace_section(
                kind=AgentDataPlaneSectionKind.HANDLES,
                title="Handles",
                rendered=(
                    render_handles_section(
                        changed_handles,
                        flat_handle_container_public_paths=(
                            namespace.flat_handle_container_public_paths
                        ),
                        container_tallies=changed_tallies,
                    )
                    if changed_handles or changed_tallies
                    else ""
                ),
                removed=removed_handles,
            )
        )
    )
    changed_variables, removed_variables = _diff_variables(
        previous.namespace_observation.variables, namespace.variables
    )
    if recovery is not None:
        reported_names = frozenset(
            (
                *recovery.omitted_names,
                *(
                    (
                        item.public_path
                        for item in recovery.lost_value_graph.observation.variables
                    )
                    if recovery.lost_value_graph is not None
                    else ()
                ),
            )
        )
        removed_variables = tuple(
            path for path in removed_variables if path not in reported_names
        )
    result.extend(
        _optional(
            _changed_namespace_section(
                kind=AgentDataPlaneSectionKind.VARIABLES,
                title="Variables",
                rendered=(
                    render_variables_section(
                        namespace.model_copy(update={"variables": changed_variables})
                    )
                    if changed_variables
                    else ""
                ),
                removed=removed_variables,
            )
        )
    )
    return tuple(result)


def _optional(
    section: AgentDataPlaneSection | None,
) -> tuple[AgentDataPlaneSection, ...]:
    return () if section is None else (section,)


def _changed_namespace_section(
    *,
    kind: AgentDataPlaneSectionKindValue,
    title: str,
    rendered: str,
    removed: tuple[str, ...],
) -> AgentDataPlaneSection | None:
    removed_block = "\n".join(
        f"{public_path}{REMOVED_MARKER}" for public_path in removed
    )
    body = "\n".join(part for part in (rendered, removed_block) if part)
    if not body:
        return None
    return AgentDataPlaneSection(
        kind=kind, title=title, body=body, placement=SectionPlacement.STATE
    )


def _diff_functions(
    previous: tuple[AgentDataPlaneFunction, ...],
    current: tuple[AgentDataPlaneFunction, ...],
) -> tuple[tuple[AgentDataPlaneFunction, ...], tuple[str, ...]]:
    previous_by_path = {function.public_path: function for function in previous}
    current_paths = {function.public_path for function in current}
    changed_or_added = tuple(
        function
        for function in current
        if _function_changed(previous_by_path.get(function.public_path), function)
    )
    removed = tuple(path for path in previous_by_path if path not in current_paths)
    return changed_or_added, removed


def _function_changed(
    prior: AgentDataPlaneFunction | None, current: AgentDataPlaneFunction
) -> bool:
    if prior is None:
        return True
    return (
        prior.last_modified_step_id != current.last_modified_step_id
        or prior.signature != current.signature
    )


def _diff_handles(
    previous: tuple[AgentDataPlaneHandleObservation, ...],
    current: tuple[AgentDataPlaneHandleObservation, ...],
) -> tuple[tuple[AgentDataPlaneHandleObservation, ...], tuple[str, ...]]:
    previous_by_path = {handle.public_path: handle for handle in previous}
    current_paths = {handle.public_path for handle in current}
    changed_or_added = tuple(
        handle
        for handle in current
        if _handle_changed(previous_by_path.get(handle.public_path), handle)
    )
    removed = tuple(path for path in previous_by_path if path not in current_paths)
    return changed_or_added, removed


def _handle_changed(
    prior: AgentDataPlaneHandleObservation | None,
    current: AgentDataPlaneHandleObservation,
) -> bool:
    if prior is None:
        return True
    return (
        prior.handle_type != current.handle_type
        or prior.lifecycle_kind != current.lifecycle_kind
        or prior.state != current.state
        or prior.operation != current.operation
    )


def _diff_variables(
    previous: tuple[AgentDataPlaneVariable, ...],
    current: tuple[AgentDataPlaneVariable, ...],
) -> tuple[tuple[AgentDataPlaneVariable, ...], tuple[str, ...]]:
    previous_by_path = {variable.public_path: variable for variable in previous}
    current_paths = {variable.public_path for variable in current}
    changed_or_added = tuple(
        variable
        for variable in current
        if _variable_changed(previous_by_path.get(variable.public_path), variable)
    )
    removed = tuple(path for path in previous_by_path if path not in current_paths)
    return changed_or_added, removed


def _variable_changed(
    prior: AgentDataPlaneVariable | None, current: AgentDataPlaneVariable
) -> bool:
    if prior is None:
        return True
    # Allocation size and access stamps can change while restoring the same
    # value. The whole-value fingerprint preserves changes beyond an excerpt;
    # the memory estimate matters to this row only when its soft-limit mark changes.
    value_changed = (
        prior.value_fingerprint != current.value_fingerprint
        if prior.value_fingerprint is not None and current.value_fingerprint is not None
        else prior.last_changed_step_id != current.last_changed_step_id
    )
    return (
        value_changed
        or prior.value_type != current.value_type
        or prior.bounded_value_excerpt != current.bounded_value_excerpt
        or prior.checkpoint_omission != current.checkpoint_omission
        or is_oversized_resident_variable(prior.estimated_bytes)
        != is_oversized_resident_variable(current.estimated_bytes)
    )


def _changed_other_sections(
    previous_full_sections: tuple[AgentDataPlaneSection, ...],
    current_sections: tuple[AgentDataPlaneSection, ...],
) -> tuple[AgentDataPlaneSection, ...]:
    """Entry diffs for Instructions; whole-body changes for other contributions.

    Each Memory Index and declared state section compares its body with the
    preceding Step and emits only a changed section.

    ``previous_full_sections`` is the previous retained turn's *complete*
    non-namespace sections (``RetainedStateSegment.sections``), not what that
    turn's own segment rendered: a CHANGES turn omits a section unchanged
    since its own previous Step, which is not the same fact as "unchanged
    since forever", so only the complete baseline tells the two apart.
    """

    anchor_by_key = {
        (section.kind, section.title): section.body
        for section in previous_full_sections
        if section.kind not in _NAMESPACE_SECTION_KINDS
        and section.kind not in _STEP_NOTICE_KINDS
    }
    current_relevant = tuple(
        section
        for section in current_sections
        if section.kind not in _NAMESPACE_SECTION_KINDS
    )
    current_by_key = {
        (section.kind, section.title): section for section in current_relevant
    }
    changed: list[AgentDataPlaneSection] = []
    for key, section in current_by_key.items():
        prior_body = anchor_by_key.get(key)
        if prior_body == section.body:
            continue
        delta = _row_delta_section(prior_body, section)
        if delta is not None:
            changed.append(delta)
    for (kind, title), prior_body in anchor_by_key.items():
        if (kind, title) in current_by_key:
            continue
        removed = _removed_row_section(kind=kind, title=title, prior_body=prior_body)
        if removed is not None:
            changed.append(removed)
    return tuple(changed)


def _row_delta_section(
    prior_body: str | None, current: AgentDataPlaneSection
) -> AgentDataPlaneSection | None:
    if current.kind is AgentDataPlaneSectionKind.INSTRUCTIONS:
        return _instructions_section(
            current.title, instruction_changes_body(prior_body, current.body)
        )
    return current


def _removed_row_section(
    *,
    kind: AgentDataPlaneSectionKindValue,
    title: str,
    prior_body: str,
) -> AgentDataPlaneSection | None:
    if kind is AgentDataPlaneSectionKind.INSTRUCTIONS:
        return _instructions_section(title, instruction_changes_body(prior_body, None))
    return AgentDataPlaneSection(
        kind=kind,
        title=title,
        body=f"#{REMOVED_MARKER}",
        placement=SectionPlacement.STATE,
    )


def _instructions_section(title: str, body: str) -> AgentDataPlaneSection | None:
    if not body:
        return None
    return AgentDataPlaneSection(
        kind=AgentDataPlaneSectionKind.INSTRUCTIONS,
        title=title,
        body=body,
        placement=SectionPlacement.STATE,
    )


__all__ = [
    "MEMORY_INDEX_SECTION_KINDS",
    "build_current_state",
]
