"""Whether the dependencies a Plugin manifest declares are met here."""

from __future__ import annotations

import importlib.util
from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as distribution_version

from packaging.specifiers import SpecifierSet
from packaging.version import Version
from perdura.abi.plugin.manifest import PluginManifest
from perdura.app.plugin_host.validation.model import (
    Remediation,
    RuleId,
    RuleSeverity,
    Violation,
)
from perdura.infra.plugin.python_dependencies import install_command_for
from perdura.primitive.identities import PluginName, PluginVersion

_MANIFEST_FILE = "plugin.json"


class EnvironmentPluginDependencyValidator:
    def __call__(
        self,
        manifest: PluginManifest,
        available: frozenset[tuple[PluginName, PluginVersion]],
    ) -> tuple[Violation, ...]:
        return (
            *check_python_dependencies(manifest),
            *check_plugin_dependencies(manifest, available),
        )


def check_python_dependencies(manifest: PluginManifest) -> tuple[Violation, ...]:
    """Verify installed distribution metadata satisfies every constraint."""
    violations: list[Violation] = []
    for dependency in manifest.python_dependencies:
        module_name = dependency.module_name
        try:
            installed_version = distribution_version(dependency.package)
        except PackageNotFoundError:
            installed_version = ""
        constraint = SpecifierSet(dependency.version)
        satisfied = bool(installed_version) and Version(installed_version) in constraint
        if satisfied and _module_importable(module_name):
            continue
        if dependency.optional:
            violations.append(
                Violation(
                    severity=RuleSeverity.WARNING,
                    rule_id=RuleId.DEPS_PYTHON_OPTIONAL_MISSING,
                    remediation=Remediation(
                        problem=(
                            f"optional python dependency package="
                            f"{dependency.package!r} import={module_name!r} "
                            f"installed_version={installed_version!r} does not satisfy "
                            f"constraint={dependency.version!r} or is not importable"
                        ),
                        fix=(
                            f"Install '{dependency.package}' to enable the "
                            f"feature with `{install_command_for(manifest.name)}`, "
                            "or leave it uninstalled to run without it"
                        ),
                        location=f"{_MANIFEST_FILE}:python_dependencies",
                    ),
                )
            )
            continue
        violations.append(
            Violation(
                severity=RuleSeverity.ERROR,
                rule_id=RuleId.DEPS_PYTHON_MISSING,
                remediation=Remediation(
                    problem=(
                        f"required python dependency package={dependency.package!r} "
                        f"import={module_name!r} installed_version="
                        f"{installed_version!r} does not satisfy "
                        f"constraint={dependency.version!r} or is not importable"
                    ),
                    fix=(
                        f"Install '{dependency.package}' with "
                        f"`{install_command_for(manifest.name)}` (a Builtin Plugin), "
                        "or mark the dependency optional in plugin.json"
                    ),
                    location=f"{_MANIFEST_FILE}:python_dependencies",
                ),
            )
        )
    return tuple(violations)


def check_plugin_dependencies(
    manifest: PluginManifest,
    available_plugins: frozenset[tuple[PluginName, PluginVersion]],
) -> tuple[Violation, ...]:
    """Verify declared plugin dependencies are present in the available set."""
    violations: list[Violation] = []
    for dependency in manifest.plugin_dependencies:
        dependency_key = (dependency.name, dependency.version)
        if dependency_key in available_plugins:
            continue
        if dependency.optional:
            violations.append(
                Violation(
                    severity=RuleSeverity.WARNING,
                    rule_id=RuleId.DEPS_PLUGIN_OPTIONAL_MISSING,
                    remediation=Remediation(
                        problem=(
                            "optional exact plugin dependency is not in the "
                            f"available set; name={dependency.name!r} "
                            f"version={dependency.version!r}"
                        ),
                        fix=(
                            f"Install plugin '{dependency.name}' version "
                            f"'{dependency.version}' to gain the optional "
                            "integration, or leave it disabled"
                        ),
                        location=f"{_MANIFEST_FILE}:plugin_dependencies",
                    ),
                )
            )
            continue
        violations.append(
            Violation(
                severity=RuleSeverity.ERROR,
                rule_id=RuleId.DEPS_PLUGIN_MISSING,
                remediation=Remediation(
                    problem=(
                        "required exact plugin dependency is not in the available "
                        f"set; name={dependency.name!r} "
                        f"version={dependency.version!r}"
                    ),
                    fix=(
                        f"Install plugin '{dependency.name}' version "
                        f"'{dependency.version}' so it can load before this plugin"
                    ),
                    location=f"{_MANIFEST_FILE}:plugin_dependencies",
                ),
            )
        )
    return tuple(violations)


def _module_importable(module_name: str) -> bool:
    try:
        return importlib.util.find_spec(module_name) is not None
    except (ImportError, AttributeError, ValueError):
        return False


__all__ = [
    "EnvironmentPluginDependencyValidator",
    "check_plugin_dependencies",
    "check_python_dependencies",
]
