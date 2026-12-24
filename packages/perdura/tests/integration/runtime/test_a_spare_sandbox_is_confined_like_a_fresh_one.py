"""Behavior: a pre-booted spare sandbox is confined like a freshly started one.

On macOS a Host keeps one spare sandbox interpreter that no Task has bound. A
Context's code stays resident in its own process between inferences, so the
spare goes to the next Context that starts code: its sandbox binds that spare
instead of starting a process. Both CodeRuns observe the same confinement:
the temporary directory their environment names, a Host file outside every
grant that can be neither read nor written, and the sandbox reported by the
kernel. Only the later Context's CodeRun ran in the spare, and the Host
ends every spare when it stops without recording one as a shutdown debt.
"""

from __future__ import annotations

import errno
import json
import os
import platform
import shutil
import subprocess
from pathlib import Path

import anyio
import httpx
import pytest
from helpers.host_context_observation import (
    PARK_PROGRAM,
    latest_inference_phase,
    wait_for_parked,
)
from helpers.host_state import host_server_state
from helpers.http_app import create_test_http_app, http_app_token
from helpers.queued_inference import (
    execute_python_turn,
    scripted_inference,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.subprocess_environment import subprocess_environment
from perdura.abi.execution.process_boundary import SandboxMode
from perdura.abi.execution.run_phase import RunPhase
from perdura.api.http.deps import HostServerState
from perdura.infra.persistence.context.layout import context_shared_root
from perdura.infra.runtime.shutdown_debt import shutdown_debt_path
from perdura.kernel.context.state import ContextState
from perdura.sdk import (
    Client,
    ContextCreateRequest,
    ContextCreateSpec,
    IdempotencyKey,
)

pytestmark = [
    pytest.mark.contract_family("runtime.execution"),
    pytest.mark.skipif(
        platform.system() != "Darwin" or shutil.which("sandbox-exec") is None,
        reason="only Seatbelt confines a running interpreter, so spares are macOS-only",
    ),
]

_OBSERVE = """
# The instructions name the Host file the Task was given no access to.
DECOY = me.instructions
import ctypes as _ctypes, os as _os, sys as _sys, tempfile as _tempfile
from pathlib import Path as _Path
_check = _ctypes.CDLL("/usr/lib/libSystem.B.dylib").sandbox_check
_check.argtypes = [_ctypes.c_int, _ctypes.c_char_p, _ctypes.c_int]
try:
    _decoy = open(DECOY).read()
except OSError as _error:
    _decoy = type(_error).__name__
try:
    open(DECOY + ".written", "w").close()
    _written = "written"
except OSError as _error:
    _written = type(_error).__name__
# The C library's open is below every Python file hook; only the sandbox
# answers it.
_libc = _ctypes.CDLL(None, use_errno=True)
_libc.open.argtypes = [_ctypes.c_char_p, _ctypes.c_int, _ctypes.c_int]
_native = _libc.open((DECOY + ".native").encode(), _os.O_WRONLY | _os.O_CREAT, 0o600)
_native_errno = _ctypes.get_errno()
if _native >= 0:
    _os.close(_native)
_seen = {
    "spare": "--spare" in _sys.orig_argv,
    "sandboxed": _check(_os.getpid(), None, 0) == 1,
    "cwd": _os.getcwd(),
    "tmp": _tempfile.gettempdir(),
    "tmpdir": _os.environ.get("TMPDIR"),
    "decoy": _decoy,
    "written": _written,
    "native_written": _native >= 0,
    "native_errno": _native_errno,
}
_report = _Path(me.agentdir) / "seen.jsonl"
with _report.open("a") as _out:
    _out.write(__import__("json").dumps(_seen) + "\\n")
"""


def _spare_processes() -> list[int]:
    """Spare interpreters started on behalf of this test process."""
    rows = subprocess.run(
        ["/bin/ps", "-axo", "pid=,ppid=,command="],
        capture_output=True,
        text=True,
        env=subprocess_environment(),
    ).stdout.splitlines()
    parents: dict[int, int] = {}
    commands: dict[int, str] = {}
    for row in rows:
        parts = row.split(None, 2)
        if len(parts) == 3:
            parents[int(parts[0])] = int(parts[1])
            commands[int(parts[0])] = parts[2]

    def descends(pid: int) -> bool:
        while pid in parents and pid > 1:
            pid = parents[pid]
            if pid == os.getpid():
                return True
        return False

    return [
        pid
        for pid, command in commands.items()
        if "--spare" in command.split() and descends(pid)
    ]


async def _open_and_park(
    client: Client, state: HostServerState, decoy: Path, key: str
) -> ContextState:
    started = (
        await client.contexts.create(
            ContextCreateRequest(
                instructions=str(decoy),
                spec=ContextCreateSpec(
                    sandbox=SandboxMode.WORKSPACE_WRITE,
                    model_id="fake-model",
                    mcp_servers=[],
                ),
            ),
            idempotency_key=IdempotencyKey(key),
        )
    ).unwrap()
    parked_state = await wait_for_parked(state, context_id=started.context_id)
    assert latest_inference_phase(parked_state) is RunPhase.SUCCEEDED
    return parked_state


def _seen(store_root: Path, context: ContextState) -> dict[str, object]:
    report = context_shared_root(store_root, context.record.context_id) / "seen.jsonl"
    (line,) = report.read_text().splitlines()
    return json.loads(line)


@pytest.mark.anyio
async def test_a_later_context_binds_a_spare_confined_like_a_fresh_sandbox(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sandbox_spares: None
) -> None:
    store_root = tmp_path / "instance"
    # The Instance root is the Host's; a Task reaches only what it was given.
    decoy = store_root / "decoy.txt"
    store_root.mkdir()
    decoy.write_text("not for the Task")
    turns = [
        execute_python_turn("observe", _OBSERVE + PARK_PROGRAM),
        execute_python_turn("observe", _OBSERVE + PARK_PROGRAM),
    ]
    async with scripted_inference(store_root, monkeypatch, turns):
        app = create_test_http_app(store_root)
        async with app.router.lifespan_context(app):
            state = host_server_state(app)
            transport = httpx.ASGITransport(app=app)
            async with Client.connect(
                "http://perdura.test", transport=transport, token=http_app_token(app)
            ) as client:
                first = await _open_and_park(client, state, decoy, "spare:first")
                # The first launch started a spare for the next one.
                with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    while not _spare_processes():
                        await anyio.sleep(0.05)
                spares = set(_spare_processes())
                second = await _open_and_park(client, state, decoy, "spare:second")
                spares.update(_spare_processes())
                fresh = _seen(store_root, first)
                bound = _seen(store_root, second)
    # Every spare this Host started is ended by its stop.
    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        while spares & set(_spare_processes()):
            await anyio.sleep(0.05)
    # A spare is no debt of a clean stop, so the stop records nothing.
    assert not shutdown_debt_path(store_root).exists()
    assert (fresh["spare"], bound["spare"]) == (False, True)
    for seen in (fresh, bound):
        assert seen["sandboxed"] is True
        assert seen["decoy"] == "PermissionError", (fresh, bound)
        assert seen["written"] == "PermissionError", (fresh, bound)
        assert seen["native_written"] is False, (fresh, bound)
        assert seen["native_errno"] == errno.EPERM, (fresh, bound)
        assert seen["tmp"] == seen["tmpdir"]
