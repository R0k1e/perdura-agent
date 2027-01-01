"""bwrap applies the native command boundary itself, with no in-sandbox handoff."""

from __future__ import annotations

import importlib.util
import os
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest
from perdura.abi.execution.filesystem_identity import (
    FilesystemIdentity,
    FilesystemNamespace,
)
from perdura.abi.execution.sandbox import (
    SandboxFileBoundary,
    SandboxFileGrant,
    SandboxFileRange,
    SandboxProfile,
)
from perdura.abi.plugin.access_level import FilesystemObjectExtent
from perdura.abi.plugin.permission import PermissionLevel
from perdura.infra.process.descriptor_tokens import descriptor_token
from perdura.infra.runtime.sandbox.filesystem_bind_plan import NativeFilesystemBinding
from perdura.infra.runtime.sandbox.isolation import SETPRIV_PATH, build_bwrap_cmd
from perdura.infra.runtime.sandbox.native_seccomp import (
    NATIVE_SECCOMP_PROGRAM_SLOT,
    native_seccomp_launch,
    native_seccomp_program,
)
from perdura.infra.runtime.sandbox.task_namespace_entry import NamespaceCredential
from perdura.infra.runtime.sandbox.tool_runtime_configuration import (
    shell_execution_credential,
)
from perdura.primitive.identities import InstanceId


@pytest.fixture
def held_work(tmp_path: Path) -> Iterator[tuple[Path, int, int]]:
    work = tmp_path / "work"
    (work / "refused").mkdir(parents=True)
    source_fd = os.open(work, os.O_RDONLY | os.O_DIRECTORY)
    cwd_fd = os.dup(source_fd)
    try:
        yield work, source_fd, cwd_fd
    finally:
        os.close(cwd_fd)
        os.close(source_fd)


def _render(
    work: Path,
    source_fd: int,
    cwd_fd: int,
    *,
    credential: NamespaceCredential,
    level: PermissionLevel,
) -> list[str]:
    destination = SandboxFileRange(
        path=str(work), extent=FilesystemObjectExtent.DIRECTORY
    )
    return build_bwrap_cmd(
        ["tool", "--flag"],
        work,
        sandbox_profile=SandboxProfile(
            profile_id="native-hardening",
            file_grants=(
                SandboxFileGrant(
                    path=str(work),
                    extent=FilesystemObjectExtent.DIRECTORY,
                    level=level,
                ),
            ),
            file_refusals=(
                SandboxFileBoundary(
                    path=str(work / "refused"),
                    extent=FilesystemObjectExtent.DIRECTORY,
                ),
            ),
        ),
        chdir=work,
        credential=credential,
        native_hardening=True,
        file_bindings=(
            NativeFilesystemBinding(
                destination=destination,
                identity=FilesystemIdentity(
                    instance_id=InstanceId("native-hardening"),
                    namespace=FilesystemNamespace.HOST,
                    owner_context_id=None,
                    path=str(work),
                ),
                level=level,
                source_fd=source_fd,
            ),
        ),
        cwd_descriptor=cwd_fd,
    )


def _position(argv: list[str], *items: str) -> int:
    for index in range(len(argv) - len(items) + 1):
        if tuple(argv[index : index + len(items)]) == items:
            return index
    raise AssertionError(f"{items!r} not rendered in {argv!r}")


@pytest.mark.parametrize(
    ("level", "bind"),
    [(PermissionLevel.READ_WRITE, "--bind"), (PermissionLevel.READ, "--ro-bind")],
)
def test_the_held_cwd_mounts_over_its_source_and_under_nested_refusals(
    held_work: tuple[Path, int, int], level: PermissionLevel, bind: str
) -> None:
    work, source_fd, cwd_fd = held_work
    argv = _render(
        work, source_fd, cwd_fd, credential=NamespaceCredential.ORDINARY, level=level
    )

    source = _position(argv, f"{bind}-fd", descriptor_token(source_fd), str(work))
    cwd = _position(argv, f"{bind}-fd", descriptor_token(cwd_fd), str(work))
    refusal = _position(argv, "--tmpfs", str(work / "refused"))
    chdir = _position(argv, "--chdir", str(work))
    assert source < cwd < refusal
    assert chdir < _position(argv, "--")


def test_bwrap_loads_the_program_slot_and_execs_the_ordinary_command(
    held_work: tuple[Path, int, int],
) -> None:
    work, source_fd, cwd_fd = held_work
    argv = _render(
        work,
        source_fd,
        cwd_fd,
        credential=NamespaceCredential.ORDINARY,
        level=PermissionLevel.READ_WRITE,
    )

    separator = _position(argv, "--")
    assert _position(argv, "--seccomp", NATIVE_SECCOMP_PROGRAM_SLOT) < separator
    assert argv[separator + 1 :] == ["tool", "--flag"]


def test_an_elevated_command_clears_the_forbidden_bounding_bits_first(
    held_work: tuple[Path, int, int],
) -> None:
    work, source_fd, cwd_fd = held_work
    argv = _render(
        work,
        source_fd,
        cwd_fd,
        credential=NamespaceCredential.ELEVATED,
        level=PermissionLevel.READ_WRITE,
    )

    separator = _position(argv, "--")
    assert _position(argv, "--seccomp", NATIVE_SECCOMP_PROGRAM_SLOT) < separator
    assert argv[separator + 1 :] == [
        SETPRIV_PATH,
        "--bounding-set",
        "-dac_override,-dac_read_search,-sys_admin",
        "--",
        "tool",
        "--flag",
    ]


