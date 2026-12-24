"""Agent-visible Plugin authoring, publication and activation lifecycle."""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from helpers.instance_state import build_empty_instance_settings
from helpers.plugin_acquisition_context import context
from helpers.plugin_authoring import (
    author_plugin,
    install_plugin_package,
    write_plugin_source,
)
from helpers.process_scratch import process_scratch_for_tests
from perdura.abi.execution.plugin_operations import (
    PluginExactPackageRequest,
    PluginPathRequest,
    validate_plugin_request,
)
from perdura.abi.execution.run_owned_operations import PluginOperation
from perdura.abi.json import JsonObject, JsonValue
from perdura.abi.notice.message import Message
from perdura.abi.plugin.catalog import PluginAdmissionStatus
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
from perdura.infra.plugin.validation_sandbox import run_sandbox_checks
from perdura.infra.resource.store import ContentAddressedResourceStore
from perdura.infra.runtime.execution.live_step_context import LiveStepKernelContext
from perdura.kernel.actor.state import InstanceState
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


class _Lifecycle:
    """Plugin library operations bound to one Context Run filesystem grant."""

    def __init__(self, tmp_path: Path, ctx: LiveStepKernelContext) -> None:
        self.ctx = ctx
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
                validate_declarations=run_sandbox_checks,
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
        if operation in (
            PluginOperation.NEW,
            PluginOperation.CHECKOUT,
            PluginOperation.PACK,
        ):
            request = validate_plugin_request(operation, arguments)
            assert isinstance(request, (PluginExactPackageRequest, PluginPathRequest))
            return await author_plugin(
                self.use_cases,
                self.runtime,
                self.ctx,
                operation=operation,
                request=request,
            )
        if operation is PluginOperation.INSTALL:
            captured = await self.use_cases.capture_agent_plugin_source(
                ctx=self.ctx, path=str(arguments["path"])
            )
            return await install_plugin_package(
                self.use_cases,
                self.runtime,
                captured.package,
                context_id=_CONTEXT_ID,
                idempotency_key=str(key),
                content_digest=str(arguments["content_digest"]),
            )
        if operation is PluginOperation.REMOVE:
            target = self.use_cases.prepare_plugin_removal(
                self.runtime,
                name=PluginName(str(arguments["name"])),
                version=PluginVersion(str(arguments["version"])),
            )
            return await self.use_cases.agent_remove_prepared(
                self.runtime, target=target, idempotency_key=key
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


@pytest.fixture
async def lifecycle(tmp_path: Path, anyio_backend: str) -> AsyncIterator[_Lifecycle]:
    async with context(tmp_path / "author", workspace=True) as (ctx, _):
        yield _Lifecycle(tmp_path, ctx)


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
async def test_draft_creation_remains_context_local(lifecycle: _Lifecycle) -> None:
    draft = await lifecycle.execute(
        PluginOperation.NEW, {"name": "weather-plugin", "version": "1.0.0"}
    )

    assert isinstance(draft, dict)
    path = Path(str(draft["path"]))
    assert path.is_absolute()
    assert (path / "plugin.json").is_file()
    assert _catalog_family_versions(await lifecycle.catalog()) == {}


@pytest.mark.anyio
@pytest.mark.parametrize("operation", [PluginOperation.NEW, PluginOperation.CHECKOUT])
async def test_authoring_refuses_an_existing_draft_and_keeps_its_edits(
    lifecycle: _Lifecycle, tmp_path: Path, operation: PluginOperation
) -> None:
    name = "weather-plugin"
    if operation is PluginOperation.CHECKOUT:
        _record_builtin_package(lifecycle, tmp_path, name=name)
    draft = lifecycle.ctx.private_root / "plugins" / name
    draft.mkdir(parents=True)
    edit = draft / "notes.txt"
    edit.write_text("keep this edit", encoding="utf-8")

    with pytest.raises(ValueError, match="already exists"):
        await lifecycle.execute(operation, {"name": name, "version": "1.0.0"})

    assert edit.read_text(encoding="utf-8") == "keep this edit"


def _record_builtin_package(
    lifecycle: _Lifecycle,
    tmp_path: Path,
    *,
    name: str,
) -> Path:
    package_root = write_plugin_source(tmp_path / "catalog", name=name)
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
async def test_draft_checkout_remains_context_local(
    lifecycle: _Lifecycle, tmp_path: Path
) -> None:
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
    lifecycle: _Lifecycle,
) -> None:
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
    lifecycle: _Lifecycle,
) -> None:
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
    lifecycle: _Lifecycle,
) -> None:
    packed = await _authored_package(lifecycle, name="weather-plugin")

    with pytest.raises(ValueError, match="expected package identity"):
        await lifecycle.execute(
            PluginOperation.INSTALL,
            _install_arguments(packed, content_digest="b" * 64),
        )

    assert _catalog_family_versions(await lifecycle.catalog()) == {}


@pytest.mark.anyio
async def test_activation_binds_one_explicit_installed_version(
    lifecycle: _Lifecycle,
) -> None:
    packed = await _authored_package(lifecycle, name="weather-plugin")
    await lifecycle.execute(PluginOperation.INSTALL, _install_arguments(packed))

    await lifecycle.activate_instance("weather-plugin", "1.0.0")

    binding = lifecycle.runtime.state.plugins.binding(packed["name"])
    assert binding is not None
    assert str(binding.version) == "1.0.0"
    assert binding.content_digest == packed["content_digest"]


@pytest.mark.anyio
async def test_activated_surface_is_visible_on_the_next_step(
    lifecycle: _Lifecycle,
) -> None:
    packed = await _authored_package(lifecycle, name="weather-plugin")
    await lifecycle.execute(PluginOperation.INSTALL, _install_arguments(packed))
    before = _binding_names(await lifecycle.catalog())

    await lifecycle.activate_instance("weather-plugin", "1.0.0")

    assert before == []
    assert _binding_names(await lifecycle.catalog()) == ["weather-plugin"]


@pytest.mark.anyio
async def test_deactivation_removes_only_the_selected_family_binding(
    lifecycle: _Lifecycle,
) -> None:
    for name in ("weather-plugin", "calendar-plugin"):
        packed = await _authored_package(lifecycle, name=name)
        await lifecycle.execute(PluginOperation.INSTALL, _install_arguments(packed))
        await lifecycle.activate_instance(name, "1.0.0")

    await lifecycle.deactivate_instance("weather-plugin")

    assert _binding_names(await lifecycle.catalog()) == ["calendar-plugin"]


@pytest.mark.anyio
async def test_removal_accepts_an_exact_unreferenced_package(
    lifecycle: _Lifecycle,
) -> None:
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
    lifecycle: _Lifecycle, tmp_path: Path
) -> None:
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
    lifecycle: _Lifecycle,
) -> None:
    packed = await _authored_package(lifecycle, name="weather-plugin")
    await lifecycle.execute(PluginOperation.INSTALL, _install_arguments(packed))
    before = await lifecycle.catalog()

    with pytest.raises((ValueError, OSError)):
        await lifecycle.execute(
            PluginOperation.INSTALL,
            _install_arguments(packed, path="/etc/absolute-package.zip"),
        )

    assert await lifecycle.catalog() == before


pytestmark = pytest.mark.contract_family("runtime.plugins")
