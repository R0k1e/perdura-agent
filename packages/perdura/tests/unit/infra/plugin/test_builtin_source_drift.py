"""A live Builtin package stays pinned to its startup bytes.

When a builtin plugin's in-tree source changes (new content digest) while a
previously persisted instance binding still pins the startup digest,
materializing its artifacts must use the same startup package even if the
mutable source tree changes. A new Host startup may adopt the new bytes.

This is a behavior test: it drives the real
``materialize_effective_plugin_artifacts`` and observes files on disk, not
internal calls. It is self-contained and does not read the source-drift spec at
runtime.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from helpers.directory_storage_owner import directory_storage_guard
from helpers.instance_rows import instance_rows
from helpers.instance_state import build_empty_instance_settings
from perdura.abi.plugin.filesystem import ArtifactCopyScope
from perdura.abi.plugin.manifest import PluginManifest
from perdura.abi.plugin.ownership import PluginBinding
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.app.plugin_host.registry_contracts import PluginPackageRegistration
from perdura.infra.plugin.artifact_materializer import (
    PinnedPluginArtifactBinding,
    ResolvedPluginPackage,
    materialize_pinned_plugin_artifacts,
)
from perdura.infra.plugin.package_archive import build_canonical_plugin_package
from perdura.kernel.instance.plugins import InstancePluginState
from perdura.kernel.instance.rows import InstanceRows
from perdura.primitive.identities import (
    MessageId,
    PluginContentDigest,
    PluginName,
    PluginVersion,
)

_NAME = PluginName("weather")
_VERSION = PluginVersion("1.0.0")


def _write_builtin_source(root: Path, *, seed_body: bytes) -> PluginManifest:
    """Write one builtin plugin source tree with a per-job filesystem seed."""

    root.mkdir(parents=True, exist_ok=True)
    manifest_payload = {
        "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
        "name": str(_NAME),
        "version": str(_VERSION),
        "description": "weather source-drift fixture",
        "extensions": {
            "dev.perdura": {
                "abi": 1,
                "entrypoint": "dev.perdura/plugin.py:register",
                "filesystem": [
                    {
                        "scope": "context",
                        "package_relative_source": "seeds/job",
                        "plugin_relative_target": "weather",
                    }
                ],
            }
        },
    }
    manifest_path = root / "plugin.json"
    manifest_path.write_text(
        json.dumps(manifest_payload, sort_keys=True), encoding="utf-8"
    )
    entrypoint_root = root / "dev.perdura"
    entrypoint_root.mkdir()
    (entrypoint_root / "plugin.py").write_text(
        "def register(ctx):\n    return None\n", encoding="utf-8"
    )
    seed = root / "seeds" / "job" / "data.txt"
    seed.parent.mkdir(parents=True, exist_ok=True)
    seed.write_bytes(seed_body)
    return PluginManifest.model_validate(
        json.loads(manifest_path.read_text(encoding="utf-8"))
    )


def _register_builtin(
    registry: PluginRegistry, manifest: PluginManifest, root: Path
) -> None:
    package = build_canonical_plugin_package(root)
    registry.record_plugin_package(
        PluginPackageRegistration(
            manifest=manifest,
            root=root,
            content=package.content,
            content_digest=package.content_digest,
            provided_surfaces=frozenset(),
        )
    )


def _instance_pinned_to(digest: PluginContentDigest) -> InstanceRows:
    return instance_rows(
        settings=build_empty_instance_settings(),
        plugins=InstancePluginState(
            bindings=(
                PluginBinding(
                    name=_NAME,
                    version=_VERSION,
                    content_digest=digest,
                    binding_message_id=MessageId("bind-weather"),
                ),
            )
        ),
    )


def test_builtin_source_drift_materializes_startup_package(
    tmp_path: Path, request: pytest.FixtureRequest
) -> None:
    root = tmp_path / "builtin" / "weather"
    manifest = _write_builtin_source(root, seed_body=b"v1")
    stale_digest = build_canonical_plugin_package(root).content_digest

    registry = PluginRegistry()
    _register_builtin(registry, manifest, root)

    # Ship new source: identical manifest, changed packaged bytes -> new digest,
    # exactly the shape of a builtin edit that does not bump the version.
    (root / "seeds" / "job" / "data.txt").write_bytes(b"v2")
    current_digest = build_canonical_plugin_package(root).content_digest
    assert current_digest != stale_digest

    instance_state = _instance_pinned_to(stale_digest)
    pin = instance_state.plugins.binding(_NAME)
    assert pin is not None
    startup = registry.plugin_package(str(_NAME), str(_VERSION))
    assert startup is not None
    package = ResolvedPluginPackage(
        name=startup.manifest.name,
        version=startup.manifest.version,
        content=startup.content,
        content_digest=startup.content_digest,
        manifest=startup.manifest,
    )
    workdir = tmp_path / "workdir"
    workdir.mkdir()

    materialized = materialize_pinned_plugin_artifacts(
        storage_guard=directory_storage_guard(tmp_path, request=request),
        binding=PinnedPluginArtifactBinding(
            name=pin.name,
            version=pin.version,
            content_digest=pin.content_digest,
            manifest=startup.manifest,
        ),
        package=package,
        scope=ArtifactCopyScope.CONTEXT,
        target_root=workdir,
        marker_root=tmp_path / "runtime",
    )

    assert len(materialized) == 1
    assert materialized[0].copied_file_count == 1
    assert (workdir / ".perdura/plugins/weather/weather/data.txt").read_bytes() == b"v1"
