"""Native Context registration keeps Step presentation and lane guides distinct."""

from perdura.abi.notice.message import (
    Message,
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_transform import MESSAGE_POSTED, AgentViewContext
from perdura.kernel.agent.notice.message_transform_pipeline import (
    run_message_presentation_pipeline,
)
from perdura.kernel.context.change import CONTEXT_CHANGED
from perdura.kernel.context.definitions import context_message_definitions
from perdura.kernel.context.messages import RUN_ADMITTED
from perdura.kernel.context.presentation_catalog import (
    install_context_message_presentations,
)
from perdura.kernel.context.result_delivered import CONTEXT_RESULT_DELIVERED
from perdura.kernel.context.work.messages import (
    WORK_WAIT_CONDITION_FAILED,
    WORK_WAIT_REPLY_REFUSED,
)
from perdura.kernel.context.work.tool_guide import WORK_TOOL_RESULT
from perdura.kernel.execution.code_history_compaction import (
    CodeHistoryCompactionPlan,
    CodeHistorySourceRange,
    CompactablePrefixMode,
)
from perdura.kernel.execution.opening_brief import RUN_OPENING_BRIEF
from perdura.kernel.execution.step_report import STEP_REPORT
from perdura.kernel.execution.step_write_receipt import STEP_WRITE_RECEIPT
from perdura.kernel.messaging.definition_installation import (
    compose_effective_message_definition_registry,
)
from perdura.kernel.messaging.definition_registry import MessageDefinitionRegistry
from perdura.kernel.messaging.presentation_registry import (
    MessageGuideContributionRegistry,
)
from perdura.kernel.operation.handle_ready import HANDLE_READY
from perdura.kernel.run.special_requests import (
    RUN_COMPRESSION_REQUESTED,
    RUN_MAINTENANCE_REQUESTED,
    MaintenanceEvidenceStepRef,
    RunCompressionRequested,
    RunMaintenanceRequested,
)
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    OccurredAt,
    RunId,
    RuntimeComponentId,
    SchemaVersion,
    StepId,
    StepSeq,
)


def _registry() -> tuple[MessageDefinitionRegistry, MessageGuideContributionRegistry]:
    registry = MessageDefinitionRegistry()
    guides = MessageGuideContributionRegistry()
    for definition in context_message_definitions():
        registry.register(definition)
    install_context_message_presentations(
        registry=registry,
        guide_registry=guides,
        additional_presentations=(),
    )
    registry.close()
    return registry, guides


def _compression_request_message(
    mode: CompactablePrefixMode = CompactablePrefixMode.CODE_HISTORY_INDEX,
    *,
    message_id: str = "compression-request-2",
) -> Message:
    return Message(
        meta=MessageMeta(
            id=MessageId(message_id),
            name=RUN_COMPRESSION_REQUESTED,
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("actor:context:run"),
            ),
            at=OccurredAt(1),
        ),
        data=RunCompressionRequested(
            context_id=ContextId("context-1"),
            run_id=RunId("run-1"),
            plan=CodeHistoryCompactionPlan(
                mode=mode,
                source_characters=0,
                source_step_range=CodeHistorySourceRange(
                    start_step_index=0, end_step_index=1
                ),
                keep_steps=1,
            ),
        ),
    )


def _maintenance_request_message() -> Message:
    return Message(
        meta=MessageMeta(
            id=MessageId("maintenance-request-1"),
            name=RUN_MAINTENANCE_REQUESTED,
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("actor:context:run"),
            ),
            at=OccurredAt(1),
        ),
        data=RunMaintenanceRequested(
            context_id=ContextId("context-1"),
            run_id=RunId("run-1"),
            effective_interval_steps=10,
            evidence_steps=(
                MaintenanceEvidenceStepRef(
                    step_id=StepId("step-1"), step_index=StepSeq(1)
                ),
            ),
        ),
    )


