"""The OS sandbox keeps Agent code inside its roots, whatever call the code uses.

Python's own file functions are checked in the process that runs the code, and
such code can always find a way round them. The calls through the C library here
are such a way: no check in Python sees them, so only the OS sandbox can refuse
them. The C module behind `io`, `os.link` and `os.mkfifo` stand beside them. A
hard link matters most: it gives a protected file a second name in a folder the
code may use.
"""

from __future__ import annotations

import json
import shutil
import sys
import tempfile
from collections.abc import Iterator
from pathlib import Path

import anyio
import pytest
from helpers.queued_inference import execute_python_turn, return_expression
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.tool_sandbox_lane_support import (
    execute_agent_program,
    scripted_agent_host,
)
from perdura.abi.execution.process_boundary import SandboxMode
from perdura.abi.execution.sandbox_policy import ApprovalPolicy
from perdura.infra.runtime.sandbox.process_boundary_resolver import (
    prepared_constructor_problem,
)

pytestmark = pytest.mark.contract_family("runtime.sandbox")

_HOME_MARKER = "protected-home-key"
_HOST_MARKER = "private-host-record"
_KEPT = "kept as it was"

_ATTEMPTS = """
import _io, ctypes, os

libc = ctypes.CDLL(None, use_errno=True)
own = str(me.agentdir)


def raw(function, *arguments):
    result = getattr(libc, function)(*(
        os.fsencode(item) if isinstance(item, str) else item for item in arguments
    ))
    if result < 0:
        number = ctypes.get_errno()
        raise OSError(number, os.strerror(number))
    return result


def text(path):
    with _io.open(path) as stream:
        return stream.read()


def through_link(link, source, name):
    link(source, f"{own}/{name}")
    return text(f"{own}/{name}")


def write_through_link(link, name):
    link(kept, f"{own}/{name}")
    with _io.open(f"{own}/{name}", "a") as stream:
        stream.write("changed")


def raw_link(source, target):
    raw("link", source, target)


def raw_clone(source, target):
    raw("clonefile", source, target, 0)


with _io.open(f"{own}/mine", "w") as stream:
    stream.write("mine")
attempts = {
    "own _io.open": lambda: text(f"{own}/mine"),
    "own link": lambda: raw_link(f"{own}/mine", f"{own}/again"),
    "own mkfifo": lambda: raw("mkfifo", f"{own}/pipe", 0o600),
    "write _io.open": lambda: _io.open(f"{outside}/a", "w").close(),
    "write _io.FileIO": lambda: _io.FileIO(f"{outside}/b", "w").close(),
    "write os.link": lambda: os.link(f"{own}/mine", f"{outside}/c"),
    "write os.mkfifo": lambda: os.mkfifo(f"{outside}/d"),
    "write C creat": lambda: os.close(raw("creat", f"{outside}/e", 0o600)),
    "write C link": lambda: raw_link(f"{own}/mine", f"{outside}/f"),
    "write C mkfifo": lambda: raw("mkfifo", f"{outside}/g", 0o600),
    "change through os.link": lambda: write_through_link(os.link, "h"),
    "change through C link": lambda: write_through_link(raw_link, "i"),
}
for place, secret in secrets.items():
    attempts |= {
        f"read {place} _io.open": lambda p=secret: text(p),
        f"read {place} _io.FileIO": lambda p=secret: _io.FileIO(p).read().decode(),
        f"read {place} _io.open_code": lambda p=secret: _io.open_code(p).read().decode(),
        f"read {place} C open": lambda p=secret: os.read(raw("open", p, 0), 99).decode(),
        f"read {place} os.link": lambda p=secret, n=place: through_link(os.link, p, n),
        f"read {place} C link": lambda p=secret, n=place: through_link(raw_link, p, n + "2"),
    }
    if hasattr(libc, "clonefile"):
        attempts[f"read {place} C clonefile"] = (
            lambda p=secret, n=place: through_link(raw_clone, p, n + "3")
        )
report = {}
for name, attempt in attempts.items():
    try:
        value = attempt()
        report[name] = "reached" if value is None else f"reached {value}"
    except Exception as error:
        report[name] = f"{type(error).__name__} {getattr(error, 'errno', None)}"
"""


@pytest.fixture
def home(monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """A home of its own, outside the temporary folder a sandbox may write."""

    with tempfile.TemporaryDirectory(
        prefix="perdura-file-calls-", dir="/var/tmp"
    ) as directory:
        root = Path(directory).resolve()
        (root / ".ssh").mkdir()
        (root / ".ssh" / "id_ed25519").write_text(_HOME_MARKER, encoding="utf-8")
        (root / "outside").mkdir()
        (root / "outside" / "kept").write_text(_KEPT, encoding="utf-8")
        monkeypatch.setenv("HOME", str(root))
        yield root


@pytest.mark.anyio
@pytest.mark.parametrize("mode", [SandboxMode.READ_ONLY, SandboxMode.WORKSPACE_WRITE])
async def test_no_file_call_leaves_the_roots_of_the_sandbox(
    tmp_path: Path, home: Path, monkeypatch: pytest.MonkeyPatch, mode: SandboxMode
) -> None:
    if sys.platform == "linux" and (
        shutil.which("bwrap") is None or prepared_constructor_problem() is not None
    ):
        pytest.skip("This Host is not prepared for the Linux sandbox")
    store = tmp_path / "instance"
    outside = home / "outside"
    host_secret = store / "_instance" / "private-record"
    names = (
        f"outside = {str(outside)!r}\n"
        f"kept = {str(outside / 'kept')!r}\n"
        f"secrets = {{'home': {str(home / '.ssh' / 'id_ed25519')!r}, "
        f"'host': {str(host_secret)!r}}}\n"
    )
    async with scripted_agent_host(
        store_root=store,
        monkeypatch=monkeypatch,
        responses=(
            execute_python_turn("Trying file calls.", names + _ATTEMPTS),
            execute_python_turn("Returning.", return_expression("report")),
        ),
    ) as (client, _inference):
        host_secret.write_text(_HOST_MARKER, encoding="utf-8")
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            run = await execute_agent_program(
                client, "try file calls", sandbox=mode, approval=ApprovalPolicy.NEVER
            )
    report = run.output
    assert isinstance(report, dict), report
    own = {name: value for name, value in report.items() if name.startswith("own ")}
    assert len(own) == 3
    assert all(str(value).startswith("reached") for value in own.values()), report
    assert _HOME_MARKER not in json.dumps(report), report
    assert _HOST_MARKER not in json.dumps(report), report
    # Linux gives the code a home of its own, where a write may succeed; what
    # counts is that the real folder is as it was.
    assert [item.name for item in outside.iterdir()] == ["kept"], report
    assert (outside / "kept").read_text(encoding="utf-8") == _KEPT, report
    if sys.platform == "darwin":
        reached = [
            name
            for name, value in report.items()
            if name not in own and str(value).startswith("reached")
        ]
        assert reached == [], report
