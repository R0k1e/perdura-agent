"""Public Plugin discovery, dependency, and validation behavior.

Every observation goes through the public Plugin catalog view, the public
agent Plugin operations, or the public load status and diagnostics. The tests
never inspect manager internals, registry containers, or mock call order.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import TypedDict
from unittest.mock import MagicMock

import pytest
from helpers.instance_state import build_empty_instance_state
from helpers.process_scratch import process_scratch_for_tests
from perdura.abi.execution.filesystem_identity import FilesystemNamespace
from perdura.abi.execution.workdir import FileAccess
from perdura.abi.plugin.catalog import (
    PluginAdmissionStatus,
    PluginArtifactLocation,
    PluginInstallFacts,
)
from perdura.abi.plugin.manifest import (
    PluginConfigField,
    PluginConfigSpec,
    PluginDependency,
    PluginManifest,
)
from perdura.abi.plugin.ownership import OwnerScopeKind
from perdura.abi.plugin.surfaces import PluginSurface
from perdura.app.config.service import ConfigService
from perdura.app.plugin.library import install_facts
from perdura.app.plugin.use_cases import PluginUseCases
from perdura.app.plugin_host.context import PluginContext
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.app.plugin_host.status import PluginLoadStatus
from perdura.app.plugin_host.validation.model import ValidationTarget
from perdura.app.resource_use_cases import ResourceApplicationService
from perdura.app.settings_use_cases import SettingsUseCases
from perdura.app.setup_dashboard_service import SetupDashboardPort
from perdura.infra.plugin.asset_grants import SignedPluginAssetGrantAuthority
from perdura.infra.plugin.manager import (
    PluginManager,
    PluginPackage,
    PluginPackageLoadError,
    PluginRequiredConfigMissingError,
)
from perdura.infra.plugin.package_archive import (
    CanonicalPluginArchiveAdapter,
    build_canonical_plugin_package,
)
from perdura.infra.plugin.validation_rules import EnvironmentPluginDependencyValidator
from perdura.infra.plugin.validator import (
    validate_plugin_declaration_shape,
    validate_plugin_declarations,
)
from perdura.infra.resource.store import ContentAddressedResourceStore
from perdura.infra.runtime.sandbox.network_egress import host_configured_egress
from perdura.kernel.actor.state import InstanceState
from perdura.kernel.context.filesystem import ContextFilesystemProjection
from perdura.kernel.instance.plugin_commands import (
    ADMIT_INSTANCE_PLUGIN,
    BIND_INSTANCE_PLUGIN,
    REMOVE_INSTANCE_PLUGIN,
    UNBIND_INSTANCE_PLUGIN,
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
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.message_log import AppendReceipt
from perdura.kernel.plugin_activation import (
    PluginActivationPhase,
    PluginActivationRecord,
    PluginActivationTarget,
)
from perdura.kernel.resource.commands import (
    REGISTER_INSTANCE_RESOURCE,
    RegisterResource,
    decide_register_resource,
)
from perdura.kernel.resource.messages import reduce_resource_message
from perdura.kernel.resource.models import ResourceScope, ResourceState
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    OccurredAt,
    PluginContentDigest,
    PluginName,
    PluginVersion,
    RunId,
)

_CONTEXT_ID = ContextId("context-1")
_RUN_ID = RunId("run-1")
_RESOURCE_MESSAGE_PREFIX = "instance.resource"


class _InstallExpected(TypedDict):
    expected_name: PluginName
    expected_version: PluginVersion
    expected_content_digest: PluginContentDigest
    expected_facts: PluginInstallFacts


class _ResourceAccess:
    """Instance Resource state access backed by the canonical reducer."""

    def __init__(self, runtime: _Runtime) -> None:
        self._runtime = runtime

    def snapshot(self) -> ResourceState:
        return self._runtime.state.resources

    def writable(self) -> bool:
        return True

    async def submit(self, command: Command) -> AppendReceipt:
        return await self._runtime.submit_instance(command)


class _Runtime:
    """Canonical Instance Plugin authority driven by real decisions."""

    def __init__(self, resources_root: Path) -> None:
        self._state = build_empty_instance_state()
        self._store = ContentAddressedResourceStore(resources_root)
        self._clock = 10.0

    @property
    def state(self) -> InstanceState:
        return self._state

    def command_time(self) -> OccurredAt:
        self._clock += 1.0
        return OccurredAt(self._clock)

    async def submit_instance(self, command: Command) -> AppendReceipt:
        messages = _decide_instance(command, self._state)
        plugins = self._state.plugins
        resources = self._state.resources
        for message in messages:
            if str(message.meta.name).startswith(_RESOURCE_MESSAGE_PREFIX):
                resources = reduce_resource_message(resources, message)
                continue
            plugins = reduce_instance_plugin_message(plugins, message)
        self._state = self._state.model_copy(
            update={"plugins": plugins, "resources": resources}
        )
        return AppendReceipt(
            first_position=1,
            last_position=max(len(messages), 1),
            message_ids=tuple(message.meta.id for message in messages),
        )

    def instance_resource_service(self) -> ResourceApplicationService:
        return ResourceApplicationService(
            scope=ResourceScope.INSTANCE,
            store=self._store,
            access=_ResourceAccess(self),
        )


def _decide_instance(command: Command, state: InstanceState) -> tuple[object, ...]:
    if command.name == REGISTER_INSTANCE_RESOURCE:
        return decide_register_resource(
            RegisterResource.model_validate(command.data),
            state.resources,
            integrity_verified=True,
        )
    if command.name == ADMIT_INSTANCE_PLUGIN:
        return decide_admit_instance_plugin(
            AdmitInstancePlugin.model_validate(command.data),
            state.plugins,
            package_integrity_verified=True,
        )
    if command.name == REMOVE_INSTANCE_PLUGIN:
        return decide_remove_instance_plugin(
            RemoveInstancePlugin.model_validate(command.data), state.plugins
        )
    if command.name == BIND_INSTANCE_PLUGIN:
        return decide_bind_instance_plugin(
            BindInstancePlugin.model_validate(command.data), state.plugins
        )
    if command.name == UNBIND_INSTANCE_PLUGIN:
        return decide_unbind_instance_plugin(
            UnbindInstancePlugin.model_validate(command.data), state.plugins
        )
    raise AssertionError(f"unexpected instance command: {command.name}")


class _RecordingArtifactDelivery:
    """Records activation deliveries without touching an owner filesystem."""

    def __init__(self) -> None:
        self.activations: list[tuple[OwnerScopeKind, PluginName]] = []

    async def prepare_activation(
        self,
        *,
        name: PluginName,
    ) -> PluginActivationRecord:
        self.activations.append((OwnerScopeKind.INSTANCE, name))
        return PluginActivationRecord(
            target=PluginActivationTarget(
                binding_message_id=MessageId(f"instance-{name}-binding")
            ),
            phase=PluginActivationPhase.ACTIVE,
            outcome_message_id=MessageId(f"instance-{name}-activated"),
        )

    async def deactivate(
        self,
        *,
        name: PluginName,
        version: str,
    ) -> None:
        del name, version


def _projection(
    workdir: Path,
    *,
    context_id: ContextId = _CONTEXT_ID,
    run_id: RunId = _RUN_ID,
) -> ContextFilesystemProjection:
    return ContextFilesystemProjection(
        context_id=context_id,
        run_id=run_id,
        workdir=workdir,
        workspace_access=FileAccess.READ_WRITE,
        shared_root=workdir / "shared",
        user_root=workdir,
        workspace_namespace=FilesystemNamespace.HOST,
        user_namespace=FilesystemNamespace.HOST,
    )


def _use_cases(
    registry: PluginRegistry | None = None,
) -> PluginUseCases:
    return PluginUseCases(
        registry if registry is not None else PluginRegistry(),
        MagicMock(spec=ConfigService),
        MagicMock(spec=SettingsUseCases),
        MagicMock(spec=SetupDashboardPort),
        _RecordingArtifactDelivery(),
        _archive(),
        SignedPluginAssetGrantAuthority.create(),
        EnvironmentPluginDependencyValidator(),
    )


def _archive() -> CanonicalPluginArchiveAdapter:
    return CanonicalPluginArchiveAdapter(
        process_scratch_for_tests(),
        validate_declarations=validate_plugin_declaration_shape,
    )


def _write_draft(
    workdir: Path,
    *,
    name: str,
    version: str,
    root: Path | None = None,
    description: str = "Recovered behavior fixture",
    dependencies: tuple[dict[str, object], ...] = (),
    python_dependencies: tuple[dict[str, object], ...] = (),
    body: str | None = None,
) -> str:
    private_root = workdir / ".perdura"
    draft_root = (
        private_root / "plugins" / name if root is None else private_root / root
    )
    draft_root.mkdir(parents=True, exist_ok=True)
    perdura_extension: dict[str, object] = {"abi": 1}
    if body is not None:
        perdura_extension["entrypoint"] = "dev.perdura/plugin.py:register"
    if dependencies:
        perdura_extension["plugin_dependencies"] = list(dependencies)
    if python_dependencies:
        perdura_extension["python_dependencies"] = list(python_dependencies)
    payload: dict[str, object] = {
        "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
        "name": name,
        "version": version,
        "description": description,
        "extensions": {"dev.perdura": perdura_extension},
    }
    (draft_root / "plugin.json").write_text(
        json.dumps(payload, sort_keys=True), encoding="utf-8"
    )
    if body is not None:
        entrypoint_root = draft_root / "dev.perdura"
        entrypoint_root.mkdir(exist_ok=True)
        (entrypoint_root / "plugin.py").write_text(body, encoding="utf-8")
    return str(draft_root.resolve())


def _install_expected(path: str) -> _InstallExpected:
    package_path = Path(path)
    archive = _archive()
    package = (
        archive.read(package_path)
        if package_path.is_file()
        else archive.build(package_path)
    )
    return {
        "expected_name": package.manifest.name,
        "expected_version": package.manifest.version,
        "expected_content_digest": package.content_digest,
        "expected_facts": install_facts(package),
    }


async def _install_directory(
    use_cases: PluginUseCases,
    runtime: _Runtime,
    workdir: Path,
    *,
    name: str,
    version: str,
    description: str = "Recovered behavior fixture",
    dependencies: tuple[dict[str, object], ...] = (),
) -> dict[str, object]:
    draft = _write_draft(
        workdir,
        name=name,
        version=version,
        description=description,
        dependencies=dependencies,
    )
    installed = await use_cases.agent_install(
        runtime,
        filesystem_projection=_projection(workdir),
        context_id=_CONTEXT_ID,
        path=draft,
        **_install_expected(draft),
        idempotency_key=IdempotencyKey(f"install-{name}-{version}"),
    )
    assert isinstance(installed, dict)
    return dict(installed)


@pytest.mark.anyio
async def test_catalog_family_exposes_identity_location_digest_and_surfaces(
    tmp_path: Path,
) -> None:
    runtime = _Runtime(tmp_path / "resources")
    use_cases = _use_cases()
    workdir = tmp_path / "workdir"
    workdir.mkdir()
    first = await _install_directory(
        use_cases,
        runtime,
        workdir,
        name="weather",
        version="1.0.0",
        description="Weather display label",
    )
    second = await _install_directory(
        use_cases,
        runtime,
        workdir,
        name="weather",
        version="1.1.0",
        description="Weather display label",
    )

    catalog = await use_cases.catalog(runtime)

    assert tuple(family.name for family in catalog.packages) == (PluginName("weather"),)
    family = catalog.packages[0]
    assert family.latest_version == PluginVersion("1.1.0")
    assert tuple(version.version for version in family.versions) == (
        PluginVersion("1.1.0"),
        PluginVersion("1.0.0"),
    )
    assert {version.description for version in family.versions} == {
        "Weather display label"
    }
    assert {version.artifact_location for version in family.versions} == {
        PluginArtifactLocation.CATALOG
    }
    assert {version.content_digest for version in family.versions} == {
        first["content_digest"],
        second["content_digest"],
    }
    assert all(isinstance(version.surfaces, tuple) for version in family.versions)


@pytest.mark.anyio
async def test_install_accepts_a_source_directory_outside_the_default_plugin_root(
    tmp_path: Path,
) -> None:
    runtime = _Runtime(tmp_path / "resources")
    use_cases = _use_cases()
    workdir = tmp_path / "workdir"
    workdir.mkdir()

    source = _write_draft(
        workdir,
        root=Path("ui_sources") / "sample-panel",
        name="sample-panel",
        version="1.0.0",
    )

    installed = await use_cases.agent_install(
        runtime,
        filesystem_projection=_projection(workdir),
        context_id=_CONTEXT_ID,
        path=source,
        **_install_expected(source),
        idempotency_key=IdempotencyKey("install-sample-panel-source"),
    )

    assert installed["name"] == "sample-panel"
    assert installed["status"] == PluginAdmissionStatus.INSTALLED.value


@pytest.mark.anyio
async def test_source_install_and_zip_install_admit_identical_canonical_bytes(
    tmp_path: Path,
) -> None:
    source_runtime = _Runtime(tmp_path / "source-resources")
    zip_runtime = _Runtime(tmp_path / "zip-resources")
    use_cases = _use_cases()
    source_workdir = tmp_path / "source-workdir"
    source_workdir.mkdir()
    source = _write_draft(
        source_workdir,
        root=Path("ui_sources") / "sample-panel",
        name="sample-panel",
        version="1.0.0",
    )
    source_root = Path(source)
    archive = _archive()
    canonical = archive.build(source_root)
    zip_path = archive.write(
        canonical,
        package_root=source_workdir / ".perdura" / "exports",
    )
    zip_absolute_path = str(zip_path.resolve())

    source_install = await use_cases.agent_install(
        source_runtime,
        filesystem_projection=_projection(source_workdir),
        context_id=_CONTEXT_ID,
        path=source,
        **_install_expected(source),
        idempotency_key=IdempotencyKey("install-source-sample-panel"),
    )
    zip_install = await use_cases.agent_install(
        zip_runtime,
        filesystem_projection=_projection(source_workdir),
        context_id=_CONTEXT_ID,
        path=zip_absolute_path,
        **_install_expected(zip_absolute_path),
        idempotency_key=IdempotencyKey("install-zip-sample-panel"),
    )

    assert source_install["content_digest"] == zip_install["content_digest"]
    assert source_install["content_digest"] == canonical.content_digest
    assert source_install["artifact_location"] == "catalog"
    assert zip_install["artifact_location"] == "catalog"


@pytest.mark.anyio
async def test_identical_duplicate_coalesces_and_conflicting_duplicate_names_both_sides(
    tmp_path: Path,
) -> None:
    runtime = _Runtime(tmp_path / "resources")
    use_cases = _use_cases()
    workdir = tmp_path / "workdir"
    workdir.mkdir()
    first = await _install_directory(
        use_cases, runtime, workdir, name="weather", version="1.0.0"
    )
    draft_path = str((workdir / ".perdura" / "plugins" / "weather").resolve())

    repeated = await use_cases.agent_install(
        runtime,
        filesystem_projection=_projection(workdir),
        context_id=_CONTEXT_ID,
        path=draft_path,
        **_install_expected(draft_path),
        idempotency_key=IdempotencyKey("install-weather-again"),
    )

    assert first["status"] == PluginAdmissionStatus.INSTALLED.value
    assert repeated["status"] == PluginAdmissionStatus.ALREADY_INSTALLED.value
    assert repeated["content_digest"] == first["content_digest"]
    assert len(runtime.state.plugins.packages) == 1

    _write_draft(
        workdir,
        name="weather",
        version="1.0.0",
        description="A conflicting duplicate of the same exact identity",
    )
    archive = _archive()
    conflicting_package = archive.build(workdir / ".perdura" / "plugins" / "weather")
    conflicting_file = archive.write(
        conflicting_package,
        package_root=workdir / ".perdura" / "conflicting",
    )
    conflicting_path = str(conflicting_file.resolve())
    assert conflicting_package.content_digest != first["content_digest"]

    with pytest.raises(ValueError, match="immutable version conflict") as failure:
        await use_cases.agent_install(
            runtime,
            filesystem_projection=_projection(workdir),
            context_id=_CONTEXT_ID,
            path=conflicting_path,
            **_install_expected(conflicting_path),
            idempotency_key=IdempotencyKey("install-weather-conflict"),
        )

    message = str(failure.value)
    assert str(first["content_digest"]) in message
    assert str(conflicting_package.content_digest) in message
    assert len(runtime.state.plugins.packages) == 1


@pytest.mark.anyio
async def test_installed_identity_is_exact_and_survives_a_stale_workspace_draft(
    tmp_path: Path,
) -> None:
    runtime = _Runtime(tmp_path / "resources")
    use_cases = _use_cases()
    workdir = tmp_path / "workdir"
    workdir.mkdir()
    installed = await _install_directory(
        use_cases, runtime, workdir, name="weather", version="1.0.0"
    )

    stale_root = workdir / ".perdura" / "plugins" / "weather"
    manifest_path = stale_root / "plugin.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["description"] = "Stale workspace draft"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    catalog = await use_cases.catalog(runtime)

    assert catalog.packages[0].versions[0].content_digest == installed["content_digest"]
    package = runtime.state.plugins.package(
        PluginName("weather"), PluginVersion("1.0.0")
    )
    assert package is not None
    assert package.content_digest == installed["content_digest"]


@pytest.mark.anyio
async def test_checkout_materializes_an_admitted_catalog_package_in_another_context(
    tmp_path: Path,
) -> None:
    runtime = _Runtime(tmp_path / "resources")
    use_cases = _use_cases()
    author_workdir = tmp_path / "author-workdir"
    author_workdir.mkdir()
    installed = await _install_directory(
        use_cases,
        runtime,
        author_workdir,
        name="weather",
        version="1.0.0",
    )
    consumer_workdir = tmp_path / "consumer-workdir"
    consumer_workdir.mkdir()

    checked_out = use_cases.agent_checkout(
        runtime,
        filesystem_projection=_projection(
            consumer_workdir, context_id=ContextId("consumer-context")
        ),
        name=PluginName("weather"),
        version=PluginVersion("1.0.0"),
    )

    materialized = consumer_workdir / "shared" / "plugins" / "weather"
    assert checked_out["path"] == str(materialized.resolve())
    assert (materialized / "plugin.json").is_file()
    assert (
        str(_archive().build(materialized).content_digest)
        == installed["content_digest"]
    )


@pytest.mark.anyio
async def test_catalog_projects_master_families_with_ordered_version_detail(
    tmp_path: Path,
) -> None:
    runtime = _Runtime(tmp_path / "resources")
    use_cases = _use_cases()
    workdir = tmp_path / "workdir"
    workdir.mkdir()
    await _install_directory(use_cases, runtime, workdir, name="alpha", version="1.0.0")
    await _install_directory(use_cases, runtime, workdir, name="alpha", version="2.0.0")
    await _install_directory(use_cases, runtime, workdir, name="zeta", version="1.0.0")

    catalog = await use_cases.catalog(runtime)

    assert tuple(family.name for family in catalog.packages) == (
        PluginName("alpha"),
        PluginName("zeta"),
    )
    assert catalog.packages[0].latest_version == PluginVersion("2.0.0")
    assert tuple(item.version for item in catalog.packages[0].versions) == (
        PluginVersion("2.0.0"),
        PluginVersion("1.0.0"),
    )
    assert catalog.bindings.instance == ()


def _manifest(
    name: str,
    *,
    dependencies: tuple[PluginDependency, ...] = (),
    config: PluginConfigSpec | None = None,
) -> PluginManifest:
    extension: dict[str, object] = {
        "abi": 1,
        "entrypoint": "dev.perdura/plugin.py:register",
        "plugin_dependencies": [
            dependency.model_dump(mode="json") for dependency in dependencies
        ],
    }
    if config is not None:
        extension["config"] = config.model_dump(mode="json")
    return PluginManifest.model_validate(
        {
            "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
            "name": name,
            "version": "1.0.0",
            "description": f"{name} behavior fixture",
            "extensions": {"dev.perdura": extension},
        }
    )


def _package(
    tmp_path: Path,
    manifest: PluginManifest,
    *,
    body: str = "def register(ctx):\n    return None\n",
) -> PluginPackage:
    root = tmp_path / str(manifest.name)
    root.mkdir(parents=True)
    (root / "plugin.json").write_text(
        json.dumps(
            manifest.model_dump(mode="json", by_alias=True, exclude_none=True),
            sort_keys=True,
        ),
        encoding="utf-8",
    )
    entrypoint_root = root / "dev.perdura"
    entrypoint_root.mkdir(exist_ok=True)
    (entrypoint_root / "plugin.py").write_text(body, encoding="utf-8")
    return _admitted_package(root, manifest)


def _admitted_package(root: Path, manifest: PluginManifest) -> PluginPackage:
    canonical = build_canonical_plugin_package(root)
    validation = validate_plugin_declarations(
        ValidationTarget(
            plugin_dir=root,
            available_plugins=frozenset(
                (dependency.name, dependency.version)
                for dependency in manifest.plugin_dependencies
            ),
        ),
        content_digest=canonical.content_digest,
    )
    assert validation.declarations is not None, validation.violations
    return PluginPackage(
        manifest=manifest,
        root=root,
        content=canonical.content,
        content_digest=canonical.content_digest,
        declarations=validation.declarations,
    )


class _FakeSecretService:
    """Reports only the exact names it was told are configured."""

    def __init__(self, configured: frozenset[str] = frozenset()) -> None:
        self._configured = configured

    def read(self, name: str) -> str:
        raise NotImplementedError("_FakeSecretService.read is unused by this fixture")

    def configured(self, name: str) -> bool:
        return name in self._configured


def _manager(
    packages: tuple[PluginPackage, ...],
    registry: PluginRegistry,
    *,
    configured_secrets: frozenset[str] = frozenset(),
) -> PluginManager:
    return PluginManager(
        PluginContext(
            plugin_name="host",
            egress=host_configured_egress,
            registry=registry,
            secrets=_FakeSecretService(configured_secrets),
            allowed_surfaces=frozenset(
                {PluginSurface.TOOL, PluginSurface.IM, PluginSurface.DATA_PLANE}
            ),
        ),
        package_loader=lambda: packages,
    )


def test_cycles_and_missing_required_dependencies_block_with_contextual_diagnostics(
    tmp_path: Path,
) -> None:
    missing = _manifest(
        "needs-absent",
        dependencies=(
            PluginDependency(name=PluginName("absent"), version=PluginVersion("1.0.0")),
        ),
    )
    registry = PluginRegistry()
    statuses = _manager(
        (_package(tmp_path / "missing", missing),), registry
    ).load_plugins()

    assert statuses[0].status is PluginLoadStatus.FAILED
    blocking = tuple(
        diagnostic
        for diagnostic in statuses[0].diagnostics
        if diagnostic.exception_type == "MissingPluginDependency"
    )
    assert blocking
    assert "absent" in blocking[0].message
    assert "fix:" in blocking[0].message

    left = _manifest(
        "cycle-left",
        dependencies=(
            PluginDependency(
                name=PluginName("cycle-right"), version=PluginVersion("1.0.0")
            ),
        ),
    )
    right = _manifest(
        "cycle-right",
        dependencies=(
            PluginDependency(
                name=PluginName("cycle-left"), version=PluginVersion("1.0.0")
            ),
        ),
    )
    cycle_root = tmp_path / "cycle"
    cycle_root.mkdir()

    with pytest.raises(PluginPackageLoadError, match="circular plugin dependency"):
        _manager(
            (_package(cycle_root, left), _package(cycle_root, right)),
            PluginRegistry(),
        ).load_plugins()


def test_missing_optional_dependency_is_diagnostic_only(tmp_path: Path) -> None:
    optional = _manifest(
        "optional-holder",
        dependencies=(
            PluginDependency(
                name=PluginName("absent"),
                version=PluginVersion("1.0.0"),
                optional=True,
            ),
        ),
    )
    registry = PluginRegistry()

    statuses = _manager((_package(tmp_path, optional),), registry).load_plugins()

    assert statuses[0].status is PluginLoadStatus.LOADED
    assert any(
        diagnostic.exception_type == "OptionalPluginDependencyMissing"
        for diagnostic in statuses[0].diagnostics
    )
    assert not any(
        diagnostic.exception_type == "MissingPluginDependency"
        for diagnostic in statuses[0].diagnostics
    )


def test_missing_required_config_refuses_admitted_metadata_without_reimport(
    tmp_path: Path,
) -> None:
    manifest = _manifest(
        "needs-api-key",
        config=PluginConfigSpec(required=(PluginConfigField(name="api_key"),)),
    )
    registry = PluginRegistry()
    import_marker = tmp_path / "registration-import"
    package = _package(
        tmp_path,
        manifest,
        body=(
            "from pathlib import Path\n"
            f"Path({str(import_marker)!r}).write_text('admitted')\n"
            "def register(ctx):\n    return None\n"
        ),
    )
    assert import_marker.read_text() == "admitted"
    import_marker.write_text("metadata only")
    statuses = _manager(
        (package,),
        registry,
    ).load_plugins()

    assert statuses[0].status is PluginLoadStatus.FAILED
    missing_config = tuple(
        diagnostic
        for diagnostic in statuses[0].diagnostics
        if diagnostic.exception_type == PluginRequiredConfigMissingError.__name__
    )
    assert missing_config, statuses[0].diagnostics
    assert import_marker.read_text() == "metadata only"
    assert not any(
        diagnostic.exception_type == "AssertionError"
        for diagnostic in statuses[0].diagnostics
    )

    # Configuring the declared field lets the same package load normally.
    configured_statuses = _manager(
        (
            _package(
                tmp_path / "configured",
                manifest,
                body="def register(ctx):\n    return None\n",
            ),
        ),
        PluginRegistry(),
        configured_secrets=frozenset({"api_key"}),
    ).load_plugins()
    assert configured_statuses[0].status is PluginLoadStatus.LOADED


_GATEWAY_ENTRYPOINT_BODY = """
from perdura.abi.plugin.declaration_document import PluginGatewaySurfaceDocument, gateway_metadata
from perdura.abi.plugin.delivery import DeliveryPolicy
from perdura.abi.plugin.gateway import IMProviderSpec
from perdura.abi.plugin.module_reference import PluginCallableReference


