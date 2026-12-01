"""Generated Dashboard attribution identifies the shipped product version."""

from __future__ import annotations

import tomllib
from pathlib import Path

import anyio
from helpers.subprocess_environment import node_executable, subprocess_environment

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

_REPO_ROOT = Path(__file__).resolve().parents[6]


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Run the notice generator over prepared npm license files and read package metadata; no application or installer starts.",
)
async def test_generated_notices_identify_the_product_version(tmp_path: Path) -> None:
    completed = await anyio.run_process(
        [
            node_executable(),
            str(_REPO_ROOT / "apps/dashboard-web/scripts/emit-notices.mjs"),
        ],
        cwd=_REPO_ROOT,
        env=subprocess_environment(VITE_PERDURA_DASHBOARD_OUTPUT_DIR=str(tmp_path)),
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    manifest = tomllib.loads(
        (_REPO_ROOT / "packages/perdura/pyproject.toml").read_text()
    )
    title = (tmp_path / "THIRD_PARTY_NOTICES.txt").read_text().splitlines()[0]
    assert title.split()[-1] == manifest["project"]["version"]
