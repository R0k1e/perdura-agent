"""Plugin catalog application authority."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol

from perdura.abi.execution.agent_failure import FailureClause, stated_text_sentence
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.notice.message import Message
from perdura.abi.plugin.activation_diagnostics import (
    PluginActivationDiagnostic,
    PluginActivationLoadPhase,
)
from perdura.abi.plugin.catalog import (
    PluginArtifactLocation,
    PluginBindingLoadState,
    PluginBindingView,
    PluginComponent,
)
from perdura.abi.plugin.configuration import PluginConfigState
from perdura.abi.plugin.manifest import PluginManifest
from perdura.abi.plugin.ownership import PluginBinding
from perdura.abi.plugin.surfaces import (
    PluginSurface,
    PluginSurfaceSet,
    ordered_plugin_surfaces,
    plugin_surfaces_from_manifest,
)
from perdura.app.plugin.package import PortablePluginPackage
from perdura.app.plugin_host.registry_contracts import (
    PluginNotFoundError,
    PluginPackageRegistration,
)
from perdura.app.plugin_host.validation.model import RuleSeverity, Violation
from perdura.app.resource_use_cases import ResourceApplicationService
from perdura.kernel.context.reads import ContextReads
from perdura.kernel.instance.plugin_catalog import PluginCatalogPackage
from perdura.kernel.instance.rows import InstanceRows
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.message_log import AppendReceipt, CommandCommitReceipt
from perdura.kernel.plugin_activation import (
    PluginActivationPhase,
    PluginActivationRecord,
    PluginActivationTarget,
)
from perdura.kernel.resource.errors import ResourceCorrupt
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    MessageId,
    OccurredAt,
    PluginContentDigest,
    PluginName,
    PluginVersion,
)

if TYPE_CHECKING:
    from perdura.app.plugin.use_cases import PluginUseCases


class PluginCatalogRuntime(Protocol):
    @property
    def state(self) -> InstanceRows: ...

    def command_time(self) -> OccurredAt: ...

    async def submit_instance(self, command: Command) -> AppendReceipt: ...

    def instance_resource_service(self) -> ResourceApplicationService: ...


class PluginInstanceRuntime(PluginCatalogRuntime, Protocol):
    async def read_instance_command_receipt(
        self, command_id: CommandId
    ) -> CommandCommitReceipt | None: ...

    async def read_instance_message(self, message_id: MessageId) -> Message | None: ...


class PluginLibraryRuntime(PluginInstanceRuntime, ContextReads, Protocol):
    async def require_owner(self, context_id: ContextId) -> None:
        """Open the Context's owner, or raise that it cannot serve."""
        ...


def _binding_load_report(
    activation: PluginActivationRecord | None,
    target: PluginActivationTarget | None,
) -> tuple[PluginBindingLoadState, PluginActivationDiagnostic | None]:
    """Report the held binding's load state and, when it failed, the loader fact."""

    if activation is None or activation.target != target:
        return PluginBindingLoadState.NOT_LOADED, None
    if activation.phase is PluginActivationPhase.ACTIVE:
        return PluginBindingLoadState.LOADED, None
    return PluginBindingLoadState.FAILED, activation.diagnostic


@dataclass(frozen=True)
class ResolvedCatalogPackage:
    name: PluginName
    version: PluginVersion
    content_digest: PluginContentDigest
    artifact_location: PluginArtifactLocation
    manifest: PluginManifest
    content: bytes
    admission_warnings: tuple[Violation, ...] = ()


@dataclass(frozen=True)
class UnreadableCatalogPackage:
    """A stored Catalog package whose content the Instance store cannot give back."""

    package: PluginCatalogPackage
    cause: str


@dataclass(frozen=True)
class CatalogReading:
    """Every package the Host can run, and each stored one it cannot read."""

    packages: tuple[ResolvedCatalogPackage, ...]
    unreadable: tuple[UnreadableCatalogPackage, ...]

    def unreadable_cause(self, name: PluginName, version: PluginVersion) -> str | None:
        return next(
            (
                item.cause
                for item in self.unreadable
                if item.package.name == name and item.package.version == version
            ),
            None,
        )


