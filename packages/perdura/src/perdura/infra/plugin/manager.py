"""Materialize admitted Plugin declaration data without executing package code."""

from __future__ import annotations

from dataclasses import dataclass, replace
from hashlib import sha256
from pathlib import Path
from typing import Protocol

from perdura.abi.notice.message_definition_schema import (
    MessageDefinitionSchema,
    stored_message_definition_schema,
)
from perdura.abi.plugin.declaration_document import PluginDeclarationDocument
from perdura.abi.plugin.manifest import PluginManifest
from perdura.abi.plugin.module_reference import PluginModulePackage
from perdura.abi.plugin.surfaces import (
    PluginSurface,
    PluginSurfaceSet,
    plugin_surfaces_from_manifest,
)
from perdura.app.plugin_host.context import PluginContext
from perdura.app.plugin_host.registry_contracts import PluginPackageRegistration
from perdura.app.plugin_host.status import (
    PluginDiagnostic,
    PluginLoadPhase,
    PluginLoadStatus,
    PluginStatus,
)
from perdura.app.plugin_host.validation.model import RuleId, Violation
from perdura.app.plugin_host.validation.topology import resolve_dependency_order
from perdura.infra.plugin.abi_validation import enforce_abi_compatibility
from perdura.infra.plugin.module_loader import PLUGIN_MODULE_LOADER
from perdura.infra.plugin.package_archive import (
    build_canonical_source_package,
    read_plugin_package_contents,
)
from perdura.infra.plugin.validation_rules import (
    check_plugin_dependencies,
    check_python_dependencies,
)
from perdura.primitive.identities import (
    PluginContentDigest,
    PluginName,
    PluginVersion,
)


class PluginPackageLoadError(ValueError):
    pass


@dataclass(frozen=True)
class PluginPackage:
    manifest: PluginManifest
    root: Path
    content: bytes | None = None
    content_digest: PluginContentDigest | None = None
    declarations: PluginDeclarationDocument | None = None
    lease_lock: Path | None = None


class PluginPackageLoader(Protocol):
    def __call__(self) -> tuple[PluginPackage, ...]: ...


