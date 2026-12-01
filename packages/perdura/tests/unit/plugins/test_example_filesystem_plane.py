from __future__ import annotations

import json
from pathlib import Path

from perdura.abi.plugin.filesystem import ArtifactCopyScope
from perdura.abi.plugin.manifest import PluginManifest

_EXAMPLES_ROOT = Path(__file__).resolve().parents[5] / "examples" / "plugins"


def test_example_filesystem_plane_declares_only_relative_authority() -> None:
    root = _EXAMPLES_ROOT / "example_filesystem_plane"
    manifest = PluginManifest.model_validate(
        json.loads((root / "plugin.json").read_text(encoding="utf-8"))
    )
    job_specs = tuple(
        spec for spec in manifest.filesystem if spec.scope is ArtifactCopyScope.CONTEXT
    )
    task_specs = tuple(
        spec for spec in manifest.filesystem if spec.scope is ArtifactCopyScope.RUN
    )

    assert len(job_specs) == 1
    assert len(task_specs) == 1
    assert manifest.name == "example-filesystem-plane"
    assert job_specs[0].package_relative_source == "seeds/job_seed"
    assert job_specs[0].plugin_relative_target == "job_seed"
    assert task_specs[0].package_relative_source == "seeds/task_seed"
    assert task_specs[0].plugin_relative_target == "task_seed"
