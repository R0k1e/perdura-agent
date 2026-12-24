"""Dashboard Plugin package export behavior at the Application boundary."""

from __future__ import annotations

from hashlib import sha256
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from helpers.actor_deadline import actor_test_deadline
from helpers.instance_rows import instance_rows
from helpers.instance_state import build_empty_instance_settings
from helpers.process_scratch import process_scratch_for_tests
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.execution.filesystem_identity import FilesystemNamespace
from perdura.abi.execution.workdir import FileAccess
from perdura.abi.plugin.catalog import PluginAdmissionStatus, PluginArtifactLocation
from perdura.app.application_boundary import (
    BoundaryCallContext,
    BoundarySourcePlane,
    BoundaryTraceContext,
    ConflictBoundaryError,
    MutationCallContext,
    NotFoundBoundaryError,
    ValidationBoundaryError,
)
from perdura.app.config.service import ConfigService
from perdura.app.plugin.use_cases import PluginUseCases
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.app.plugin_host.registry_contracts import PluginPackageRegistration
from perdura.app.resource_use_cases import ResourceApplicationService
from perdura.app.settings_use_cases import SettingsUseCases
from perdura.app.setup_dashboard_service import SetupDashboardPort
from perdura.contracts.dashboard.plugins import PluginCatalogView
from perdura.infra.plugin.asset_grants import SignedPluginAssetGrantAuthority
from perdura.infra.plugin.package_archive import (
    CanonicalPluginArchiveAdapter,
    read_canonical_plugin_package,
)
from perdura.infra.plugin.validation_rules import EnvironmentPluginDependencyValidator
from perdura.infra.plugin.validator import validate_plugin_declaration_shape
from perdura.kernel.context.filesystem import ContextFilesystemProjection
from perdura.kernel.instance.plugin_catalog import PluginCatalogPackage
from perdura.kernel.instance.plugins import InstancePluginState
from perdura.kernel.instance.rows import InstanceRows
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.message_log import AppendReceipt
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    OccurredAt,
    PluginName,
    PluginVersion,
    RequestId,
    ResourceId,
    RunId,
)
from returns.result import Failure, Success

_BUILTIN_NAME = PluginName("export-builtin")
_ADMITTED_NAME = PluginName("export-admitted")
_VERSION = PluginVersion("1.0.0")


class _ExportRuntime:
    """One instance runtime exposing only the Catalog reads export depends on."""

    def __init__(
        self,
        *,
        packages: tuple[PluginCatalogPackage, ...] = (),
        package_content: bytes = b"",
    ) -> None:
        self._state = instance_rows(
            settings=build_empty_instance_settings(),
            plugins=InstancePluginState(packages=packages),
        )
        self._resources = MagicMock(spec=ResourceApplicationService)
        self._resources.read.return_value = package_content

    @property
    def state(self) -> InstanceRows:
        return self._state

    def command_time(self) -> OccurredAt:
        return OccurredAt(1.0)

    async def submit_instance(self, command: Command) -> AppendReceipt:
        raise AssertionError(f"unexpected instance command: {command.name}")

    def new_deadline(self) -> LocalDeadline:
        return actor_test_deadline()

    def instance_resource_service(self) -> ResourceApplicationService:
        return self._resources


