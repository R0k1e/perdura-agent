"""Hatchling custom build hook: packaging integrity guard for forced inclusions.

Root cause this hook fixes: the wheel/sdist targets `force-include` built
artifacts (most notably the dashboard bundle package resource) that do not
exist in a fresh checkout. Hatchling's own machinery surfaces that as a bare
`FileNotFoundError` with no actionable guidance, and it does so identically
for editable ("dev") installs and for real distributable builds — so
`uv sync` (which builds an editable wheel) could never succeed without first
building the frontend, even though editable installs import directly from the
source tree and do not need the bundled assets at all.

This hook restores the intended split:
  - Editable installs (`uv sync`, `uv run ...`): entries under the dashboard
    bundle directory and the Builtin declaration document directory are
    dropped from the forced-inclusion map; everything else from the
    authoritative `force-include` table in pyproject.toml is kept. Local
    dev/test iteration never requires a frontend or declaration build.
  - Standard wheel/sdist builds (`uv build`): every forced-inclusion source is
    mandatory. Missing sources fail the build immediately with an explicit
    location/cause/context error instead of hatchling's opaque traceback.
  - The internal `task-runtime` wheel profile keeps the non-Dashboard forced
    inclusions but omits the Host UI bundle for a source-checkout Task venv.
  - Every non-editable perdura wheel carries the `sandbox-runtime` group's
    requirements, read from pyproject.toml, so a Host installed from wheels
    seeds its sealed runtime with that group's closure and nothing else.
"""

from __future__ import annotations

import os
import shutil
import tempfile
import tomllib
from pathlib import Path
from typing import Any

from hatchling.builders.hooks.plugin.interface import BuildHookInterface

# Single knowledge point for "the frontend build output lives here"; the list
# of forced inclusions itself stays authoritative in pyproject.toml.
_DASHBOARD_ASSETS_RELATIVE = Path("src/perdura/assets/dashboard")
_BUILTIN_DECLARATIONS_RELATIVE = Path("src/perdura/plugins/builtin_declarations")
_BUILD_PROFILE_ENV = "PERDURA_TASK_ENVIRONMENT_PERDURA_BUILD_PROFILE"
_TASK_RUNTIME_BUILD_PROFILE = "task-runtime"
_SANDBOX_RUNTIME_GROUP = "sandbox-runtime"
# The one distribution whose pyproject.toml declares that group.
_SEALED_RUNTIME_OWNER = "perdura"
_SANDBOX_RUNTIME_REQUIREMENTS_DESTINATION = (
    "src/perdura/assets/sandbox-runtime-requirements.txt"
)

_FRONTEND_BUILD_HINT = (
    "run `npm ci && npm --workspace perdura-dashboard-web run build` "
    "from the repo root, then retry `uv build`. Editable installs (`uv sync`, "
    "`uv run ...`) do not require this step."
)
_DECLARATIONS_BUILD_HINT = (
    "run `uv run python -m perdura.infra.plugin.builtin_declaration_documents` "
    "from the repo root, then retry `uv build`. Editable installs (`uv sync`, "
    "`uv run ...`) do not require this step."
)


