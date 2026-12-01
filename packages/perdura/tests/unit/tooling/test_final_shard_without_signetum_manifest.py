"""A final shard runs from a gate manifest that has no Signetum manifest beside it.

The public tree carries `test-gates.toml` but not `signetum.toml`. Its CI
shards start the same entry as the private tree, so the entry must validate
the shard from the gate manifest alone, while a Signetum manifest that is
present is still held to the shared worker budget.
"""

import shutil
from pathlib import Path

import pytest
from test_gate import DEFAULT_CONFIG, REPO_ROOT, app
from typer.testing import CliRunner

_SIGNETUM_MANIFEST = REPO_ROOT / "signetum.toml"


def _final_shard(config: Path) -> int:
    result = CliRunner().invoke(
        app,
        [
            "final",
            "--validate-only",
            "--shard",
            "unit",
            "--slice-index",
            "0",
            "--slices",
            "6",
            "--config",
            str(config),
        ],
    )
    if result.exception is not None and not isinstance(result.exception, SystemExit):
        raise result.exception
    return result.exit_code


def test_final_shard_runs_beside_no_signetum_manifest(tmp_path: Path) -> None:
    config = tmp_path / DEFAULT_CONFIG.name
    shutil.copyfile(DEFAULT_CONFIG, config)

    assert _final_shard(config) == 0


@pytest.mark.skipif(
    not _SIGNETUM_MANIFEST.is_file(), reason="the public tree has no Signetum manifest"
)
def test_final_shard_refuses_a_signetum_shard_that_caps_workers(
    tmp_path: Path,
) -> None:
    config = tmp_path / DEFAULT_CONFIG.name
    shutil.copyfile(DEFAULT_CONFIG, config)
    manifest = _SIGNETUM_MANIFEST.read_text(encoding="utf-8")
    capped = manifest.replace(
        'name = "perdura:final-unit"\n', 'name = "perdura:final-unit"\nworkers = 2\n'
    )
    (tmp_path / _SIGNETUM_MANIFEST.name).write_text(capped, encoding="utf-8")

    assert _final_shard(config) == 2
