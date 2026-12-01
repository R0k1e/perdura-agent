"""Present a special Run request and the obligation of its isolated lane."""

from perdura.abi.notice.message import Message
from perdura.abi.notice.message_transform import (
    AgentViewContext,
    AgentVisibleMessageProjection,
    MessageGuideContribution,
    MessagePresentation,
)
from perdura.kernel.execution.message_visibility import (
    RUN_COMPRESSION_REQUEST_VISIBILITY,
    RUN_MAINTENANCE_REQUEST_VISIBILITY,
)
from perdura.kernel.execution.presentation_guide_rules import (
    _SPECIAL_REQUEST_GUIDE_RULE,
    _SPECIAL_STEPS_COMPRESSION_GUIDE_RULE,
    _SPECIAL_STEPS_MAINTENANCE_GUIDE_RULE,
    _special_steps_compression_guide,
    _special_steps_maintenance_guide,
    _SpecialRequestGuide,
)
from perdura.kernel.messaging.definition_registry import MessageDefinitionRegistry
from perdura.kernel.messaging.presentation_registry import (
    MessageGuideContributionRegistry,
)
from perdura.kernel.run.special_requests import (
    RUN_COMPRESSION_REQUESTED,
    RUN_MAINTENANCE_REQUESTED,
    RunCompressionRequested,
    RunMaintenanceRequested,
)


def _present(
    message: Message, context: AgentViewContext
) -> AgentVisibleMessageProjection:
    del context
    payload = message.data
    if isinstance(payload, RunCompressionRequested):
        data = payload.plan.model_dump(mode="json")
    elif isinstance(payload, RunMaintenanceRequested):
        data = {
            "effective_interval_steps": payload.effective_interval_steps,
            "evidence_steps": [
                int(reference.step_index) for reference in payload.evidence_steps
            ],
        }
    else:
        raise TypeError("Special request presentation requires its canonical payload")
    return AgentVisibleMessageProjection(data=data)


def _request_guide(message: Message, context: AgentViewContext) -> tuple[str, ...]:
    del context
    return _SpecialRequestGuide()(message.data)


def _compression_guide(message: Message, context: AgentViewContext) -> tuple[str, ...]:
    del context
    return _special_steps_compression_guide(message.data)


def _maintenance_guide(message: Message, context: AgentViewContext) -> tuple[str, ...]:
    del context
    return _special_steps_maintenance_guide(message.data)


def install_special_run_presentations(
    registry: MessageDefinitionRegistry, guides: MessageGuideContributionRegistry
) -> None:
    for name, visibility, contributor, rule in (
        (
            RUN_COMPRESSION_REQUESTED,
            RUN_COMPRESSION_REQUEST_VISIBILITY,
            _compression_guide,
            _SPECIAL_STEPS_COMPRESSION_GUIDE_RULE,
        ),
        (
            RUN_MAINTENANCE_REQUESTED,
            RUN_MAINTENANCE_REQUEST_VISIBILITY,
            _maintenance_guide,
            _SPECIAL_STEPS_MAINTENANCE_GUIDE_RULE,
        ),
    ):
        registry.register_presentation(
            name,
            MessagePresentation(projector=_present),
            owner="core.run",
            visibility=visibility,
        )
        guides.register(
            MessageGuideContribution(
                target=name,
                contributor_id="special-request",
                contributor=_request_guide,
                injection_rule=_SPECIAL_REQUEST_GUIDE_RULE,
            ),
            owner="core.run",
        )
        guides.register(
            MessageGuideContribution(
                target=name,
                contributor_id="special-lane",
                contributor=contributor,
                injection_rule=rule,
            ),
            owner="core.run",
        )
