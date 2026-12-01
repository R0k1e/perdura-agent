"""Register what the Agent reads back about its own Steps, and its guides.

The Step report, bounded write and check receipts, opening brief and shown
observations form one group. Context metadata, Work, Plugin activation,
communication have their own registrations. Newly reachable
Handle contracts are fields of step.report, without a second mailbox item.
"""

from __future__ import annotations

from perdura.abi.notice.message_transform import (
    MessageGuideContribution,
    MessagePresentation,
)
from perdura.kernel.execution.message_visibility import (
    STEP_CHECK_RECEIPT_VISIBILITY,
    STEP_WRITE_RECEIPT_VISIBILITY,
)
from perdura.kernel.execution.observation_show_transform import (
    OBSERVATION_SHOWN,
    OBSERVATION_SHOWN_VISIBILITY,
    observation_shown_guide,
    observation_shown_presentation,
)
from perdura.kernel.execution.opening_brief import (
    RUN_OPENING_BRIEF,
    RUN_OPENING_BRIEF_VISIBILITY,
    RunOpeningBriefPresentation,
    run_opening_brief_guide,
)
from perdura.kernel.execution.step_check_receipt import STEP_CHECK_RECEIPT
from perdura.kernel.execution.step_check_receipt_transform import (
    StepCheckReceiptPresentation,
)
from perdura.kernel.execution.step_report import STEP_REPORT, STEP_REPORT_VISIBILITY
from perdura.kernel.execution.step_report_transform import (
    StepReportPresentation,
    step_report_guide_contribution,
)
from perdura.kernel.execution.step_write_receipt import STEP_WRITE_RECEIPT
from perdura.kernel.execution.step_write_receipt_transform import (
    StepWriteReceiptPresentation,
    step_write_receipt_guide,
)
from perdura.kernel.messaging.definition_registry import MessageDefinitionRegistry
from perdura.kernel.messaging.presentation_registry import (
    MessageGuideContributionRegistry,
)


def install_step_scope_presentations(
    registry: MessageDefinitionRegistry,
    guide_registry: MessageGuideContributionRegistry,
) -> None:
    """Install every presentation a Task reads back about its own execution."""

    _install_step_write_receipt_presentation(registry, guide_registry)
    _install_step_check_receipt_presentation(registry)
    _install_step_report_presentation(registry, guide_registry)
    _install_run_opening_brief_presentation(registry, guide_registry)
    _install_observation_shown_presentation(registry, guide_registry)


def _install_step_write_receipt_presentation(
    registry: MessageDefinitionRegistry,
    guide_registry: MessageGuideContributionRegistry,
) -> None:
    registry.register_presentation(
        STEP_WRITE_RECEIPT,
        MessagePresentation(projector=StepWriteReceiptPresentation()),
        owner="core.run",
        visibility=STEP_WRITE_RECEIPT_VISIBILITY,
    )
    guide_registry.register(
        MessageGuideContribution(
            target=STEP_WRITE_RECEIPT,
            contributor_id="step-write-receipt",
            contributor=step_write_receipt_guide,
            injection_rule=(
                "Runs when a step.write_receipt Message is projected to the "
                "Agent. Whose writes these are, that their content is the "
                "Task's own unjudged product, and that receiving them is an "
                "observation rather than new work are now stated once in the "
                "static instruction's [inbound_observation] block (MBX-003); "
                "this guide does not repeat them. When the same Step also "
                "first read an input no earlier Step of this Task had read, "
                "it adds one sentence naming those input paths beside the "
                "paths written. When the receipt names at least one written "
                "text file, it adds file.show for each path whose sample is "
                "partial, a count (never a growing path list) for files the "
                "receipt could not sample at all, and "
                "WorkItemHandle.complete named by each completable WorkItem's "
                'own goal (never a bare "the active WorkItem"), for every '
                "WorkItem whose done_when this Step's written paths satisfy."
            ),
        ),
        owner="core.run",
    )


def _install_step_check_receipt_presentation(
    registry: MessageDefinitionRegistry,
) -> None:
    """What this Step's own checks found, as the next Step reads it.

    No guide contribution: the lines are the whole statement, and what to do
    about a check that passed is the Agent's own business. A guide here would
    be text repeated on every Step that checks anything.
    """

    registry.register_presentation(
        STEP_CHECK_RECEIPT,
        MessagePresentation(projector=StepCheckReceiptPresentation()),
        owner="core.run",
        visibility=STEP_CHECK_RECEIPT_VISIBILITY,
    )


def _install_step_report_presentation(
    registry: MessageDefinitionRegistry,
    guide_registry: MessageGuideContributionRegistry,
) -> None:
    """The Step's own receipt, and the guides its own fields determine.

    A tool outcome is not one of them: `plugin.<name>.tool_result` keeps its
    own visibility and its own guide contributions, because outcomes cannot
    share one item without giving up their returned values. What moved here is the guidance the
    Step-scope names carried: a newly reachable Handle type's contract, and
    the calls a correctable failure determines.
    """

    registry.register_presentation(
        STEP_REPORT,
        MessagePresentation(projector=StepReportPresentation()),
        owner="core.run",
        visibility=STEP_REPORT_VISIBILITY,
    )
    guide_registry.register(step_report_guide_contribution(), owner="core.run")


def _install_observation_shown_presentation(
    registry: MessageDefinitionRegistry,
    guide_registry: MessageGuideContributionRegistry,
) -> None:
    guide_registry.register(
        MessageGuideContribution(
            target=OBSERVATION_SHOWN,
            contributor_id="truncated-value-show",
            contributor=observation_shown_guide,
            injection_rule="A truncated value show explains its page and continuation.",
        ),
        owner="core.run",
    )
    registry.register_presentation(
        OBSERVATION_SHOWN,
        observation_shown_presentation(),
        owner="core.run",
        visibility=OBSERVATION_SHOWN_VISIBILITY,
    )


def _install_run_opening_brief_presentation(
    registry: MessageDefinitionRegistry,
    guide_registry: MessageGuideContributionRegistry,
) -> None:
    """The items addressed to a Task at its own start, and how to read them.

    Each statement is the fact, minted into its own canonical Message so what
    the Agent saw is what the log records. The guide is the two sentences that
    turn those statements into action: a listed path is a name, not its
    content, and a listed Skill whose description matches the request is
    activated before acting. It rides the one item every Task opens with, so
    it is read once.
    """

    registry.register_presentation(
        RUN_OPENING_BRIEF,
        MessagePresentation(projector=RunOpeningBriefPresentation()),
        owner="core.run",
        visibility=RUN_OPENING_BRIEF_VISIBILITY,
    )
    guide_registry.register(
        MessageGuideContribution(
            target=RUN_OPENING_BRIEF,
            contributor_id="task-opening-brief",
            contributor=run_opening_brief_guide,
            injection_rule=(
                "Runs when the run.opening_brief Message that states "
                "me.workspace is projected to the Agent. A listed path is a name, not its content: "
                "show(path=...) that path before depending on wording, "
                "structure, or pixels. A "
                "listed Skill whose description matches what the Task was asked "
                "to do is activated with skill.activate, and its text is read "
                "in [Instructions] on the next Step before acting."
            ),
        ),
        owner="core.run",
    )


__all__ = ["install_step_scope_presentations"]