def _unresolvable_binding_view(
    binding: PluginBinding, *, cause: str | None = None
) -> PluginBindingView:
    """Report one held binding whose package this Host cannot resolve.

    The loader records the same phase for the same condition, so the row states
    the failure in the loader's own vocabulary rather than inventing a second
    one. Surfaces and configuration requirement are properties of a manifest
    that cannot be read, so neither is claimed here.
    """

    exception_type = PluginNotFoundError.__name__
    summary = (
        "Plugin Catalog package is absent; "
        f"name={binding.name!r} version={binding.version!r}"
    )
    if cause is not None:
        exception_type = ResourceCorrupt.__name__
        summary = cause
    return PluginBindingView(
        name=binding.name,
        version=binding.version,
        content_digest=binding.content_digest,
        load_state=PluginBindingLoadState.FAILED,
        load_diagnostic=PluginActivationDiagnostic(
            phase=PluginActivationLoadPhase.PACKAGE,
            exception_type=exception_type,
            developer=DeveloperDiagnostic(summary=summary[:1024]),
            agent_sentence=stated_text_sentence(
                None,
                summary,
                FailureClause.DID_NOT_COMPLETE,
                subject="This Plugin",
            )[:1024],
        ),
        config_state=PluginConfigState.NOT_REQUIRED,
        enabled_surfaces=(),
    )


def _retired_builtin_binding_names(
    runtime: PluginCatalogRuntime,
    catalog: tuple[ResolvedCatalogPackage, ...],
) -> tuple[PluginName, ...]:
    """Instance-held binding names that no package in the running Host answers.

    A Catalog package cannot be removed while a binding references it
    (``PluginRemovalBoundRefusal``), so a bound name the whole Catalog lacks was
    contributed by the Built-in registry that no longer ships it. Convergence is
    therefore scoped to Built-in names without reading a provenance field the
    binding does not carry. A stored package whose content cannot be read is
    still in the Catalog: its binding stays and reports why it cannot load.
    """

    resolvable = frozenset(package.name for package in catalog) | frozenset(
        package.name for package in runtime.state.plugins.packages
    )
    return tuple(
        sorted(
            binding.name
            for binding in runtime.state.plugins.bindings
            if binding.name not in resolvable
        )
    )


def _in_catalog(
    catalog: tuple[ResolvedCatalogPackage, ...],
    name: PluginName,
    version: PluginVersion,
) -> ResolvedCatalogPackage | None:
    return next(
        (item for item in catalog if item.name == name and item.version == version),
        None,
    )


def require_catalog_package_in(
    catalog: tuple[ResolvedCatalogPackage, ...],
    name: PluginName,
    version: PluginVersion,
) -> ResolvedCatalogPackage:
    package = _in_catalog(catalog, name, version)
    if package is None:
        raise PluginNotFoundError(
            f"Plugin Catalog package is absent; name={name!r} version={version!r}"
        )
    return package


def catalog_packages(
    self: PluginUseCases, runtime: PluginCatalogRuntime
) -> tuple[ResolvedCatalogPackage, ...]:
    return read_catalog(self, runtime).packages


def read_catalog(self: PluginUseCases, runtime: PluginCatalogRuntime) -> CatalogReading:
    """Resolve every package; a stored one whose content is gone is set aside.

    Lost content makes only that package unavailable, with the store's cause.
    The Host goes on with every other package.
    """

    admitted: list[ResolvedCatalogPackage] = []
    unreadable: list[UnreadableCatalogPackage] = []
    held = runtime.state.resources
    for package in runtime.state.plugins.packages:
        try:
            # Builtins never read the Instance store; only a stored package does.
            content = runtime.instance_resource_service().content(
                held.require(package.package_id)
            )
        except ResourceCorrupt as error:
            unreadable.append(UnreadableCatalogPackage(package, str(error)))
            continue
        admitted.append(
            ResolvedCatalogPackage(
                name=package.name,
                version=package.version,
                content_digest=package.content_digest,
                artifact_location=PluginArtifactLocation.CATALOG,
                manifest=package.manifest,
                content=content,
            )
        )
    builtins: list[ResolvedCatalogPackage] = []
    for registration in self._registry.list_plugin_packages():
        builtins.append(
            ResolvedCatalogPackage(
                name=registration.manifest.name,
                version=registration.manifest.version,
                content_digest=registration.content_digest,
                artifact_location=PluginArtifactLocation.BUILTIN,
                manifest=registration.manifest,
                content=registration.content,
            )
        )
    keys = tuple((package.name, package.version) for package in (*builtins, *admitted))
    if len(keys) != len(frozenset(keys)):
        raise ValueError(
            "Plugin Catalog contains a Built-in/admitted identity collision; "
            f"keys={keys!r}"
        )
    return CatalogReading(packages=(*builtins, *admitted), unreadable=tuple(unreadable))


