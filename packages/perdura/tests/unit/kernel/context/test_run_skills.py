"""Skill activation belongs to one admitted Run and its frozen Plugin pins."""

import pytest
from helpers.context_execution import bind_responsible, read_responsible
from perdura.abi.notice.message import (
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.plugin.ownership import PluginBinding
from perdura.abi.tool.availability import AgentRole
from perdura.kernel.context.admission import admit_run
from perdura.kernel.context.models import (
    ContextDeclarations,
    ContextRecord,
    retain_definition_pins,
)
from perdura.kernel.context.resolution import ContextLineage, resolve_context
from perdura.kernel.context.skill.commands import (
    ActivateRunSkill,
    DeactivateRunSkill,
    RunSkillRefused,
    skill_command_definitions,
    skill_message_definitions,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.legacy.runs import run_by_id
from perdura.kernel.run.models import RunInvocation
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
    PluginContentDigest,
    PluginName,
    PluginVersion,
    RunId,
    RuntimeComponentId,
)


def _state() -> ContextState:
    context_id = ContextId("research")
    binding = PluginBinding(
        name=PluginName("research-skills"),
        version=PluginVersion("1.0.0"),
        content_digest=PluginContentDigest("a" * 64),
        binding_message_id=MessageId("bound"),
    )
    initial = bind_responsible(
        ContextState(
            record=ContextRecord(
                context_id=context_id,
                parent_context_id=None,
                layer=AgentRole.PERSONAL,
                title="Research",
                instructions="Investigate",
                opened_message_id=MessageId("opened"),
                declarations=ContextDeclarations(plugin_bindings=(binding,)),
            ),
            definition_pins=retain_definition_pins((), (binding,)),
        )
    )
    for name in ("first", "second"):
        initial = admit_run(
            initial,
            RunInvocation(
                context_id=context_id,
                run_id=RunId(name),
                operation_id=OperationId(name),
            ),
            ContextLineage(nodes=(initial.record,)),
            configuration=resolve_context(ContextLineage(nodes=(initial.record,))),
            responsible=read_responsible(initial),
            system_recovery_ceiling=3,
        )
    return initial


def _apply(state, request, *, available=True):
    commands = skill_command_definitions(
        skill_is_effective=lambda run, plugin, name: available
        and plugin == PluginName("research-skills")
        and name == "review"
    )
    definition = next(item for item in commands if item.input_model is type(request))
    assert definition.authorizer(request, state)
    messages = definition.decision(request, state)
    definitions = {item.name: item for item in skill_message_definitions()}
    for message in messages:
        state = definitions[message.meta.name].reducer(state, message)
    return state


def _activate(run_id="first"):
    return ActivateRunSkill(
        context_id=ContextId("research"),
        run_id=RunId(run_id),
        plugin_name=PluginName("research-skills"),
        name="review",
        message_id=MessageId(f"activate-{run_id}"),
        occurred_at=OccurredAt(1),
        source=RuntimeMessageSource(
            kind=MessageSourceKind.RUNTIME,
            content_authority=MessageAuthority.RUNTIME,
            component_id=RuntimeComponentId("test"),
        ),
    )


def test_activation_is_run_local_and_uses_frozen_binding_after_live_release():
    state = _state()
    released = state.model_copy(
        update={
            "record": state.record.model_copy(
                update={"declarations": ContextDeclarations()}
            )
        }
    )
    active = _apply(released, _activate())
    assert run_by_id(active, RunId("first")).execution_skills[0].name == "review"
    assert run_by_id(active, RunId("second")).execution_skills == ()
    with pytest.raises(RunSkillRefused):
        _apply(active, _activate())
    inactive = _apply(
        active,
        DeactivateRunSkill(
            context_id=ContextId("research"),
            run_id=RunId("first"),
            name="review",
            message_id=MessageId("deactivate"),
            occurred_at=OccurredAt(2),
            source=_activate().source,
        ),
    )
    assert run_by_id(inactive, RunId("first")).execution_skills == ()


def test_an_unavailable_skill_cannot_be_activated():
    with pytest.raises(RunSkillRefused):
        _apply(_state(), _activate(), available=False)
