"""Admission findings of a Plugin source directory, as an install computes them."""

from __future__ import annotations

from pathlib import Path

from perdura.app.plugin_host.validation.model import PluginValidationResult, Violation
from perdura.infra.plugin.package_archive import (
    CanonicalPluginArchiveAdapter,
    build_canonical_plugin_package,
)
from perdura.infra.plugin.validation_sandbox import run_sandbox_checks
from perdura.primitive.identities import PluginName, PluginVersion

from helpers.process_scratch import process_scratch_for_tests


def validate_plugin(
    source: Path,
    *,
    available_plugins: frozenset[tuple[PluginName, PluginVersion]] = frozenset(),
    hooked_names: frozenset[str] = frozenset(),
    operations_of_perdura: frozenset[str] = frozenset(),
) -> tuple[Violation, ...]:
    """Every finding of installing the package at ``source``."""
    return CanonicalPluginArchiveAdapter(
        process_scratch_for_tests(), validate_declarations=run_sandbox_checks
    ).validate_source(
        build_canonical_plugin_package(source),
        available_plugins=available_plugins,
        hooked_names=hooked_names,
        operations_of_perdura=operations_of_perdura,
    )


def admit_declarations(source: Path) -> PluginValidationResult:
    """Run the package's registration once and return what it declared."""
    package = build_canonical_plugin_package(source)
    return run_sandbox_checks(
        source, package.manifest, content_digest=package.content_digest
    )
