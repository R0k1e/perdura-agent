"""Agent-visible Plugin authoring, publication and activation lifecycle."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from helpers.instance_state import build_empty_instance_settings
from helpers.process_scratch import process_scratch_for_tests
from perdura.abi.execution.filesystem_identity import FilesystemNamespace
from perdura.abi.execution.run_owned_operations import PluginOperation
from perdura.abi.execution.workdir import FileAccess
from perdura.abi.json import JsonObject, JsonValue
from perdura.abi.notice.message import Message
from perdura.abi.plugin.catalog import PluginAdmissionStatus, PluginInstallFacts
from perdura.abi.plugin.resource import MediaType
from perdura.app.application_boundary import (
    BoundaryCallContext,
    BoundarySourcePlane,
    BoundaryTraceContext,
    MutationCallContext,
)
from perdura.app.config.service import ConfigService
from perdura.app.plugin.use_cases import PluginUseCases
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.app.plugin_host.registry_contracts import PluginPackageRegistration
from perdura.app.settings_use_cases import SettingsUseCases
from perdura.app.setup_dashboard_service import SetupDashboardPort
from perdura.infra.plugin.asset_grants import SignedPluginAssetGrantAuthority
from perdura.infra.plugin.package_archive import (
    CanonicalPluginArchiveAdapter,
    build_canonical_plugin_package,
)
from perdura.infra.plugin.validation_rules import EnvironmentPluginDependencyValidator
from perdura.infra.plugin.validator import validate_plugin_declaration_shape
from perdura.infra.resource.store import ContentAddressedResourceStore
from perdura.kernel.actor.state import InstanceState
from perdura.kernel.context.filesystem import ContextFilesystemProjection
from perdura.kernel.instance.plugin_commands import (
    AdmitInstancePlugin,
    BindInstancePlugin,
    RemoveInstancePlugin,
    UnbindInstancePlugin,
    decide_admit_instance_plugin,
    decide_bind_instance_plugin,
    decide_remove_instance_plugin,
    decide_unbind_instance_plugin,
)
from perdura.kernel.instance.plugin_messages import reduce_instance_plugin_message
from perdura.kernel.instance.plugins import InstancePluginState
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.idempotency import derive_resource_id
from perdura.kernel.messaging.message_log import AppendReceipt
from perdura.kernel.plugin_activation import (
    PluginActivationPhase,
    PluginActivationRecord,
    PluginActivationTarget,
)
from perdura.kernel.resource.models import ResourceRecord
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import (
    ContextId,
    LogPosition,
    MessageId,
    OccurredAt,
    PluginContentDigest,
    PluginName,
    PluginVersion,
    RequestId,
    ResourceId,
    RunId,
)

_CONTEXT_ID = ContextId("context-1")
_RUN_ID = RunId("run-1")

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
        media_type: MediaType,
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
    """Instance runtime whose Plugin Catalog evolves through canonical commands."""

    def __init__(self, resource_root: Path) -> None:
        self._plugins = InstancePluginState()
        self._resources = _ContentResources(resource_root)
        self.commands: list[Command] = []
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
        messages = self._decide(command)
        for message in messages:
            if str(message.meta.name).startswith(_INSTANCE_PLUGIN_MESSAGE_PREFIX):
                self._plugins = reduce_instance_plugin_message(self._plugins, message)
        self.commands.append(command)
        return AppendReceipt(
            first_position=LogPosition(1),
            last_position=LogPosition(max(len(messages), 1)),
            message_ids=tuple(message.meta.id for message in messages),
        )

    def instance_resource_service(self) -> _ContentResources:
        return self._resources

    def _decide(self, command: Command) -> tuple[Message, ...]:
        data = command.data
        if isinstance(data, AdmitInstancePlugin):
            return decide_admit_instance_plugin(
                data, self._plugins, package_integrity_verified=True
            )
        if isinstance(data, RemoveInstancePlugin):
            return decide_remove_instance_plugin(data, self._plugins)
        if isinstance(data, BindInstancePlugin):
            return decide_bind_instance_plugin(data, self._plugins)
        if isinstance(data, UnbindInstancePlugin):
            return decide_unbind_instance_plugin(data, self._plugins)
        raise AssertionError(f"unexpected instance command: {command.name}")


def _projection(private_root: Path) -> ContextFilesystemProjection:
    return ContextFilesystemProjection(
        context_id=_CONTEXT_ID,
        run_id=_RUN_ID,
        workdir=private_root.parent,
        workspace_access=FileAccess.READ_WRITE,
        shared_root=private_root.parent / "shared",
        user_root=private_root.parent,
        workspace_namespace=FilesystemNamespace.HOST,
        user_namespace=FilesystemNamespace.HOST,
    )


class _Lifecycle:
    """Plugin library operations bound to one Context Run filesystem grant."""

    def __init__(self, tmp_path: Path) -> None:
        self.workdir = tmp_path / "workdir"
        self.workdir.mkdir(parents=True, exist_ok=True)
        self.private_root = self.workdir / ".perdura"
        self.filesystem_projection = _projection(self.private_root)
        self.registry = PluginRegistry()
        self.runtime_lifecycle = MagicMock()
        self.runtime_lifecycle.prepare_activation = AsyncMock(
            return_value=PluginActivationRecord(
                target=PluginActivationTarget(
                    binding_message_id=MessageId("activation-binding")
                ),
                phase=PluginActivationPhase.ACTIVE,
                outcome_message_id=MessageId("plugin-activated"),
            )
        )
        self.runtime_lifecycle.deactivate = AsyncMock(return_value=None)
        self.runtime = _CatalogRuntime(tmp_path / "resources")
        self.use_cases = PluginUseCases(
            self.registry,
            MagicMock(spec=ConfigService),
            MagicMock(spec=SettingsUseCases),
            MagicMock(spec=SetupDashboardPort),
            self.runtime_lifecycle,
            CanonicalPluginArchiveAdapter(
                process_scratch_for_tests(),
                validate_declarations=validate_plugin_declaration_shape,
            ),
            SignedPluginAssetGrantAuthority.create(),
            EnvironmentPluginDependencyValidator(),
        )
        self._operations = 0

    async def execute(
        self, operation: PluginOperation, arguments: JsonObject
    ) -> JsonValue:
        self._operations += 1
        key = IdempotencyKey(f"operation-{self._operations}")
        if operation is PluginOperation.LIST:
            return await self.use_cases.agent_list(self.runtime)
        if operation is PluginOperation.NEW:
            return self.use_cases.agent_new(
                self.runtime,
                filesystem_projection=self.filesystem_projection,
                name=PluginName(str(arguments["name"])),
                version=PluginVersion(str(arguments["version"])),
            )
        if operation is PluginOperation.CHECKOUT:
            return self.use_cases.agent_checkout(
                self.runtime,
                filesystem_projection=self.filesystem_projection,
                name=PluginName(str(arguments["name"])),
                version=PluginVersion(str(arguments["version"])),
            )
        if operation is PluginOperation.PACK:
            return self.use_cases.agent_pack(
                filesystem_projection=self.filesystem_projection,
                path=str(arguments["path"]),
            )
        if operation is PluginOperation.PREPARE_INSTALL:
            return self.use_cases.agent_prepare_install(
                filesystem_projection=self.filesystem_projection,
                path=str(arguments["path"]),
            )
        if operation is PluginOperation.INSTALL:
            return await self.use_cases.agent_install(
                self.runtime,
                filesystem_projection=self.filesystem_projection,
                context_id=_CONTEXT_ID,
                path=str(arguments["path"]),
                expected_name=PluginName(str(arguments["name"])),
                expected_version=PluginVersion(str(arguments["version"])),
                expected_content_digest=PluginContentDigest(
                    str(arguments["content_digest"])
                ),
                # The install Tool passes the facts its preparation read.
                expected_facts=PluginInstallFacts.model_validate(
                    self.use_cases.agent_prepare_install(
                        filesystem_projection=self.filesystem_projection,
                        path=str(arguments["path"]),
                    )["facts"]
                ),
                idempotency_key=key,
            )
        if operation is PluginOperation.REMOVE:
            return await self.use_cases.agent_remove(
                self.runtime,
                name=PluginName(str(arguments["name"])),
                version=PluginVersion(str(arguments["version"])),
                idempotency_key=key,
            )
        raise ValueError(f"unsupported test Plugin operation: {operation.value}")

    async def catalog(self) -> JsonObject:
        view = await self.use_cases.catalog(self.runtime)
        return view.model_dump(mode="json")

    async def activate_instance(self, name: str, version: str) -> None:
        self._operations += 1
        await self.use_cases.activate_instance(
            self.runtime,
            name=PluginName(name),
            version=PluginVersion(version),
            idempotency_key=IdempotencyKey(f"activation-{self._operations}"),
        )

    async def deactivate_instance(self, name: str) -> None:
        self._operations += 1
        result = await self.use_cases.dashboard_deactivate(
            MutationCallContext(
                call=BoundaryCallContext(
                    request_id=RequestId(f"deactivation-{self._operations}"),
                    principal_id=None,
                    capabilities=frozenset(),
                    source_plane=BoundarySourcePlane.DASHBOARD,
                    trace_context=BoundaryTraceContext(),
                ),
                idempotency_key=IdempotencyKey(f"deactivation-{self._operations}"),
            ),
            self.runtime,
            name=name,
        )
        result.unwrap()


async def _authored_package(
    lifecycle: _Lifecycle,
    *,
    name: str,
    version: str = "1.0.0",
) -> JsonObject:
    draft = await lifecycle.execute(
        PluginOperation.NEW, {"name": name, "version": version}
    )
    assert isinstance(draft, dict)
    packed = await lifecycle.execute(PluginOperation.PACK, {"path": str(draft["path"])})
    assert isinstance(packed, dict)
    return packed


def _install_arguments(
    package: JsonObject,
    *,
    path: str | None = None,
    content_digest: str | None = None,
) -> JsonObject:
    return {
        "path": str(package["path"] if path is None else path),
        "name": package["name"],
        "version": package["version"],
        "content_digest": (
            package["content_digest"] if content_digest is None else content_digest
        ),
    }


def _binding_names(catalog: JsonObject) -> list[str]:
    bindings = catalog["bindings"]
    assert isinstance(bindings, dict)
    plugins = bindings["instance"]
    assert isinstance(plugins, list)
    return [str(entry["name"]) for entry in plugins if isinstance(entry, dict)]


def _catalog_family_versions(catalog: JsonObject) -> dict[str, list[str]]:
    packages = catalog["packages"]
    assert isinstance(packages, list)
    families: dict[str, list[str]] = {}
    for family in packages:
        assert isinstance(family, dict)
        versions = family["versions"]
        assert isinstance(versions, list)
        families[str(family["name"])] = [
            str(entry["version"]) for entry in versions if isinstance(entry, dict)
        ]
    return families


@pytest.mark.anyio
async def test_draft_creation_remains_context_local(tmp_path: Path) -> None:
    lifecycle = _Lifecycle(tmp_path)

    draft = await lifecycle.execute(
        PluginOperation.NEW, {"name": "weather-plugin", "version": "1.0.0"}
    )

    assert isinstance(draft, dict)
    path = Path(str(draft["path"]))
    assert path.is_absolute()
    assert (path / "plugin.json").is_file()
    assert _catalog_family_versions(await lifecycle.catalog()) == {}


def _record_builtin_package(
    lifecycle: _Lifecycle,
    tmp_path: Path,
    *,
    name: str,
) -> Path:
    catalog_root = tmp_path / f"catalog-{name}"
    catalog_root.mkdir()
    scaffold = lifecycle.use_cases.agent_new(
        lifecycle.runtime,
        filesystem_projection=_projection(catalog_root / ".perdura"),
        name=PluginName(name),
        version=PluginVersion("1.0.0"),
    )
    package_root = Path(str(scaffold["path"]))
    package = build_canonical_plugin_package(package_root)
    lifecycle.registry.record_plugin_package(
        PluginPackageRegistration(
            manifest=package.manifest,
            root=package_root,
            content=package.content,
            content_digest=package.content_digest,
            provided_surfaces=frozenset(),
        )
    )
    return package_root


@pytest.mark.anyio
async def test_draft_checkout_remains_context_local(tmp_path: Path) -> None:
    lifecycle = _Lifecycle(tmp_path)
    _record_builtin_package(lifecycle, tmp_path, name="atlas-plugin")

    checked_out = await lifecycle.execute(
        PluginOperation.CHECKOUT, {"name": "atlas-plugin", "version": "1.0.0"}
    )

    assert isinstance(checked_out, dict)
    path = Path(str(checked_out["path"]))
    assert path.is_absolute()
    assert (path / "plugin.json").is_file()


@pytest.mark.anyio
async def test_packing_the_same_draft_produces_the_same_package_identity(
    tmp_path: Path,
) -> None:
    lifecycle = _Lifecycle(tmp_path)
    draft = await lifecycle.execute(
        PluginOperation.NEW, {"name": "weather-plugin", "version": "1.0.0"}
    )
    assert isinstance(draft, dict)

    first = await lifecycle.execute(PluginOperation.PACK, {"path": str(draft["path"])})
    second = await lifecycle.execute(PluginOperation.PACK, {"path": str(draft["path"])})

    assert isinstance(first, dict)
    assert isinstance(second, dict)
    assert first["content_digest"] == second["content_digest"]
    assert (first["name"], first["version"]) == (second["name"], second["version"])


@pytest.mark.anyio
async def test_installation_admits_one_exact_immutable_package(
    tmp_path: Path,
) -> None:
    lifecycle = _Lifecycle(tmp_path)
    packed = await _authored_package(lifecycle, name="weather-plugin")

    first = await lifecycle.execute(PluginOperation.INSTALL, _install_arguments(packed))
    second = await lifecycle.execute(
        PluginOperation.INSTALL, _install_arguments(packed)
    )

    assert isinstance(first, dict)
    assert isinstance(second, dict)
    assert first["status"] == PluginAdmissionStatus.INSTALLED.value
    assert second["status"] == PluginAdmissionStatus.ALREADY_INSTALLED.value
    assert first["content_digest"] == packed["content_digest"]
    assert _catalog_family_versions(await lifecycle.catalog()) == {
        "weather-plugin": ["1.0.0"]
    }


@pytest.mark.anyio
async def test_installation_refuses_content_substitution_before_catalog_mutation(
    tmp_path: Path,
) -> None:
    lifecycle = _Lifecycle(tmp_path)
    packed = await _authored_package(lifecycle, name="weather-plugin")

    with pytest.raises(ValueError, match="expected package identity"):
        await lifecycle.execute(
            PluginOperation.INSTALL,
            _install_arguments(packed, content_digest="b" * 64),
        )

    assert _catalog_family_versions(await lifecycle.catalog()) == {}


@pytest.mark.anyio
async def test_activation_binds_one_explicit_installed_version(
    tmp_path: Path,
) -> None:
    lifecycle = _Lifecycle(tmp_path)
    packed = await _authored_package(lifecycle, name="weather-plugin")
    await lifecycle.execute(PluginOperation.INSTALL, _install_arguments(packed))

    await lifecycle.activate_instance("weather-plugin", "1.0.0")

    binding = lifecycle.runtime.state.plugins.binding(packed["name"])
    assert binding is not None
    assert str(binding.version) == "1.0.0"
    assert binding.content_digest == packed["content_digest"]


@pytest.mark.anyio
async def test_activated_surface_is_visible_on_the_next_step(tmp_path: Path) -> None:
    lifecycle = _Lifecycle(tmp_path)
    packed = await _authored_package(lifecycle, name="weather-plugin")
    await lifecycle.execute(PluginOperation.INSTALL, _install_arguments(packed))
    before = _binding_names(await lifecycle.catalog())

    await lifecycle.activate_instance("weather-plugin", "1.0.0")

    assert before == []
    assert _binding_names(await lifecycle.catalog()) == ["weather-plugin"]


@pytest.mark.anyio
async def test_deactivation_removes_only_the_selected_family_binding(
    tmp_path: Path,
) -> None:
    lifecycle = _Lifecycle(tmp_path)
    for name in ("weather-plugin", "calendar-plugin"):
        packed = await _authored_package(lifecycle, name=name)
        await lifecycle.execute(PluginOperation.INSTALL, _install_arguments(packed))
        await lifecycle.activate_instance(name, "1.0.0")

    await lifecycle.deactivate_instance("weather-plugin")

    assert _binding_names(await lifecycle.catalog()) == ["calendar-plugin"]


@pytest.mark.anyio
async def test_removal_accepts_an_exact_unreferenced_package(tmp_path: Path) -> None:
    lifecycle = _Lifecycle(tmp_path)
    packed = await _authored_package(lifecycle, name="weather-plugin")
    await lifecycle.execute(PluginOperation.INSTALL, _install_arguments(packed))

    removed = await lifecycle.execute(
        PluginOperation.REMOVE, {"name": "weather-plugin", "version": "1.0.0"}
    )

    assert isinstance(removed, dict)
    assert removed["status"] == "removed"
    assert _catalog_family_versions(await lifecycle.catalog()) == {}


@pytest.mark.anyio
async def test_removal_rejects_referenced_or_inexact_packages(
    tmp_path: Path,
) -> None:
    lifecycle = _Lifecycle(tmp_path)
    packed = await _authored_package(lifecycle, name="weather-plugin")
    await lifecycle.execute(PluginOperation.INSTALL, _install_arguments(packed))
    await lifecycle.activate_instance("weather-plugin", "1.0.0")

    with pytest.raises(ValueError):
        await lifecycle.execute(
            PluginOperation.REMOVE, {"name": "weather-plugin", "version": "1.0.0"}
        )
    with pytest.raises(ValueError):
        await lifecycle.execute(
            PluginOperation.REMOVE, {"name": "weather-plugin", "version": "9.9.9"}
        )
    builtin_root = _record_builtin_package(lifecycle, tmp_path, name="atlas-plugin")
    assert builtin_root.is_dir()
    with pytest.raises(ValueError):
        await lifecycle.execute(
            PluginOperation.REMOVE, {"name": "atlas-plugin", "version": "1.0.0"}
        )

    assert _catalog_family_versions(await lifecycle.catalog()) == {
        "atlas-plugin": ["1.0.0"],
        "weather-plugin": ["1.0.0"],
    }


@pytest.mark.anyio
async def test_failed_lifecycle_operation_leaves_prior_state_unchanged(
    tmp_path: Path,
) -> None:
    lifecycle = _Lifecycle(tmp_path)
    packed = await _authored_package(lifecycle, name="weather-plugin")
    await lifecycle.execute(PluginOperation.INSTALL, _install_arguments(packed))
    before = await lifecycle.catalog()

    with pytest.raises(ValueError):
        await lifecycle.execute(
            PluginOperation.INSTALL,
            _install_arguments(packed, path="/etc/absolute-package.zip"),
        )

    assert await lifecycle.catalog() == before


pytestmark = pytest.mark.contract_family("runtime.plugins")
