"""Behavior: Tasks read the Host CLI roots they run from, and no write root.

The Host home is not a Task read root: it holds credentials no list names.
The profile grants the startup Host PATH directories and the installs their
executables need instead, and excludes the macOS login keychain and the Linux
login keyrings whatever an approval covers. These are standalone unit tests
over `base_sandbox_profile`'s pure profile-construction logic; the real-Task
reads are in
`tests/integration/runtime/test_a_task_reads_only_what_was_granted.py`.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest
from perdura.abi.execution.process_environment import (
    HostFilesystemMode,
    capture_host_execution_snapshot,
)
from perdura.abi.execution.sandbox import ProcessMode
from perdura.infra.runtime.sandbox import access_profile
from perdura.infra.runtime.sandbox.access_profile import (
    SandboxAccessSeed,
    base_sandbox_profile,
)
from perdura.infra.runtime.sandbox.filesystem_facts import FilesystemFacts


def _profile(
    tmp_path: Path,
    *,
    platform: str,
    host_environment=None,
    host_filesystem: HostFilesystemMode = HostFilesystemMode.RUNTIME_MINIMAL,
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(sys, "platform", platform)
    scratch = tmp_path / "sandbox-scratch"
    scratch.mkdir(exist_ok=True)
    monkeypatch.setattr(access_profile, "SANDBOX_TEMPORARY_DIRECTORY", str(scratch))
    workdir = tmp_path / "workdir"
    workdir.mkdir(parents=True, exist_ok=True)
    return base_sandbox_profile(
        facts=FilesystemFacts(),
        access_seed=SandboxAccessSeed(
            file_read_roots=(str(workdir),),
            file_write_roots=(str(workdir),),
            process_mode=ProcessMode.ALLOW,
        ),
        workdir=workdir,
        runtime_root=workdir / "runtime",
        storage_dir=workdir,
        host_filesystem=host_filesystem,
        host_environment=host_environment,
    )


def test_macos_grants_host_path_directories_read_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cli_dir = tmp_path / "homebrew" / "bin"
    cli_dir.mkdir(parents=True)
    host_home = tmp_path / "host-home"
    host_home.mkdir()
    snapshot = capture_host_execution_snapshot(
        {"PATH": f"{cli_dir}:/usr/bin", "HOME": str(host_home)}
    )

    profile = _profile(
        tmp_path,
        platform="darwin",
        host_environment=snapshot,
        monkeypatch=monkeypatch,
    )

    assert str(cli_dir) in profile.file_read_roots
    assert str(cli_dir) not in profile.file_write_roots


def test_macos_grants_a_path_directory_opt_formula_symlink_targets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A PATH-launched binary's shared-library dependency is commonly packaged
    as a separate formula and exposed through the package manager's own
    per-prefix symlink hub rather than bundled under the consuming binary's
    own tree -- Homebrew's `bash` linking against its independently-installed
    `readline` formula via `<prefix>/opt/readline` is exactly this shape.
    Granting only the `bin` directory leaves dyld unable to resolve it and
    the process aborts at launch."""

    prefix = tmp_path / "homebrew"
    cli_dir = prefix / "bin"
    cli_dir.mkdir(parents=True)
    cellar_target = prefix / "Cellar" / "readline" / "8.3.0"
    cellar_target.mkdir(parents=True)
    opt_dir = prefix / "opt"
    opt_dir.mkdir()
    (opt_dir / "readline").symlink_to(cellar_target)
    host_home = tmp_path / "host-home"
    host_home.mkdir()
    snapshot = capture_host_execution_snapshot(
        {"PATH": f"{cli_dir}:/usr/bin", "HOME": str(host_home)}
    )

    profile = _profile(
        tmp_path,
        platform="darwin",
        host_environment=snapshot,
        monkeypatch=monkeypatch,
    )

    assert str(cli_dir) in profile.file_read_roots
    assert str(opt_dir) in profile.file_read_roots
    assert str(cellar_target) in profile.file_read_roots
    assert str(cellar_target) not in profile.file_write_roots