class PluginManager:
    """Loads plugin entrypoints against a PluginContext.

    Invariant: load/probe/unload orchestration is host-generic. The manager may
    inspect registrations and manifests, but it must not hardcode concrete
    builtin plugin behavior; runtime reload must keep working without a process
    restart by operating on owner-scoped registrations only.
    """

    def __init__(
        self,
        context: PluginContext,
        *,
        package_loader: PluginPackageLoader,
    ) -> None:
        self._context = context
        self._package_loader = package_loader
        self._loaded_names: set[PluginName] = set()
        self._active_allowed_surfaces: PluginSurfaceSet | None = None

    def load_plugins(
        self,
        *,
        allowed_surfaces: PluginSurfaceSet | None = None,
        target_names: frozenset[str] | None = None,
    ) -> tuple[PluginStatus, ...]:
        """Load package-owned Plugins through one lifecycle."""
        packages = self._package_loader()
        selected_packages = (
            packages
            if target_names is None
            else _selected_packages(packages, target_names=target_names)
        )
        self._active_allowed_surfaces = allowed_surfaces
        resolved_packages = tuple(
            self._resolve_package(package) for package in selected_packages
        )
        ordered_plugins = _topological_order(resolved_packages)
        loaded: list[PluginStatus] = []
        loaded_ok_packages: set[tuple[PluginName, PluginVersion]] = set()
        try:
            for package in ordered_plugins:
                manifest = package.manifest
                dependency_diagnostics = _plugin_dependency_diagnostics(
                    manifest,
                    available_plugins=frozenset(loaded_ok_packages),
                    phase=PluginLoadPhase.VALIDATED,
                )
                blocking = tuple(
                    diagnostic
                    for diagnostic in dependency_diagnostics
                    if diagnostic.exception_type == "MissingPluginDependency"
                )
                if blocking:
                    loaded_plugin = _failed_plugin_status(
                        package, dependency_diagnostics
                    )
                else:
                    resolved_plugin = self.load_package(
                        package,
                        allowed_surfaces=allowed_surfaces,
                    )
                    loaded_plugin = (
                        replace(
                            resolved_plugin,
                            diagnostics=resolved_plugin.diagnostics
                            + dependency_diagnostics,
                        )
                        if dependency_diagnostics
                        else resolved_plugin
                    )
                self.record_package(package, status=loaded_plugin)
                self._loaded_names.add(manifest.name)
                loaded.append(loaded_plugin)
                if loaded_plugin.status is PluginLoadStatus.LOADED:
                    self._context._registry.mark_owner_loaded(str(manifest.name))
                    loaded_ok_packages.add((manifest.name, manifest.version))
            self._context.validate_all_contract_references()
            return tuple(loaded)
        finally:
            self._active_allowed_surfaces = None

    def load_package(
        self,
        plugin: PluginPackage,
        *,
        allowed_surfaces: PluginSurfaceSet | None = None,
    ) -> PluginStatus:
        resolved_plugin = self._resolve_package(plugin)
        self._active_allowed_surfaces = allowed_surfaces
        try:
            return self._load_package(resolved_plugin)
        finally:
            self._active_allowed_surfaces = None

    def record_package(self, package: PluginPackage, *, status: PluginStatus) -> None:
        """Record the exact verified runtime package and its loaded surfaces."""
        self._context._registry.record_plugin_package(
            PluginPackageRegistration(
                manifest=package.manifest,
                root=package.root,
                content=_require_package_content(package),
                content_digest=_require_package_digest(package),
                provided_surfaces=status.provided_surfaces,
                message_definitions=_declared_message_definitions(
                    package, status=status.status
                ),
                validation_diagnostics=status.diagnostics,
                declarations=package.declarations,
            )
        )

    @staticmethod
    def _resolve_package(plugin: PluginPackage) -> PluginPackage:
        content = plugin.content
        content_digest = plugin.content_digest
        if content is None and content_digest is None:
            canonical = build_canonical_source_package(plugin.root)
            return replace(
                plugin,
                manifest=canonical.manifest,
                content=canonical.content,
                content_digest=canonical.content_digest,
            )
        if content is None or content_digest is None:
            raise ValueError(
                "PluginPackage requires content and content_digest together; "
                f"name={plugin.manifest.name!r} version={plugin.manifest.version!r}"
            )
        actual_digest = PluginContentDigest(sha256(content).hexdigest())
        if actual_digest != content_digest:
            raise ValueError(
                "PluginPackage content digest mismatch; "
                f"name={plugin.manifest.name!r} version={plugin.manifest.version!r} "
                f"expected={content_digest!r} actual={actual_digest!r}"
            )
        return plugin

    def _load_package(self, plugin: PluginPackage) -> PluginStatus:
        enforce_abi_compatibility(plugin.manifest, origin=str(plugin.root))
        if plugin.manifest.name in self._loaded_names:
            return PluginStatus(
                status=PluginLoadStatus.FAILED,
                phase=PluginLoadPhase.VALIDATED,
                provided_surfaces=_package_declared_surfaces(plugin),
                diagnostics=(
                    PluginDiagnostic(
                        phase=PluginLoadPhase.VALIDATED,
                        exception_type="DuplicatePluginName",
                        message=(
                            "PluginManager._load_package: duplicate plugin name "
                            f"attempted={plugin.manifest.name!r}"
                        ),
                    ),
                ),
            )
        phase = PluginLoadPhase.VALIDATED
        diagnostics = _dependency_diagnostics(plugin.manifest, phase=phase)
        if any(
            item.exception_type == "MissingPluginDependency" for item in diagnostics
        ):
            return _failed_plugin_status(plugin, diagnostics)
        context = self._context.for_plugin(
            plugin.manifest.name,
            allowed_surfaces=self._active_allowed_surfaces,
        )
        try:
            document = plugin.declarations
            if document is None:
                raise ValueError("Plugin package has no admitted declaration document")
            digest = _require_package_digest(plugin)
            if document.content_digest != digest:
                raise ValueError("Plugin declaration document content digest mismatch")
            missing_config = _missing_required_config_for_context(
                plugin.manifest, context
            )
            if missing_config:
                raise PluginRequiredConfigMissingError(
                    plugin_name=str(plugin.manifest.name),
                    missing_fields=missing_config,
                )
            before = self._context.registration_snapshot()
            context.apply_document(
                document,
                package=PluginModulePackage(
                    name=plugin.manifest.name,
                    content_digest=digest,
                    root=plugin.root,
                    lease_lock=plugin.lease_lock,
                ),
                resolve_reference=PLUGIN_MODULE_LOADER.resolve,
                load_module=PLUGIN_MODULE_LOADER.load_module,
            )
            return PluginStatus(
                status=PluginLoadStatus.LOADED,
                phase=PluginLoadPhase.REGISTERED,
                provided_surfaces=_manifest_declared_surfaces(
                    plugin.manifest,
                    content=plugin.content,
                    content_digest=digest,
                    registered=self._context.provided_surfaces_since(before),
                ),
                diagnostics=diagnostics,
            )
        except Exception as error:
            context.rollback_registration()
            return _failed_plugin_status(
                plugin,
                (
                    *diagnostics,
                    PluginDiagnostic(
                        phase=phase,
                        exception_type=type(error).__name__,
                        message=str(error),
                    ),
                ),
            )


