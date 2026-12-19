"""Fresh execution admission revalidates selected Skill names against current pins."""

import pytest
from helpers.context_definitions import (
    context_message_registry,
    fixture_delivery_policy,
)
from helpers.context_execution import bind_responsible, read_responsible
from helpers.declared_waker_fixtures import project_context_batch
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.notice.message import (
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.plugin.ownership import PluginBinding
from perdura.abi.tool.availability import AgentRole
from perdura.kernel.config import StepExecutionConfig
from perdura.kernel.context.admission import admit_run
from perdura.kernel.context.commands import AdmitRun
from perdura.kernel.context.definitions import ADMIT_RUN, context_command_definitions
from perdura.kernel.context.models import (
    ContextDeclarations,
    ContextRecord,
    retain_definition_pins,
)
from perdura.kernel.context.resolution import ContextLineage, resolve_context
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.skill import ExecutionSkillPin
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


@pytest.mark.parametrize("ending", [RunPhase.WAITING, RunPhase.PAUSED, RunPhase.FAILED])
@pytest.mark.parametrize("available", [True, False])
def test_a_continued_skill_is_rebound_only_when_current_package_declares_it(
    ending: RunPhase, available: bool
) -> None:
    owner = ContextId("owner")
    old_binding = PluginBinding(
        name=PluginName("skills"),
        version=PluginVersion("1.0.0"),
        content_digest=PluginContentDigest("a" * 64),
        binding_message_id=MessageId("old-binding"),
    )
    new_binding = PluginBinding(
        name=old_binding.name,
        version=PluginVersion("2.0.0"),
        content_digest=PluginContentDigest("b" * 64),
        binding_message_id=MessageId("new-binding"),
    )
    state = bind_responsible(
        ContextState(
            record=ContextRecord(
                context_id=owner,
                parent_context_id=None,
                layer=AgentRole.PERSONAL,
                instructions="Retain selected skills",
                opened_message_id=MessageId("opened"),
                declarations=ContextDeclarations(plugin_bindings=(old_binding,)),
            ),
            definition_pins=retain_definition_pins((), (old_binding,)),
        )
    )
    state = admit_run(
        state,
        RunInvocation(
            context_id=owner,
            run_id=RunId("previous"),
            operation_id=OperationId("previous"),
        ),
        ContextLineage(nodes=(state.record,)),
        configuration=resolve_context(ContextLineage(nodes=(state.record,))),
        responsible=read_responsible(state),
        system_recovery_ceiling=3,
    )
    historical = state.runs[0].model_copy(
        update={
            "phase": ending,
            "execution_skills": (
                ExecutionSkillPin(
                    plugin_name=old_binding.name,
                    name="review",
                    activation_message_id=MessageId("old-activation"),
                ),
            ),
        }
    )
    current_bindings = (new_binding,) if available else ()
    state = state.model_copy(
        update={
            "runs": (historical,),
            "record": state.record.model_copy(
                update={
                    "declarations": ContextDeclarations(
                        plugin_bindings=current_bindings
                    )
                }
            ),
            "definition_pins": retain_definition_pins(
                state.definition_pins, current_bindings
            ),
        }
    )
    configuration = resolve_context(ContextLineage(nodes=(state.record,)))
    definitions = context_message_registry()
    commands = context_command_definitions(
        StepExecutionConfig(runtime_operation_timeout_seconds=5),
        message_definitions=definitions,
        skill_is_effective=lambda run, plugin, name: available
        and name == "review"
        and any(
            item.name == plugin and item.binding == new_binding
            for item in run.configuration.plugins
        ),
        delivery_policies=fixture_delivery_policy,
    )
    request = AdmitRun(
        invocation=RunInvocation(
            context_id=owner,
            run_id=RunId("fresh"),
            operation_id=OperationId("fresh"),
            wake_message_id=MessageId("wake"),
        ),
        lineage=ContextLineage(nodes=(state.record,)),
        configuration=configuration,
        responsible=read_responsible(state),
        message_id=MessageId("admitted"),
        occurred_at=OccurredAt(2),
        source=RuntimeMessageSource(
            kind=MessageSourceKind.RUNTIME,
            content_authority=MessageAuthority.RUNTIME,
            component_id=RuntimeComponentId("test"),
        ),
        system_recovery_ceiling=3,
    )
    command = next(item for item in commands if item.name == ADMIT_RUN)
    admitted = project_context_batch(state, command.decision(request, state))
    assert admitted.runs[0] == historical
    assert admitted.runs[-1].configuration == configuration
    selected = admitted.runs[-1].execution_skills
    assert tuple(pin.name for pin in selected) == (("review",) if available else ())
    if available:
        assert (
            selected[0].activation_message_id
            != historical.execution_skills[0].activation_message_id
        )
