"""Run artifacts materialize from their exact frozen Plugin package pin."""

from __future__ import annotations

import json
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest
from helpers.directory_storage_owner import directory_storage_guard
from perdura.abi.execution.workdir import PLUGINS_ROOT_RELATIVE
from perdura.abi.plugin.filesystem import ArtifactCopyScope
from perdura.infra.plugin.artifact_materializer import (
    PinnedPluginArtifactBinding,
    ResolvedPluginPackage,
    materialize_pinned_plugin_artifacts,
)
from perdura.infra.plugin.package_archive import build_canonical_plugin_package
from perdura.primitive.identities import (
    PluginName,
    PluginVersion,
)


def _package(*, name: str, target: str) -> ResolvedPluginPackage:
    manifest_bytes = json.dumps(
        {
            "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
            "name": name,
            "version": "1.0.0",
            "description": f"{name} artifacts.",
            "extensions": {
                "dev.perdura": {
                    "abi": 1,
                    "entrypoint": "dev.perdura/plugin.py:register",
                    "filesystem": [
                        {
                            "scope": "context",
                            "package_relative_source": "seeds/context",
                            "plugin_relative_target": target,
                        }
                    ],
                }
            },
        },
        sort_keys=True,
    ).encode("utf-8")
    with TemporaryDirectory(prefix="artifact-package-") as directory:
        source = Path(directory)
        (source / "plugin.json").write_bytes(manifest_bytes)
        files = {
            "dev.perdura/plugin.py": b"def register(ctx): pass\n",
            "seeds/context/marker.txt": b"present",
        }
        for relative, value in files.items():
            destination = source / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(value)
        canonical = build_canonical_plugin_package(source)
    content = canonical.content
    manifest = canonical.manifest
    return ResolvedPluginPackage(
        name=PluginName(name),
        version=PluginVersion("1.0.0"),
        content=content,
        content_digest=canonical.content_digest,
        manifest=manifest,
    )


def test_a_run_plugin_materializes_its_exact_pinned_package(
    tmp_path: Path, request: pytest.FixtureRequest
) -> None:
    package = _package(name="weather", target="weather")
    binding = PinnedPluginArtifactBinding(
        name=package.name,
        version=package.version,
        content_digest=package.content_digest,
        manifest=package.manifest,
    )
    workdir = tmp_path / "workdir"
    workdir.mkdir()

    materialized = materialize_pinned_plugin_artifacts(
        storage_guard=directory_storage_guard(tmp_path, request=request),
        binding=binding,
        package=package,
        scope=ArtifactCopyScope.CONTEXT,
        target_root=workdir,
        marker_root=tmp_path / "runtime",
    )

    assert len(materialized) == 1
    marker = workdir / PLUGINS_ROOT_RELATIVE / "weather/weather/marker.txt"
    assert marker.read_bytes() == b"present"