class ForcedIncludeGuardBuildHook(BuildHookInterface):
    """Enforces forced-inclusion presence on real builds; relaxes it on editable installs."""

    PLUGIN_NAME = "forced-include-guard"

    # `build_data: dict[str, Any]` — Type-boundary rationale: the value shape is fixed by the
    # third-party hatchling `BuildHookInterface.initialize` signature, which
    # exports no narrower type.
    def initialize(self, version: str, build_data: dict[str, Any]) -> None:
        dashboard_assets_root = Path(self.root) / _DASHBOARD_ASSETS_RELATIVE
        declarations_root = Path(self.root) / _BUILTIN_DECLARATIONS_RELATIVE
        forced_inclusions = self.build_config.force_include
        if self.target_name == "sdist":
            # Configured destinations replace Hatch's automatic metadata inputs.
            # Remaining checkout links become regular archived inputs.
            build_data["force_include"] = {
                str(Path(source).resolve()): destination
                for source, destination in build_data["force_include"].items()
                if destination not in forced_inclusions.values()
            }

        build_root = Path(self.root).resolve()
        if self.target_name == "wheel" and (build_root / "PKG-INFO").is_file():
            # Source distributions contain declared destinations, not checkout siblings.
            archived_inclusions = {
                str(build_root / destination)
                if not Path(source).resolve().is_relative_to(build_root)
                else source: destination
                for source, destination in forced_inclusions.items()
            }
            forced_inclusions.clear()
            forced_inclusions.update(archived_inclusions)

        is_editable_wheel_build = self.target_name == "wheel" and version == "editable"
        if is_editable_wheel_build:
            # Editable installs run directly against the source tree: the built
            # dashboard bundle and Builtin declaration documents are produced
            # after sync, so drop them from the forced-inclusion map while
            # keeping every other entry from the authoritative config.
            build_data["force_include_editable"] = {
                source: relative
                for source, relative in forced_inclusions.items()
                if not _is_generated_package_resource(
                    source,
                    build_root=Path(self.root),
                    dashboard_assets_root=dashboard_assets_root,
                    declarations_root=declarations_root,
                )
            }
            return

        if self.target_name == "wheel" and self.metadata.name == _SEALED_RUNTIME_OWNER:
            requirements = self._write_sandbox_runtime_requirements()
            build_data["force_include"][str(requirements)] = (
                _SANDBOX_RUNTIME_REQUIREMENTS_DESTINATION
            )

        build_profile = os.environ.get(_BUILD_PROFILE_ENV)
        if build_profile is not None:
            if build_profile != _TASK_RUNTIME_BUILD_PROFILE:
                raise RuntimeError(
                    f"[packages/perdura/hatch_build.py:{type(self).__name__}] "
                    f"Unsupported build profile={build_profile!r}; "
                    f"expected={_TASK_RUNTIME_BUILD_PROFILE!r} or unset."
                )
            if self.target_name != "wheel":
                raise RuntimeError(
                    f"[packages/perdura/hatch_build.py:{type(self).__name__}] "
                    "The task-runtime profile is valid only for wheel builds; "
                    f"target={self.target_name!r}"
                )
            task_runtime_force_inclusions = {
                source: relative
                for source, relative in forced_inclusions.items()
                if not _is_dashboard_asset_source(
                    source,
                    build_root=Path(self.root),
                    dashboard_assets_root=dashboard_assets_root,
                )
            }
            # `build_data["force_include"]` is additive in Hatchling: it cannot
            # remove entries already present in the target configuration. The
            # cached mapping exposed by `build_config.force_include` is the
            # effective target map, so narrow that existing map in place.
            forced_inclusions.clear()
            forced_inclusions.update(task_runtime_force_inclusions)

        missing_sources = sorted(
            source for source in forced_inclusions if not Path(source).exists()
        )
        if not missing_sources:
            return

        missing_lines = "\n".join(f"  - {source}" for source in missing_sources)
        build_root = Path(self.root)
        hints: list[str] = []
        if any(
            _is_dashboard_asset_source(
                source,
                build_root=build_root,
                dashboard_assets_root=dashboard_assets_root,
            )
            for source in missing_sources
        ):
            hints.append(_FRONTEND_BUILD_HINT)
        if any(
            _is_builtin_declaration_source(
                source,
                build_root=build_root,
                declarations_root=declarations_root,
            )
            for source in missing_sources
        ):
            hints.append(_DECLARATIONS_BUILD_HINT)
        remediation = (
            " ".join(hints)
            if hints
            else "restore the listed files before retrying the build."
        )
        raise RuntimeError(
            f"[packages/perdura/hatch_build.py:{type(self).__name__}] "
            f"Forced-inclusion sources missing for the '{self.target_name}' "
            f"'{version}' build:\n{missing_lines}\n"
            f"Cause: pyproject.toml force-includes these paths in every "
            f"distributable artifact, but they do not exist in this build root. "
            f"Context: {remediation}"
        )

    # `build_data: dict[str, Any]` — Type-boundary rationale: as in `initialize`.
    def finalize(
        self, version: str, build_data: dict[str, Any], artifact_path: str
    ) -> None:
        generated = getattr(self, "_generated_root", None)
        if generated is not None:
            shutil.rmtree(generated, ignore_errors=True)

    def _write_sandbox_runtime_requirements(self) -> Path:
        pyproject = Path(self.root) / "pyproject.toml"
        groups = tomllib.loads(pyproject.read_text(encoding="utf-8")).get(
            "dependency-groups", {}
        )
        requirements = groups.get(_SANDBOX_RUNTIME_GROUP)
        if not isinstance(requirements, list) or not all(
            isinstance(requirement, str) for requirement in requirements
        ):
            raise RuntimeError(
                f"[packages/perdura/hatch_build.py:{type(self).__name__}] "
                f"dependency group {_SANDBOX_RUNTIME_GROUP!r} must be a list of "
                f"requirement strings; pyproject={str(pyproject)!r}"
            )
        self._generated_root = Path(tempfile.mkdtemp(prefix="perdura-wheel-"))
        written = self._generated_root / "sandbox-runtime-requirements.txt"
        written.write_text(
            "".join(f"{requirement}\n" for requirement in requirements),
            encoding="utf-8",
        )
        return written


def _is_dashboard_asset_source(
    source: str, *, build_root: Path, dashboard_assets_root: Path
) -> bool:
    """Match force-include sources against the package root, not cwd."""

    return (
        (build_root / source).resolve().is_relative_to(dashboard_assets_root.resolve())
    )


def _is_builtin_declaration_source(
    source: str, *, build_root: Path, declarations_root: Path
) -> bool:
    """Match force-include sources against the package root, not cwd."""

    return (build_root / source).resolve().is_relative_to(declarations_root.resolve())


def _is_generated_package_resource(
    source: str,
    *,
    build_root: Path,
    dashboard_assets_root: Path,
    declarations_root: Path,
) -> bool:
    return _is_dashboard_asset_source(
        source,
        build_root=build_root,
        dashboard_assets_root=dashboard_assets_root,
    ) or _is_builtin_declaration_source(
        source,
        build_root=build_root,
        declarations_root=declarations_root,
    )