def test_each_profile_owns_its_formula_link_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prefix = tmp_path / "homebrew"
    cli = prefix / "bin"
    cli.mkdir(parents=True)
    hub = prefix / "opt"
    hub.mkdir()
    targets = tuple(prefix / "Cellar" / "formula" / version for version in ("1", "2"))
    for target in targets:
        target.mkdir(parents=True)
    link = hub / "formula"
    link.symlink_to(targets[0])
    snapshot = capture_host_execution_snapshot({"PATH": str(cli)})
    timestamp = hub.stat()
    first = _profile(
        tmp_path, platform="darwin", host_environment=snapshot, monkeypatch=monkeypatch
    )
    link.unlink()
    link.symlink_to(targets[1])
    os.utime(hub, ns=(timestamp.st_atime_ns, timestamp.st_mtime_ns))
    second = _profile(
        tmp_path, platform="darwin", host_environment=snapshot, monkeypatch=monkeypatch
    )

    first_targets = set(first.file_read_roots) & {str(target) for target in targets}
    second_targets = set(second.file_read_roots) & {str(target) for target in targets}
    assert first_targets == {str(targets[0])}
    assert second_targets == {str(targets[1])}


def test_macos_grants_no_opt_directory_when_none_exists(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cli_dir = tmp_path / "homebrew" / "bin"
    cli_dir.mkdir(parents=True)
    absent_opt_dir = cli_dir.parent / "opt"
    host_home = tmp_path / "host-home"
    host_home.mkdir()
    snapshot = capture_host_execution_snapshot(
        {"PATH": f"{cli_dir}:/usr/bin", "HOME": str(host_home)}
    )

    profile = _profile(
        tmp_path,
        platform="darwin",
        host_environment=snapshot,
        monkeypatch=monkeypatch,
    )

    assert str(cli_dir) in profile.file_read_roots
    assert str(absent_opt_dir) not in profile.file_read_roots


def test_macos_grants_nothing_when_the_declared_home_does_not_exist(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    missing_home = tmp_path / "no-such-home"
    snapshot = capture_host_execution_snapshot({"HOME": str(missing_home)})

    profile = _profile(
        tmp_path,
        platform="darwin",
        host_environment=snapshot,
        monkeypatch=monkeypatch,
    )

    assert str(missing_home) not in profile.file_read_roots


def test_macos_grants_nothing_when_no_host_environment_is_supplied(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    profile = _profile(
        tmp_path,
        platform="darwin",
        host_environment=None,
        monkeypatch=monkeypatch,
    )

    workdir_root = str(tmp_path / "workdir")
    assert profile.file_read_roots == (workdir_root,)


def test_linux_grants_no_host_home_root_even_when_one_is_declared(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The Linux Task home is private and starts empty; the Host home is no root."""

    host_home = tmp_path / "host-home"
    host_home.mkdir()
    snapshot = capture_host_execution_snapshot({"HOME": str(host_home)})

    profile = _profile(
        tmp_path,
        platform="linux",
        host_environment=snapshot,
        monkeypatch=monkeypatch,
    )

    assert str(host_home) not in profile.file_read_roots


pytestmark = pytest.mark.contract_family("runtime.execution")


def test_macos_excludes_the_host_homes_keychains_from_its_read_grant(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    host_home = tmp_path / "host-home"
    host_home.mkdir()
    snapshot = capture_host_execution_snapshot({"HOME": str(host_home)})

    macos = _profile(
        tmp_path, platform="darwin", host_environment=snapshot, monkeypatch=monkeypatch
    )
    linux = _profile(
        tmp_path, platform="linux", host_environment=snapshot, monkeypatch=monkeypatch
    )

    assert macos.file_excluded_roots == (str(host_home / "Library" / "Keychains"),)
    assert linux.file_excluded_roots == (
        str(host_home / ".local" / "share" / "keyrings"),
        str(host_home / ".local" / "share" / "kwalletd"),
    )
    assert not (host_home / ".local" / "share" / "keyrings").exists()
    assert not (host_home / ".local" / "share" / "kwalletd").exists()


def test_macos_reads_the_developer_directory_the_host_selects(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`DEVELOPER_DIR` names it wherever it lies, as `xcrun` would use it."""

    developer_dir = tmp_path / "Tools" / "Xcode.app" / "Contents" / "Developer"
    developer_dir.mkdir(parents=True)
    snapshot = capture_host_execution_snapshot({"DEVELOPER_DIR": str(developer_dir)})

    macos = _profile(
        tmp_path, platform="darwin", host_environment=snapshot, monkeypatch=monkeypatch
    )
    linux = _profile(
        tmp_path, platform="linux", host_environment=snapshot, monkeypatch=monkeypatch
    )

    assert str(developer_dir.resolve()) in macos.file_read_roots
    assert str(developer_dir.resolve()) not in macos.file_write_roots
    assert str(developer_dir.resolve()) not in linux.file_read_roots
