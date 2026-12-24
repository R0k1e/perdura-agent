"""Instance Catalog admission remains available beside an isolated Context fault."""

from pathlib import Path

import pytest
from helpers.context_execution import responsible_descriptor
from helpers.context_view import view_context
from helpers.native_external_runs import native_external_runs
from helpers.sqlite_transaction import sqlite_transaction
from perdura.abi.execution.context import ExecutionSettings
from perdura.abi.notice.message import (
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.plugin.manifest import PluginManifest
from perdura.abi.plugin.resource import MediaType
from perdura.abi.tool.availability import AgentRole
from perdura.app.context_actor_access import ContextRuntimeUnavailableError
from perdura.infra.persistence.context.layout import context_store_path
from perdura.kernel.actor.ref import ActorFaultedError
from perdura.kernel.context.models import ContextDeclarations
from perdura.kernel.context.settings_commands import (
    CHANGE_CONTEXT_SETTINGS,
    ChangeContextSettings,
)
from perdura.kernel.instance.context_provisioning import ContextProvisioningIntent
from perdura.kernel.instance.plugin_commands import (
    ADMIT_INSTANCE_PLUGIN,
    AdmitInstancePlugin,
)
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.idempotency import derive_message_id
from perdura.kernel.operation.deadline import create_local_deadline
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    OperationId,
    PluginContentDigest,
    PluginName,
    PluginVersion,
    RuntimeComponentId,
)

pytestmark = [
    pytest.mark.contract_family("runtime.plugins"),
    pytest.mark.no_dashboard_release_input,
]


def _intent(context_id: ContextId, parent_id: ContextId) -> ContextProvisioningIntent:
    return ContextProvisioningIntent(
        context_id=context_id,
        parent_context_id=parent_id,
        layer=AgentRole.PERSONAL if parent_id is None else AgentRole.WORKSPACE,
        source_context_id=parent_id,
        operation_id=OperationId(f"create:{context_id}"),
        title=str(context_id),
        instructions="Keep Context fault containment independent of Instance Catalog facts",
        initial_declarations=ContextDeclarations(),
        initial_responsible=responsible_descriptor(context_id),
        parent_endpoint=responsible_descriptor(parent_id),
    )


def _settings_command(opened, context_id: ContextId, key: str) -> Command:
    current = opened.contexts.resident_state(context_id)
    if current is None:
        raise ContextRuntimeUnavailableError(context_id)
    command_id = CommandId(key)
    return Command(
        command_id=command_id,
        name=CHANGE_CONTEXT_SETTINGS,
        data=ChangeContextSettings(
            context_id=context_id,
            expected_revision=current.record.revision,
            settings=ExecutionSettings(default_model_id="healthy-sibling"),
            message_id=derive_message_id(command_id, 0),
            occurred_at=opened.instance.command_time(),
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("test.instance-catalog-fault"),
            ),
        ),
    )


def _reject_next_owner_commit(path: Path) -> None:
    with sqlite_transaction(path) as connection:
        connection.execute(
            """CREATE TRIGGER reject_catalog_sibling_commit
               BEFORE UPDATE ON actor_state_root
               BEGIN SELECT RAISE(ABORT, 'injected Context owner commit failure'); END"""
        )


@pytest.mark.anyio
async def test_instance_catalog_admission_succeeds_beside_quarantined_context(
    tmp_path: Path,
) -> None:
    broken, sibling = ContextId("catalog-broken-owner"), ContextId("catalog-sibling")
    plugin_name = PluginName("catalog-isolation-probe")
    plugin_version = PluginVersion("1.0.0")
    content_digest = PluginContentDigest("a" * 64)
    manifest = PluginManifest.model_validate(
        {
            "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
            "name": str(plugin_name),
            "version": str(plugin_version),
            "description": "A minimal Instance Catalog admission fixture",
            "extensions": {
                "dev.perdura": {
                    "abi": 1,
                    "entrypoint": "dev.perdura/plugin.py:register",
                }
            },
        }
    )

    async with native_external_runs(tmp_path) as opened:
        parent = opened.instance.state.contexts.personal_context_id
        if parent is None:
            raise ValueError("The actual Instance must have its personal Context")
        await opened.provisioning.create(_intent(broken, parent))
        await opened.provisioning.create(_intent(sibling, parent))
        _reject_next_owner_commit(context_store_path(tmp_path, broken))

        with pytest.raises(ActorFaultedError):
            await opened.contexts.submit(
                broken,
                _settings_command(opened, broken, "break-context-owner"),
                deadline=create_local_deadline(5),
            )
        with pytest.raises(ContextRuntimeUnavailableError):
            await view_context(opened.contexts, broken)

        resources = opened.instance.instance_resource_service()
        package_record = await resources.prepare(
            idempotency_key=IdempotencyKey("catalog-isolation-package"),
            data=b"verified immutable catalog package fixture",
            media_type=MediaType("application/zip"),
        )
        command_id = CommandId("admit-instance-catalog-probe")
        await opened.instance.submit_instance(
            Command(
                command_id=command_id,
                name=ADMIT_INSTANCE_PLUGIN,
                data=AdmitInstancePlugin(
                    name=plugin_name,
                    version=plugin_version,
                    content_digest=content_digest,
                    package=package_record,
                    manifest=manifest,
                    message_id=derive_message_id(command_id, 1),
                    resource_message_id=derive_message_id(command_id, 0),
                    occurred_at=opened.instance.command_time(),
                    admitted_for=sibling,
                ),
            )
        )

        admitted = opened.instance.state.plugins.package(plugin_name, plugin_version)
        assert admitted is not None
        assert admitted.content_digest == content_digest
        assert admitted.package_id == package_record.resource_id
        assert (
            await view_context(opened.contexts, sibling)
        ).record.context_id == sibling
        assert opened.instance.control_plane_fault is None

        with sqlite_transaction(context_store_path(tmp_path, broken)) as connection:
            connection.execute("DROP TRIGGER reject_catalog_sibling_commit")

    async with native_external_runs(tmp_path, recover=True) as restarted:
        assert restarted.instance.state.plugins.package(
            plugin_name, plugin_version
        ) == (admitted)
        assert (
            await view_context(restarted.contexts, sibling)
        ).record.context_id == sibling
