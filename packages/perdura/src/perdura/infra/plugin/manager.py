"""Materialize admitted Plugin declaration data without executing package code."""

from __future__ import annotations

from dataclasses import replace

from perdura.abi.notice.message_definition_schema import (
    MessageDefinitionSchema,
    stored_message_definition_schema,
)
from perdura.abi.plugin.manifest import PluginManifest
from perdura.abi.plugin.surfaces import (
    PluginSurface,
    PluginSurfaceSet,
    plugin_surfaces_from_manifest,
)
from perdura.app.plugin_host.context import PluginContext
from perdura.app.plugin_host.operation_names import operations_taken_from_perdura
from perdura.app.plugin_host.registry_contracts import (
    PluginPackage,
    PluginPackageRegistration,
)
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
    read_plugin_package_contents,
)
from perdura.infra.plugin.validation_rules import (
    check_plugin_dependencies,
    check_python_dependencies,
)
from perdura.primitive.identities import (
    PluginName,
    PluginVersion,
)


class PluginPackageLoadError(ValueError):
    pass


class PluginOperationNameTakenError(ValueError):
    """A package declares an operation under a name of Perdura."""


def load_plugins(
    context: PluginContext, packages: tuple[PluginPackage, ...]
) -> tuple[PluginStatus, ...]:
    """Load and record every package, dependencies before their dependents."""
    loaded: list[PluginStatus] = []
    loaded_ok: set[tuple[PluginName, PluginVersion]] = set()
    for package in _topological_order(packages):
        manifest = package.manifest
        dependency_diagnostics = _violations_to_diagnostics(
            check_plugin_dependencies(manifest, frozenset(loaded_ok))
        )
        if _blocks(dependency_diagnostics):
            status = _failed_plugin_status(package, dependency_diagnostics)
        else:
            status = load_package(context, package)
            status = replace(
                status, diagnostics=status.diagnostics + dependency_diagnostics
            )
        record_package(context, package, status=status)
        loaded.append(status)
        if status.status is PluginLoadStatus.LOADED:
            context._registry.mark_owner_loaded(str(manifest.name))
            loaded_ok.add((manifest.name, manifest.version))
    context.validate_all_contract_references()
    return tuple(loaded)


def record_package(
    context: PluginContext, package: PluginPackage, *, status: PluginStatus
) -> None:
    """Record the exact verified runtime package and its loaded surfaces."""
    context._registry.record_plugin_package(
        PluginPackageRegistration(
            manifest=package.manifest,
            root=package.root,
            content=package.content,
            content_digest=package.content_digest,
            lease_lock=package.lease_lock,
            provided_surfaces=status.provided_surfaces,
            message_definitions=_declared_message_definitions(
                package, status=status.status
            ),
            validation_diagnostics=status.diagnostics,
            declarations=package.declarations,
        )
    )


def load_package(host_context: PluginContext, plugin: PluginPackage) -> PluginStatus:
    """Register one package's declared surfaces, or none of them."""
    enforce_abi_compatibility(plugin.manifest, origin=str(plugin.root))
    diagnostics = _violations_to_diagnostics(check_python_dependencies(plugin.manifest))
    if _blocks(diagnostics):
        return _failed_plugin_status(plugin, diagnostics)
    context = host_context.for_plugin(plugin.manifest.name)
    try:
        document = plugin.declarations
        if document is None:
            raise ValueError("Plugin package has no admitted declaration document")
        missing_config = _missing_required_config_for_context(plugin.manifest, context)
        if missing_config:
            raise PluginRequiredConfigMissingError(
                plugin_name=str(plugin.manifest.name), missing_fields=missing_config
            )
        context.apply_document(
            document,
            package=plugin.module,
            resolve_reference=PLUGIN_MODULE_LOADER.resolve,
            load_module=PLUGIN_MODULE_LOADER.load_module,
        )
        return PluginStatus(
            status=PluginLoadStatus.LOADED,
            phase=PluginLoadPhase.REGISTERED,
            provided_surfaces=_package_declared_surfaces(
                plugin, context.installed_surfaces(document)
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
                    phase=PluginLoadPhase.VALIDATED,
                    exception_type=type(error).__name__,
                    message=str(error),
                ),
            ),
        )


def load_foreign_package(
    host_context: PluginContext,
    plugin: PluginPackage,
    *,
    operations_of_perdura: frozenset[str],
) -> PluginStatus:
    """Load a package this Host does not ship, unless it takes a name of Perdura."""

    document = plugin.declarations
    taken = (
        ()
        if document is None
        else operations_taken_from_perdura(document, operations_of_perdura)
    )
    if not taken:
        return load_package(host_context, plugin)
    return _failed_plugin_status(
        plugin,
        tuple(
            PluginDiagnostic(
                phase=PluginLoadPhase.VALIDATED,
                exception_type=PluginOperationNameTakenError.__name__,
                message=sentence,
            )
            for sentence in taken
        ),
    )


def takes_operation_names(status: PluginStatus) -> bool:
    """Whether this package was refused for declaring operations of Perdura."""

    return any(
        item.exception_type == PluginOperationNameTakenError.__name__
        for item in status.diagnostics
    )


def _blocks(diagnostics: tuple[PluginDiagnostic, ...]) -> bool:
    return any(item.exception_type == "MissingPluginDependency" for item in diagnostics)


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


def _package_declared_surfaces(
    package: PluginPackage, registered: PluginSurfaceSet = frozenset()
) -> PluginSurfaceSet:
    declared = plugin_surfaces_from_manifest(package.manifest, registered)
    try:
        discovered = read_plugin_package_contents(
            package.content, expected_digest=package.content_digest
        ).skills()
    except ValueError:
        return declared
    if discovered.declarations:
        declared |= {PluginSurface.SKILL}
    if discovered.filesystem:
        declared |= {PluginSurface.FILESYSTEM_PLANE}
    return declared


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
) -> tuple[PluginDiagnostic, ...]:
    return tuple(
        PluginDiagnostic(
            phase=PluginLoadPhase.VALIDATED,
            exception_type=_EXCEPTION_TYPE_BY_RULE[violation.rule_id],
            message=(
                f"{violation.remediation.problem} | fix: {violation.remediation.fix}"
            ),
        )
        for violation in violations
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
            "load_plugins: circular plugin dependency "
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


__all__ = [
    "PluginRequiredConfigMissingError",
    "load_package",
    "load_plugins",
    "record_package",
]
