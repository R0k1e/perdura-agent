"""A Plugin's declared Python dependencies install into the Instance on demand."""

from __future__ import annotations

import errno
import os
import shutil
import subprocess
import sys
from importlib.metadata import PackageNotFoundError
from pathlib import Path

import pytest
from perdura.abi.plugin.manifest import PluginManifest
from perdura.infra.persistence.instance.store_layout import (
    instance_cache_root,
    instance_plugin_python_root,
    instance_replaced_plugin_python_root,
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
from perdura.infra.runtime.instance_cache import InstanceCache


def _manifest(name: str) -> PluginManifest:
    return next(
        package.manifest
        for package in shipped_builtin_plugin_packages()
        if package.manifest.name == name
    )


class _Runner:
    def __init__(self, *, exit_code: int = 0, said: str = "boom") -> None:
        self.argv: list[list[str]] = []
        self.exit_code = exit_code
        self.said = said

    def __call__(
        self, argv: list[str], **_: object
    ) -> subprocess.CompletedProcess[str]:
        self.argv.append(argv)
        return subprocess.CompletedProcess(argv, self.exit_code, "", self.said)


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
    copy = Path(runner.argv[0][runner.argv[0].index("--target") + 1])
    # uv writes into a copy that then becomes the installed directory.
    assert copy != root
    assert not copy.exists()
    assert root.is_dir()
    assert not instance_replaced_plugin_python_root(tmp_path).exists()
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


def test_a_failed_installation_states_no_password_of_the_package_index(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("shutil.which", lambda _: "/fake/uv")
    said = "no answer from https://ops:dummy-pass@index.test/simple"  # pragma: allowlist secret
    with pytest.raises(PluginDependencyInstallError) as failed:
        install_plugin_python_dependencies(
            instance_dir=tmp_path,
            plugin=_manifest("feishu"),
            run=_Runner(exit_code=2, said=said),
        )
    assert "dummy-pass" not in str(failed.value)
    assert "@index.test/simple" in str(failed.value)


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


def test_a_second_installer_is_refused_while_one_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("shutil.which", lambda _: "/fake/uv")
    plugin = _manifest("feishu")
    refused: list[str] = []

    def second_starts(argv: list[str], **_: object) -> subprocess.CompletedProcess[str]:
        with pytest.raises(PluginDependencyInstallError) as error:
            install_plugin_python_dependencies(
                instance_dir=tmp_path, plugin=plugin, run=_Runner()
            )
        refused.append(str(error.value))
        return subprocess.CompletedProcess(argv, 0, "", "")

    install_plugin_python_dependencies(
        instance_dir=tmp_path, plugin=plugin, run=second_starts
    )
    (reason,) = refused
    assert "another installation of Plugin dependencies is running" in reason


def test_a_failed_installation_keeps_what_was_installed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("shutil.which", lambda _: "/fake/uv")
    root = instance_plugin_python_root(tmp_path)
    root.mkdir(parents=True)
    (root / "earlier.py").write_text("")

    def half(argv: list[str], **_: object) -> subprocess.CompletedProcess[str]:
        (Path(argv[argv.index("--target") + 1]) / "half.py").write_text("")
        return subprocess.CompletedProcess(argv, 1, "", "boom")

    with pytest.raises(PluginDependencyInstallError, match="boom"):
        install_plugin_python_dependencies(
            instance_dir=tmp_path, plugin=_manifest("feishu"), run=half
        )
    assert [item.name for item in root.iterdir()] == ["earlier.py"]


def test_disk_full_while_copying_fails_cleanly_and_keeps_existing_packages(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("shutil.which", lambda _: "/fake/uv")
    root = instance_plugin_python_root(tmp_path)
    root.mkdir(parents=True)
    (root / "earlier.py").write_text("kept = True\n")

    def copytree_full(src: Path, dst: Path, *, symlinks: bool = False) -> None:
        del symlinks
        dst.mkdir(parents=True, exist_ok=True)
        (dst / "partial.py").write_text("half")
        raise shutil.Error(
            [
                (
                    str(src / "earlier.py"),
                    str(dst / "earlier.py"),
                    os.strerror(errno.ENOSPC),
                )
            ]
        )

    monkeypatch.setattr("shutil.copytree", copytree_full)
    with pytest.raises(PluginDependencyInstallError, match="No space left on device"):
        install_plugin_python_dependencies(
            instance_dir=tmp_path, plugin=_manifest("feishu"), run=_Runner()
        )
    assert [item.name for item in root.iterdir()] == ["earlier.py"]
    assert (root / "earlier.py").read_text() == "kept = True\n"
    staging_area = instance_cache_root(tmp_path) / "plugin-python"
    assert not list(staging_area.glob("staging-*"))
    assert not instance_replaced_plugin_python_root(tmp_path).exists()


def test_activation_reconciles_replaced_packages_after_a_kill(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "path", list(sys.path))
    monkeypatch.delenv("PYTHONPATH", raising=False)
    root = instance_plugin_python_root(tmp_path)
    replaced = instance_replaced_plugin_python_root(tmp_path)

    # Killed between root.rename(replaced) and copy.rename(root): old packages return.
    replaced.mkdir(parents=True)
    (replaced / "earlier.py").write_text("old = True\n")
    activate_plugin_python_site(tmp_path)
    assert not replaced.exists()
    assert (root / "earlier.py").read_text() == "old = True\n"

    # Killed after copy.rename(root) before rmtree(replaced): replaced is deleted.
    replaced.mkdir(parents=True)
    (replaced / "stale.py").write_text("stale = True\n")
    activate_plugin_python_site(tmp_path)
    assert not replaced.exists()
    assert (root / "earlier.py").read_text() == "old = True\n"


def test_instance_cache_protects_active_staging_and_reclaims_abandoned_staging(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("shutil.which", lambda _: "/fake/uv")
    cache_root = instance_cache_root(tmp_path)
    abandoned = cache_root / "plugin-python" / f"staging-install-{'a' * 32}"
    abandoned.mkdir(parents=True)
    (abandoned / "half.py").write_text("")
    with InstanceCache.open(cache_root):
        pass
    assert not abandoned.exists()

    seen_after_reclaim: list[bool] = []

    def during_install(
        argv: list[str], **_: object
    ) -> subprocess.CompletedProcess[str]:
        target = Path(argv[argv.index("--target") + 1])
        (target / "in_progress.py").write_text("")
        with InstanceCache.open(cache_root):
            pass
        seen_after_reclaim.append((target / "in_progress.py").is_file())
        return subprocess.CompletedProcess(argv, 0, "", "")

    install_plugin_python_dependencies(
        instance_dir=tmp_path, plugin=_manifest("feishu"), run=during_install
    )
    assert seen_after_reclaim == [True]
    assert (instance_plugin_python_root(tmp_path) / "in_progress.py").is_file()
