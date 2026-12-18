"""Which declared Agent surfaces a resolved ablation policy withdraws.

The mapping from a switch to the surface it governs lives here rather than on
`AblationPolicy`, which names tenses of state and knows nothing about tool
modules, and rather than in the composition root, which would then hold the
rule in the same place it applies it.
"""

from __future__ import annotations

from perdura.abi.notice.agent_context import TranscriptPresentation
from perdura.abi.notice.retained_turn_window import RetainedTurnWindow
from perdura.abi.plugin.browser import BROWSER_TOOL_MODULE
from perdura.abi.plugin.permission import PERMISSIONS_TOOL_MODULE
from perdura.abi.tool.documentation_snapshot import AbsentModule, AbsentModuleReason
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.app.plugin_host.registry_contracts import MessageGuideOwnerExclusion
from perdura.app.syscall_reconciliation import (
    LostOutcomeSettlement,
    settle_lost_outcome_as_unknown,
)
from perdura.kernel.ablation import AblationPolicy
from perdura.kernel.communication.queries import ChannelHistoryResolution
from perdura.kernel.context.event_wake import EventWakeMode
from perdura.kernel.context.resolution import ResolvedContext
from perdura.kernel.execution.code_history_compaction import CompactablePrefixMode
from perdura.kernel.execution.step_interruption import EFFECT_SETTLEMENT_SURFACE
from perdura.kernel.execution.step_namespace_generations import StepNamespaceResidency
from perdura.kernel.messaging.presentation_registry import (
    MessageGuideContributionRegistry,
)
from perdura.kernel.run.interrupted_step_recovery import (
    InterruptedOperationRecovery,
    settle_interrupted_operation,
)

#: The tool module through which a Task holds and discharges commitments. One
#: name, shared by the resolver below and the Host registration context that
#: declines it, so the withdrawal cannot address a module that moved.
WORK_TOOL_MODULE = "work"

#: The persistent namespace, as a withdrawal name. No tool module declares it;
#: the static instruction's passages that teach a carried interpreter name it,
#: so a run without the namespace drops them by the passage rule every
#: withdrawn module already follows.
NAMESPACE_PERSISTENCE_SURFACE = "runtime.namespace"

#: The bounded retained-turn window, as a withdrawal name: the passages that
#: teach a window jump name it, and a run whose window is unbounded drops them.
CONTEXT_BOUND_SURFACE = "runtime.context_bound"

#: Exact history outside the admitted window, as a withdrawal name. Search
#: stays callable; the passages that teach reading back what left the window
#: name this surface and leave with past retrievability.
HISTORY_RETRIEVAL_SURFACE = "runtime.history"

#: The automatic state directory, as a withdrawal name. The passages that
#: teach Variables, Functions, Handles, and the other projected inventories
#: name this surface. Withdrawing it does not withdraw the namespace, history,
#: or work those inventories describe.
STATE_PROJECTION_SURFACE = "runtime.state_projection"


BROWSER_INSTALLATION = "perdura plugin-deps install tool-browser"
"""The command a person runs to install the browser the Host cannot launch."""


def absent_tool_modules(*, chromium_ready: bool) -> dict[str, AbsentModule]:
    """The withdrawn modules the Agent is told are absent, with their reason.

    Withdrawal alone leaves the Agent unable to learn that a task needs the
    browser; this names the fact and leaves every callable withdrawn.
    """

    if chromium_ready:
        return {}
    return {
        BROWSER_TOOL_MODULE: AbsentModule(
            reason=AbsentModuleReason.NOT_INSTALLED,
            installation=BROWSER_INSTALLATION,
        )
    }


def withdrawn_tool_modules(
    policy: AblationPolicy,
    *,
    chromium_ready: bool,
) -> frozenset[str]:
    """The built-in tool modules, and runtime surfaces, this run does not declare.

    A module is withdrawn because the ablation policy removes its capability or
    because the Host cannot run what it drives: a browser whose Chromium
    executable is absent is declared to no Agent, so none is taught a callable
    that would fail inside a Step. A run that cannot read its past back
    withdraws the history-teaching surface and keeps search callable. A run
    without a persistent namespace or a bounded window withdraws the surface
    name its taught passages carry.
    """

    withdrawn: set[str] = set()
    if not policy.commitment_authority:
        withdrawn.add(WORK_TOOL_MODULE)
    if not policy.past_is_retrievable:
        withdrawn.add(HISTORY_RETRIEVAL_SURFACE)
    if not policy.namespace_persistence:
        withdrawn.add(NAMESPACE_PERSISTENCE_SURFACE)
    if not policy.context_bounded:
        withdrawn.add(CONTEXT_BOUND_SURFACE)
    if transcript_presentation(policy) is TranscriptPresentation.ORDINARY_TRANSCRIPT:
        withdrawn.add(STATE_PROJECTION_SURFACE)
    if not chromium_ready:
        withdrawn.add(BROWSER_TOOL_MODULE)
    # Permission teaching is withdrawn. request_approval stays callable.
    withdrawn.add(PERMISSIONS_TOOL_MODULE)
    if not policy.effect_settlement:
        # No passage is tagged with this name, so teaching is unchanged.
        # Handle, guide, and Step projections omit outcome uncertainty.
        withdrawn.add(EFFECT_SETTLEMENT_SURFACE)
    return frozenset(withdrawn)


