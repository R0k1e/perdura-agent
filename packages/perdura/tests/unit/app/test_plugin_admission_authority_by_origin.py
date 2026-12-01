"""Behavior coverage for shared Catalog admission and Context reach.

Admission authority by origin governs source validation and activation
reach, while the shared Catalog decision makes package visibility independent of the
admitting Context. `workspace.plugins.install`'s Tool permission removal is covered
separately by `tests/unit/plugins/builtin/test_plugin_execution_provider_permissions.py`
and `tests/unit/plugins/test_permission_names_the_tool_and_its_module.py`;
this file covers the catalog-ownership half through `PluginUseCases`' public
surface: `admit_declared_package` and `catalog`.
"""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from helpers.instance_state import build_empty_instance_settings
from helpers.process_scratch import process_scratch_for_tests
from perdura.abi.plugin.catalog import PluginAdmissionStatus
from perdura.app.config.service import ConfigService
from perdura.app.plugin.use_cases import PluginUseCases
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.app.settings_use_cases import SettingsUseCases
from perdura.app.setup_dashboard_service import SetupDashboardPort
from perdura.infra.plugin.asset_grants import SignedPluginAssetGrantAuthority
from perdura.infra.plugin.package_archive import CanonicalPluginArchiveAdapter
from perdura.infra.plugin.validation_rules import EnvironmentPluginDependencyValidator
from perdura.infra.plugin.validator import validate_plugin_declaration_shape
from perdura.infra.resource.store import ContentAddressedResourceStore
from perdura.kernel.actor.state import InstanceState
from perdura.kernel.instance.plugin_commands import (
    AdmitInstancePlugin,
    decide_admit_instance_plugin,
)
from perdura.kernel.instance.plugin_messages import reduce_instance_plugin_message
from perdura.kernel.instance.plugins import InstancePluginState
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.idempotency import derive_resource_id
from perdura.kernel.messaging.message_log import AppendReceipt
from perdura.kernel.resource.models import ResourceRecord
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import (
    ContextId,
    LogPosition,
    OccurredAt,
    PluginName,
    ResourceId,
)

_CONTEXT_A = ContextId("context-a")
_CONTEXT_B = ContextId("context-b")
_INSTANCE_PLUGIN_MESSAGE_PREFIX = "instance.plugin_"


class _ContentResources:
    """Content-addressed byte store behind the instance Resource surface."""

    def __init__(self, root: Path) -> None:
        self._store = ContentAddressedResourceStore(root)
        self._records: dict[ResourceId, ResourceRecord] = {}

    def prepare(
        self,
        *,
        idempotency_key: IdempotencyKey,
        data: bytes,
        media_type: object,
    ) -> ResourceRecord:
        written = self._store.put(data)
        record = ResourceRecord(
            resource_id=derive_resource_id(idempotency_key),
            digest=written.digest,
            size=written.size,
            media_type=media_type,
            locator=written.locator,
        )
        self._records[record.resource_id] = record
        return record

    def read(self, resource_id: ResourceId) -> bytes:
        return self._store.read(self._records[resource_id])


class _CatalogRuntime:
    """Instance runtime whose Plugin Catalog evolves through canonical commands.

    Catalog admission is Instance-owned and independent of the Context that
    supplied a run-declared package.
    """

    def __init__(self, resource_root: Path) -> None:
        self._plugins = InstancePluginState()
        self._resources = _ContentResources(resource_root)
        self._time = 3.0

    @property
    def state(self) -> InstanceState:
        return InstanceState(
            settings=build_empty_instance_settings(), plugins=self._plugins
        )

    def command_time(self) -> OccurredAt:
        self._time += 1.0
        return OccurredAt(self._time)

    async def submit_instance(self, command: Command) -> AppendReceipt:
        data = command.data
        if not isinstance(data, AdmitInstancePlugin):
            raise AssertionError(f"unexpected instance command: {command.name}")
        messages = decide_admit_instance_plugin(
            data, self._plugins, package_integrity_verified=True
        )
        for message in messages:
            if str(message.meta.name).startswith(_INSTANCE_PLUGIN_MESSAGE_PREFIX):
                self._plugins = reduce_instance_plugin_message(self._plugins, message)
        return AppendReceipt(
            first_position=LogPosition(1),
            last_position=LogPosition(max(len(messages), 1)),
            message_ids=tuple(message.meta.id for message in messages),
        )

    def instance_resource_service(self) -> _ContentResources:
        return self._resources


def _use_cases() -> PluginUseCases:
    return PluginUseCases(
        PluginRegistry(),
        MagicMock(spec=ConfigService),
        MagicMock(spec=SettingsUseCases),
        MagicMock(spec=SetupDashboardPort),
        MagicMock(),
        CanonicalPluginArchiveAdapter(
            process_scratch_for_tests(),
            validate_declarations=validate_plugin_declaration_shape,
        ),
        SignedPluginAssetGrantAuthority.create(),
        EnvironmentPluginDependencyValidator(),
    )


def _write_plugin_source(root: Path, *, name: str, version: str) -> None:
    root.mkdir(parents=True, exist_ok=True)
    payload = {
        "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
        "name": name,
        "version": version,
        "description": f"{name} admission fixture",
        "extensions": {
            "dev.perdura": {"abi": 1, "entrypoint": "dev.perdura/plugin.py:register"}
        },
    }
    (root / "plugin.json").write_text(
        json.dumps(payload, sort_keys=True), encoding="utf-8"
    )
    entrypoint = root / "dev.perdura" / "plugin.py"
    entrypoint.parent.mkdir(parents=True, exist_ok=True)
    entrypoint.write_text("def register(ctx):\n    return None\n", encoding="utf-8")