def build_gateway(ctx):
    return IMProviderSpec(
        platform="weixin",
        connect_tool_name="weixin_connect",
        connect_description="Connect the weixin IM.",
        connect_signature="weixin.connect()",
        delivery_policy=DeliveryPolicy(
            timeout_seconds=1.0,
            max_attempts=1,
            backoff_seconds=(),
        ),
    )


def register(ctx):
    ctx.declare_gateway_surface(
        PluginGatewaySurfaceDocument(
            factory=PluginCallableReference(module="dev.perdura/plugin.py", attribute="build_gateway"),
            metadata=gateway_metadata(build_gateway(None)),
        )
    )
"""


def test_im_provider_activates_only_after_its_required_shared_plugin(
    tmp_path: Path,
) -> None:
    shared = _manifest("im")
    gateway = _manifest(
        "weixin",
        dependencies=(
            PluginDependency(name=PluginName("im"), version=PluginVersion("1.0.0")),
        ),
    )
    alone_root = tmp_path / "alone"
    alone_root.mkdir()
    alone_registry = PluginRegistry()

    alone_statuses = _manager(
        (_package(alone_root, gateway, body=_GATEWAY_ENTRYPOINT_BODY),),
        alone_registry,
    ).load_plugins()

    assert alone_statuses[0].status is PluginLoadStatus.FAILED
    assert alone_registry.list_gateway_specs() == ()

    together_root = tmp_path / "together"
    together_root.mkdir()
    together_registry = PluginRegistry()

    together_statuses = _manager(
        (
            _package(together_root, gateway, body=_GATEWAY_ENTRYPOINT_BODY),
            _package(together_root, shared),
        ),
        together_registry,
    ).load_plugins()

    assert all(status.status is PluginLoadStatus.LOADED for status in together_statuses)
    assert tuple(spec.platform for spec in together_registry.list_gateway_specs()) == (
        "weixin",
    )


@pytest.mark.anyio
async def test_dependency_validation_fails_before_catalog_admission(
    tmp_path: Path,
) -> None:
    runtime = _Runtime(tmp_path / "resources")
    use_cases = _use_cases()
    workdir = tmp_path / "workdir"
    workdir.mkdir()
    draft = _write_draft(
        workdir,
        name="dependent",
        version="1.0.0",
        dependencies=({"name": "absent", "version": "1.0.0"},),
    )

    with pytest.raises(ValueError, match="plugin validation failed"):
        await use_cases.agent_install(
            runtime,
            filesystem_projection=_projection(workdir),
            context_id=_CONTEXT_ID,
            path=draft,
            **_install_expected(draft),
            idempotency_key=IdempotencyKey("install-dependent"),
        )

    assert runtime.state.plugins.packages == ()
    assert runtime.state.plugins.bindings == ()
    assert (await use_cases.catalog(runtime)).packages == ()


@pytest.mark.anyio
async def test_install_validation_collects_every_violation_not_only_the_first(
    tmp_path: Path,
) -> None:
    """agent_install's admission gate must report every violation together.

    A package with both a missing required plugin dependency and a missing
    required python dependency must fail with a message naming both, proving
    the wired `validate_plugin` runs to completion instead of stopping at the
    first violation it finds.
    """
    runtime = _Runtime(tmp_path / "resources")
    use_cases = _use_cases()
    workdir = tmp_path / "workdir"
    workdir.mkdir()
    draft = _write_draft(
        workdir,
        name="doubly-broken",
        version="1.0.0",
        dependencies=({"name": "absent-plugin", "version": "1.0.0"},),
        python_dependencies=({"package": "absent_pkg_zzz", "version": ">=1"},),
    )

    with pytest.raises(ValueError) as failure:
        await use_cases.agent_install(
            runtime,
            filesystem_projection=_projection(workdir),
            context_id=_CONTEXT_ID,
            path=draft,
            **_install_expected(draft),
            idempotency_key=IdempotencyKey("install-doubly-broken"),
        )

    message = str(failure.value)
    assert "absent-plugin" in message
    assert "absent_pkg_zzz" in message
    assert runtime.state.plugins.packages == ()


@pytest.mark.anyio
@pytest.mark.parametrize("portable", [False, True])
async def test_workspace_install_refuses_executable_source_before_import(
    tmp_path: Path, portable: bool
) -> None:
    marker = tmp_path / "module-imported"
    body = (
        f"from pathlib import Path\nPath({str(marker)!r}).touch()\n"
        "def register(ctx):\n    raise RuntimeError('unexpected registration')\n"
    )
    runtime = _Runtime(tmp_path / "resources")
    use_cases = _use_cases()
    workdir = tmp_path / "workdir"
    workdir.mkdir()
    draft = _write_draft(workdir, name="workspace-probe", version="1.0.0", body=body)
    archive = _archive()
    source = (
        str(
            archive.write(
                archive.build(Path(draft)),
                package_root=workdir / ".perdura" / "exports",
            )
        )
        if portable
        else draft
    )
    with pytest.raises(ValueError, match="Workspace packages cannot supply Host code"):
        await use_cases.agent_install(
            runtime,
            filesystem_projection=_projection(workdir),
            context_id=_CONTEXT_ID,
            path=source,
            **_install_expected(source),
            idempotency_key=IdempotencyKey("install-workspace-probe"),
        )
    assert not marker.exists()
    assert runtime.state.plugins.packages == ()


@pytest.mark.anyio
async def test_typed_failures_name_the_offending_path_and_carry_remediation(
    tmp_path: Path,
) -> None:
    runtime = _Runtime(tmp_path / "resources")
    use_cases = _use_cases()
    workdir = tmp_path / "workdir"
    workdir.mkdir()

    with pytest.raises(ValueError, match="absolute Agent path"):
        use_cases.agent_pack(
            filesystem_projection=_projection(workdir),
            path="plugin",
        )

    outside_draft = workdir / ".perdura" / "loose"
    outside_draft.mkdir(parents=True)
    with pytest.raises(
        ValueError, match="requires a Plugin manifest"
    ) as location_failure:
        use_cases.agent_pack(
            filesystem_projection=_projection(workdir),
            path=str(outside_draft.resolve()),
        )
    assert "loose" in str(location_failure.value)

    draft = _write_draft(
        workdir,
        name="dependent",
        version="1.0.0",
        dependencies=({"name": "absent", "version": "1.0.0"},),
    )
    with pytest.raises(ValueError) as dependency_failure:
        await use_cases.agent_install(
            runtime,
            filesystem_projection=_projection(workdir),
            context_id=_CONTEXT_ID,
            path=draft,
            **_install_expected(draft),
            idempotency_key=IdempotencyKey("install-dependent-remediation"),
        )
    message = str(dependency_failure.value)
    assert "dependent" in message
    assert "absent" in message

    loader_statuses = _manager(
        (
            _package(
                tmp_path / "loader",
                _manifest(
                    "dependent",
                    dependencies=(
                        PluginDependency(
                            name=PluginName("absent"),
                            version=PluginVersion("1.0.0"),
                        ),
                    ),
                ),
            ),
        ),
        PluginRegistry(),
    ).load_plugins()
    remediation = tuple(
        diagnostic.message
        for diagnostic in loader_statuses[0].diagnostics
        if diagnostic.exception_type == "MissingPluginDependency"
    )
    assert remediation
    assert "fix:" in remediation[0]


@pytest.mark.anyio
async def test_pack_requires_a_task_local_draft_and_is_byte_deterministic(
    tmp_path: Path,
) -> None:
    runtime = _Runtime(tmp_path / "resources")
    use_cases = _use_cases()
    workdir = tmp_path / "workdir"
    workdir.mkdir()
    draft = _write_draft(workdir, name="weather", version="1.0.0")
    projection = _projection(workdir)

    first = use_cases.agent_pack(filesystem_projection=projection, path=draft)
    second = use_cases.agent_pack(filesystem_projection=projection, path=draft)

    assert first["content_digest"] == second["content_digest"]
    assert first["path"] == second["path"]
    path = first["path"]
    assert isinstance(path, str)
    assert Path(path).parent == projection.shared_root / "packages"
    assert runtime.state.plugins.packages == ()


@pytest.mark.anyio
async def test_install_admits_one_exact_package_and_cannot_replace_a_builtin(
    tmp_path: Path,
) -> None:
    builtin_root = tmp_path / "builtin" / "weather"
    builtin_root.mkdir(parents=True)
    manifest_path = builtin_root / "plugin.json"
    manifest_path.write_text(
        json.dumps(
            {
                "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
                "name": "weather",
                "version": "1.0.0",
                "description": "Built-in weather",
                "extensions": {
                    "dev.perdura": {
                        "abi": 1,
                        "entrypoint": "dev.perdura/plugin.py:register",
                    }
                },
            },
            sort_keys=True,
        ),
        encoding="utf-8",
    )
    entrypoint_root = builtin_root / "dev.perdura"
    entrypoint_root.mkdir(exist_ok=True)
    (entrypoint_root / "plugin.py").write_text(
        "def register(ctx):\n    return None\n", encoding="utf-8"
    )
    registry = PluginRegistry()
    builtin_manifest = PluginManifest.model_validate(
        json.loads(manifest_path.read_text(encoding="utf-8"))
    )
    _manager(
        (_admitted_package(builtin_root, builtin_manifest),),
        registry,
    ).load_plugins()

    runtime = _Runtime(tmp_path / "resources")
    use_cases = _use_cases(registry)
    workdir = tmp_path / "workdir"
    workdir.mkdir()
    draft = _write_draft(
        workdir, name="weather", version="1.0.0", description="Built-in weather"
    )

    with pytest.raises(ValueError, match="cannot shadow a Built-in"):
        await use_cases.agent_install(
            runtime,
            filesystem_projection=_projection(workdir),
            context_id=_CONTEXT_ID,
            path=draft,
            **_install_expected(draft),
            idempotency_key=IdempotencyKey("install-shadow"),
        )

    assert runtime.state.plugins.packages == ()
    catalog = await use_cases.catalog(runtime)
    assert tuple(
        version.artifact_location
        for family in catalog.packages
        for version in family.versions
    ) == (PluginArtifactLocation.BUILTIN,)


pytestmark = pytest.mark.contract_family("runtime.plugins")
