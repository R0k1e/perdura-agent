from __future__ import annotations

import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

import pytest
from helpers.subprocess_environment import subprocess_environment
from perdura import __main__ as cli_entrypoint
from perdura.infra.runtime.instance_lock import (
    InstanceLock,
    InstanceLockHolder,
    instance_lock_path,
)

PATH_BLOCK = (
    "# >>> perdura tool path >>>\n"
    'export PATH=/opt/perdura-test/bin:"$PATH"\n'
    "# <<< perdura tool path <<<\n"
)


@dataclass(frozen=True)
class Installation:
    home: Path
    instance: Path
    lock: Path
    launcher: Path
    checkout: Path
    unrelated: Path


def _git(*arguments: str, cwd: Path) -> None:
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=Perdura Test",
            "-c",
            "user.email=test@example.invalid",
            # Background maintenance would add and remove files in the
            # checkout while a test compares its contents.
            "-c",
            "gc.auto=0",
            "-c",
            "maintenance.auto=false",
            *arguments,
        ],
        cwd=cwd,
        env=subprocess_environment(),
        check=True,
        capture_output=True,
    )


@pytest.fixture
def installation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Installation:
    home = tmp_path / "home"
    home.mkdir()
    origin = tmp_path / "origin.git"
    _git("init", "--bare", "-q", str(origin), cwd=tmp_path)
    checkout = home / "perdura-agent"
    _git("clone", "-q", str(origin), str(checkout), cwd=tmp_path)
    (checkout / "scripts").mkdir()
    (checkout / "scripts" / "install.sh").write_text("#!/usr/bin/env bash\n")
    (checkout / "packages" / "perdura").mkdir(parents=True)
    (checkout / "packages" / "perdura" / "pyproject.toml").write_text("[project]\n")
    (checkout / ".gitignore").write_text(".venv-production/\n")
    _git("add", ".", cwd=checkout)
    _git("commit", "-q", "-m", "chore: seed the checkout", cwd=checkout)
    _git("push", "-q", "origin", "HEAD", cwd=checkout)
    _git("fetch", "-q", "origin", cwd=checkout)
    console_script = checkout / ".venv-production" / "bin" / "perdura"
    console_script.parent.mkdir(parents=True)
    console_script.write_text("#!/bin/sh\n")
    launcher = home / ".local" / "bin" / "perdura"
    launcher.parent.mkdir(parents=True)
    launcher.symlink_to(console_script)
    (home / ".zshrc").write_text(f"alias ll='ls -l'\n{PATH_BLOCK}export EDITOR=vi\n")
    (home / ".profile").write_text(f"{PATH_BLOCK}umask 022\n")
    (home / ".bashrc").write_text("set -o vi\n")
    instance = home / ".perdura"
    (instance / "_instance").mkdir(parents=True)
    (instance / "_instance" / "settings.json").write_text("{}\n")
    lock = instance_lock_path(instance)
    lock.write_text("")
    unrelated = home / "notes.txt"
    unrelated.write_text("mine\n")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PERDURA_INSTANCE_DIR", str(instance))
    return Installation(home, instance, lock, launcher, checkout, unrelated)


def test_uninstall_removes_only_what_perdura_installed(
    installation: Installation,
) -> None:
    assert cli_entrypoint.main(["uninstall", "--yes"]) == 0

    assert not installation.instance.exists()
    assert not installation.lock.exists()
    assert not installation.launcher.exists() and not installation.launcher.is_symlink()
    assert installation.checkout.is_dir()
    home = installation.home
    assert (home / ".zshrc").read_text() == "alias ll='ls -l'\nexport EDITOR=vi\n"
    assert (home / ".profile").read_text() == "umask 022\n"
    assert (home / ".bashrc").read_text() == "set -o vi\n"
    assert installation.unrelated.read_text() == "mine\n"


def test_keep_data_keeps_the_instance(installation: Installation) -> None:
    assert cli_entrypoint.main(["uninstall", "--yes", "--keep-data"]) == 0

    assert (installation.instance / "_instance" / "settings.json").is_file()
    assert installation.lock.exists()
    assert not installation.launcher.is_symlink()
    assert installation.checkout.is_dir()


