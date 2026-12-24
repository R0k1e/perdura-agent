"""Native Plugin catalog authoring and Run-local Skill activation boundaries."""

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from helpers.actor_deadline import actor_test_deadline
from helpers.context_execution import bind_responsible, read_responsible
from helpers.instance_rows import with_views
from helpers.instance_state import build_empty_instance_state
from helpers.process_scratch import process_scratch_for_tests
from perdura.abi.execution.context_operations import ContextCaller
from perdura.abi.execution.filesystem_identity import FilesystemNamespace
from perdura.abi.execution.run_owned_operations import PluginOperation, SkillOperation
from perdura.abi.plugin.ownership import PluginBinding
from perdura.abi.tool.availability import AgentRole
from perdura.app.plugin.use_cases import PluginUseCases
from perdura.app.plugin_agent_use_cases import SkillAgentUseCases
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.infra.plugin.asset_grants import SignedPluginAssetGrantAuthority
from perdura.infra.plugin.package_archive import CanonicalPluginArchiveAdapter
from perdura.infra.plugin.validation_rules import EnvironmentPluginDependencyValidator
from perdura.infra.plugin.validator import validate_plugin_declaration_shape
from perdura.kernel.context.admission import admit_run
from perdura.kernel.context.filesystem import (
    ContextFilesystemRoots,
    build_context_filesystem_projection,
)
from perdura.kernel.context.models import (
    ContextDeclarations,
    ContextRecord,
    retain_definition_pins,
)
from perdura.kernel.context.resolution import ContextLineage, resolve_context
from perdura.kernel.context.skill.commands import (
    skill_command_definitions,
    skill_message_definitions,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.instance.plugin_catalog import PluginCatalogPackage
from perdura.kernel.instance.plugins import InstancePluginState
from perdura.kernel.run.models import RunInvocation
from perdura.plugins.builtin.plugin.execution_provider import PluginExecutionProvider
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
    PluginName,
    PluginVersion,
    ResourceId,
    RunId,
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
            validate_declarations=validate_plugin_declaration_shape,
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
    for identity in ("first", "second"):
        state = admit_run(
            state,
            RunInvocation(
                context_id=context_id,
                run_id=RunId(identity),
                operation_id=OperationId(identity),
            ),
            ContextLineage(nodes=(state.record,)),
            configuration=resolve_context(ContextLineage(nodes=(state.record,))),
            responsible=read_responsible(state),
            system_recovery_ceiling=3,
        )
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
        definitions = skill_command_definitions(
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
        reducers = {item.name: item.reducer for item in skill_message_definitions()}
        for fact in facts:
            updated = reducers[fact.meta.name](current[0], fact)
            assert isinstance(updated, ContextState)
            current[0] = updated

    contexts.submit = AsyncMock(side_effect=submit)
    configurations = MagicMock()
    configurations.require_context_access = AsyncMock()
    service = SkillAgentUseCases(
        use_cases,
        runtime,
        contexts=contexts,
        configurations=configurations,
        deadline_factory=actor_test_deadline,
    )
    return service, current, contexts, configurations


def _caller(identity="first"):
    return ContextCaller(
        context_id=ContextId("research"),
        run_id=RunId(identity),
        operation_id=OperationId(f"skill-{identity}"),
    )


def test_plugin_execution_provider_registers_the_closed_catalog_operation_set():
    assert {item.name for item in PluginExecutionProvider().ops()} == {
        item.value for item in PluginOperation
    }


def test_skill_authority_is_read_only_and_rejects_unavailable_capabilities(tmp_path):
    service, current, contexts, _ = _fixture(tmp_path)
    before = current[0]
    run, available = service.require_skill_authority(
        operation=SkillOperation.ACTIVATE,
        arguments={"name": "review-code"},
        caller=_caller(),
    )
    assert run.invocation.run_id == RunId("first")
    assert tuple(item.declaration.name for item in available) == ("review-code",)
    assert current[0] == before
    with pytest.raises(ValueError, match="not effective"):
        service.require_skill_authority(
            operation=SkillOperation.ACTIVATE,
            arguments={"name": "unavailable"},
            caller=_caller(),
        )


@pytest.mark.anyio
async def test_skill_activation_changes_only_its_run_and_uses_frozen_package(tmp_path):
    service, current, contexts, _ = _fixture(tmp_path)
    before = await service.execute_skill(
        operation=SkillOperation.LIST, arguments={}, caller=_caller()
    )
    assert before[0]["state"] == "inactive"
    await service.execute_skill(
        operation=SkillOperation.ACTIVATE,
        arguments={"name": "review-code"},
        caller=_caller(),
    )
    current[0] = current[0].model_copy(
        update={
            "record": current[0].record.model_copy(
                update={"declarations": ContextDeclarations()}
            )
        }
    )
    first = await service.execute_skill(
        operation=SkillOperation.LIST, arguments={}, caller=_caller()
    )
    second = await service.execute_skill(
        operation=SkillOperation.LIST, arguments={}, caller=_caller("second")
    )
    assert first[0]["state"] == "active"
    assert second[0]["state"] == "inactive"
    assert "origin" not in first[0]
    await service.execute_skill(
        operation=SkillOperation.DEACTIVATE,
        arguments={"name": "review-code"},
        caller=_caller(),
    )
    after = await service.execute_skill(
        operation=SkillOperation.LIST, arguments={}, caller=_caller()
    )
    assert after[0]["state"] == "inactive"
    assert contexts.submit.await_count == 2


@pytest.mark.anyio
async def test_repeated_skill_transitions_are_idempotent_and_unknown_name_is_refused(
    tmp_path,
):
    service, _, _, _ = _fixture(tmp_path)
    outcomes = []
    for operation in (
        SkillOperation.DEACTIVATE,
        SkillOperation.ACTIVATE,
        SkillOperation.ACTIVATE,
        SkillOperation.DEACTIVATE,
        SkillOperation.DEACTIVATE,
    ):
        result = await service.execute_skill(
            operation=operation,
            arguments={"name": "review-code"},
            caller=_caller(),
        )
        outcomes.append((result["state"], result["changed"]))
    assert outcomes == [
        ("inactive", False),
        ("active", True),
        ("active", False),
        ("inactive", True),
        ("inactive", False),
    ]
    with pytest.raises(ValueError, match="not effective"):
        await service.execute_skill(
            operation=SkillOperation.ACTIVATE,
            arguments={"name": "unknown"},
            caller=_caller(),
        )


@pytest.mark.anyio
async def test_live_context_access_is_checked_before_skill_inventory(tmp_path):
    service, _, contexts, configurations = _fixture(tmp_path)
    configurations.require_context_access.side_effect = PermissionError(
        "Context was closed"
    )
    with pytest.raises(PermissionError, match="closed"):
        await service.execute_skill(
            operation=SkillOperation.LIST, arguments={}, caller=_caller()
        )


def test_authoring_new_returns_one_absolute_draft_and_refuses_existing_path(tmp_path):
    private = tmp_path / "private"
    private.mkdir()
    projection = build_context_filesystem_projection(
        user_namespace=FilesystemNamespace.HOST,
        context_id=ContextId("research"),
        run_id=RunId("first"),
        roots=ContextFilesystemRoots(
            workspace_namespace=FilesystemNamespace.HOST,
            workspace=tmp_path / "workspace",
            shared=tmp_path / "shared",
        ),
        user_root=(
            ContextFilesystemRoots(
                workspace_namespace=FilesystemNamespace.HOST,
                workspace=tmp_path / "workspace",
                shared=tmp_path / "shared",
            )
        ).workspace,
    )
    use_cases = _use_cases()
    result = use_cases.agent_new(
        MagicMock(),
        filesystem_projection=projection,
        name=PluginName("reader"),
        version=PluginVersion("1.0.0"),
    )
    assert Path(result["path"]).is_absolute()
    assert Path(result["path"]).is_dir()
    with pytest.raises(ValueError):
        use_cases.agent_new(
            MagicMock(),
            filesystem_projection=projection,
            name=PluginName("reader"),
            version=PluginVersion("1.0.0"),
        )
