"""Which Data Plane sections an ordinary transcript admits.

One predicate, used by the canonical assembly and by recorded reconstruction.
Renderers do not read section prose. A state-projecting presentation returns its sections unchanged.

Ordinary input admits required normative definition and instruction sections,
and the invocation and recovery sections the execution contract requires. An
unknown state contribution is withheld. The body of an admitted section is
the body its typed producer recorded.
"""

from __future__ import annotations

from typing import Protocol

from perdura.abi.notice.agent_context import (
    AgentDataPlaneSectionKind,
    AgentDataPlaneSectionKindValue,
    SectionPlacement,
    TranscriptPresentation,
)

# Roles the execution contract still has to show when no directory is projected.
# Instructions are state. Model and definition changes are notices.
# Invocation and namespace recovery carry boundary feedback, not an inventory.
_REQUIRED_STATE_ROLES = frozenset(
    {
        AgentDataPlaneSectionKind.INSTRUCTIONS.value,
        AgentDataPlaneSectionKind.INVOCATION.value,
        AgentDataPlaneSectionKind.NAMESPACE_RECOVERY.value,
        "model_change",
        "definition_change",
    }
)
# Me and the compacted transcript are the definition bodies whose change
# notices restate normative input. A plugin state kind that merely ends in
# `_changes` is not one of them.
_NORMATIVE_CHANGE_BASES = frozenset(
    {
        AgentDataPlaneSectionKind.CONTEXT,
        AgentDataPlaneSectionKind.COMPACTED_TRANSCRIPT,
    }
)
_CHANGES_SUFFIX = "_changes"


def section_kind_value(kind: AgentDataPlaneSectionKindValue) -> str:
    """The stored name of one section kind."""

    return kind.value if isinstance(kind, AgentDataPlaneSectionKind) else kind


class PlacedSection(Protocol):
    @property
    def kind(self) -> AgentDataPlaneSectionKindValue: ...

    @property
    def placement(self) -> SectionPlacement: ...


def present_sections[T: PlacedSection](
    sections: tuple[T, ...],
    presentation: TranscriptPresentation,
) -> tuple[T, ...]:
    """The sections this presentation may put in a transcript request.

    Admission is the section's kind and placement. The predicate does not
    rewrite a body: a directory notice recorded inside another section is the
    caller's recorded segment to withhold, not a heading this function parses.
    """

    if presentation is not TranscriptPresentation.ORDINARY_TRANSCRIPT:
        return sections
    return tuple(section for section in sections if _ordinary_admits(section))


def _ordinary_admits(section: PlacedSection) -> bool:
    value = section_kind_value(section.kind)
    if value.endswith(_CHANGES_SUFFIX):
        return value[: -len(_CHANGES_SUFFIX)] in _NORMATIVE_CHANGE_BASES
    if value in _REQUIRED_STATE_ROLES:
        return True
    if value == AgentDataPlaneSectionKind.CODE_HISTORY.value:
        return False
    # Definition placement is normative input, including a kind this runtime
    # does not enumerate. State placement of an unknown kind is hidden state.
    return section.placement is SectionPlacement.DEFINITION


__all__ = [
    "present_sections",
    "section_kind_value",
]
