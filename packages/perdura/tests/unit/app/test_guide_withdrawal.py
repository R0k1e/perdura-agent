"""A run that withdraws the guide contributes nothing from the guide stage.

GUIDE-001. The withdrawal reaches the pipeline through the exclusion
`run_message_presentation_pipeline` already accepts, so what these exercise is
the resolved owner set and its effect on a real projection -- no second
parameter, no bypass in the pipeline, and no branch in a contributor.
"""

from __future__ import annotations

import pytest
from perdura.abi.notice.message import (
    Message,
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_definition import MessageDefinition, MessageScope
from perdura.abi.notice.message_name import parse_message_name
from perdura.abi.notice.message_transform import (
    AgentViewContext,
    AgentVisibleMessageProjection,
    MessageGuideContribution,
    MessagePresentation,
)
from perdura.abi.notice.message_visibility import (
    ContextBroadcastAudience,
    MessageVisibility,
    WakeAlways,
)
from perdura.abi.tool.availability import AgentRole
from perdura.app.ablation_surfaces import resolved_guide_owner_exclusion
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.kernel.ablation import AblationPolicy, ResearchSubAblation
from perdura.kernel.agent.notice.message_transform_pipeline import (
    run_message_presentation_pipeline,
)
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.context.resolution import ContextLineage, resolve_context
from perdura.kernel.messaging.definition_installation import (
    EffectiveMessageDefinitionRegistry,
    compose_effective_message_definition_registry,
)
from perdura.kernel.messaging.definition_registry import MessageDefinitionRegistry
from perdura.kernel.messaging.presentation_registry import (
    MessageGuideContributionRegistry,
)
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    OccurredAt,
    RuntimeComponentId,
    SchemaVersion,
)
from pydantic import BaseModel, ConfigDict

_TARGET = "test.visible"
#: One runtime-owned contribution and one Plugin-owned one. The complete
#: runtime never withdraws a `core.` owner, so a rule that empties the guide
#: has to reach past the effective-owner rule rather than reuse it.
_RUNTIME_OWNER = "core.test"
_PLUGIN_OWNER = "tool-test"
_BROADCAST_VISIBILITY = MessageVisibility(
    audience=ContextBroadcastAudience(),
    wake=WakeAlways(),
)


class _Payload(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    text: str


def _reduce(state: BaseModel, message: Message) -> BaseModel:
    del message
    return state


def _message() -> Message:
    return Message(
        meta=MessageMeta(
            id=MessageId("message-1"),
            name=parse_message_name(_TARGET),
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("actor:test"),
            ),
            at=OccurredAt(1.0),
        ),
        data=_Payload(text="message-1"),
    )


def _presented(
    message: Message, context: AgentViewContext
) -> AgentVisibleMessageProjection:
    del context
    return AgentVisibleMessageProjection(data=message.data)


def _definitions() -> EffectiveMessageDefinitionRegistry:
    definitions = MessageDefinitionRegistry()
    target = parse_message_name(_TARGET)
    definitions.register(
        MessageDefinition(
            name=target,
            scope=MessageScope.CONTEXT,
            payload=_Payload,
            schema_version=SchemaVersion(1),
            reducer=_reduce,
        )
    )
    definitions.register_presentation(
        target,
        MessagePresentation(projector=_presented),
        owner="test",
        visibility=_BROADCAST_VISIBILITY,
    )
    definitions.close()
    effective, _installer = compose_effective_message_definition_registry(definitions)
    return effective


def _registry_with_two_guide_owners() -> PluginRegistry:
    registry = PluginRegistry()
    target = parse_message_name(_TARGET)
    for owner in (_RUNTIME_OWNER, _PLUGIN_OWNER):
        registry.register_message_guide_contribution(
            MessageGuideContribution(
                target=target,
                contributor_id=owner,
                contributor=lambda message, context, owner=owner: (f"call {owner}",),
                injection_rule=(
                    "Runs when this Message is projected to the Agent; adds "
                    "test guidance."
                ),
            ),
            owner=owner,
        )
    return registry


