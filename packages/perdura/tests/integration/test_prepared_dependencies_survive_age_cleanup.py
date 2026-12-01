"""A newly copied dependency remains importable during age-based scratch cleanup."""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path

import anyio
import pytest
from helpers.subprocess_environment import subprocess_environment

from tools.perdura_development.scripts.validation.prepared_environment import (
    copy_prepared_tree,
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
