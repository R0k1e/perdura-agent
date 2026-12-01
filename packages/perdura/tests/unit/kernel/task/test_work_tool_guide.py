from __future__ import annotations

import pytest
from helpers.builtin_plugins import register_standard_plugins
from helpers.long_context_history import long_context
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.syscall import (
    SyscallError,
    SyscallErrorCategory,
    SyscallErrorCode,
)
from perdura.abi.notice.message_transform import (
    AgentViewContext,
)
from perdura.abi.plugin.tool_result import (
    PluginToolResultPayload,
)
from perdura.abi.tool.documentation_snapshot import ToolDocsSnapshot
from perdura.app.plugin_host.context import PluginContext
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.infra.runtime.registration import RuntimeDriverRegistry
from perdura.infra.runtime.sandbox.network_egress import host_configured_egress
from perdura.kernel.context.change import CONTEXT_CHANGED
from perdura.kernel.context.change_transform import context_change_guide_contribution
from perdura.kernel.context.scheduling.messages import reduce_schedule_message
from perdura.kernel.context.scheduling.models import ScheduleId
from perdura.kernel.context.work.messages import reduce_work_message
from perdura.kernel.context.work.models import (
    FireWorkDeadline,
    RegisterWorkWait,
    WorkPhase,
)
from perdura.kernel.context.work.tool_guide import (
    work_tool_result_payload_guide,
    work_wait_deadline_noticed_guides,
    work_wait_resolved_guides,
)
from perdura.kernel.context.work.wait import MessageMatch, MessageWorkWait
from perdura.kernel.context.work.wait_commands import (
    decide_fire_work_deadline,
    decide_register_work_wait,
)
from perdura.kernel.vfs.dispatcher import VFSDispatcher
from perdura.primitive.identities import (
    MessageId,
    OccurredAt,
    OperationId,
)

# Each of these guides is about the WorkItem the result or wake belongs to.
_WORK_ITEM = ("WorkItemHandle",)


@pytest.fixture(scope="module")
def tool_docs() -> ToolDocsSnapshot:
    registry = PluginRegistry()
    register_standard_plugins(
        PluginContext(
            plugin_name="builtin",
            egress=host_configured_egress,
            registry=registry,
            driver_registry=RuntimeDriverRegistry(VFSDispatcher(), browser_driver=None),
        )
    )
    return registry.build_tool_docs_snapshot()


def _work_refusal(details: object) -> PluginToolResultPayload:
    return PluginToolResultPayload(
        operation_id=OperationId("operation-1"),
        tool_name="work.complete",
        error=SyscallError(
            category=SyscallErrorCategory.VALIDATION,
            code=SyscallErrorCode("work_transition_invalid"),
            developer=DeveloperDiagnostic(
                summary="the WorkItem refused this transition"
            ),
            agent_sentence="the WorkItem refused this transition",
            details=details,
        ),
    )


def test_a_refusal_with_no_mapped_trigger_adds_nothing(
    tool_docs: ToolDocsSnapshot,
) -> None:
    """An allowed trigger this module cannot map to a Handle method (a
    retired or unknown trigger name) never fabricates a candidate."""

    assert (
        work_tool_result_payload_guide(
            _work_refusal(
                {
                    "phase": "completed",
                    "trigger": "start",
                    "allowed_triggers": ["reopen"],
                }
            ),
            AgentViewContext(tool_docs_snapshot=tool_docs),
        )
        == ()
    )


def test_the_wake_time_passage_makes_the_next_wait_conditional(
    tool_docs: ToolDocsSnapshot,
) -> None:
    """A deadline notice preserves the wait and contributes its permitted calls."""

    context_state = long_context(runs=1, steps_per_run=1, messages_per_run=0).state
    item = context_state.work.items[0]
    registration = RegisterWorkWait(
        run_id=context_state.runs[0].invocation.run_id,
        work_item_id=item.work_item_id,
        wait=MessageWorkWait(
            matches=(MessageMatch(reply_to=MessageId("question")),),
            deadline_at=OccurredAt(10),
        ),
        deadline_schedule_id=ScheduleId("deadline"),
        message_id=MessageId("registration"),
        schedule_message_id=MessageId("schedule-registered"),
        occurred_at=OccurredAt(1),
    )
    registered = decide_register_work_wait(
        registration, context_state.work, context_state.schedules
    )
    waiting = reduce_work_message(context_state.work, registered[0])
    schedules = reduce_schedule_message(context_state.schedules, registered[1])
    fired = decide_fire_work_deadline(
        FireWorkDeadline(
            work_item_id=item.work_item_id,
            registration_id=registration.message_id,
            schedule_id=ScheduleId("deadline"),
            schedule_message_id=MessageId("schedule-fired"),
            work_message_id=MessageId("deadline-noticed"),
            fired_at=OccurredAt(10),
        ),
        waiting,
        schedules,
    )
    after_notice = reduce_work_message(waiting, fired[1]).require(item.work_item_id)
    assert after_notice.phase is WorkPhase.ACTIVE
    assert after_notice.active_wait == waiting.require(item.work_item_id).active_wait
    assert after_notice.active_wait is not None
    assert after_notice.active_wait.registration_id == registration.message_id
    assert after_notice.active_wait.run_id == registration.run_id
    assert after_notice.active_wait.wait == registration.wait

    contribution = context_change_guide_contribution()
    assert contribution.target == CONTEXT_CHANGED == fired[2].meta.name
    context = AgentViewContext(tool_docs_snapshot=tool_docs)
    guide = contribution.contributor(fired[2], context)
    assert guide == work_wait_deadline_noticed_guides(context)


def test_wait_guides_state_the_wake_time_passage_without_a_tool_docs_snapshot() -> None:
    """The next-call candidates read the effective tool documentation and
    state nothing without it. FRONT-001: the moved wake-time passage is not
    tool-documentation-dependent, so it still leads even when
    `tool_docs_snapshot` is absent -- a Task whose wait actually resolves or
    hits a deadline must never lose this guidance to an unrelated
    precondition.

    Which body runs is the `job.changed` line's transition, which
    `JobChangedGuide` dispatches on.
    """

    context = AgentViewContext()
    resolved = work_wait_resolved_guides(context)
    deadline = work_wait_deadline_noticed_guides(context)
    assert resolved == ()
    assert len(deadline) == 1


def _wait_refusal(phase: str) -> PluginToolResultPayload:
    return PluginToolResultPayload(
        operation_id=OperationId("operation-1"),
        tool_name="work.item.resolve",
        error=SyscallError(
            category=SyscallErrorCategory.VALIDATION,
            code=SyscallErrorCode("work_wait_refused"),
            developer=DeveloperDiagnostic(
                summary=("Message is not yet a settled Message for the owning Task")
            ),
            agent_sentence="Message is not yet a settled Message for the owning Task",
            details={"adapter": "VFSDispatcher", "phase": phase},
        ),
    )


@pytest.mark.parametrize("phase", ["ready", "completed", "cancelled"])
def test_a_refused_wait_on_a_ready_or_terminal_work_item_offers_nothing(
    tool_docs: ToolDocsSnapshot,
    phase: str,
) -> None:
    """MBX-009: a work_wait_refused whose WorkItem is READY or terminal has

    no wait-related call to offer -- there is no held wait and no legal
    transition this refusal's own state determines -- so this stays silent
    instead of falling back to a phase table (the pre-fix behaviour, which
    wrongly offered `start` for a READY item that never registered a wait at
    all).
    """

    assert (
        work_tool_result_payload_guide(
            _wait_refusal(phase),
            AgentViewContext(tool_docs_snapshot=tool_docs),
        )
        == ()
    )
