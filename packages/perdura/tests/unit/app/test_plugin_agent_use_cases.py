"""Native Plugin catalog authoring and Skill activation boundaries."""

from unittest.mock import AsyncMock, MagicMock

import pytest
from helpers.actor_deadline import actor_test_deadline
from helpers.context_execution import bind_responsible
from helpers.instance_rows import with_views
from helpers.instance_state import build_empty_instance_state
from helpers.native_work import CODE_CLAIM, INFERENCE, with_code, with_inference
from helpers.process_scratch import process_scratch_for_tests
from perdura.abi.execution.context_operations import ContextCaller
from perdura.abi.execution.run_owned_operations import PluginOperation, SkillOperation
from perdura.abi.execution.syscall import (
    CodeRunOperationOrigin,
    OperationPhase,
    SyscallName,
    SyscallRequest,
)
from perdura.abi.json import JsonObject, JsonValue
from perdura.abi.notice.message import MessageAuthority
from perdura.abi.plugin.ownership import PluginBinding
from perdura.abi.tool.availability import AgentRole
from perdura.app.plugin.use_cases import PluginUseCases
from perdura.app.plugin_agent_use_cases import SkillAgentUseCases
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.infra.plugin.asset_grants import SignedPluginAssetGrantAuthority
from perdura.infra.plugin.package_archive import CanonicalPluginArchiveAdapter
from perdura.infra.plugin.validation_rules import EnvironmentPluginDependencyValidator
from perdura.infra.plugin.validation_sandbox import run_sandbox_checks
from perdura.kernel.context.models import (
    ContextDeclarations,
    ContextRecord,
    retain_definition_pins,
)
from perdura.kernel.context.resolution import ContextLineage, resolve_context
from perdura.kernel.context.skill.commands import (
    inference_skill_command_definitions,
    inference_skill_message_definitions,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.instance.plugin_catalog import PluginCatalogPackage
from perdura.kernel.instance.plugins import InstancePluginState
from perdura.kernel.operation.records import NativeOperationRecord, NativeOperationState
from perdura.plugins.builtin.plugin.execution_provider import PluginExecutionProvider
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
    ResourceId,
)


def _use_cases() -> PluginUseCases:
    return PluginUseCases(
        PluginRegistry(),
        MagicMock(),
        MagicMock(),
        MagicMock(),
        MagicMock(),
        CanonicalPluginArchiveAdapter(
            process_scratch_for_tests(),
            validate_declarations=run_sandbox_checks,
        ),
        SignedPluginAssetGrantAuthority.create(),
        EnvironmentPluginDependencyValidator(),
    )


def _fixture(tmp_path):
    source = tmp_path / "review"
    source.mkdir()
    (source / "SKILL.md").write_text(
        "---\nname: review-code\ndescription: Review the complete change.\n"
        "metadata:\n  when_to_use: When a change is ready for inspection.\n"
        '  version: "1.0.0"\n---\n# Review\n',
        encoding="utf-8",
    )
    package = CanonicalPluginArchiveAdapter(process_scratch_for_tests()).build(source)
    pin = PluginBinding(
        name=package.manifest.name,
        version=package.manifest.version,
        content_digest=package.content_digest,
        binding_message_id=MessageId("bound"),
    )
    context_id = ContextId("research")
    state = bind_responsible(
        ContextState(
            record=ContextRecord(
                context_id=context_id,
                parent_context_id=None,
                layer=AgentRole.PERSONAL,
                title="Research",
                instructions="Read",
                opened_message_id=MessageId("opened"),
                declarations=ContextDeclarations(plugin_bindings=(pin,)),
            ),
            definition_pins=retain_definition_pins((), (pin,)),
        )
    )
    state = with_code(with_inference(state))
    catalog_package = PluginCatalogPackage(
        name=pin.name,
        version=pin.version,
        content_digest=pin.content_digest,
        package_id=ResourceId("package"),
        manifest=package.manifest,
        admission_message_id=MessageId("admitted"),
        admitted_for=context_id,
    )
    runtime = MagicMock()
    runtime.state = with_views(
        build_empty_instance_state(),
        plugins=InstancePluginState(packages=(catalog_package,)),
    )
    runtime.command_time.return_value = OccurredAt(3)
    runtime.instance_resource_service.return_value.read.return_value = package.content
    use_cases = _use_cases()
    contexts = MagicMock()
    current = [state]
    contexts.resident_state.side_effect = lambda context_id: current[0]

    async def submit(context_id, command, *, deadline):
        assert context_id == current[0].record.context_id
        definitions = inference_skill_command_definitions(
            skill_is_effective=lambda configuration, plugin, name: any(
                item.plugin_name == plugin and item.declaration.name == name
                for item in use_cases.effective_skills(
                    runtime, configuration=configuration
                )
            )
        )
        definition = next(item for item in definitions if item.name == command.name)
        assert definition.authorizer(command.data, current[0])
        facts = definition.decision(command.data, current[0])
        reducers = {
            item.name: item.reducer for item in inference_skill_message_definitions()
        }
        for fact in facts:
            updated = reducers[fact.meta.name](current[0], fact)
            assert isinstance(updated, ContextState)
            current[0] = updated

    contexts.submit = AsyncMock(side_effect=submit)
    configurations = MagicMock()
    configurations.require_context_access = AsyncMock()
    configurations.inference_execution = AsyncMock()
    configurations.resident_configuration.return_value = resolve_context(
        ContextLineage(nodes=(state.record,))
    )
    service = SkillAgentUseCases(
        use_cases,
        runtime,
        contexts=contexts,
        configurations=configurations,
        deadline_factory=actor_test_deadline,
    )
    return service, current, contexts, configurations