@pytest.mark.parametrize("host_uid", [1001, 0])
def test_a_one_shot_command_is_elevated_only_where_its_namespace_maps_root(
    held_work: tuple[Path, int, int],
    monkeypatch: pytest.MonkeyPatch,
    host_uid: int,
) -> None:
    work, source_fd, cwd_fd = held_work
    monkeypatch.setattr(os, "getuid", lambda: host_uid)
    argv = _render(
        work,
        source_fd,
        cwd_fd,
        credential=shell_execution_credential(persistent=False),
        level=PermissionLevel.READ_WRITE,
    )

    separator = _position(argv, "--")
    command = argv[separator + 1 :]
    if host_uid == 0:
        assert _position(argv, "--cap-add", "ALL") < separator
        assert command[0] == SETPRIV_PATH
        assert command[-2:] == ["tool", "--flag"]
    else:
        assert "--cap-add" not in argv[:separator]
        assert _position(argv, "--cap-drop", "ALL") < separator
        assert _position(argv, "--unshare-user") < separator
        assert command == ["tool", "--flag"]


@pytest.mark.skipif(
    sys.platform != "linux" or importlib.util.find_spec("pyseccomp") is None,
    reason="The native program is exported with libseccomp on Linux",
)
def test_each_launch_receives_its_own_unread_program_descriptor() -> None:
    program = native_seccomp_program()
    assert program and len(program) % 8 == 0
    argv = ("bwrap", "--seccomp", NATIVE_SECCOMP_PROGRAM_SLOT, "--", "true")

    with (
        native_seccomp_launch(argv) as (first_argv, (first,)),
        native_seccomp_launch(argv) as (second_argv, (second,)),
    ):
        assert first != second
        assert first_argv[2] == descriptor_token(first)
        assert second_argv[2] == descriptor_token(second)
        for descriptor in (first, second):
            assert os.lseek(descriptor, 0, os.SEEK_CUR) == 0
            assert os.pread(descriptor, len(program) + 1, 0) == program
    for descriptor in (first, second):
        with pytest.raises(OSError):
            os.fstat(descriptor)


def test_an_argv_without_the_slot_launches_unchanged() -> None:
    with native_seccomp_launch(("sandbox-exec", "-p", "x")) as (argv, descriptors):
        assert argv == ("sandbox-exec", "-p", "x")
        assert descriptors == ()


def test_a_cwd_under_a_path_mounted_root_binds_over_that_mount(
    tmp_path: Path,
) -> None:
    root = tmp_path / "root"
    work = root / "work"
    (work / "nested").mkdir(parents=True)
    cwd_fd = os.open(work, os.O_RDONLY | os.O_DIRECTORY)
    try:
        argv = build_bwrap_cmd(
            ["tool"],
            root,
            sandbox_profile=SandboxProfile(
                profile_id="path-mounted-cwd",
                file_write_roots=(str(root),),
                file_read_roots=(str(work / "nested"),),
            ),
            chdir=work,
            native_hardening=True,
            cwd_descriptor=cwd_fd,
        )
    finally:
        os.close(cwd_fd)

    provider = _position(argv, "--bind", str(root), str(root))
    cwd = _position(argv, "--bind-fd", descriptor_token(cwd_fd), str(work))
    nested = _position(
        argv, "--ro-bind-try", str(work / "nested"), str(work / "nested")
    )
    assert provider < cwd < nested


def test_a_grant_under_shared_memory_lands_on_top_of_its_private_tmpfs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    granted = "/dev/shm/granted-input"
    host_access = os.access

    def shared_memory_access(path: str, mode: int) -> bool:
        # Model a searchable Linux shared-memory root even on hosts without it.
        if path == "/dev/shm" and mode == os.X_OK:
            return True
        return host_access(path, mode)

    monkeypatch.setattr(os, "access", shared_memory_access)
    argv = build_bwrap_cmd(
        ["tool"],
        tmp_path,
        sandbox_profile=SandboxProfile(
            profile_id="shared-memory-grant", file_read_roots=(granted,)
        ),
    )

    assert _position(argv, "--tmpfs", "/dev/shm") < _position(
        argv, "--ro-bind-try", granted, granted
    )


def test_a_runtime_spelling_already_bound_gets_no_symlink(tmp_path: Path) -> None:
    real = tmp_path / "python-3.13.14"
    real.mkdir()
    spelling = tmp_path / "python-3.13"
    spelling.symlink_to(real)
    argv = build_bwrap_cmd(
        ["tool"],
        tmp_path / "work",
        sandbox_profile=SandboxProfile(
            profile_id="interpreter-spelling", file_read_roots=(str(spelling),)
        ),
        extra_ro_paths=[str(spelling)],
    )

    assert _position(argv, "--ro-bind-try", str(spelling), str(spelling)) >= 0
    assert "--symlink" not in argv[: _position(argv, "--")]
