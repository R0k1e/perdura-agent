"""The Data Plane's definition/state split and what it does to the cache.

Covers SEGMENT-PLACEMENT-001..006, CACHE-BOUNDARY-001/002,
MEMORY-INDEX-PLACEMENT-001, SNAPSHOT-MIXED-001 and CONTRACT-VERSION-001
against the public prompt-rendering and cache-projection boundaries.
"""

from __future__ import annotations

import pytest
from helpers.window_policies import window_policy
from perdura.abi.context_observation import (
    ContextSubscriptionObservation,
    subscription_line,
)
from perdura.abi.notice.agent_context import (
    AgentDataPlaneSection,
    AgentDataPlaneSectionKind,
    SectionPlacement,
    TimezonePolicy,
)
from perdura.abi.notice.data_plane_observation import AgentDataPlaneNamespaceObservation
from perdura.abi.notice.retained_turn_window import (
    RetainedTurnWindow,
)
from perdura.abi.plugin.events import (
    EventFunctionAction,
    EventSubscriptionOrigin,
    SubscriptionId,
    TimerEverySource,
)
from perdura.kernel.execution.agent_prompt import (
    AGENT_PROMPT_CONTRACT_VERSION,
    AgentPromptSnapshot,
    CurrentState,
)
from perdura.kernel.execution.agent_prompt_segments import (
    ContextPrefix,
    StateSegmentForm,
)
from perdura.primitive.identities import (
    MessageId,
)

# ---------------------------------------------------------------------------
# SEGMENT-PLACEMENT-001 / -003: where each segment travels
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# SEGMENT-PLACEMENT-002: placement is fixed per kind, declared per plugin
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# SEGMENT-PLACEMENT-004: the heading, and the index it needs
# ---------------------------------------------------------------------------


def test_a_state_section_requires_a_recorded_current_step_index() -> None:
    """SEGMENT-PLACEMENT-004: `current_step_index` is None only for a payload
    recorded before this contract, which carries no state section at all."""
    with pytest.raises(ValueError, match="current_step_index"):
        AgentPromptSnapshot(
            context_prefix=ContextPrefix(),
            definition_change_pending=False,
            observation_is_call_result=False,
            current_step_index=None,
            namespace_observation=AgentDataPlaneNamespaceObservation(
                functions=(), handles=(), variables=(), variable_memory_total_bytes=0
            ),
            current_visible_messages=(),
            window_policy=window_policy(
                RetainedTurnWindow.unbounded(), replay_retained_calls=True
            ),
            dashboard_assembly=None,
            contract_version=AGENT_PROMPT_CONTRACT_VERSION,
            static_prompt_content="instructions",
            current_state=CurrentState(
                form=StateSegmentForm.FULL,
                full_sections=(),
                sections=(
                    AgentDataPlaneSection(
                        kind=AgentDataPlaneSectionKind.HANDLES,
                        title="Handles",
                        body="me.dashboard: ChannelHandle",
                        placement=SectionPlacement.STATE,
                    ),
                ),
            ),
            retained_turns=(),
            current_mailbox_content="[Mailbox] Step=0",
            current_inbox_message_ids=(MessageId("m"),),
            timezone_policy=TimezonePolicy(),
        )


# ---------------------------------------------------------------------------
# SEGMENT-PLACEMENT-005: the eviction floor is the same function of the window
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# SEGMENT-PLACEMENT-006 / SNAPSHOT-MIXED-001 / CONTRACT-VERSION-001
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# CACHE-BOUNDARY-001 / -002
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# MEMORY-INDEX-PLACEMENT-001
# ---------------------------------------------------------------------------


def test_a_recorded_subscription_name_leads_its_line_without_replacing_the_source() -> (
    None
):
    source = TimerEverySource(seconds=86400, max_fires=4)
    action = EventFunctionAction(
        name="export_morning_sheet",
        code="async def export_morning_sheet(event):\n    return event\n",
    )
    unnamed = ContextSubscriptionObservation(
        subscription_id=SubscriptionId("timer-current"),
        source=source,
        action=action,
        origin=EventSubscriptionOrigin.AGENT,
        fire_count=0,
        next_fire_at=None,
    )
    named = unnamed.model_copy(update={"name": "Morning export"})

    unnamed_line = subscription_line(unnamed)
    named_line = subscription_line(named)
    assert named.name is not None
    assert named_line.startswith(named.name)
    assert named_line.endswith(unnamed_line)
    assert action.name not in named_line
