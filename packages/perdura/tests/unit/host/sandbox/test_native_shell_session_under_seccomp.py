"""A persistent bash session starts and stays alive under the native seccomp program.

`_PersistentShell` asks bwrap to load the exported native program and exec
`bash --norc --noprofile`, then keeps that bash alive for the session's
lifetime, feeding it one command after another over stdin. bash asks the kernel
for its own process group while it initializes, and a filter that refuses that
query ends the session before the first command is read -- a failure the Host
only sees later, as an unexpected EOF on stdout.

The program is loaded the way bwrap loads it -- ``no_new_privs`` and then
``prctl(PR_SET_SECCOMP, SECCOMP_MODE_FILTER)`` with the raw bytes -- by a fresh
subprocess, because seccomp is process-wide and irreversible. Linux-gated at the
module level: seccomp-BPF does not exist on macOS, so this file reports as
skipped there and a Linux runner is where it decides.
"""

from __future__ import annotations

import importlib.util
import signal
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.subprocess_environment import subprocess_environment
from perdura.infra.runtime.sandbox.native_seccomp import (
    NATIVE_SECCOMP_PROGRAM_SLOT,
    native_seccomp_launch,
)

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = pytest.mark.skipif(
    sys.platform != "linux",
    reason="seccomp-BPF exists only on a real Linux kernel",
)

# Reads the program from the named descriptor, loads it as bwrap does, then
# execs the remaining argv.
_LOAD_AND_EXEC = """
import ctypes, os, sys
descriptor = int(sys.argv[1])
program = b""
while chunk := os.read(descriptor, 65536):
    program += chunk
os.close(descriptor)
class Filter(ctypes.Structure):
    _fields_ = [("len", ctypes.c_ushort), ("filter", ctypes.c_char_p)]
libc = ctypes.CDLL(None, use_errno=True)
if libc.prctl(38, 1, 0, 0, 0) != 0:
    raise OSError(ctypes.get_errno(), "PR_SET_NO_NEW_PRIVS")
program_filter = Filter(len(program) // 8, program)
if libc.prctl(22, 2, ctypes.byref(program_filter), 0, 0) != 0:
    raise OSError(ctypes.get_errno(), "PR_SET_SECCOMP")
os.execvp(sys.argv[2], sys.argv[2:])
"""


@pytest.fixture
def program_descriptor() -> Iterator[int]:
    if importlib.util.find_spec("pyseccomp") is None:
        pytest.skip("pyseccomp is unavailable, so no program can be exported")
    with native_seccomp_launch((NATIVE_SECCOMP_PROGRAM_SLOT,)) as (_argv, descriptors):
        (descriptor,) = descriptors
        yield descriptor


def _native(descriptor: int, *argv: str) -> tuple[str, ...]:
    return (sys.executable, "-I", "-c", _LOAD_AND_EXEC, str(descriptor), *argv)


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="A fixed loader installs the exported native seccomp program and starts a persistent bash; stdin receives only the fixed echo markers used to observe session persistence.",
)
def test_a_bash_session_runs_successive_commands_under_the_native_program(
    program_descriptor: int,
) -> None:
    session = subprocess.Popen(
        _native(program_descriptor, "bash", "--norc", "--noprofile"),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=subprocess_environment(),
        pass_fds=(program_descriptor,),
    )
    stdin = session.stdin
    stdout = session.stdout
    stderr_stream = session.stderr
    assert stdin is not None
    assert stdout is not None
    assert stderr_stream is not None
    try:
        replies: list[str] = []
        try:
            for marker in ("first", "second"):
                stdin.write(f"echo {marker}; grep '^Seccomp:' /proc/self/status\n")
                stdin.flush()
                replies.append(stdout.readline().strip())
                replies.append(stdout.readline().split()[-1])
            stdin.close()
        except BrokenPipeError:
            # bash is already gone; its own words say why.
            session.wait(timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS)
        returncode = session.wait(timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS)
        stderr = stderr_stream.read()
    finally:
        session.kill()
        session.wait()

    assert replies == ["first", "2", "second", "2"], stderr
    assert returncode == 0, stderr


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The native shell probe only creates temporary filesystem objects and queries groups or free space; no environment or interpreter is acquired.",
)
def test_native_commands_create_directories_and_query_groups_and_free_space(
    tmp_path: Path, program_descriptor: int
) -> None:
    destination = tmp_path / "first" / "second" / "third"
    result = subprocess.run(
        _native(
            program_descriptor,
            "bash",
            "--norc",
            "--noprofile",
            "-c",
            'mkdir -p "$1" && id -G && stat -f -c %a "$1" && '
            'flock "$1/cache.lock" true && mkfifo "$1/ready" && '
            'if mknod "$1/device" c 1 3 2>/dev/null; then exit 94; fi; '
            'test -p "$1/ready" && test ! -e "$1/device"',
            "probe",
            str(destination),
        ),
        capture_output=True,
        text=True,
        timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS,
        env=subprocess_environment(),
        pass_fds=(program_descriptor,),
    )
    assert result.returncode == 0, result.stderr
    assert destination.is_dir()
    assert (destination / "cache.lock").is_file()
    assert (destination / "ready").is_fifo()
    assert not (destination / "device").exists()
    assert all(group.isdecimal() for group in result.stdout.split())


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The native tar probe only archives and extracts a temporary fixture tree.",
)
def test_native_tar_creates_and_extracts_an_archive(
    tmp_path: Path, program_descriptor: int
) -> None:
    source = tmp_path / "source"
    (source / "sub").mkdir(parents=True)
    (source / "sub" / "file").write_text("data\n")
    extracted = tmp_path / "extracted"
    extracted.mkdir()
    result = subprocess.run(
        _native(
            program_descriptor,
            "bash",
            "--norc",
            "--noprofile",
            "-c",
            'cd "$1" && tar -cf tree.tar -C source . && tar -xf tree.tar -C extracted',
            "probe",
            str(tmp_path),
        ),
        capture_output=True,
        text=True,
        timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS,
        env=subprocess_environment(),
        pass_fds=(program_descriptor,),
    )
    assert result.returncode == 0, result.stderr
    assert (extracted / "sub" / "file").read_text() == "data\n"


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The native probe only arms a one-second alarm and waits for it.",
)
def test_a_native_alarm_ends_its_command(program_descriptor: int) -> None:
    result = subprocess.run(
        _native(
            program_descriptor,
            sys.executable,
            "-I",
            "-c",
            "import signal, time; signal.alarm(1); time.sleep(10)",
        ),
        capture_output=True,
        text=True,
        timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS,
        env=subprocess_environment(),
        pass_fds=(program_descriptor,),
    )
    assert result.returncode == -signal.SIGALRM, result.stderr
