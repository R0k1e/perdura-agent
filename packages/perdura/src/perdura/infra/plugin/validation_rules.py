"""Filesystem and environment adapter for static Plugin validation rules.

These rules need no import of the plugin's own code. The manifest rule keeps
`PluginManifest` as the single authority on what a legal manifest is: it tries to
build the model and CLASSIFIES each pydantic error (by builtin type, loc, and
message) into a Violation, reading the offending value from the raw mapping to
phrase the remediation. It never re-decides legality itself; the validator owns
only the remediation wording.
"""

from __future__ import annotations

import importlib.util
import re
from collections.abc import Mapping
from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as distribution_version
from pathlib import Path

from packaging.specifiers import SpecifierSet
from packaging.version import Version
from perdura.abi.plugin.manifest import PluginManifest
from perdura.app.plugin_host.validation.model import (
    Remediation,
    RuleId,
    RuleSeverity,
    ValidationTarget,
    Violation,
)
from perdura.infra.plugin.python_dependencies import install_command_for
from perdura.primitive.identities import PluginName, PluginVersion
from perdura.primitive.json import load_json
from pydantic import ValidationError

_MANIFEST_FILE = "plugin.json"
_AGENT_PLUGINS_SCHEMA = "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json"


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


def parse_manifest(
    target: ValidationTarget,
) -> tuple[PluginManifest | None, tuple[Violation, ...]]:
    """Return the parsed manifest, or None plus the violations explaining why.

    A None manifest means later stages (layout, deps, surfaces) cannot run; the
    caller reports only what is returned here.
    """
    manifest_path = target.manifest_path
    if not manifest_path.exists():
        return None, (_manifest_location_violation(target.plugin_dir),)
    raw = _load_json(manifest_path)
    if isinstance(raw, _JsonLoadFailure):
        return None, (_unparsable_violation(manifest_path, raw.detail),)
    if not isinstance(raw, Mapping):
        return None, (
            _unparsable_violation(
                manifest_path, "manifest top-level must be a JSON object of fields"
            ),
        )
    normalized_raw = {str(key): value for key, value in raw.items()}
    try:
        manifest = PluginManifest.model_validate(normalized_raw)
    except ValidationError as exc:
        return None, (
            *(
                _translate_manifest_error(error, normalized_raw)
                for error in exc.errors()
            ),
            *_unknown_manifest_field_violations(normalized_raw),
        )
    return manifest, _unknown_manifest_field_violations(normalized_raw)


def _unknown_manifest_field_violations(
    raw: Mapping[str, object],
) -> tuple[Violation, ...]:
    known_fields = {
        "$schema",
        "name",
        "version",
        "description",
        "author",
        "homepage",
        "repository",
        "license",
        "keywords",
        "extensions",
    }
    return tuple(
        _unknown_field_violation(field)
        for field in sorted(set(raw).difference(known_fields))
    )


