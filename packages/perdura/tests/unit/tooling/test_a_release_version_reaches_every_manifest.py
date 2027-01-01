"""One release version is carried to, and compared with, every place that repeats it."""

from __future__ import annotations

import shutil
import tomllib
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from types import ModuleType

import pytest

_REPOSITORY = Path(__file__).resolve().parents[5]
_TOOL = Path("apps/dashboard-desktop/scripts/desktop_release.py")
_AUTHORITY = Path("packages/perdura/pyproject.toml")
_CLI = Path("apps/perdura-cli/pyproject.toml")


def _release_tool(root: Path) -> ModuleType:
    spec = spec_from_file_location("desktop_release_of_a_checkout", root / _TOOL)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {root / _TOOL}")
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def checkout(tmp_path: Path) -> Path:
    """The release tool with the manifests it reads, away from the repository."""

    workspace = tomllib.loads((_REPOSITORY / "pyproject.toml").read_text())
    members = workspace["tool"]["uv"]["workspace"]["members"]
    for relative in (
        _TOOL,
        Path("pyproject.toml"),
        Path("apps/dashboard-desktop/src-tauri/Cargo.toml"),
        Path("apps/dashboard-desktop/src-tauri/tauri.conf.json"),
        *(Path(member) / "pyproject.toml" for member in members),
    ):
        target = tmp_path / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(_REPOSITORY / relative, target)
    return tmp_path


def _edit(path: Path, old: str, new: str) -> None:
    text = path.read_text()
    assert text.count(old) == 1
    path.write_text(text.replace(old, new))


def test_the_manifests_of_this_checkout_agree() -> None:
    assert _release_tool(_REPOSITORY).verify_versions(None) == 0


def test_a_new_version_is_carried_to_every_manifest(checkout: Path) -> None:
    tool = _release_tool(checkout)
    current = tool.read_pyproject_version()
    _edit(checkout / _AUTHORITY, f'\nversion = "{current}"', '\nversion = "7.8.9"')
    assert tool.verify_versions("v7.8.9") == 1

    assert tool.sync_versions() == 0

    assert tool.verify_versions("v7.8.9") == 0
    cli = tomllib.loads((checkout / _CLI).read_text())["project"]
    assert cli["version"] == "7.8.9"
    assert {"perdura==7.8.9", "perdura-sdk==7.8.9"} <= set(cli["dependencies"])
    runtime = tomllib.loads((checkout / _AUTHORITY).read_text())["project"]
    assert "perdura-abi==7.8.9" in runtime["dependencies"]


@pytest.mark.parametrize("written", ["perdura-sdk==0.0.1", "perdura-sdk"])
def test_a_requirement_left_at_another_version_is_refused_and_named(
    checkout: Path, capsys: pytest.CaptureFixture[str], written: str
) -> None:
    tool = _release_tool(checkout)
    current = tool.read_pyproject_version()
    _edit(checkout / _CLI, f'"perdura-sdk=={current}"', f'"{written}"')

    assert tool.verify_versions(None) == 1
    assert f"{_CLI} requires {written}\n" in capsys.readouterr().err


def test_a_package_left_at_another_version_is_refused_and_named(
    checkout: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    tool = _release_tool(checkout)
    current = tool.read_pyproject_version()
    _edit(checkout / _CLI, f'\nversion = "{current}"', '\nversion = "0.0.1"')

    assert tool.verify_versions(None) == 1
    assert f"{_CLI}=0.0.1" in capsys.readouterr().err