def _catalog_package(
    self: PluginUseCases,
    runtime: PluginCatalogRuntime,
    name: PluginName,
    version: PluginVersion,
) -> ResolvedCatalogPackage | None:
    return _in_catalog(self.catalog_packages(runtime), name, version)


def require_catalog_package(
    self: PluginUseCases,
    runtime: PluginCatalogRuntime,
    name: PluginName,
    version: PluginVersion,
) -> ResolvedCatalogPackage:
    return require_catalog_package_in(self.catalog_packages(runtime), name, version)


def require_satisfied_dependencies(
    self: PluginUseCases,
    catalog: tuple[ResolvedCatalogPackage, ...],
    manifest: PluginManifest,
    *,
    operation: str,
) -> None:
    available = frozenset((package.name, package.version) for package in catalog)
    violations = self._dependency_validator(manifest, available)
    blocking = tuple(
        violation
        for violation in violations
        if violation.severity is RuleSeverity.ERROR
    )
    if not blocking:
        return
    problems = tuple(violation.remediation.problem for violation in blocking)
    raise ValueError(
        f"{operation} dependency validation failed; "
        f"name={manifest.name!r} version={manifest.version!r} "
        f"problems={problems!r}"
    )


def _supported_surfaces(
    self: PluginUseCases, package: ResolvedCatalogPackage
) -> tuple[PluginSurface, ...]:
    return ordered_plugin_surfaces(_provided_surfaces(self, package))


def _components(
    self: PluginUseCases, package: PortablePluginPackage
) -> tuple[PluginComponent, ...]:
    components: list[PluginComponent] = []
    try:
        skills = self._package_archive.discover_skills(package)
    except ValueError:
        skills = ()
    if skills:
        components.append(PluginComponent.SKILLS)
    try:
        mcp_servers = self._package_archive.discover_mcp_servers(package)
    except ValueError:
        mcp_servers = ()
    if mcp_servers:
        components.append(PluginComponent.MCP)
    return tuple(components)


def _provided_surfaces(
    self: PluginUseCases, package: ResolvedCatalogPackage
) -> PluginSurfaceSet:
    registration = self._registry.plugin_package(
        str(package.name), str(package.version)
    )
    if registration is not None:
        return registration.provided_surfaces
    declared = set(plugin_surfaces_from_manifest(package.manifest))
    try:
        skills = self._package_archive.discover_skills(package)
    except ValueError:
        skills = ()
    if skills:
        declared.add(PluginSurface.SKILL)
    try:
        filesystem = self._package_archive.discover_skill_filesystem(package)
    except ValueError:
        filesystem = ()
    if filesystem:
        declared.add(PluginSurface.FILESYSTEM_PLANE)
    return frozenset(declared)


def _binding_projection(
    self: PluginUseCases,
    runtime: PluginCatalogRuntime,
    binding: PluginBinding,
    *,
    activation: PluginActivationRecord | None,
    target: PluginActivationTarget | None,
    configured: bool,
    config_refusal: str | None,
    catalog: CatalogReading,
) -> PluginBindingView:
    package = _in_catalog(catalog.packages, binding.name, binding.version)
    if package is None:
        return _unresolvable_binding_view(
            binding, cause=catalog.unreadable_cause(binding.name, binding.version)
        )
    load_state, load_diagnostic = _binding_load_report(activation, target)
    return PluginBindingView(
        name=binding.name,
        version=binding.version,
        content_digest=binding.content_digest,
        load_state=load_state,
        load_diagnostic=load_diagnostic,
        config_refusal=config_refusal,
        config_state=(
            PluginConfigState.REQUIRED
            if config_refusal is not None
            else PluginConfigState.NOT_REQUIRED
            if not package.manifest.config.required
            else PluginConfigState.READY
            if configured
            else PluginConfigState.REQUIRED
        ),
        enabled_surfaces=_supported_surfaces(self, package),
    )


def _require_package(
    self: PluginUseCases, plugin_name: str
) -> PluginPackageRegistration:
    normalized = plugin_name.strip()
    packages = tuple(
        package
        for package in self._registry.list_plugin_packages()
        if package.manifest.name == normalized
    )
    if not packages:
        raise PluginNotFoundError(f"Plugin {normalized!r} not found")
    if len(packages) != 1:
        raise ValueError(
            "Plugin runtime package lookup requires an exact version; "
            f"name={normalized!r} "
            f"versions={tuple(item.manifest.version for item in packages)!r}"
        )
    return packages[0]