def retained_turn_window(
    policy: AblationPolicy,
    *,
    observation_window: int,
    observation_window_ceiling: int,
) -> RetainedTurnWindow:
    """The retained-turn window template this run's Steps assemble prompts
    under, at floor 0: Step admission rebuilds it with the Task's own
    recorded floor before applying it (PROMPT-TAIL-005).

    The one place the configured bound, ceiling and the ablation policy meet.
    Only the context bound decides whether the window jumps. Whether what
    leaves it can be read back is a separate component: `compactable_prefix_mode`
    and `channel_history_resolution` answer that.
    """

    if policy.context_bounded:
        return RetainedTurnWindow.jumping(
            bound=observation_window,
            ceiling=observation_window_ceiling,
            floor=0,
        )
    return RetainedTurnWindow.unbounded()


def transcript_presentation(policy: AblationPolicy) -> TranscriptPresentation:
    """The presentation resolved for this run, frozen for its lifetime.

    The ablation configuration is the only input. ``minus_pi`` is the ordinary
    transcript; every other configuration keeps projecting state.
    """

    return policy.transcript_presentation


def step_namespace_residency(policy: AblationPolicy) -> StepNamespaceResidency:
    """How this run's Steps share a Python execution residency.

    The whole observable difference this switch makes. Its consequence -- the
    absent `[Functions]`/`[Variables]` sections -- is not selected here: the
    sections follow from an interpreter that carried nothing (NAMESPACE-002).
    """

    if policy.namespace_persistence:
        return StepNamespaceResidency.PERSISTENT
    return StepNamespaceResidency.FRESH_PER_STEP


def compactable_prefix_mode(
    policy: AblationPolicy, *, window: RetainedTurnWindow
) -> CompactablePrefixMode:
    """Which prefix this run compacts, and what replaces it.

    The Code History index only where Code History fills and its Steps can be
    read back: a bounded window with a retrievable past. Every other run
    summarizes its own turns, so an unbounded window never selects an index
    nothing is ever evicted into.
    """

    if policy.past_is_retrievable and not window.is_unbounded:
        return CompactablePrefixMode.CODE_HISTORY_INDEX
    return CompactablePrefixMode.RETAINED_TURNS_SUMMARY


def channel_history_resolution(policy: AblationPolicy) -> ChannelHistoryResolution:
    """Whether a channel history read reaches this Job's persisted messages.

    The Handle method, its declaration and its capability entry are the same
    either way. A run without a retrievable past keeps the messages whose
    identities were recorded visible inside the reading Step's retained window
    and withholds the rest, rather than withdrawing the name.
    """

    if policy.past_is_retrievable:
        return ChannelHistoryResolution.RETRIEVED
    return ChannelHistoryResolution.WITHDRAWN


def resolved_guide_owner_exclusion(
    policy: AblationPolicy,
    registry: PluginRegistry,
    guides: MessageGuideContributionRegistry,
) -> MessageGuideOwnerExclusion:
    """The one guide owner-exclusion rule this run holds.

    A run that withdraws the guide excludes every registered owner rather
    than the ineffective ones, so `run_message_presentation_pipeline`'s
    existing `excluded_guide_owners` input empties every contribution list.
    """

    if policy.guide:
        return registry.excluded_message_guide_owners
    owners = frozenset(item.owner for item in guides.registrations())

    def excluded_owners(*, configuration: ResolvedContext) -> frozenset[str]:
        del configuration
        return owners

    return excluded_owners


def event_wake_mode(policy: AblationPolicy) -> EventWakeMode:
    """Whether an event, or only a message, wakes this run's Tasks.

    The one answer every wake decision reads: which deliveries wake, whether
    an unsettled Operation counts as a waker, and whether an event firing
    opens an execution. The passages teaching event wakes belong to the work
    module and leave with it (`withdrawn_tool_modules`).
    """

    if policy.event_wake:
        return EventWakeMode.EVENTS_AND_MESSAGES
    return EventWakeMode.MESSAGES_ONLY


def projects_recorded_effect_uncertainty(policy: AblationPolicy) -> bool:
    """Whether this run states outcome uncertainty to the Agent.

    The same switch `withdrawn_tool_modules` records as
    ``EFFECT_SETTLEMENT_SURFACE``. Settlement does not read it.
    """

    return policy.effect_settlement


def resolved_interrupted_operation_recovery(
    policy: AblationPolicy,
) -> InterruptedOperationRecovery:
    """The one interrupted-Step recovery decision this run holds.

    Both switch values record a started operation as outcome-unknown. The off
    value withdraws that uncertainty from Agent projections instead of minting
    a not-started command. ``policy`` stays on the signature every surface
    resolver already has.
    """

    del policy
    return settle_interrupted_operation


def resolved_lost_outcome_settlement(
    policy: AblationPolicy,
) -> LostOutcomeSettlement:
    """The one startup-convergence settlement this run holds.

    The sibling of `resolved_interrupted_operation_recovery` for the
    operations interrupted-Step recovery never sees: those of a Step already
    terminal, or of a Task no longer active. Both restart paths read this
    owner, and neither rewrites a started operation as not dispatched.
    """

    del policy
    return settle_lost_outcome_as_unknown


__all__ = [
    "CONTEXT_BOUND_SURFACE",
    "EFFECT_SETTLEMENT_SURFACE",
    "HISTORY_RETRIEVAL_SURFACE",
    "NAMESPACE_PERSISTENCE_SURFACE",
    "STATE_PROJECTION_SURFACE",
    "WORK_TOOL_MODULE",
    "absent_tool_modules",
    "channel_history_resolution",
    "compactable_prefix_mode",
    "event_wake_mode",
    "projects_recorded_effect_uncertainty",
    "resolved_guide_owner_exclusion",
    "resolved_interrupted_operation_recovery",
    "resolved_lost_outcome_settlement",
    "retained_turn_window",
    "step_namespace_residency",
    "transcript_presentation",
    "withdrawn_tool_modules",
]
