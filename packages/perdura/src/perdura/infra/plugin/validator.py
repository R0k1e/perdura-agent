"""Validator orchestration: validate_plugin / validate_plugins.

`validate_plugin` runs the universal-contract rules in order and collects every
violation (no first-error-stop). It never raises. `validate_plugins` adds the one
check that needs the whole batch — the plugin-dependency cycle — and keeps each
plugin's diagnosis independent of the others.
"""

from __future__ import annotations

from collections.abc import Sequence

from perdura.app.plugin_host.validation.model import (
    PluginAppProfileRefused,
    PluginValidationResult,
    Remediation,
    RuleId,
    RuleSeverity,
    ValidationTarget,
    Violation,
)
from perdura.app.plugin_host.validation.topology import resolve_dependency_order
from perdura.infra.plugin.package_archive import (
    app_profile_declarations,
    app_profile_violation,
    build_canonical_plugin_package,
    read_plugin_package_contents,
)
from perdura.infra.plugin.validation_rules import (
    check_layout,
    check_plugin_dependencies,
    check_python_dependencies,
    parse_manifest,
)
from perdura.infra.plugin.validation_sandbox import run_sandbox_checks
from perdura.primitive.identities import PluginContentDigest

_MANIFEST_FILE = "plugin.json"


def validate_plugin(target: ValidationTarget) -> tuple[Violation, ...]:
    """Validate one plugin's universal structural contract.

    Returns every violation found; an empty tuple means the plugin is legal.
    Never raises — any internal failure is itself reported as a violation.
    """
    return _validate(target, content_digest=None, check_dependencies=True).violations


def validate_plugin_declarations(
    target: ValidationTarget, *, content_digest: PluginContentDigest
) -> PluginValidationResult:
    """Validate once and return the declarations captured by that same child."""
    return _validate(target, content_digest=content_digest, check_dependencies=True)


def validate_plugin_declaration_shape(
    target: ValidationTarget, *, content_digest: PluginContentDigest
) -> PluginValidationResult:
    """Capture digest-owned declaration shape without ambient dependency facts."""
    shape_target = ValidationTarget(plugin_dir=target.plugin_dir)
    return _validate(
        shape_target, content_digest=content_digest, check_dependencies=False
    )


def _validate(
    target: ValidationTarget,
    *,
    content_digest: PluginContentDigest | None,
    check_dependencies: bool,
) -> PluginValidationResult:
    try:
        return _validate_one(
            target,
            content_digest=content_digest,
            check_dependencies=check_dependencies,
        )
    except Exception as exc:
        return PluginValidationResult(violations=(_internal_error(target, exc),))


def validate_plugins(
    targets: Sequence[ValidationTarget],
) -> tuple[tuple[Violation, ...], ...]:
    """Validate a batch, aligned to input order.

    Each plugin is diagnosed independently (a broken plugin never affects another)
    and the cross-plugin dependency cycle check is layered on top.
    """
    per_target = [validate_plugin(target) for target in targets]
    cycle_violations = _detect_cycles(targets)
    return tuple(
        per_target[index]
        + ((cycle_violations[index],) if index in cycle_violations else ())
        for index in range(len(per_target))
    )


def _validate_one(
    target: ValidationTarget,
    *,
    content_digest: PluginContentDigest | None,
    check_dependencies: bool,
) -> PluginValidationResult:
    manifest, manifest_violations = parse_manifest(target)
    if manifest is None:
        return PluginValidationResult(violations=manifest_violations)
    violations: list[Violation] = list(manifest_violations)
    if manifest.ui is not None and manifest.ui.command_app is not None:
        package = build_canonical_plugin_package(target.plugin_dir)
        contents = read_plugin_package_contents(
            package.content, expected_digest=package.content_digest
        )
        try:
            app = app_profile_declarations(contents)
        except PluginAppProfileRefused as error:
            return PluginValidationResult(
                violations=(*violations, app_profile_violation(error))
            )
        return PluginValidationResult(violations=tuple(violations), declarations=app)
    layout_violations = check_layout(manifest, target)
    violations.extend(layout_violations)
    if check_dependencies:
        violations.extend(check_python_dependencies(manifest))
        violations.extend(check_plugin_dependencies(manifest, target.available_plugins))
    module_missing = any(
        violation.rule_id is RuleId.LAYOUT_ENTRYPOINT_MODULE_MISSING
        for violation in layout_violations
    )
    if module_missing:
        return PluginValidationResult(violations=tuple(violations))
    digest = (
        build_canonical_plugin_package(target.plugin_dir).content_digest
        if content_digest is None
        else content_digest
    )
    sandbox = run_sandbox_checks(target, manifest, content_digest=digest)
    all_violations = (*violations, *sandbox.violations)
    return PluginValidationResult(
        violations=all_violations,
        declarations=(
            None
            if any(item.severity is RuleSeverity.ERROR for item in all_violations)
            else sandbox.declarations
        ),
    )


def _detect_cycles(
    targets: Sequence[ValidationTarget],
) -> dict[int, Violation]:
    dependencies_by_name: dict[str, frozenset[str]] = {}
    index_by_name: dict[str, int] = {}
    for index, target in enumerate(targets):
        manifest, _ = parse_manifest(target)
        if manifest is None:
            continue
        dependencies_by_name[manifest.name] = frozenset(
            dependency.name for dependency in manifest.plugin_dependencies
        )
        index_by_name[manifest.name] = index
    _, cyclic_names = resolve_dependency_order(
        list(dependencies_by_name), dependencies_by_name
    )
    if not cyclic_names:
        return {}
    cycle_violation = _cycle_violation(sorted(cyclic_names))
    return {index_by_name[name]: cycle_violation for name in cyclic_names}


def _cycle_violation(members: list[str]) -> Violation:
    return Violation(
        severity=RuleSeverity.ERROR,
        rule_id=RuleId.DEPS_CYCLE,
        remediation=Remediation(
            problem=f"plugin dependency cycle among {members}",
            fix=(
                "Break the cycle; plugin_dependencies must form a directed acyclic "
                "graph"
            ),
            location=f"{_MANIFEST_FILE}:plugin_dependencies",
        ),
    )


def _internal_error(target: ValidationTarget, exc: Exception) -> Violation:
    return Violation(
        severity=RuleSeverity.ERROR,
        rule_id=RuleId.MANIFEST_UNPARSABLE,
        remediation=Remediation(
            problem=(
                f"validator could not evaluate plugin at {target.plugin_dir}: "
                f"{type(exc).__name__}: {exc}"
            ),
            fix="Inspect the plugin directory and manifest for unreadable content",
            location=str(target.plugin_dir),
        ),
    )


__all__ = [
    "validate_plugin",
    "validate_plugin_declaration_shape",
    "validate_plugin_declarations",
    "validate_plugins",
]
