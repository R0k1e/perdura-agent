"""A dependent package's wheel rebuilds from its own source distribution.

perdura-abi, perdura-sdk and perdura-cli load the one shared Hatch build hook
from a regular file. Their source distributions must carry that hook, so a
wheel builds from the extracted archive alone, away from the checkout.
"""

from __future__ import annotations

import shutil
import subprocess
import tarfile
import zipfile
from pathlib import Path

import pytest
from helpers.subprocess_environment import subprocess_environment

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

REPOSITORY_ROOT = Path(__file__).resolve().parents[4]

pytestmark = pytest.mark.contract_family("cli.public")


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Runs uv build on one workspace package or one extracted source distribution; the build backend is acquired by hosted CI, which owns environment installs.",
)
def _uv_build(arguments: list[str], *, cwd: Path) -> None:
    executable = shutil.which("uv")
    if executable is None:
        raise ValueError(
            "test_a_dependent_package_rebuilds_from_its_sdist: uv is unavailable"
        )
    subprocess.run(
        [executable, "build", *arguments],
        cwd=cwd,
        env=subprocess_environment(),
        check=True,
    )


@pytest.mark.environment_install
@pytest.mark.parametrize("package", ["perdura-abi", "perdura-sdk", "perdura-cli"])
def test_a_dependent_package_wheel_rebuilds_from_its_extracted_sdist(
    tmp_path: Path, package: str
) -> None:
    archives = tmp_path / "sdist"
    _uv_build(
        ["--package", package, "--sdist", "--out-dir", str(archives)],
        cwd=REPOSITORY_ROOT,
    )
    (archive,) = archives.glob("*.tar.gz")
    extracted = tmp_path / "extracted"
    with tarfile.open(archive) as source:
        source.extractall(extracted, filter="data")
    (source_root,) = extracted.iterdir()
    assert not any(path.is_symlink() for path in source_root.rglob("*"))

    wheels = tmp_path / "wheel"
    _uv_build(["--wheel", "--out-dir", str(wheels), "."], cwd=source_root)

    (wheel,) = wheels.glob("*.whl")
    with zipfile.ZipFile(wheel) as built:
        names = built.namelist()
    assert any(name.endswith(".dist-info/licenses/LICENSE") for name in names)