def check_layout(
    manifest: PluginManifest,
    target: ValidationTarget,
) -> tuple[Violation, ...]:
    """Verify the manifest's canonical entrypoint file exists without importing it."""
    if manifest.entrypoint is None:
        return ()
    module_name = manifest.entrypoint.split(":", 1)[0]
    if (target.plugin_dir / module_name).is_file():
        return ()
    return (
        Violation(
            severity=RuleSeverity.ERROR,
            rule_id=RuleId.LAYOUT_ENTRYPOINT_MODULE_MISSING,
            remediation=Remediation(
                problem=(
                    f"entrypoint file {module_name!r} is missing under the "
                    f"plugin directory {target.plugin_dir!s}"
                ),
                fix=f"Create the package entrypoint file {module_name!r}",
                location=f"{_MANIFEST_FILE}:entrypoint",
            ),
        ),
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
    """Verify declared plugin dependencies are present in the available set.

    This is the single authority for plugin-dependency resolution; the loader
    reuses it instead of re-deciding availability.
    """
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


def _load_json(path: Path) -> object:
    try:
        return load_json(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, TypeError, ValueError) as exc:
        return _JsonLoadFailure(str(exc))


class _JsonLoadFailure:
    """Sentinel carrying the JSON/IO error detail (never a Mapping)."""

    def __init__(self, detail: str) -> None:
        self.detail = detail


def _module_importable(module_name: str) -> bool:
    try:
        return importlib.util.find_spec(module_name) is not None
    except (ImportError, AttributeError, ValueError):
        return False


def _manifest_location_violation(plugin_dir: Path) -> Violation:
    return Violation(
        severity=RuleSeverity.ERROR,
        rule_id=RuleId.LAYOUT_MANIFEST_LOCATION,
        remediation=Remediation(
            problem=(
                f"no manifest found at the expected location "
                f"{plugin_dir / _MANIFEST_FILE}"
            ),
            fix=f"Create the manifest at '{plugin_dir / _MANIFEST_FILE}'",
            location=str(plugin_dir),
        ),
    )


def _unparsable_violation(manifest_path: Path, detail: str) -> Violation:
    return Violation(
        severity=RuleSeverity.ERROR,
        rule_id=RuleId.MANIFEST_UNPARSABLE,
        remediation=Remediation(
            problem=f"manifest could not be parsed: {detail}",
            fix="Fix the JSON so the manifest is a valid object of fields",
            location=_MANIFEST_FILE,
        ),
    )


def _translate_manifest_error(
    error: Mapping[str, object], raw: Mapping[str, object]
) -> Violation:
    """Classify one pydantic error into a Violation.

    PluginManifest decides legality; this only classifies the error (by builtin
    type, loc, and message) and reads the offending value from the raw mapping to
    phrase the remediation.
    """
    error_type = str(error.get("type", ""))
    location = _error_loc(error)
    message = str(error.get("msg", ""))
    field = location.split(".")[-1] if location else ""

    if error_type == "extra_forbidden":
        if _is_portable_envelope_extra(error):
            return _unknown_field_violation(field)
        return _generic_manifest_violation(field, message)
    if error_type == "missing":
        return _required_field_violation(field)
    if field in {"schema_url", "$schema"} or "$schema" in message:
        return _schema_violation(raw)
    if field == "entrypoint" or "entrypoint must" in message:
        return _entrypoint_syntax_violation(raw)
    if "cannot be both required and optional" in message:
        return _config_overlap_violation(raw)
    if "frontend install fields are forbidden" in message:
        return _frontend_forbidden_violation(message)
    if "must be non-empty" in message:
        return _required_field_violation(_nonempty_field(message) or field)
    return _generic_manifest_violation(field, message)


def _error_loc(error: Mapping[str, object]) -> str:
    loc = error.get("loc")
    if isinstance(loc, tuple) and loc:
        return ".".join(str(part) for part in loc)
    return ""


def _is_portable_envelope_extra(error: Mapping[str, object]) -> bool:
    loc = error.get("loc")
    return isinstance(loc, tuple) and len(loc) == 1


def _nonempty_field(message: str) -> str:
    match = re.search(r"(\w+) must be non-empty", message)
    return match.group(1) if match else ""


def _frontend_field(message: str) -> str:
    match = re.search(r"field=['\"]?([\w-]+)", message)
    return match.group(1) if match else "frontend field"


def _config_overlap_fields(raw: Mapping[str, object]) -> list[str]:
    config = _manifest_value(raw, "config")
    if not isinstance(config, Mapping):
        return []
    config_map = {str(key): value for key, value in config.items()}
    required = _config_field_names(config_map.get("required"))
    optional = _config_field_names(config_map.get("optional"))
    return sorted(required & optional)


def _config_field_names(entries: object) -> set[str]:
    if not isinstance(entries, (list, tuple)):
        return set()
    names: set[str] = set()
    for entry in entries:
        if not isinstance(entry, Mapping):
            continue
        entry_map = {str(key): value for key, value in entry.items()}
        name = entry_map.get("name")
        if isinstance(name, str) and name:
            names.add(name)
    return names


def _manifest_value(raw: Mapping[str, object], field: str) -> object:
    direct = raw.get(field)
    if direct is not None:
        return direct
    extensions = raw.get("extensions")
    if not isinstance(extensions, Mapping):
        return None
    perdura_extension = extensions.get("dev.perdura")
    if not isinstance(perdura_extension, Mapping):
        return None
    return perdura_extension.get(field)


def _required_field_violation(field: str) -> Violation:
    name = field or "field"
    return Violation(
        severity=RuleSeverity.ERROR,
        rule_id=RuleId.MANIFEST_REQUIRED_FIELD,
        remediation=Remediation(
            problem=f"required field {name!r} is empty or missing",
            fix=f"provide a non-empty {name} in plugin.json",
            location=f"{_MANIFEST_FILE}:{name}",
        ),
    )


def _entrypoint_syntax_violation(raw: Mapping[str, object]) -> Violation:
    actual = _manifest_value(raw, "entrypoint")
    return Violation(
        severity=RuleSeverity.ERROR,
        rule_id=RuleId.MANIFEST_ENTRYPOINT_SYNTAX,
        remediation=Remediation(
            problem=(
                f"entrypoint={actual!r} must name 'dev.perdura/plugin.py:function' "
                "with a non-empty function name"
            ),
            fix=(
                "rewrite entrypoint as 'dev.perdura/plugin.py:function', e.g. "
                "'dev.perdura/plugin.py:register'"
            ),
            location=f"{_MANIFEST_FILE}:entrypoint",
        ),
    )


def _schema_violation(raw: Mapping[str, object]) -> Violation:
    actual = raw.get("$schema", raw.get("schema_url"))
    return Violation(
        severity=RuleSeverity.ERROR,
        rule_id=RuleId.MANIFEST_SCHEMA,
        remediation=Remediation(
            problem=(
                f"$schema={actual!r} is not the Agent Plugins v1.0.0 schema; "
                f"expected={_AGENT_PLUGINS_SCHEMA!r}"
            ),
            fix=f"set $schema to {_AGENT_PLUGINS_SCHEMA!r}",
            location=f"{_MANIFEST_FILE}:$schema",
        ),
    )


def _frontend_forbidden_violation(message: str) -> Violation:
    field = _frontend_field(message)
    return Violation(
        severity=RuleSeverity.ERROR,
        rule_id=RuleId.MANIFEST_FRONTEND_FORBIDDEN,
        remediation=Remediation(
            problem=f"forbidden frontend install field {field!r} is present",
            fix=(
                f"remove '{field}'; the host serves built UI assets and never "
                "installs frontend dependencies"
            ),
            location=f"{_MANIFEST_FILE}:{field}",
        ),
    )


def _config_overlap_violation(raw: Mapping[str, object]) -> Violation:
    overlap = _config_overlap_fields(raw)
    return Violation(
        severity=RuleSeverity.ERROR,
        rule_id=RuleId.MANIFEST_CONFIG_OVERLAP,
        remediation=Remediation(
            problem=(
                f"config field(s) {overlap} declared in both required and optional"
            ),
            fix="keep each config field in only required or only optional",
            location=f"{_MANIFEST_FILE}:config",
        ),
    )


def _unknown_field_violation(field: str) -> Violation:
    name = field or "field"
    return Violation(
        severity=RuleSeverity.WARNING,
        rule_id=RuleId.MANIFEST_UNKNOWN_FIELD,
        remediation=Remediation(
            problem=f"unknown manifest field {name!r}",
            fix=f"remove '{name}' or correct it to a known manifest field",
            location=f"{_MANIFEST_FILE}:{name}",
        ),
    )


def _generic_manifest_violation(field: str, message: str) -> Violation:
    return Violation(
        severity=RuleSeverity.ERROR,
        rule_id=RuleId.MANIFEST_UNPARSABLE,
        remediation=Remediation(
            problem=f"manifest field {field or '<root>'} failed validation: {message}",
            fix="correct the field to satisfy the plugin manifest schema",
            location=f"{_MANIFEST_FILE}:{field}" if field else _MANIFEST_FILE,
        ),
    )


__all__ = [
    "EnvironmentPluginDependencyValidator",
    "check_layout",
    "check_plugin_dependencies",
    "check_python_dependencies",
    "parse_manifest",
]