def _use_cases(registry: PluginRegistry) -> PluginUseCases:
    return PluginUseCases(
        registry,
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


def _context() -> BoundaryCallContext:
    return BoundaryCallContext(
        request_id=RequestId("plugin-package-export"),
        principal_id=None,
        capabilities=frozenset(),
        source_plane=BoundarySourcePlane.DASHBOARD,
        trace_context=BoundaryTraceContext(),
    )


def _mutation_context() -> MutationCallContext:
    return MutationCallContext(
        call=_context(),
        idempotency_key=IdempotencyKey("plugin-package-admission"),
    )


def _projection(private_root: Path) -> ContextFilesystemProjection:
    return ContextFilesystemProjection(
        workspace_namespace=FilesystemNamespace.HOST,
        user_namespace=FilesystemNamespace.HOST,
        context_id=ContextId("context"),
        run_id=RunId("run"),
        workdir=private_root.parent,
        workspace_access=FileAccess.READ_WRITE,
        shared_root=private_root.parent / "shared",
        user_root=private_root.parent,
    )


def _scaffold_root(
    use_cases: PluginUseCases,
    workdir: Path,
    *,
    name: PluginName,
) -> Path:
    result = use_cases.agent_new(
        _ExportRuntime(),
        filesystem_projection=_projection(workdir / ".perdura"),
        name=name,
        version=_VERSION,
    )
    path = result["path"]
    if not isinstance(path, str):
        raise TypeError(f"workspace.plugins.dev.new path must be text; value={path!r}")
    return Path(path)


def _builtin_fixture(tmp_path: Path) -> tuple[PluginUseCases, _ExportRuntime, Path]:
    registry = PluginRegistry()
    use_cases = _use_cases(registry)
    root = _scaffold_root(use_cases, tmp_path / "source", name=_BUILTIN_NAME)
    portable = CanonicalPluginArchiveAdapter(process_scratch_for_tests()).build(root)
    registry.record_plugin_package(
        PluginPackageRegistration(
            manifest=portable.manifest,
            root=root,
            content=portable.content,
            content_digest=portable.content_digest,
            provided_surfaces=frozenset(),
        )
    )
    return use_cases, _ExportRuntime(), root


def _admitted_fixture(tmp_path: Path) -> tuple[PluginUseCases, _ExportRuntime, bytes]:
    registry = PluginRegistry()
    use_cases = _use_cases(registry)
    root = _scaffold_root(use_cases, tmp_path / "source", name=_ADMITTED_NAME)
    portable = CanonicalPluginArchiveAdapter(process_scratch_for_tests()).build(root)
    package = PluginCatalogPackage(
        name=portable.manifest.name,
        version=portable.manifest.version,
        content_digest=portable.content_digest,
        package_id=ResourceId("export-admitted-package"),
        manifest=portable.manifest,
        admission_message_id=MessageId("export-admitted"),
        admitted_for=None,
    )
    runtime = _ExportRuntime(
        packages=(package,),
        package_content=portable.content,
    )
    return use_cases, runtime, portable.content


def _catalog_digest(catalog: PluginCatalogView, name: PluginName) -> str:
    family = next(item for item in catalog.packages if item.name == name)
    version = next(item for item in family.versions if item.version == _VERSION)
    return str(version.content_digest)


@pytest.mark.anyio
async def test_builtin_export_is_canonical_stable_and_catalog_digest_equal(
    tmp_path: Path,
) -> None:
    use_cases, runtime, _root = _builtin_fixture(tmp_path)

    first = await use_cases.dashboard_export_package(
        _context(),
        runtime,
        name=str(_BUILTIN_NAME),
        version=str(_VERSION),
    )
    second = await use_cases.dashboard_export_package(
        _context(),
        runtime,
        name=str(_BUILTIN_NAME),
        version=str(_VERSION),
    )

    assert isinstance(first, Success)
    assert isinstance(second, Success)
    export = first.unwrap()
    assert export.content == second.unwrap().content
    assert export.filename == f"{_BUILTIN_NAME}-{_VERSION}.zip"
    assert sha256(export.content).hexdigest() == str(export.content_digest)
    assert str(export.content_digest) == _catalog_digest(
        await use_cases.catalog(runtime), _BUILTIN_NAME
    )

    archive = tmp_path / "builtin-export.zip"
    archive.write_bytes(export.content)
    reread = read_canonical_plugin_package(archive)
    assert reread.content_digest == export.content_digest
    assert reread.manifest.name == _BUILTIN_NAME
    assert reread.manifest.version == _VERSION


@pytest.mark.anyio
async def test_export_names_the_archive_exactly_as_materializing_it_would(
    tmp_path: Path,
) -> None:
    use_cases, runtime, root = _builtin_fixture(tmp_path)
    archive = CanonicalPluginArchiveAdapter(process_scratch_for_tests())

    result = await use_cases.dashboard_export_package(
        _context(),
        runtime,
        name=str(_BUILTIN_NAME),
        version=str(_VERSION),
    )

    assert isinstance(result, Success)
    materialized = archive.write(
        archive.build(root),
        package_root=tmp_path / "materialized",
    )
    assert result.unwrap().filename == materialized.name


@pytest.mark.anyio
async def test_admitted_export_returns_the_admitted_bytes_and_catalog_digest(
    tmp_path: Path,
) -> None:
    use_cases, runtime, admitted_content = _admitted_fixture(tmp_path)

    result = await use_cases.dashboard_export_package(
        _context(),
        runtime,
        name=str(_ADMITTED_NAME),
        version=str(_VERSION),
    )

    assert isinstance(result, Success)
    export = result.unwrap()
    assert export.content == admitted_content
    assert export.filename == f"{_ADMITTED_NAME}-{_VERSION}.zip"
    assert sha256(export.content).hexdigest() == str(export.content_digest)
    assert str(export.content_digest) == _catalog_digest(
        await use_cases.catalog(runtime), _ADMITTED_NAME
    )

    archive = tmp_path / "admitted-export.zip"
    archive.write_bytes(export.content)
    reread = read_canonical_plugin_package(archive)
    assert reread.content_digest == export.content_digest
    assert reread.manifest.name == _ADMITTED_NAME


@pytest.mark.anyio
async def test_exported_bytes_are_admitted_back_under_the_same_digest(
    tmp_path: Path,
) -> None:
    """The round trip: what this Backend exports, this Backend admits again.

    The runtime refuses every Command, so reaching a receipt at all proves the
    duplicate admitted nothing a second time.
    """
    use_cases, runtime, _admitted_content = _admitted_fixture(tmp_path)

    export = await use_cases.dashboard_export_package(
        _context(),
        runtime,
        name=str(_ADMITTED_NAME),
        version=str(_VERSION),
    )
    assert isinstance(export, Success)
    exported = export.unwrap()

    admission = await use_cases.dashboard_admit_package(
        _mutation_context(),
        runtime,
        content=exported.content,
    )

    assert isinstance(admission, Success)
    receipt = admission.unwrap()
    assert receipt.name == _ADMITTED_NAME
    assert receipt.version == _VERSION
    assert receipt.content_digest == exported.content_digest
    assert receipt.status is PluginAdmissionStatus.ALREADY_INSTALLED
    assert receipt.artifact_location is PluginArtifactLocation.CATALOG


@pytest.mark.anyio
async def test_admission_refuses_bytes_that_are_not_a_canonical_package(
    tmp_path: Path,
) -> None:
    use_cases, runtime, _admitted_content = _admitted_fixture(tmp_path)

    result = await use_cases.dashboard_admit_package(
        _mutation_context(),
        runtime,
        content=b"not-an-archive",
    )

    assert isinstance(result, Failure)
    error = result.failure()
    assert isinstance(error, ValidationBoundaryError)
    assert "canonical" in error.problem.message.lower()


@pytest.mark.anyio
async def test_admission_refuses_to_shadow_a_builtin_name(tmp_path: Path) -> None:
    use_cases, runtime, root = _builtin_fixture(tmp_path)
    shadowing = CanonicalPluginArchiveAdapter(process_scratch_for_tests()).build(root)

    result = await use_cases.dashboard_admit_package(
        _mutation_context(),
        runtime,
        content=shadowing.content,
    )

    assert isinstance(result, Failure)
    error = result.failure()
    assert isinstance(error, ConflictBoundaryError)
    assert "Built-in" in error.problem.message
    assert str(_BUILTIN_NAME) in error.problem.message


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("name", "version"),
    (
        ("export_absent", "1.0.0"),
        (str(_BUILTIN_NAME), "9.9.9"),
    ),
)
async def test_absent_package_yields_not_found_naming_name_and_version(
    tmp_path: Path,
    name: str,
    version: str,
) -> None:
    use_cases, runtime, _root = _builtin_fixture(tmp_path)

    result = await use_cases.dashboard_export_package(
        _context(),
        runtime,
        name=name,
        version=version,
    )

    assert isinstance(result, Failure)
    error = result.failure()
    assert isinstance(error, NotFoundBoundaryError)
    assert name in error.problem.message
    assert version in error.problem.message
