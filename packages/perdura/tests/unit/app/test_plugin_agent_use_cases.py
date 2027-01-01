"""Native Plugin catalog authoring and the Skills code changes for its Inference."""

from pathlib import Path
from typing import NamedTuple, cast
from unittest.mock import AsyncMock, MagicMock

import pytest
from helpers.actor_deadline import actor_test_deadline
from helpers.context_store import CONTEXT, open_context_store
from helpers.conversation_rows import code_call, code_claim
from helpers.instance_rows import package_resources, with_views
from helpers.instance_state import build_empty_instance_state
from helpers.process_scratch import process_scratch_for_tests
from helpers.stored_context import StoredContext
from helpers.work_rows import queued_inference
from perdura.abi.execution.context_operations import ContextCaller
from perdura.abi.execution.run_owned_operations import PluginOperation, SkillOperation
from perdura.abi.json import JsonObject
from perdura.abi.plugin.ownership import PluginBinding
from perdura.app.context_actor_access import ContextActorAccess
from perdura.app.plugin.use_cases import PluginUseCases
from perdura.app.plugin_agent_use_cases import SkillAgentUseCases
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.infra.plugin.asset_grants import SignedPluginAssetGrantAuthority
from perdura.infra.plugin.package_archive import CanonicalPluginArchiveAdapter
from perdura.infra.plugin.validation_rules import EnvironmentPluginDependencyValidator
from perdura.infra.plugin.validation_sandbox import run_sandbox_checks
from perdura.kernel.context.configuration_rows import keep_configuration
from perdura.kernel.context.models import ContextDeclarations
from perdura.kernel.context.resolution import ContextLineage, resolve_context
from perdura.kernel.context.rows import (
    INFERENCE,
    ContextTransaction,
    context_record,
    latest,
)
from perdura.kernel.context.skill_rows import skill_commands
from perdura.kernel.instance.plugin_catalog import PluginCatalogPackage
from perdura.kernel.instance.plugins import InstancePluginState
from perdura.plugins.builtin.plugin.execution_provider import PluginExecutionProvider
from perdura.primitive.identities import (
    MessageId,
    OccurredAt,
    OperationId,
    ResourceId,
)

pytestmark = pytest.mark.anyio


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


class _Running(NamedTuple):
    """Code that runs for an Inference whose Context binds one Skill package."""

    service: SkillAgentUseCases
    context: StoredContext
    configurations: MagicMock

    async def calls(
        self, call: str, operation: SkillOperation, name: str | None = "review-code"
    ) -> ContextCaller:
        """The code makes one call; every call has its own identity."""

        arguments = {} if name is None else {"name": name}
        made = code_call(call, operation.value, arguments)
        made = made.model_copy(
            update={
                "origin": made.origin.model_copy(
                    update={"claim_message_id": code_claim("code").claim_id}
                )
            }
        )
        await self.context.store.step(lambda tx: tx.put(made))
        return ContextCaller(
            context_id=CONTEXT, run_id=None, operation_id=made.operation_id
        )

    async def asks(
        self, call: str, operation: SkillOperation, name: str | None = "review-code"
    ) -> object:
        arguments: JsonObject = {} if name is None else {"name": name}
        return await self.service.execute_skill(
            operation=operation,
            arguments=arguments,
            caller=await self.calls(call, operation, name),
        )

    async def lists(self, call: str) -> str:
        listed = await self.asks(call, SkillOperation.LIST, None)
        assert isinstance(listed, list) and len(listed) == 1
        shown = listed[0]
        assert isinstance(shown, dict)
        assert shown["name"] == "review-code"
        assert "origin" not in shown
        return str(shown["state"])


async def _running(tmp_path: Path) -> _Running:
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
    store = await open_context_store(tmp_path / "domain.db", code_claim("code"))
    record = await store.read(context_record)
    configuration = resolve_context(
        ContextLineage(
            nodes=(
                record.model_copy(
                    update={"declarations": ContextDeclarations(plugin_bindings=(pin,))}
                ),
            )
        )
    )

    def admits(tx: ContextTransaction) -> None:
        kept = keep_configuration(tx, configuration)
        tx.put(queued_inference("turn", configuration_ref=kept))

    await store.step(admits)
    packages = (
        PluginCatalogPackage(
            name=pin.name,
            version=pin.version,
            content_digest=pin.content_digest,
            package_id=ResourceId("package"),
            manifest=package.manifest,
            admission_message_id=MessageId("admitted"),
            admitted_for=CONTEXT,
        ),
    )
    runtime = MagicMock()
    runtime.state = with_views(
        build_empty_instance_state(),
        plugins=InstancePluginState(packages=packages),
        resources=package_resources(packages, package.content),
    )
    runtime.command_time.return_value = OccurredAt(3)
    runtime.instance_resource_service.return_value.content.return_value = (
        package.content
    )
    use_cases = _use_cases()
    context = StoredContext(
        store,
        commands=skill_commands(
            lambda held, plugin, name: any(
                item.plugin_name == plugin and item.declaration.name == name
                for item in use_cases.effective_skills(runtime, configuration=held)
            )
        ),
    )
    configurations = MagicMock()
    configurations.resident_configuration.return_value = configuration
    configurations.require_context_access = AsyncMock()
    configurations.inference_execution = AsyncMock()
    service = SkillAgentUseCases(
        use_cases,
        runtime,
        contexts=cast("ContextActorAccess", context),
        configurations=configurations,
        deadline_factory=actor_test_deadline,
    )
    return _Running(service, context, configurations)


