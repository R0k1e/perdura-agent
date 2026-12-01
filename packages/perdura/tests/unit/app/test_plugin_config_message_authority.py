"""Instance and Context Messages are the two Plugin configuration authorities."""

from __future__ import annotations

from hashlib import sha256
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from helpers.context_plugin_services import _call, _harness
from helpers.instance_state import build_empty_instance_settings
from helpers.process_scratch import process_scratch_for_tests
from perdura.abi.plugin.manifest import PluginManifest
from perdura.abi.plugin.ownership import PluginBinding
from perdura.abi.plugin.surfaces import PluginSurface
from perdura.app.config.service import ConfigService
from perdura.app.plugin.package import PluginDependencyValidator
from perdura.app.plugin.use_cases import PluginUseCases
from perdura.app.plugin_asset_access import PluginAssetGrantAuthority
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.app.plugin_host.registry_contracts import PluginPackageRegistration
from perdura.app.settings_use_cases import SettingsUseCases
from perdura.app.setup_dashboard_service import SetupDashboardPort
from perdura.contracts.dashboard.context_plugins import ContextPluginConfigPatchRequest
from perdura.infra.plugin.package_archive import CanonicalPluginArchiveAdapter
from perdura.infra.plugin.validator import validate_plugin_declaration_shape
from perdura.kernel.actor.state import InstanceState
from perdura.kernel.context.plugin_commands import ConfigureContextPlugin
from perdura.kernel.instance.plugin_commands import ConfigureInstancePlugin
from perdura.kernel.instance.plugins import InstancePluginState
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.message_log import AppendReceipt
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import (
    CommandName,
    ContextId,
    LogPosition,
    MessageId,
    OccurredAt,
    PluginContentDigest,
    PluginName,
)
from returns.result import Success


class _InstanceRuntime:
    def __init__(self, *, package: PluginPackageRegistration) -> None:
        binding = PluginBinding(
            name=package.manifest.name,
            version=package.manifest.version,
            content_digest=package.content_digest,
            binding_message_id=MessageId("sample-bound"),
        )
        self.state = InstanceState(
            settings=build_empty_instance_settings(),
            plugins=InstancePluginState(bindings=(binding,)),
        )
        self.commands: list[Command] = []

    def command_time(self) -> OccurredAt:
        return OccurredAt(1.0)

    async def submit_instance(self, command: Command) -> AppendReceipt:
        self.commands.append(command)
        message_id = getattr(command.data, "message_id", MessageId("configured"))
        return AppendReceipt(
            first_position=LogPosition(len(self.commands)),
            last_position=LogPosition(len(self.commands)),
            message_ids=(message_id,),
        )


def _registration(root: Path) -> PluginPackageRegistration:
    manifest = PluginManifest.model_validate(
        {
            "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
            "name": "sample",
            "version": "1.0.0",
            "description": "Sample",
            "extensions": {
                "dev.perdura": {
                    "entrypoint": "dev.perdura/plugin.py:register",
                    "config": {"optional": [{"name": "region"}]},
                }
            },
        }
    )
    content = b"canonical package bytes"
    return PluginPackageRegistration(
        manifest=manifest,
        root=root,
        content=content,
        content_digest=PluginContentDigest(sha256(content).hexdigest()),
        provided_surfaces=frozenset({PluginSurface.CONFIG}),
    )


def _plugin_use_cases(
    registry: PluginRegistry, settings: SettingsUseCases
) -> PluginUseCases:
    return PluginUseCases(
        registry,
        MagicMock(spec=ConfigService),
        settings,
        MagicMock(spec=SetupDashboardPort),
        MagicMock(),
        CanonicalPluginArchiveAdapter(
            process_scratch_for_tests(),
            validate_declarations=validate_plugin_declaration_shape,
        ),
        MagicMock(spec=PluginAssetGrantAuthority),
        MagicMock(spec=PluginDependencyValidator),
    )


@pytest.mark.anyio
async def test_instance_configuration_commits_the_values_on_its_canonical_message(
    tmp_path: Path,
) -> None:
    registry = PluginRegistry()
    registration = _registration(tmp_path / "sample")
    registry.record_plugin_package(registration)
    runtime = _InstanceRuntime(package=registration)
    use_cases = _plugin_use_cases(registry, MagicMock(spec=SettingsUseCases))

    await use_cases.write_instance_config(
        runtime,
        "sample",
        "1.0.0",
        {"region": "us-east"},
        IdempotencyKey("configure-instance-sample"),
    )

    assert len(runtime.commands) == 1
    command = runtime.commands[0]
    assert command.name == CommandName("instance.configure_plugin")
    assert isinstance(command.data, ConfigureInstancePlugin)
    assert command.data.config.values == {"region": "us-east"}


@pytest.mark.anyio
async def test_context_configuration_commits_only_an_opaque_secret_reference(
    tmp_path: Path,
) -> None:
    secret = "held-only-by-the-context-secret-store"  # pragma: allowlist secret
    service, runtime, _backend, _materializer = _harness(tmp_path)

    result = await service.patch(
        _call("configure-context"),
        ContextId("leaf"),
        PluginName("sample"),
        ContextPluginConfigPatchRequest(
            expected_revision=0,
            values={"region": "leaf-region", "token": secret},
        ),
    )

    assert isinstance(result, Success)
    assert len(runtime.commands) == 1
    command = runtime.commands[0]
    assert command.name == CommandName("context.configure_plugin")
    assert isinstance(command.data, ConfigureContextPlugin)
    assert command.data.context_id == ContextId("leaf")
    assert command.data.configuration.config.values["region"] == "leaf-region"
    assert secret not in command.model_dump_json()
    assert len(command.data.secret_changes) == 1
    assert command.data.secret_changes[0].context_id == ContextId("leaf")
