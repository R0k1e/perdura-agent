"""Calls on the caller's own memory and held descriptors, under the real filter.

apt flushes its mapped package cache with msync, and the filter used to refuse
that with EPERM in the ordinary Shell and under shell.sudo alike. Each probe
here maps or opens a file it created, makes one call of that class, and must
succeed. A seccomp filter is process-wide and irreversible, so every probe runs
in a throwaway subprocess that installs the real filter before the call.

Linux-gated at the module level: seccomp-BPF does not exist on macOS.
"""

from __future__ import annotations

import importlib.util
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.subprocess_environment import subprocess_environment

pytestmark = pytest.mark.skipif(
    sys.platform != "linux",
    reason="seccomp-BPF exists only on a real Linux kernel",
)

_PAGE = 4096

_PROBE_CHILD = textwrap.dedent(
    """
    import ctypes
    import mmap
    import os
    import sys

    from perdura.abi.execution.sandbox import ProcessMode
    from perdura.infra.runtime.sandbox.patches import build_linux_seccomp_filter

    probe, path, copy = sys.argv[1:4]
    libc = ctypes.CDLL(None, use_errno=True)
    libc.mincore.argtypes = [ctypes.c_void_p, ctypes.c_size_t, ctypes.c_void_p]
    libc.sync_file_range.argtypes = [
        ctypes.c_int, ctypes.c_int64, ctypes.c_int64, ctypes.c_uint
    ]


    def checked(result):
        if result == -1:
            error = ctypes.get_errno()
            raise OSError(error, os.strerror(error))


    build_linux_seccomp_filter(ProcessMode.DENY).load()

    with open(path, "r+b") as handle:
        if probe == "msync":
            with mmap.mmap(handle.fileno(), 4096) as mapping:
                mapping[:5] = b"flush"
                mapping.flush()
        elif probe == "mincore":
            with mmap.mmap(handle.fileno(), 4096) as mapping:
                view = ctypes.c_char.from_buffer(mapping)
                residency = (ctypes.c_ubyte * 1)()
                checked(libc.mincore(ctypes.addressof(view), 4096, residency))
                del view
        elif probe == "munlockall":
            checked(libc.munlockall())
        elif probe == "preadv":
            buffer = bytearray(5)
            os.preadv(handle.fileno(), [buffer], 0)
            print(bytes(buffer).decode())
        elif probe == "pwritev":
            os.pwritev(handle.fileno(), [b"vecto"], 0)
        elif probe == "sync_file_range":
            # SYNC_FILE_RANGE_WRITE over the whole file.
            checked(libc.sync_file_range(handle.fileno(), 0, 0, 2))
        elif probe == "copy_file_range":
            with open(copy, "wb") as target:
                os.copy_file_range(handle.fileno(), target.fileno(), 4096)
        else:
            raise SystemExit(f"unknown probe {probe!r}")

    print("probe-ok")
    """
)


def _run_probe(probe: str, tmp_path: Path) -> subprocess.CompletedProcess[str]:
    if importlib.util.find_spec("pyseccomp") is None:
        pytest.skip("pyseccomp is unavailable, so no filter can be installed")
    source = tmp_path / "mapped.bin"
    source.write_bytes(b"probe" + bytes(_PAGE - 5))
    return subprocess.run(
        [
            sys.executable,
            "-c",
            _PROBE_CHILD,
            probe,
            str(source),
            str(tmp_path / "copy.bin"),
        ],
        capture_output=True,
        text=True,
        timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS,
        env=subprocess_environment(),
    )


def test_a_mapped_file_writes_back_under_the_installed_filter(
    tmp_path: Path,
) -> None:
    """msync is what apt's cache flush was refused at."""

    result = _run_probe("msync", tmp_path)

    assert result.returncode == 0, result.stderr
    assert (tmp_path / "mapped.bin").read_bytes()[:5] == b"flush"


@pytest.mark.parametrize("probe", ["mincore", "munlockall", "sync_file_range"])
def test_own_memory_and_descriptor_calls_succeed_under_the_installed_filter(
    tmp_path: Path, probe: str
) -> None:
    result = _run_probe(probe, tmp_path)

    assert result.returncode == 0, result.stderr
    assert "probe-ok" in result.stdout


def test_vectored_io_reads_and_writes_the_held_descriptor(tmp_path: Path) -> None:
    read = _run_probe("preadv", tmp_path)

    assert read.returncode == 0, read.stderr
    assert read.stdout.splitlines()[0] == "probe"

    written = _run_probe("pwritev", tmp_path)

    assert written.returncode == 0, written.stderr
    assert (tmp_path / "mapped.bin").read_bytes()[:5] == b"vecto"


def test_an_in_kernel_copy_fills_the_held_target(tmp_path: Path) -> None:
    result = _run_probe("copy_file_range", tmp_path)

    assert result.returncode == 0, result.stderr
    assert (tmp_path / "copy.bin").read_bytes() == (
        tmp_path / "mapped.bin"
    ).read_bytes()
