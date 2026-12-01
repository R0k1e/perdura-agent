"""No builtin Plugin seeds anything into the Job shared root."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from helpers.directory_storage_owner import directory_storage_guard
from perdura.abi.plugin.filesystem import ArtifactCopyScope
from perdura.abi.plugin.manifest import PluginManifest
from perdura.infra.plugin.artifact_materializer import (
    PinnedPluginArtifactBinding,
    materialize_pinned_plugin_artifacts,
)
from perdura.infra.plugin.package_archive import build_canonical_plugin_package
from perdura.primitive.identities import PluginName, PluginVersion

_BUILTIN_ROOT = Path(__file__).parents[3] / "src/perdura/plugins/builtin"


def _manifest(plugin_dir: str) -> PluginManifest:
    return PluginManifest.model_validate(
        json.loads(
            (_BUILTIN_ROOT / plugin_dir / "plugin.json").read_text(encoding="utf-8")
        )
    )


def test_primitives_has_no_job_shared_instruction_seed() -> None:
    manifest = _manifest("primitives")
    assert manifest.filesystem == ()


def test_llm_wiki_seeds_no_job_shared_directory() -> None:
    """Job Memory is a Job fact, so the Plugin package delivers nothing for it.

    The directory the Memory runtime writes to is created by the runtime under
    the Job shared root; a Plugin-namespaced seed would materialize a second,
    empty ``memory`` directory beside it.
    """

    assert _manifest("llm_wiki").filesystem == ()
    assert not (_BUILTIN_ROOT / "llm_wiki" / "seeds").exists()


def test_no_builtin_declares_a_filesystem_seed() -> None:
    for manifest_path in sorted(_BUILTIN_ROOT.glob("*/plugin.json")):
        manifest = _manifest(manifest_path.parent.name)
        assert manifest.filesystem == (), manifest.name


def test_real_builtin_packages_materialize_nothing_into_the_job_shared_root(
    tmp_path: Path,
    request: pytest.FixtureRequest,
) -> None:
    shared_root = tmp_path / "job" / "shared"
    shared_root.mkdir(parents=True)
    plugin_dir = "llm_wiki"
    package = build_canonical_plugin_package(_BUILTIN_ROOT / plugin_dir)
    manifest = _manifest(plugin_dir)
    binding = PinnedPluginArtifactBinding(
        name=PluginName(manifest.name),
        version=PluginVersion(manifest.version),
        content_digest=package.content_digest,
        manifest=manifest,
    )

    results = materialize_pinned_plugin_artifacts(
        storage_guard=directory_storage_guard(tmp_path, request=request),
        binding=binding,
        package=package,
        scope=ArtifactCopyScope.CONTEXT,
        target_root=shared_root,
        marker_root=shared_root,
    )

    assert results == ()
    assert sorted(item.name for item in shared_root.iterdir()) == []
