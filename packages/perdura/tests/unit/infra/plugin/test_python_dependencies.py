"""A Plugin's declared Python dependencies install into the Instance on demand."""

from __future__ import annotations

import os
import subprocess
import sys
from importlib.metadata import PackageNotFoundError
from pathlib import Path

import pytest
from perdura.abi.plugin.manifest import PluginManifest
from perdura.infra.persistence.instance.store_layout import (
    instance_plugin_python_root,
)
from perdura.infra.plugin.python_dependencies import (
    PluginDependencyInstallError,
    activate_plugin_python_site,
    install_command_for,
    install_plugin_python_dependencies,
)
from perdura.infra.plugin.validation_rules import check_python_dependencies
from perdura.infra.runtime.builtin_plugin_packages import (
    shipped_builtin_plugin_packages,
)


def _manifest(name: str) -> PluginManifest:
    return next(
        package.manifest
        for package in shipped_builtin_plugin_packages()
        if package.manifest.name == name
    )


class _Runner:
    def __init__(self, *, exit_code: int = 0) -> None:
        self.argv: list[list[str]] = []
        self.exit_code = exit_code

    def __call__(
        self, argv: list[str], **_: object
    ) -> subprocess.CompletedProcess[str]:
        self.argv.append(argv)
        return subprocess.CompletedProcess(argv, self.exit_code, "", "boom")


@pytest.mark.parametrize(
    ("plugin", "package"), [("tool-browser", "playwright"), ("feishu", "lark-oapi")]
)
def test_heavy_sdks_are_plugin_declared_and_optional(plugin: str, package: str) -> None:
    (dependency,) = _manifest(plugin).python_dependencies
    assert dependency.package == package
    assert dependency.optional


def test_a_missing_dependency_names_the_command_that_installs_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def not_installed(_: str) -> str:
        raise PackageNotFoundError

    manifest = _manifest("feishu")
    monkeypatch.setattr(
        "perdura.infra.plugin.validation_rules.distribution_version", not_installed
    )
    (violation,) = check_python_dependencies(manifest)
    assert install_command_for("feishu") in violation.remediation.fix


def test_installation_targets_the_instance_and_provisions_chromium(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("shutil.which", lambda _: "/fake/uv")
    runner = _Runner()
    result = install_plugin_python_dependencies(
        instance_dir=tmp_path, plugin=_manifest("tool-browser"), run=runner
    )
    root = instance_plugin_python_root(tmp_path)
    assert result.root == root
    assert runner.argv[0][:3] == ["/fake/uv", "--no-config", "pip"]
    assert ["--target", str(root)] == runner.argv[0][
        runner.argv[0].index("--target") : runner.argv[0].index("--target") + 2
    ]
    assert "playwright==1.63.0" in runner.argv[0]
    assert runner.argv[1][-4:] == ["-m", "playwright", "install", "chromium"]
    assert result.provisioned == ("playwright",)


def test_a_failed_installation_is_reported_with_its_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("shutil.which", lambda _: "/fake/uv")
    with pytest.raises(PluginDependencyInstallError, match="exit code 2: boom"):
        install_plugin_python_dependencies(
            instance_dir=tmp_path,
            plugin=_manifest("feishu"),
            run=_Runner(exit_code=2),
        )


def test_a_plugin_without_dependencies_has_nothing_to_install(tmp_path: Path) -> None:
    with pytest.raises(PluginDependencyInstallError, match="declares no Python"):
        install_plugin_python_dependencies(
            instance_dir=tmp_path, plugin=_manifest("tool-file")
        )


def test_activation_appends_the_installed_directory_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = instance_plugin_python_root(tmp_path)
    monkeypatch.setattr(sys, "path", list(sys.path))
    monkeypatch.delenv("PYTHONPATH", raising=False)
    activate_plugin_python_site(tmp_path)
    assert str(root) not in sys.path
    root.mkdir(parents=True)
    activate_plugin_python_site(tmp_path)
    activate_plugin_python_site(tmp_path)
    assert sys.path.count(str(root)) == 1
    assert sys.path[-1] == str(root)
    assert os.environ["PYTHONPATH"] == str(root)
