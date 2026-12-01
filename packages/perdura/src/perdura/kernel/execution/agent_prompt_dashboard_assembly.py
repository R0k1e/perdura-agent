"""Assembly-time facts recorded for the Dashboard and never sent to the Agent.

One cohesive seam, split out of `agent_prompt.py`: every model here answers
the same question -- what was true when `AgentDataPlane` was assembled that the
Provider must not be told, and that the Dashboard needs in order to name and
navigate to the thing later. Nothing here reads a mailbox, a turn,
or a rendered section, and nothing in the prompt rendering reads back from
these; `AgentPromptSnapshot` carries one of them as a field, which is what
keeps this a one-directional dependency.

`AgentDataPlane` itself is discarded once rendered to `data_plane_sections`
text and is never persisted, so each entry is self-contained rather than a
companion id positionally keyed against a structure that would not survive to
Dashboard query time.
"""

from __future__ import annotations

from perdura.abi.execution.work_claim import validate_claim
from perdura.abi.notice.agent_context import AgentDataPlaneSkill
from perdura.kernel.execution.code_history import CodeHistoryState
from perdura.primitive.identities import WorkItemId
from pydantic import BaseModel, ConfigDict, field_validator


class DashboardInstructionFile(BaseModel):
    """One file a paths declaration was read from, structured not pre-joined.

    Dashboard navigation needs to know which file a block of resident text came
    from; the Agent-facing prompt only ever sees the joined text.
    Every paths declaration's files arrive here, not AGENTS.md alone, and the
    section kind they contributed under is not carried: this field says where
    text came from, not what it rendered as.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    path: str
    text: str


class DashboardWorkItem(BaseModel):
    """One Work item as the Dashboard recorded it for one historical Step.

    Built straight from the committed `WorkState` by
    `build_dashboard_work_items`; nothing on this shape reaches the Provider.
    Work reaches the Agent through `WorkItemHandle`'s own declared
    projection alone.

    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    goal: str
    done_when: tuple[str, ...] = ()
    phase: str
    active_wait: str | None

    @field_validator("done_when", mode="before")
    @classmethod
    def _decode_claim(cls, value: object) -> tuple[str, ...]:
        decoded = validate_claim(value)
        return decoded if decoded is not None else ()


class DashboardWorkItemAssembly(BaseModel):
    """One recorded Work item paired with its Dashboard-only id.

    `work_item_id` is never sent to the Provider; captured alongside `item`
    at assembly time so a historical Step keeps this pairing even after the
    live Work item's goal is later revised — `WorkItemRecord.goal` is not
    guaranteed unique, so a goal-keyed lookup against live state would be
    unsafe.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    work_item_id: WorkItemId
    item: DashboardWorkItem


class DashboardSkillAssembly(BaseModel):
    """One pinned Skill paired with its Dashboard-only owning Plugin.

    `plugin_name` is never sent to the Provider; captured alongside `skill`
    at assembly time for the Dashboard's Skill-to-Plugin jump.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    plugin_name: str
    skill: AgentDataPlaneSkill


class DashboardAssemblyFacts(BaseModel):
    """The one companion record a prompt snapshot carries for the Dashboard."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    work_items: tuple[DashboardWorkItemAssembly, ...]
    skills: tuple[DashboardSkillAssembly, ...]
    instruction_files: tuple[DashboardInstructionFile, ...]
    code_history: CodeHistoryState


__all__ = [
    "DashboardAssemblyFacts",
    "DashboardInstructionFile",
    "DashboardSkillAssembly",
    "DashboardWorkItem",
    "DashboardWorkItemAssembly",
]