def _call(
    current: list[ContextState], operation: SkillOperation, arguments: JsonObject
) -> ContextCaller:
    """The Context's code calls once; the call is open while it is answered."""

    context_id = current[0].record.context_id
    operation_id = OperationId(f"skill-{len(current[0].operations.operations)}")
    record = NativeOperationRecord(
        host_handle_source_operation_id=None,
        operation_id=operation_id,
        context_id=context_id,
        run_id=None,
        origin=CodeRunOperationOrigin(claim_message_id=CODE_CLAIM),
        request=SyscallRequest(
            name=SyscallName(operation.value),
            result_authority=MessageAuthority.RUNTIME,
            arguments=arguments,
        ),
        request_message_id=MessageId(f"{operation_id}:requested"),
        requested_at=OccurredAt(3),
        deadline_at=OccurredAt(30),
        phase=OperationPhase.EXECUTING,
    )
    current[0] = current[0].model_copy(
        update={
            "operations": NativeOperationState(
                operations=(*current[0].operations.operations, record)
            )
        }
    )
    return ContextCaller(context_id=context_id, run_id=None, operation_id=operation_id)


async def _skill(
    service: SkillAgentUseCases,
    current: list[ContextState],
    operation: SkillOperation,
    arguments: JsonObject | None = None,
) -> JsonValue:
    arguments = arguments or {}
    return await service.execute_skill(
        operation=operation,
        arguments=arguments,
        caller=_call(current, operation, arguments),
    )


def test_plugin_execution_provider_registers_the_closed_catalog_operation_set():
    assert {item.name for item in PluginExecutionProvider().ops()} == {
        item.value for item in PluginOperation
    }


def test_skill_authority_is_read_only_and_rejects_unavailable_capabilities(tmp_path):
    service, current, contexts, _ = _fixture(tmp_path)
    caller = _call(current, SkillOperation.ACTIVATE, {"name": "review-code"})
    before = current[0]
    inference, available = service.require_skill_authority(
        operation=SkillOperation.ACTIVATE,
        arguments={"name": "review-code"},
        caller=caller,
    )
    assert inference.origin.operation_id == INFERENCE
    assert tuple(item.declaration.name for item in available) == ("review-code",)
    assert current[0] == before
    with pytest.raises(ValueError, match="not effective"):
        service.require_skill_authority(
            operation=SkillOperation.ACTIVATE,
            arguments={"name": "unavailable"},
            caller=caller,
        )


@pytest.mark.anyio
async def test_code_activates_and_deactivates_a_skill_of_its_inference(tmp_path):
    service, current, contexts, _ = _fixture(tmp_path)
    name = {"name": "review-code"}
    states = []
    for change in (None, SkillOperation.ACTIVATE, SkillOperation.DEACTIVATE):
        if change is not None:
            await _skill(service, current, change, name)
        listed = await _skill(service, current, SkillOperation.LIST)
        assert isinstance(listed, list)
        (skill,) = listed
        assert isinstance(skill, dict)
        assert "origin" not in skill
        states.append(skill["state"])
    assert states == ["inactive", "active", "inactive"]
    assert contexts.submit.await_count == 2


@pytest.mark.anyio
async def test_a_call_that_has_ended_changes_no_skill(tmp_path):
    service, current, contexts, _ = _fixture(tmp_path)
    name = {"name": "review-code"}
    caller = _call(current, SkillOperation.ACTIVATE, name)
    current[0] = current[0].model_copy(update={"operations": NativeOperationState()})
    with pytest.raises(ValueError, match="live CodeRun call"):
        await service.execute_skill(
            operation=SkillOperation.ACTIVATE, arguments=name, caller=caller
        )
    contexts.submit.assert_not_awaited()


@pytest.mark.anyio
async def test_repeated_skill_transitions_are_idempotent_and_unknown_name_is_refused(
    tmp_path,
):
    service, current, _, _ = _fixture(tmp_path)
    outcomes = []
    for operation in (
        SkillOperation.DEACTIVATE,
        SkillOperation.ACTIVATE,
        SkillOperation.ACTIVATE,
        SkillOperation.DEACTIVATE,
        SkillOperation.DEACTIVATE,
    ):
        result = await _skill(service, current, operation, {"name": "review-code"})
        outcomes.append((result["state"], result["changed"]))
    assert outcomes == [
        ("inactive", False),
        ("active", True),
        ("active", False),
        ("inactive", True),
        ("inactive", False),
    ]
    with pytest.raises(ValueError, match="not effective"):
        await _skill(service, current, SkillOperation.ACTIVATE, {"name": "unknown"})


@pytest.mark.anyio
async def test_live_context_access_is_checked_before_skill_inventory(tmp_path):
    service, current, _, configurations = _fixture(tmp_path)
    configurations.require_context_access.side_effect = PermissionError(
        "Context was closed"
    )
    with pytest.raises(PermissionError, match="closed"):
        await _skill(service, current, SkillOperation.LIST)