def test_run_presentations_and_guides_are_published_separately() -> None:
    registry, guides = _registry()
    message = _compression_request_message()
    projection = registry.resolve_presentation(message.meta.name).projector(
        message, AgentViewContext()
    )
    assert projection is not None
    assert isinstance(message.data, RunCompressionRequested)
    assert projection.data == message.data.plan.model_dump(mode="json")
    assert {
        item.contribution.contributor_id for item in guides.resolve(message.meta.name)
    } == {"special-request", "special-lane"}
    assert registry.has_presentation(STEP_REPORT)
    assert registry.has_presentation(RUN_MAINTENANCE_REQUESTED)


def test_core_guide_registry_matches_the_exact_action_and_observation_ledger() -> None:
    _definitions, guides = _registry()
    assert {
        (str(item.contribution.target), item.contribution.contributor_id)
        for item in guides.registrations()
    } == {
        ("observation.show", "truncated-value-show"),
        (str(MESSAGE_POSTED), "channel-route"),
        (str(MESSAGE_POSTED), "requester-instruction-reconcile"),
        (str(STEP_REPORT), "step-report-next-call"),
        (str(RUN_COMPRESSION_REQUESTED), "special-request"),
        (str(RUN_MAINTENANCE_REQUESTED), "special-request"),
        (str(RUN_COMPRESSION_REQUESTED), "special-lane"),
        (str(RUN_MAINTENANCE_REQUESTED), "special-lane"),
        (str(WORK_TOOL_RESULT), "work-transition-next-call"),
        ("plugin.tool-events.tool_result", "events-subscribe-next-call"),
        (str(CONTEXT_CHANGED), "job-change-next-call"),
        (str(HANDLE_READY), "terminal-read"),
        (str(CONTEXT_RESULT_DELIVERED), "delivered-file-fetch"),
        (str(STEP_WRITE_RECEIPT), "step-write-receipt"),
        (str(RUN_OPENING_BRIEF), "task-opening-brief"),
        (str(WORK_WAIT_CONDITION_FAILED), "wait-condition-reregister"),
        (str(WORK_WAIT_REPLY_REFUSED), "wait-reply-refused"),
    }


def _guide_lines(guides, message: Message, contributor_id: str) -> tuple[str, ...]:
    contributions = {
        item.contribution.contributor_id: item.contribution
        for item in guides.resolve(message.meta.name)
    }
    return contributions[contributor_id].contributor(message, AgentViewContext())


def test_special_steps_guidance_arrives_with_the_lane() -> None:
    registry, guides = _registry()
    definitions, _installer = compose_effective_message_definition_registry(registry)
    index = _compression_request_message(
        CompactablePrefixMode.CODE_HISTORY_INDEX,
        message_id="compression-index",
    )
    summary = _compression_request_message(
        CompactablePrefixMode.RETAINED_TURNS_SUMMARY,
        message_id="compression-summary",
    )
    maintenance = _maintenance_request_message()
    index_request = _guide_lines(guides, index, "special-request")
    summary_request = _guide_lines(guides, summary, "special-request")

    assert index_request != summary_request
    assert _guide_lines(guides, index, "special-lane") == _guide_lines(
        guides, summary, "special-lane"
    )
    assert _guide_lines(guides, maintenance, "special-request") == ()
    for message in (index, summary, maintenance):
        lane = _guide_lines(guides, message, "special-lane")
        per_request = _guide_lines(guides, message, "special-request")
        projected = run_message_presentation_pipeline(
            ((SchemaVersion(1), message),),
            definitions=definitions,
            guide_registry=guides,
            context=AgentViewContext(),
        )
        assert len(projected) == 1
        assert projected[0].meta.message_id == message.meta.id
        assert set(projected[0].guide) == set((*lane, *per_request))
        assert len(projected[0].guide) == len(lane) + len(per_request)


def test_special_steps_guidance_is_absent_from_a_step_that_never_opened_a_lane() -> (
    None
):
    _definitions, guides = _registry()
    assert guides.resolve(RUN_ADMITTED) == ()