def _guide_for(excluded_owners: frozenset[str]) -> tuple[str, ...]:
    visible = run_message_presentation_pipeline(
        ((SchemaVersion(1), _message()),),
        definitions=_definitions(),
        guide_registry=_registry_with_two_guide_owners().message_guide_registry,
        context=AgentViewContext(),
        excluded_guide_owners=excluded_owners,
    )
    return visible[0].guide


def _withdrawn() -> AblationPolicy:
    return AblationPolicy(
        research=ResearchSubAblation(
            guide=False,
            reason="measure whether the guide carries next-action information",
        )
    )


def _resolved(policy: AblationPolicy) -> frozenset[str]:
    registry = _registry_with_two_guide_owners()
    return resolved_guide_owner_exclusion(
        policy, registry, registry.message_guide_registry
    )(
        configuration=resolve_context(
            ContextLineage(
                nodes=(
                    ContextRecord(
                        context_id=ContextId("context-1"),
                        parent_context_id=None,
                        layer=AgentRole.PERSONAL,
                        title="Test",
                        goal="",
                    ),
                )
            )
        ),
    )


def test_a_withdrawn_guide_excludes_every_registered_owner() -> None:
    assert _resolved(_withdrawn()) == frozenset({_RUNTIME_OWNER, _PLUGIN_OWNER})


def test_the_complete_runtime_never_withdraws_a_runtime_owned_guide() -> None:
    """The two rules differ exactly where the withdrawal has to reach.

    `excluded_message_guide_owners` answers "which owner is not effective for
    this Task" and leaves every `core.` owner alone by construction, so the
    withdrawn set is a strict superset of it rather than the same answer
    computed twice.
    """

    complete = _resolved(AblationPolicy())

    assert _RUNTIME_OWNER not in complete
    assert complete < _resolved(_withdrawn())


def test_a_withdrawn_guide_leaves_the_guide_stage_contributing_nothing() -> None:
    assert _guide_for(_resolved(_withdrawn())) == ()


def test_the_complete_runtime_still_carries_the_runtime_owned_contribution() -> None:
    """The same projection under the complete runtime, so the contrast is real.

    `_PLUGIN_OWNER` is absent here because no Plugin of that name is bound,
    which is the effective-owner rule doing its ordinary job. The runtime's
    own contribution is the one the withdrawal has to remove and the
    effective-owner rule never would.
    """

    assert _guide_for(_resolved(AblationPolicy())) == (f"call {_RUNTIME_OWNER}",)


@pytest.mark.parametrize("enabled", [True, False])
def test_runtime_guides_outside_the_plugin_registry_follow_the_same_ablation(
    enabled: bool,
) -> None:
    plugins = PluginRegistry()
    guides = MessageGuideContributionRegistry()
    guides.register(
        MessageGuideContribution(
            target=parse_message_name(_TARGET),
            contributor_id="runtime-separate",
            contributor=lambda message, context: (str(message.meta.id),),
            injection_rule="Runs for the recorded test Message.",
        ),
        owner=_RUNTIME_OWNER,
    )
    configuration = resolve_context(
        ContextLineage(
            nodes=(
                ContextRecord(
                    context_id=ContextId("context-separate"),
                    parent_context_id=None,
                    layer=AgentRole.PERSONAL,
                    title="Separate core guide",
                    goal="",
                ),
            )
        )
    )
    excluded = resolved_guide_owner_exclusion(
        AblationPolicy() if enabled else _withdrawn(), plugins, guides
    )(configuration=configuration)
    visible = run_message_presentation_pipeline(
        ((SchemaVersion(1), _message()),),
        definitions=_definitions(),
        guide_registry=guides,
        context=AgentViewContext(),
        excluded_guide_owners=excluded,
    )

    assert plugins.message_guide_registry.registrations() == ()
    assert visible[0].guide == ((str(_message().meta.id),) if enabled else ())