def test_the_source_checkout_is_kept_whole_and_listed_with_its_removal_command(
    installation: Installation, capsys: pytest.CaptureFixture[str]
) -> None:
    checkout = installation.checkout
    ignored = checkout / ".venv-production" / "lib" / "ignored.txt"
    ignored.parent.mkdir(parents=True)
    ignored.write_text("local\n")
    (checkout / "stash-like.local").write_text("mine\n")
    before = sorted(p.relative_to(checkout) for p in checkout.rglob("*"))

    assert cli_entrypoint.main(["uninstall", "--yes"]) == 0

    out = capsys.readouterr().out
    assert sorted(p.relative_to(checkout) for p in checkout.rglob("*")) == before
    assert ignored.read_text() == "local\n"
    assert (checkout / ".git").is_dir()
    assert not installation.instance.exists()
    assert not installation.launcher.is_symlink()
    assert f"Keep: source checkout {checkout}" in out
    assert f"rm -rf {checkout}" in out
    assert f"Removed: source checkout {checkout}" not in out


def test_the_plan_is_printed_before_any_removal(
    installation: Installation, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli_entrypoint.main(["uninstall", "--yes"]) == 0

    lines = capsys.readouterr().out.splitlines()
    instance = str(installation.instance)
    planned = next(i for i, x in enumerate(lines) if x.startswith("Remove: Instance "))
    started = lines.index(f"Removing: Instance {instance}")
    finished = lines.index(f"Removed: Instance {instance}")
    first_removal = min(i for i, x in enumerate(lines) if x.startswith("Removing: "))
    last_plan = max(
        i for i, x in enumerate(lines) if x.startswith(("Remove: ", "Keep: "))
    )
    assert last_plan < first_removal
    assert planned < started < finished


def test_a_selected_instance_that_holds_the_checkout_is_kept(
    installation: Installation, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PERDURA_INSTANCE_DIR", str(installation.home))

    assert cli_entrypoint.main(["uninstall", "--yes"]) == 0

    assert installation.unrelated.read_text() == "mine\n"
    assert installation.checkout.is_dir()


def test_without_confirmation_nothing_is_removed(installation: Installation) -> None:
    assert cli_entrypoint.main(["uninstall"]) == 1

    assert installation.instance.is_dir()
    assert installation.launcher.is_symlink()
    assert installation.checkout.is_dir()
    assert PATH_BLOCK in (installation.home / ".zshrc").read_text()


def test_a_running_host_refuses_the_uninstall(installation: Installation) -> None:
    holder = InstanceLockHolder(pid=1, started_at=time.time(), runtime_id="test-host")
    with InstanceLock(path=installation.lock, holder=holder):
        assert cli_entrypoint.main(["uninstall", "--yes"]) == 1

    assert installation.instance.is_dir()
    assert installation.checkout.is_dir()
    assert installation.launcher.is_symlink()


def _fabricate_mise(home: Path) -> dict[str, Path]:
    binary = home / ".local" / "bin" / "mise"
    binary.write_text("#!/bin/sh\n")
    binary.chmod(0o755)
    data = home / ".local" / "share" / "mise"
    recorded = data / "installs" / "python" / "3.12.1"
    unrecorded = data / "installs" / "python" / "3.11.9"
    for tool in (recorded, unrecorded):
        (tool / "bin").mkdir(parents=True)
        (tool / "bin" / "python").write_text("")
    (data / "installs" / "python" / "3.12").symlink_to(recorded)
    (data / "downloads").mkdir()
    (data / "downloads" / "archive.tar").write_text("")
    cache = home / "Library" / "Caches" / "mise"
    cache.mkdir(parents=True)
    (cache / "entry").write_text("")
    return {
        "binary": binary,
        "data": data,
        "recorded": recorded,
        "unrecorded": unrecorded,
        "cache": cache,
    }


def _write_install_record(home: Path, mise: dict[str, Path]) -> Path:
    record = home / ".perdura.install"
    record.write_text(
        "mise_installed_by_perdura=1\n"
        f"mise_bin={mise['binary']}\n"
        f"mise_data_dir={mise['data']}\n"
        f"mise_cache_dir={mise['cache']}\n"
        f"mise_tool_path={mise['recorded']}\n"
    )
    return record


def test_uninstall_removes_the_files_and_caches_perdura_owns(
    installation: Installation,
) -> None:
    home = installation.home
    sandbox_record = home / ".perdura.sandbox.json"
    sandbox_record.write_text("{}\n")
    scoped = home / ".cache" / "perdura-install" / "uv"
    scoped.mkdir(parents=True)
    (scoped / "wheel").write_text("")
    shared = home / ".cache" / "uv"
    shared.mkdir(parents=True)
    (shared / "wheel").write_text("")
    declarations = home / ".local" / "share" / "perdura" / "plugin-declarations"
    (declarations / ("a" * 64)).mkdir(parents=True)
    (declarations / ("a" * 64) / "declarations.json").write_text("{}\n")
    other_data = home / ".local" / "share" / "other-tool"
    other_data.mkdir(parents=True)
    (other_data / "state").write_text("")

    assert cli_entrypoint.main(["uninstall", "--yes"]) == 0

    assert not sandbox_record.exists()
    assert not (home / ".cache" / "perdura-install").exists()
    assert not (home / ".local" / "share" / "perdura").exists()
    assert (other_data / "state").is_file()
    assert (shared / "wheel").is_file()
    assert installation.unrelated.read_text() == "mine\n"


def test_keep_data_keeps_the_sandbox_record(installation: Installation) -> None:
    sandbox_record = installation.home / ".perdura.sandbox.json"
    sandbox_record.write_text("{}\n")

    assert cli_entrypoint.main(["uninstall", "--yes", "--keep-data"]) == 0

    assert sandbox_record.is_file()


def test_the_mise_the_installer_installed_is_removed(
    installation: Installation, capsys: pytest.CaptureFixture[str]
) -> None:
    mise = _fabricate_mise(installation.home)
    record = _write_install_record(installation.home, mise)

    assert cli_entrypoint.main(["uninstall", "--yes"]) == 0

    assert not mise["binary"].exists()
    assert not mise["recorded"].exists()
    assert not mise["cache"].exists()
    assert not record.exists()
    # The unrecorded version stays, so the data directory is reported, not removed.
    assert mise["unrecorded"].is_dir()
    assert str(mise["data"]) in capsys.readouterr().out


def test_a_preexisting_mise_and_its_tools_survive(
    installation: Installation, monkeypatch: pytest.MonkeyPatch
) -> None:
    mise = _fabricate_mise(installation.home)
    monkeypatch.setenv("PATH", str(mise["binary"].parent))

    assert cli_entrypoint.main(["uninstall", "--yes"]) == 0

    assert mise["binary"].is_file()
    assert (mise["recorded"] / "bin" / "python").is_file()
    assert (mise["cache"] / "entry").is_file()
    assert not installation.instance.exists()


def test_what_the_installer_created_stays_once_someone_else_wrote_to_it(
    installation: Installation,
) -> None:
    home = installation.home
    mise = _fabricate_mise(home)
    state = home / ".local" / "state" / "mise"
    (state / "trusted-configs").mkdir(parents=True)
    (state / "trusted-configs" / "project").write_text("")
    (home / ".zshrc").write_text(f"{PATH_BLOCK}export EDITOR=vi\n")
    created_bin = home / ".local" / "bin"
    other_tool = created_bin / "other-tool"
    other_tool.write_text("#!/bin/sh\n")
    record = _write_install_record(home, mise)
    with record.open("a") as stream:
        stream.write(
            f"mise_state_dir={state}\n"
            f"created_file={home / '.zshrc'}\n"
            f"created_dir={created_bin}\n"
        )

    assert cli_entrypoint.main(["uninstall", "--yes"]) == 0

    assert (home / ".zshrc").read_text() == "export EDITOR=vi\n"
    assert other_tool.is_file()
    # A version Perdura did not install keeps mise's data and state with it.
    assert mise["unrecorded"].is_dir()
    assert (state / "trusted-configs" / "project").is_file()
    assert not mise["recorded"].exists()