def _declared_message_definitions(
    package: PluginPackage,
    *,
    status: PluginLoadStatus,
) -> tuple[MessageDefinitionSchema, ...]:
    """Extract each declared Message's payload shape once, at package load.

    Only a package that loaded is described. A package that failed carries its
    reason in `validation_diagnostics`, and executing the body of something that
    could not be loaded to describe it would turn a reported failure into a
    boot crash.
    """

    if status is not PluginLoadStatus.LOADED:
        return ()
    if not package.manifest.definitions:
        return ()
    document = package.declarations
    if document is None:
        raise ValueError(
            "Plugin message metadata requires an admitted declaration document"
        )
    return tuple(
        stored_message_definition_schema(item) for item in document.message_definitions
    )


def _manifest_declared_surfaces(
    manifest: PluginManifest,
    *,
    content: bytes | None = None,
    content_digest: PluginContentDigest | None = None,
    registered: PluginSurfaceSet = frozenset(),
) -> PluginSurfaceSet:
    declared = set(plugin_surfaces_from_manifest(manifest, registered))
    if content is None or content_digest is None:
        return frozenset(declared)
    contents = read_plugin_package_contents(
        content,
        expected_digest=content_digest,
    )
    try:
        discovered = contents.skills()
    except ValueError:
        discovered = None
    if discovered is None:
        return frozenset(declared)
    if discovered.declarations:
        declared.add(PluginSurface.SKILL)
    if discovered.filesystem:
        declared.add(PluginSurface.FILESYSTEM_PLANE)
    return frozenset(declared)


def _package_declared_surfaces(plugin: PluginPackage) -> PluginSurfaceSet:
    return _manifest_declared_surfaces(
        plugin.manifest,
        content=plugin.content,
        content_digest=plugin.content_digest,
    )


# Loader projection of validator dependency rule ids onto the load-diagnostic
# exception_type vocabulary. The dependency-resolution logic itself lives once in
# perdura.infra.plugin.validation_rules; the loader only reuses it.
_EXCEPTION_TYPE_BY_RULE: dict[RuleId, str] = {
    RuleId.DEPS_PYTHON_MISSING: "MissingPluginDependency",
    RuleId.DEPS_PLUGIN_MISSING: "MissingPluginDependency",
    RuleId.DEPS_PYTHON_OPTIONAL_MISSING: "OptionalPluginDependencyMissing",
    RuleId.DEPS_PLUGIN_OPTIONAL_MISSING: "OptionalPluginDependencyMissing",
}


def _violations_to_diagnostics(
    violations: tuple[Violation, ...],
    *,
    phase: PluginLoadPhase,
) -> tuple[PluginDiagnostic, ...]:
    return tuple(
        PluginDiagnostic(
            phase=phase,
            exception_type=_EXCEPTION_TYPE_BY_RULE[violation.rule_id],
            message=(
                f"{violation.remediation.problem} | fix: {violation.remediation.fix}"
            ),
        )
        for violation in violations
    )


def _dependency_diagnostics(
    manifest: PluginManifest,
    *,
    phase: PluginLoadPhase,
) -> tuple[PluginDiagnostic, ...]:
    return _violations_to_diagnostics(check_python_dependencies(manifest), phase=phase)


def _plugin_dependency_diagnostics(
    manifest: PluginManifest,
    *,
    available_plugins: frozenset[tuple[PluginName, PluginVersion]],
    phase: PluginLoadPhase,
) -> tuple[PluginDiagnostic, ...]:
    return _violations_to_diagnostics(
        check_plugin_dependencies(manifest, available_plugins), phase=phase
    )


def _failed_plugin_status(
    plugin: PluginPackage,
    diagnostics: tuple[PluginDiagnostic, ...],
) -> PluginStatus:
    return PluginStatus(
        status=PluginLoadStatus.FAILED,
        phase=PluginLoadPhase.VALIDATED,
        provided_surfaces=_package_declared_surfaces(plugin),
        diagnostics=diagnostics,
    )


