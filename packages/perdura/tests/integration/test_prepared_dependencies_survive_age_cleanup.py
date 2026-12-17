"""A newly copied dependency remains importable during age-based scratch cleanup."""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path

import anyio
import pytest
from helpers.subprocess_environment import subprocess_environment

from tools.perdura_development.scripts.validation import prepared_environment
from tools.perdura_development.scripts.validation.prepared_environment import (
    PreparationMissing,
    copy_prepared_tree,
    prepared_runtime_cache_lease,
)

pytestmark = pytest.mark.contract_family("cli.public")


@pytest.mark.anyio
async def test_old_prepared_bytes_are_new_to_their_consumer(tmp_path: Path) -> None:
    source = tmp_path / "prepared"
    package = source / "age_probe"
    package.mkdir(parents=True)
    module = package / "__init__.py"
    module.write_text("VALUE = 42\n")
    outside = tmp_path / "outside.py"
    outside.write_text("VALUE = 99\n")
    (source / "outside.py").symlink_to(outside)
    old = time.time() - 10 * 86400
    for path in (module, package, source, outside):
        os.utime(path, (old, old))
    outside_before = outside.stat()
    consumer = tmp_path / "consumer"

    copy_prepared_tree(source, consumer)

    # Model an age sweep without running the machine's privileged cleaner.
    cutoff = time.time() - 3 * 86400
    for directory, _, files in os.walk(consumer, followlinks=False):
        for name in files:
            path = Path(directory) / name
            metadata = path.lstat()
            if metadata.st_atime < cutoff and metadata.st_mtime < cutoff:
                path.unlink()
    completed = await anyio.run_process(
        (
            sys.executable,
            "-I",
            "-S",
            "-c",
            "import sys; sys.path.insert(0, sys.argv[1]); "
            "import age_probe; print(age_probe.VALUE)",
            str(consumer),
        ),
        env=subprocess_environment(),
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    assert completed.stdout.strip() == b"42"
    assert module.read_text() == "VALUE = 42\n"
    assert outside.stat().st_mtime_ns == outside_before.st_mtime_ns
    assert (consumer / "outside.py").is_symlink()


@pytest.mark.anyio
async def test_runtime_cache_lease_covers_preflight_and_worker_use(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        prepared_environment, "preparation_root", lambda _root: tmp_path
    )
    lock = tmp_path / "task-environments.lock"
    preflight = anyio.Event()
    finish = anyio.Event()

    async def worker() -> None:
        async with await anyio.open_process(
            (
                sys.executable,
                "-I",
                "-S",
                "-c",
                "import fcntl, sys; "
                "lock = open(sys.argv[1], 'ab'); "
                "fcntl.flock(lock, fcntl.LOCK_SH); "
                "print('ready', flush=True); sys.stdin.buffer.read()",
                str(lock),
            ),
            env=subprocess_environment(),
        ) as process:
            assert process.stdout is not None
            assert b"ready" in await process.stdout.receive()
            preflight.set()
            await finish.wait()
            assert process.stdin is not None
            await process.stdin.aclose()
            assert await process.wait() == 0

    async with anyio.create_task_group() as workers:
        with prepared_runtime_cache_lease(tmp_path):
            # The gate already protects the proven entry before its first worker.
            with pytest.raises(PreparationMissing, match="cache is in use"):
                with prepared_runtime_cache_lease(tmp_path, exclusive=True):
                    pytest.fail(
                        "Maintenance entered while the gate was holding a lease"
                    )
            workers.start_soon(worker)
            await preflight.wait()
        with pytest.raises(PreparationMissing, match="cache is in use"):
            with prepared_runtime_cache_lease(tmp_path, exclusive=True):
                pytest.fail("Maintenance entered while a worker was holding a lease")
        finish.set()
    with prepared_runtime_cache_lease(tmp_path, exclusive=True) as cache_root:
        assert cache_root == tmp_path / "task-environments"
