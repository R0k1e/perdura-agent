"""Skill activation belongs to an admitted Run and its frozen Plugin pins."""

from __future__ import annotations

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

_CONTEXT = ContextId("research")
_PLUGIN = PluginName("research-skills")
_SOURCE = RuntimeMessageSource(
    kind=MessageSourceKind.RUNTIME,
    content_authority=MessageAuthority.RUNTIME,
    component_id=RuntimeComponentId("test"),
)


def _state() -> ContextState:
    binding = PluginBinding(
        name=_PLUGIN,
        version=PluginVersion("1.0.0"),
        content_digest=PluginContentDigest("a" * 64),
        binding_message_id=MessageId("bound"),
    )
    initial = bind_responsible(
        ContextState(
            record=ContextRecord(
                context_id=_CONTEXT,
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
        lineage = ContextLineage(nodes=(initial.record,))
        initial = admit_run(
            initial,
            RunInvocation(
                context_id=_CONTEXT,
                run_id=RunId(name),
                operation_id=OperationId(name),
            ),
            lineage,
            configuration=resolve_context(lineage),
            responsible=read_responsible(initial),
            system_recovery_ceiling=3,
        )
    return initial


def _apply(state: ContextState, request, *, available: bool = True) -> ContextState:
    definitions = skill_command_definitions(
        skill_is_effective=lambda run, plugin, name: (
            available and plugin == _PLUGIN and name == "review"
        )
    )
    definition = next(item for item in definitions if item.input_model is type(request))
    assert definition.authorizer(request, state)
    messages = definition.decision(request, state)
    reducers = {item.name: item for item in skill_message_definitions()}
    for message in messages:
        state = reducers[message.meta.name].reducer(state, message)
    return state


def _activate(run_id: str = "first") -> ActivateRunSkill:
    return ActivateRunSkill(
        context_id=_CONTEXT,
        run_id=RunId(run_id),
        plugin_name=_PLUGIN,
        name="review",
        message_id=MessageId(f"activate-{run_id}"),
        occurred_at=OccurredAt(1),
        source=_SOURCE,
    )


def test_activate_and_deactivate_change_only_the_target_runs_skills() -> None:
    state = _state()
    activation = _activate()

    live_binding_removed = state.model_copy(
        update={
            "record": state.record.model_copy(
                update={"declarations": ContextDeclarations()}
            )
        }
    )
    active = _apply(live_binding_removed, activation)

    first_skills = run_by_id(active, RunId("first")).execution_skills
    assert len(first_skills) == 1
    assert first_skills[0].plugin_name == _PLUGIN
    assert first_skills[0].name == "review"
    assert run_by_id(active, RunId("second")).execution_skills == ()

    with pytest.raises(RunSkillRefused):
        _apply(active, activation)

    inactive = _apply(
        active,
        DeactivateRunSkill(
            context_id=_CONTEXT,
            run_id=RunId("first"),
            name="review",
            message_id=MessageId("deactivate-first"),
            occurred_at=OccurredAt(2),
            source=_SOURCE,
        ),
    )
    assert run_by_id(inactive, RunId("first")).execution_skills == ()


def test_activate_rejects_unavailable_skill_and_deactivate_rejects_inactive_skill() -> (
    None
):
    with pytest.raises(RunSkillRefused):
        _apply(_state(), _activate(), available=False)

    with pytest.raises(RunSkillRefused):
        _apply(
            _state(),
            DeactivateRunSkill(
                context_id=_CONTEXT,
                run_id=RunId("first"),
                name="review",
                message_id=MessageId("deactivate-inactive"),
                occurred_at=OccurredAt(2),
                source=_SOURCE,
            ),
        )