def test_plugin_execution_provider_registers_the_closed_catalog_operation_set() -> None:
    assert {item.name for item in PluginExecutionProvider().ops()} == {
        item.value for item in PluginOperation
    }


async def test_skill_authority_is_read_only_and_rejects_unavailable_capabilities(
    tmp_path: Path,
) -> None:
    code = await _running(tmp_path)
    caller = await code.calls("on", SkillOperation.ACTIVATE)
    before = await code.context.store.everything()

    call, available = await code.service.require_skill_authority(
        operation=SkillOperation.ACTIVATE,
        arguments={"name": "review-code"},
        caller=caller,
    )

    assert call.inference.origin.operation_id == OperationId("turn")
    assert call.claim == code_claim("code")
    assert tuple(item.declaration.name for item in available) == ("review-code",)
    with pytest.raises(ValueError, match="not effective"):
        await code.service.require_skill_authority(
            operation=SkillOperation.ACTIVATE,
            arguments={"name": "unavailable"},
            caller=caller,
        )
    # The call was made to activate, and it allows nothing else.
    with pytest.raises(ValueError, match="actual live CodeRun call"):
        await code.service.require_skill_authority(
            operation=SkillOperation.DEACTIVATE,
            arguments={"name": "review-code"},
            caller=caller,
        )
    assert await code.context.store.everything() == before
    await code.context.store.log.close()


async def test_a_skill_is_active_for_the_inference_whose_code_asked(
    tmp_path: Path,
) -> None:
    code = await _running(tmp_path)

    assert await code.lists("list-1") == "inactive"
    await code.asks("on", SkillOperation.ACTIVATE)
    assert await code.lists("list-2") == "active"
    inference = await code.context.store.read(lambda rows: latest(rows, INFERENCE))
    assert inference is not None
    assert [pin.name for pin in inference.effective_skills] == ["review-code"]
    await code.asks("off", SkillOperation.DEACTIVATE)
    assert await code.lists("list-3") == "inactive"
    assert len(code.context.submitted) == 2
    await code.context.store.log.close()


async def test_repeated_skill_transitions_are_idempotent_and_unknown_name_is_refused(
    tmp_path: Path,
) -> None:
    code = await _running(tmp_path)
    outcomes = []
    for number, operation in enumerate(
        (
            SkillOperation.DEACTIVATE,
            SkillOperation.ACTIVATE,
            SkillOperation.ACTIVATE,
            SkillOperation.DEACTIVATE,
            SkillOperation.DEACTIVATE,
        )
    ):
        result = await code.asks(f"change-{number}", operation)
        assert isinstance(result, dict)
        outcomes.append((result["state"], result["changed"]))
    assert outcomes == [
        ("inactive", False),
        ("active", True),
        ("active", False),
        ("inactive", True),
        ("inactive", False),
    ]
    with pytest.raises(ValueError, match="not effective"):
        await code.asks("unknown", SkillOperation.ACTIVATE, "unknown")
    await code.context.store.log.close()


async def test_code_that_ended_changes_no_skill(tmp_path: Path) -> None:
    code = await _running(tmp_path)
    await code.context.store.step(lambda tx: tx.delete(code_claim("code")))

    with pytest.raises(ValueError, match="actual live CodeRun call"):
        await code.asks("on", SkillOperation.ACTIVATE)
    assert code.context.submitted == []
    await code.context.store.log.close()


async def test_live_context_access_is_checked_before_skill_inventory(
    tmp_path: Path,
) -> None:
    code = await _running(tmp_path)
    code.configurations.require_context_access.side_effect = PermissionError(
        "Context was closed"
    )
    with pytest.raises(PermissionError, match="closed"):
        await code.lists("list")
    code.configurations.resident_configuration.assert_not_called()
    await code.context.store.log.close()