def _require_package_content(plugin: PluginPackage) -> bytes:
    if plugin.content is None:
        raise ValueError(
            "Plugin package was not resolved before registration; "
            f"name={plugin.manifest.name!r} version={plugin.manifest.version!r}"
        )
    return plugin.content


def _require_package_digest(plugin: PluginPackage) -> PluginContentDigest:
    if plugin.content_digest is None:
        raise ValueError(
            "Plugin package digest was not resolved before registration; "
            f"name={plugin.manifest.name!r} version={plugin.manifest.version!r}"
        )
    return plugin.content_digest


def _selected_packages(
    packages: tuple[PluginPackage, ...],
    *,
    target_names: frozenset[str],
) -> tuple[PluginPackage, ...]:
    """Select exactly the named packages, refusing a name nothing provides.

    Silently loading nothing turns a stale or misspelled package name into an
    empty registry that only fails much later, at whatever first needed a
    contribution the caller believed it had asked for.
    """

    available = frozenset(str(package.manifest.name) for package in packages)
    unknown = tuple(sorted(target_names - available))
    if unknown:
        raise ValueError(
            "PluginManager.load_plugins: no loadable package carries a requested "
            f"name; unknown={unknown!r} available={tuple(sorted(available))!r}"
        )
    return tuple(
        package for package in packages if str(package.manifest.name) in target_names
    )


def _topological_order(
    plugins: tuple[PluginPackage, ...],
) -> tuple[PluginPackage, ...]:
    """Order plugins so every in-set dependency loads before its dependents.

    Dependencies not present in the discovered set are ignored here; their
    absence is surfaced later as a load diagnostic. Input order is the stable
    tie-break among plugins whose in-set dependencies are already resolved, so
    the existing alphabetical discovery order is preserved when no edges apply.
    """
    plugins_by_name = {str(plugin.manifest.name): plugin for plugin in plugins}
    names = [str(plugin.manifest.name) for plugin in plugins]
    dependencies = {
        str(plugin.manifest.name): frozenset(
            dependency.name for dependency in plugin.manifest.plugin_dependencies
        )
        for plugin in plugins
    }
    ordered_names, cyclic_names = resolve_dependency_order(names, dependencies)
    if cyclic_names:
        cycle = ", ".join(cyclic_names)
        raise PluginPackageLoadError(
            "PluginManager._topological_order: circular plugin dependency "
            f"detected among plugins=[{cycle}]; plugin_dependencies must form "
            "a directed acyclic graph"
        )
    return tuple(plugins_by_name[name] for name in ordered_names)


def _missing_required_config_for_context(
    manifest: PluginManifest,
    context: PluginContext,
) -> tuple[str, ...]:
    # The secret store is the only answer to "is this field configured". A
    # same-named environment variable used to satisfy the check without ever
    # being read, so the real lookup failed later with nothing pointing back
    # here.
    return tuple(
        field.name
        for field in manifest.config.required
        if not context.configured(field.name)
    )


class PluginRequiredConfigMissingError(RuntimeError):
    """A package's declared required configuration is not present (MBX-011).

    Raised before the entrypoint module is imported or any activation
    callback runs, so a package with unmet required configuration never
    executes Python it declared. ``missing_fields`` names every field the
    package's manifest requires that the current context does not have
    configured; the message this carries is already the plain, field-naming
    sentence an Agent-visible activation failure reads (no phase, no
    exception repr), so a caller building
    ``PluginActivationDiagnostic.agent_sentence`` from it needs no further
    cleanup.
    """

    def __init__(self, *, plugin_name: str, missing_fields: tuple[str, ...]) -> None:
        if not missing_fields:
            raise ValueError(
                "PluginRequiredConfigMissingError requires at least one missing field"
            )
        self.plugin_name = plugin_name
        self.missing_fields = missing_fields
        super().__init__(_missing_config_sentence(plugin_name, missing_fields))


def _missing_config_sentence(
    plugin_name: str,
    missing_fields: tuple[str, ...],
) -> str:
    joined = ", ".join(repr(field) for field in missing_fields)
    fields = "field" if len(missing_fields) == 1 else "fields:"
    return (
        f"Plugin {plugin_name!r} is missing required configuration {fields} {joined}. "
        "No call sets it before the Plugin is enabled: the person stores a secret of "
        "exactly this name under Settings > Secrets in the Dashboard. A secret stored "
        "for one workspace, as workspace.secrets.store does, is not read for this. "
        "Enable the Plugin again after that."
    )


__all__ = ["PluginManager", "PluginRequiredConfigMissingError"]
