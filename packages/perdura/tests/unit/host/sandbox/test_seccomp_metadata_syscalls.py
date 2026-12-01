"""The metadata calls an ordinary copy makes, under the real seccomp filter.

Six operations that the filter refused with EPERM must now succeed, and the
three that always succeeded must keep succeeding -- the pair is what makes this
a widening rather than a replacement. Each probe runs in a throwaway subprocess
because a seccomp filter is process-wide and irreversible: it can never be
installed in the pytest process itself, and two probes cannot share one child.

Linux-gated at the module level. seccomp-BPF does not exist on macOS, which is
what this repository's developers run, so this file reports as skipped there and
a local green says nothing about the behavior it pins. A Linux runner is where
these nine decide.
"""

from __future__ import annotations

import errno
import importlib.util
import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest
from helpers.subprocess_environment import subprocess_environment

# Module-level: every case here installs the real filter, so this whole file
# reports as skipped off Linux rather than passing and covering nothing.
pytestmark = pytest.mark.skipif(
    sys.platform != "linux",
    reason="seccomp-BPF exists only on a real Linux kernel",
)

_PROBE_CHILD = textwrap.dedent(
    """
    import os
    import shutil
    import sys

    from perdura.abi.execution.sandbox import ProcessMode
    from perdura.infra.runtime.sandbox.patches import _install_linux_seccomp

    probe, source, target, destination = sys.argv[1:5]

    _install_linux_seccomp(ProcessMode.DENY)

    if probe == "os.utime":
        os.utime(target, (1_000_000, 1_000_000))
    elif probe == "os.listxattr":
        os.listxattr(target)
    elif probe == "os.setxattr":
        os.setxattr(target, "user.perdura_probe", b"1")
    elif probe == "shutil.copystat":
        shutil.copystat(source, target)
    elif probe == "shutil.copy2":
        shutil.copy2(source, destination)
    elif probe == "shutil.move":
        shutil.move(source, destination)
    elif probe == "os.chmod":
        os.chmod(target, 0o644)
    elif probe == "shutil.copyfile":
        shutil.copyfile(source, destination)
    else:
        raise SystemExit(f"unknown probe {probe!r}")

    print("probe-ok")
    """
)


def _run_probe(
    probe: str, *, source: Path, target: Path, destination: Path
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            sys.executable,
            "-c",
            _PROBE_CHILD,
            probe,
            str(source),
            str(target),
            str(destination),
        ],
        capture_output=True,
        text=True,
        timeout=60,
        env=subprocess_environment(),
    )


def _probe_files(tmp_path: Path) -> tuple[Path, Path, Path]:
    source = tmp_path / "source.txt"
    target = tmp_path / "target.txt"
    source.write_text("source content")
    target.write_text("target content")
    os.utime(source, (1_700_000_000, 1_700_000_000))
    return source, target, tmp_path / "destination.txt"


def _require_pyseccomp() -> None:
    """Skip where the filter's own library is absent: nothing can be installed."""

    if importlib.util.find_spec("pyseccomp") is None:
        pytest.skip("pyseccomp is unavailable, so no filter can be installed")


def _require_extended_attributes(path: Path) -> None:
    """Skip where the filesystem itself stores no extended attributes."""

    try:
        os.setxattr(path, "user.perdura_support_probe", b"1")
    except OSError as unsupported:
        if unsupported.errno in (errno.ENOTSUP, errno.EOPNOTSUPP):
            pytest.skip(f"{path} is on a filesystem without user extended attributes")
        raise
    os.removexattr(path, "user.perdura_support_probe")


@pytest.mark.parametrize(
    "probe",
    ["os.utime", "shutil.copystat", "shutil.copy2"],
)
def test_a_copy_that_preserves_timestamps_succeeds_under_the_installed_filter(
    tmp_path: Path, probe: str
) -> None:
    """`utimensat` is what `shutil.copy2` failed on, naming its destination."""

    _require_pyseccomp()
    source, target, destination = _probe_files(tmp_path)

    result = _run_probe(probe, source=source, target=target, destination=destination)

    assert result.returncode == 0, result.stderr
    assert "probe-ok" in result.stdout


def test_a_copy2_destination_carries_the_source_timestamp(tmp_path: Path) -> None:
    _require_pyseccomp()
    source, target, destination = _probe_files(tmp_path)

    result = _run_probe(
        "shutil.copy2", source=source, target=target, destination=destination
    )

    assert result.returncode == 0, result.stderr
    assert destination.stat().st_mtime == source.stat().st_mtime


@pytest.mark.parametrize("probe", ["os.listxattr", "os.setxattr"])
def test_extended_attribute_calls_succeed_under_the_installed_filter(
    tmp_path: Path, probe: str
) -> None:
    """The xattr gap sat latent behind the timestamp gap; each is refused alone."""

    _require_pyseccomp()
    source, target, destination = _probe_files(tmp_path)
    _require_extended_attributes(target)

    result = _run_probe(probe, source=source, target=target, destination=destination)

    assert result.returncode == 0, result.stderr
    assert "probe-ok" in result.stdout


def test_a_cross_filesystem_move_succeeds_under_the_installed_filter(
    tmp_path: Path,
) -> None:
    """A move across filesystems routes through `copy2` and failed with it."""

    _require_pyseccomp()
    source, target, _ = _probe_files(tmp_path)
    other_filesystem = Path("/dev/shm")
    if not other_filesystem.is_dir():
        pytest.skip("no second filesystem is mounted at /dev/shm")
    if other_filesystem.stat().st_dev == tmp_path.stat().st_dev:
        pytest.skip("/dev/shm is on the same filesystem as the test directory")
    destination = other_filesystem / f"perdura-move-probe-{os.getpid()}.txt"

    try:
        result = _run_probe(
            "shutil.move", source=source, target=target, destination=destination
        )

        assert result.returncode == 0, result.stderr
        assert destination.read_text() == "source content"
    finally:
        destination.unlink(missing_ok=True)


@pytest.mark.parametrize("probe", ["os.chmod", "shutil.copyfile"])
def test_the_calls_that_already_worked_still_work(tmp_path: Path, probe: str) -> None:
    """The controls: widening the filter left what already succeeded succeeding."""

    _require_pyseccomp()
    source, target, destination = _probe_files(tmp_path)

    result = _run_probe(probe, source=source, target=target, destination=destination)

    assert result.returncode == 0, result.stderr
    assert "probe-ok" in result.stdout


def test_a_same_filesystem_move_still_succeeds(tmp_path: Path) -> None:
    """A move inside one filesystem is a rename and never reached the copy path."""

    _require_pyseccomp()
    source, target, destination = _probe_files(tmp_path)

    result = _run_probe(
        "shutil.move", source=source, target=target, destination=destination
    )

    assert result.returncode == 0, result.stderr
    assert destination.read_text() == "source content"
