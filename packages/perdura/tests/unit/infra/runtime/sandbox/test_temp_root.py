"""Socket ownership stays independent of disposable temporary data."""

from __future__ import annotations

import os
import socket
import stat
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier

import pytest
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.infra.runtime.sandbox import temp_root
from perdura.infra.runtime.sandbox.temp_root import (
    allocate_sandbox_socket_path,
    ensure_user_temporary_directory,
)


@pytest.mark.parametrize(
    "prefix",
    ("perdura-probe", "perdura-eg", "perdura-tl", "perdura-cmd", "perdura-evt"),
)
def test_every_production_address_is_one_the_kernel_binds(prefix: str) -> None:
    path = allocate_sandbox_socket_path(prefix)
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as server:
            server.bind(str(path))
        assert path.name.startswith(f"{prefix}-")
        assert path.parent == Path(ensure_user_temporary_directory()).resolve()
    finally:
        path.unlink(missing_ok=True)


def test_overlapping_allocations_acquire_one_private_directory_and_bind_distinct_sockets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    width = 8
    entered = Barrier(width)
    bound = Barrier(width)
    with TemporaryDirectory(prefix="perdura-sockets-", dir="/tmp") as temporary:
        parent = Path(temporary).resolve()
        monkeypatch.setattr(temp_root, "SANDBOX_TEMPORARY_DIRECTORY", str(parent))

        def bind_one(_index: int) -> Path:
            entered.wait(timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS)
            path = allocate_sandbox_socket_path("perdura-eg")
            try:
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as server:
                    server.bind(str(path))
                    bound.wait(timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS)
                return path
            finally:
                path.unlink(missing_ok=True)

        with ThreadPoolExecutor(max_workers=width) as workers:
            paths = tuple(workers.map(bind_one, range(width)))

        directory = parent / f"perdura-{os.getuid()}"
        metadata = directory.lstat()
        assert len(set(paths)) == width
        assert {path.parent for path in paths} == {directory}
        assert metadata.st_uid == os.getuid()
        assert stat.S_IMODE(metadata.st_mode) == 0o700


@pytest.mark.parametrize("kind", ("symlink", "file", "unsafe-mode", "wrong-owner"))
def test_a_preexisting_unsafe_directory_is_refused_without_changing_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    monkeypatch.setattr(temp_root, "SANDBOX_TEMPORARY_DIRECTORY", str(tmp_path))
    uid = os.getuid()
    if kind == "wrong-owner":
        uid += 1
        monkeypatch.setattr(temp_root.os, "getuid", lambda: uid)
    directory = tmp_path / f"perdura-{uid}"
    if kind == "symlink":
        target = tmp_path / "target"
        target.mkdir(mode=0o700)
        directory.symlink_to(target, target_is_directory=True)
    elif kind == "file":
        directory.write_text("owned fixture", encoding="utf-8")
    else:
        directory.mkdir(mode=0o700)
        if kind == "unsafe-mode":
            directory.chmod(0o755)
    before = directory.lstat()

    with pytest.raises(PermissionError, match="ensure_user_temporary_directory"):
        ensure_user_temporary_directory()

    after = directory.lstat()
    assert (after.st_ino, after.st_uid, after.st_mode) == (
        before.st_ino,
        before.st_uid,
        before.st_mode,
    )