@pytest.mark.anyio
async def test_catalog_admission_is_visible_without_owner_scoping(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source" / "isolated-plugin"
    _write_plugin_source(source, name="isolated-plugin", version="1.0.0")
    use_cases = _use_cases()
    runtime = _CatalogRuntime(tmp_path / "resources")

    receipt = await use_cases.admit_declared_package(
        runtime,
        source=source,
        context_id=_CONTEXT_A,
        idempotency_key=IdempotencyKey("admit:isolated-plugin"),
    )
    assert receipt.status == PluginAdmissionStatus.INSTALLED

    catalog = await use_cases.catalog(runtime)
    assert "isolated-plugin" in {family.name for family in catalog.packages}


@pytest.mark.anyio
async def test_shared_catalog_package_can_be_reused_without_re_admission(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source" / "isolated-plugin"
    _write_plugin_source(source, name="isolated-plugin", version="1.0.0")
    use_cases = _use_cases()
    runtime = _CatalogRuntime(tmp_path / "resources")
    await use_cases.admit_declared_package(
        runtime,
        source=source,
        context_id=_CONTEXT_A,
        idempotency_key=IdempotencyKey("admit:isolated-plugin"),
    )

    visible_to_b = await use_cases.catalog(runtime)
    assert "isolated-plugin" in {family.name for family in visible_to_b.packages}


@pytest.mark.anyio
async def test_another_context_can_admit_an_edited_version_without_replacing_v1(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source" / "collaborative-plugin"
    _write_plugin_source(source, name="collaborative-plugin", version="1.0.0")
    use_cases = _use_cases()
    runtime = _CatalogRuntime(tmp_path / "resources")

    first = await use_cases.admit_declared_package(
        runtime,
        source=source,
        context_id=_CONTEXT_A,
        idempotency_key=IdempotencyKey("admit:collaborative-plugin:v1"),
    )
    assert first.status == PluginAdmissionStatus.INSTALLED

    _write_plugin_source(source, name="collaborative-plugin", version="2.0.0")
    second = await use_cases.admit_declared_package(
        runtime,
        source=source,
        context_id=_CONTEXT_B,
        idempotency_key=IdempotencyKey("admit:collaborative-plugin:v2"),
    )
    assert second.status == PluginAdmissionStatus.INSTALLED

    visible_to_a = await use_cases.catalog(runtime)
    family = next(
        item for item in visible_to_a.packages if item.name == "collaborative-plugin"
    )
    assert {str(item.version) for item in family.versions} == {"1.0.0", "2.0.0"}


@pytest.mark.anyio
async def test_repeated_declared_admission_of_the_same_package_is_idempotent(
    tmp_path: Path,
) -> None:
    """Iteration costs no approval: the same identity admits twice without error."""

    source = tmp_path / "source" / "idempotent-plugin"
    _write_plugin_source(source, name="idempotent-plugin", version="1.0.0")
    use_cases = _use_cases()
    runtime = _CatalogRuntime(tmp_path / "resources")

    first = await use_cases.admit_declared_package(
        runtime,
        source=source,
        context_id=_CONTEXT_A,
        idempotency_key=IdempotencyKey("admit:idempotent-plugin:1"),
    )
    second = await use_cases.admit_declared_package(
        runtime,
        source=source,
        context_id=_CONTEXT_A,
        idempotency_key=IdempotencyKey("admit:idempotent-plugin:2"),
    )
    assert first.status == PluginAdmissionStatus.INSTALLED
    assert second.status == PluginAdmissionStatus.ALREADY_INSTALLED


@pytest.mark.anyio
async def test_declared_admission_accepts_a_canonical_zip_source(
    tmp_path: Path,
) -> None:
    source_dir = tmp_path / "source" / "zip-plugin"
    _write_plugin_source(source_dir, name="zip-plugin", version="1.0.0")
    package = CanonicalPluginArchiveAdapter(process_scratch_for_tests()).build(
        source_dir
    )
    zip_path = tmp_path / "zip-plugin.zip"
    zip_path.write_bytes(package.content)

    use_cases = _use_cases()
    runtime = _CatalogRuntime(tmp_path / "resources")
    receipt = await use_cases.admit_declared_package(
        runtime,
        source=zip_path,
        context_id=_CONTEXT_A,
        idempotency_key=IdempotencyKey("admit:zip-plugin"),
    )
    assert receipt.status == PluginAdmissionStatus.INSTALLED
    assert receipt.name == PluginName("zip-plugin")


@pytest.mark.anyio
async def test_declared_admission_of_an_invalid_package_names_the_source(
    tmp_path: Path,
) -> None:
    empty_source = tmp_path / "source" / "empty"
    empty_source.mkdir(parents=True)
    use_cases = _use_cases()
    runtime = _CatalogRuntime(tmp_path / "resources")

    with pytest.raises(ValueError) as failure:
        await use_cases.admit_declared_package(
            runtime,
            source=empty_source,
            context_id=_CONTEXT_A,
            idempotency_key=IdempotencyKey("admit:empty"),
        )
    message = str(failure.value)
    assert str(empty_source.resolve()) in message
    assert "manifest" in message
