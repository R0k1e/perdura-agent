# Stores a released build wrote

Stores the released Perdura v0.1.4 (`b3077220f66d1c591f11afe37a3d3dac3a27e76a`,
the format every release wrote, revision 1) left, each stopped in one state
while it worked in Runs and Steps. They are the source the one-step upgrade to
the current revision reads. `identities.json` names each store's Contexts.

| Store | State the Host left |
| --- | --- |
| `three_steps` | Three Steps added up, failed to open the ledger and reported. |
| `awaiting_approval` | Killed while a command outside the sandbox awaited approval. |
| `killed_python` | Killed while a Step's Python ran. |
| `killed_effect` | Killed while a Step's command outside the sandbox ran. |
| `killed_pause`, `killed_cancel` | Killed after a pause or a cancel reached a Step's running code. |
| `model_never_answered` | Stopped while the model of a Step had not answered. |
| `delegated` | Personal opened a workspace, the workspace returned, and Personal read its outcome. |
| `killed_last` | Killed while a Step's Python ran, with no restart left for its Run. |
| `two_steps` | Two Steps of one Run ended, the second after the first's output. |
| `stopped_between_steps` | Stopped after one Step ended and before the next began. |
| `work_fact_before_receipt` | Stopped after a WorkItem fact committed and before its receipt did. |

## Capture

A clone at the release tag added this module as
`packages/perdura/tests/integration/runtime/test_capture_released_stores.py`
and ran it with `RELEASED_CAPTURE_DIR=<directory> just targeted <module>`. On
import it fixes the Instance root under `/private/var/tmp/perdura-released`,
the Home of the default File refusals at `/perdura-fixture-home` and the Host
principal at `posix-euid:1000`, so the stores carry no value of the machine
that wrote them.

```python
"""Capture stores a released (v0.1.4) Host writes, each stopped in one state."""

from __future__ import annotations

import asyncio
import json as _json
import os
import shutil as _shutil
from collections.abc import Callable
from multiprocessing.connection import Connection
from pathlib import Path

import anyio
import perdura.bootstrap.application_host as _application_host
import perdura.infra.process.host_cli as _host_cli
import pytest
from helpers.conversation_runs import (
    converse,
    permitted_personal_context,
    personal_context_id,
    post_directed_message,
)
from helpers.host_context_observation import wait_for_context_state
from helpers.host_crash import hold_host_at_cut, kill_host_at_cut
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, headers, open_lane_host
from helpers.queued_inference import execute_python_turn, scripted_inference
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.sandbox_killing_inference import write_runtime_overlay
import perdura.infra.persistence.message_log.sqlite as sqlite_adapter
from helpers.recorded_run import run_and_record
from perdura.abi.execution.run_phase import RunPhase
from perdura.bootstrap.application_host import ShutdownClock as _ShutdownClock
from perdura.primitive.identities import MessageId
from pydantic import BaseModel, ConfigDict
from perdura.kernel.context.state import ContextState
from perdura.primitive.identities import ContextId

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.execution")]

OUT = Path(os.environ.get("RELEASED_CAPTURE_DIR", "/nonexistent"))
ROOT = Path("/private/var/tmp/perdura-released")
_refusals = _application_host.default_file_refusals
_application_host.default_file_refusals = lambda *, host_home: _refusals(
    host_home=Path("/perdura-fixture-home")
)
_environment = _host_cli.HostCliExecutor.execution_environment


def _neutral_environment(self, *, instance_id, context_id):
    return _environment(
        self, instance_id=instance_id, context_id=context_id
    ).model_copy(update={"principal_identity": "posix-euid:1000"})


_host_cli.HostCliExecutor.execution_environment = _neutral_environment

_SUMS = "total = 6 * 7\nprint('the total is', total)"
_FAILS = "raise ValueError('the ledger is locked')"
_REPLIES = 'await me.dashboard.send("Reported.")\nreturn'
_LONG = (
    "from pathlib import Path\n"
    "with (Path(me.agentdir) / 'mark').open('a') as mark:\n"
    "    mark.write('x')\n"
    "import asyncio\n"
    "await asyncio.sleep(900)"
)
_EFFECT = (
    "from pathlib import Path\n"
    "mark = Path(me.agentdir) / 'mark'\n"
    "ran = shell.external(['/bin/sh', '-c', f'printf x >> \"{mark}\"; sleep 900'], "
    "justification='Mark the ledger.')\n"
    "print((await ran)['stdout'])"
)
_UNTIL_RELEASED = (
    "from pathlib import Path\n"
    "(Path(me.agentdir) / 'mark').write_text('x')\n"
    "while not (Path(me.agentdir) / 'released').exists():\n"
    "    pass\n"
    "print('the first part is done')"
)
_CUTS = {
    "python": _LONG,
    "last": _LONG,
    "effect": _EFFECT,
    "pause": _LONG,
    "cancel": _LONG,
}


def _store(name: str) -> Path:
    if (ROOT / name).exists():
        _shutil.rmtree(ROOT / name)
    (ROOT / name).mkdir(parents=True)
    return ROOT / name / "instance"


def _keep(store: Path, name: str, **facts: object) -> None:
    target = OUT / name
    if target.exists():
        _shutil.rmtree(target)
    _shutil.copytree(
        store,
        target / "instance",
        symlinks=True,
        ignore=_shutil.ignore_patterns("*.lock", "*.lock.*", "cache", "runtime", "logs"),
    )
    (target / "identities.json").write_text(
        _json.dumps(facts, sort_keys=True, indent=2) + "\n"
    )


def _marks(store: Path) -> str:
    return "".join(path.read_text() for path in store.rglob("mark"))


async def _reached(
    host: LaneHost, context_id: str, predicate: Callable[[ContextState], bool], what: str
) -> ContextState:
    runtime = host_server_state(host.app).services.runtime
    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        await runtime.snapshot(ContextId(context_id))
    return await wait_for_context_state(
        host_server_state(host.app),
        context_id=context_id,
        predicate=predicate,
        what=what,
    )


async def _allow_host_commands(host: LaneHost) -> None:
    allowed = await host.http.patch(
        "/ui-api/v1/settings/instance",
        json={
            "execution": {"always_allow": [{"kind": "shell-external", "target": "*"}]}
        },
        headers=headers("allow-host-commands", "allow-host-commands"),
    )
    assert allowed.status_code == 200, allowed.text


async def _control(host: LaneHost, context_id: str, action: str) -> None:
    answer = await host.http.post(
        f"/ui-api/v1/contexts/{context_id}:{action}",
        json={"expected_revision": 0},
        headers=headers(action, action),
    )
    assert answer.status_code == 200, answer.text


async def test_capture_three_steps(monkeypatch: pytest.MonkeyPatch) -> None:
    store = _store("three_steps")
    turns = (
        execute_python_turn("Add up.", _SUMS),
        execute_python_turn("Open the ledger.", _FAILS),
        execute_python_turn("Report.", _REPLIES),
    )
    async with scripted_inference(store, monkeypatch, turns):
        async with open_lane_host(store) as host:
            context_id = await permitted_personal_context(host)
            await converse(host, context_id, "Add up the ledger.")
    _keep(store, "three_steps", context_id=context_id)


def _hold_while_code_runs(root: Path, connection: Connection, cut: str) -> None:
    async def run(monkeypatch: pytest.MonkeyPatch) -> None:
        turn = execute_python_turn("Long work.", _CUTS[cut])
        if cut == "last":
            write_runtime_overlay(
                root, {"step_execution": {"max_system_recovery_restarts": 0}}
            )
        async with scripted_inference(root, monkeypatch, (turn,)):
            async with open_lane_host(root) as host:
                await _allow_host_commands(host)
                context_id = await permitted_personal_context(host)
                await post_directed_message(host, context_id, "Add up the ledger.")
                with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    while not _marks(root):
                        await anyio.sleep(0.05)
                if cut in {"pause", "cancel"}:
                    await _control(host, context_id, cut)
                    await _reached(
                        host,
                        context_id,
                        lambda state: state.runs[0].phase is not RunPhase.RUNNING,
                        "the control to reach the Run",
                    )
                hold_host_at_cut(connection, context_id.encode())

    with pytest.MonkeyPatch.context() as monkeypatch:
        asyncio.run(run(monkeypatch))


def _hold_while_approval_waits(root: Path, connection: Connection, cut: str) -> None:
    del cut

    async def run(monkeypatch: pytest.MonkeyPatch) -> None:
        turn = execute_python_turn("Mark.", _EFFECT)
        async with scripted_inference(root, monkeypatch, (turn,)):
            async with open_lane_host(root) as host:
                context_id = await personal_context_id(host)
                await post_directed_message(host, context_id, "Add up the ledger.")
                await _reached(
                    host,
                    context_id,
                    lambda state: any(
                        operation.authorization is not None
                        for operation in state.current_operations.operations
                    ),
                    "the command to await its approval",
                )
                hold_host_at_cut(connection, context_id.encode())

    with pytest.MonkeyPatch.context() as monkeypatch:
        asyncio.run(run(monkeypatch))


@pytest.mark.parametrize("cut", ["python", "last", "effect", "pause", "cancel"])
async def test_capture_killed(cut: str) -> None:
    name = f"killed_{cut}"
    store = _store(name)
    context_id = (await kill_host_at_cut(_hold_while_code_runs, store, cut)).decode()
    _keep(store, name, context_id=context_id)


async def test_capture_awaiting_approval() -> None:
    store = _store("awaiting_approval")
    killed = await kill_host_at_cut(_hold_while_approval_waits, store, "approval")
    _keep(store, "awaiting_approval", context_id=killed.decode())


_HAND_OFF = execute_python_turn(
    "Hand the app to a workspace.",
    "ws = await workspace.open('Build the tiny tracker app.')\nreturn",
)
_WORKSPACE_RETURNS = execute_python_turn("The app is built.", "return")
_PERSONAL_READS = execute_python_turn(
    "The workspace returned; read it.", "outcome = await ws.result()\nreturn"
)
_ENDED = (RunPhase.SUCCEEDED, RunPhase.FAILED, RunPhase.CANCELLED, RunPhase.WAITING)


async def test_capture_delegated(monkeypatch: pytest.MonkeyPatch) -> None:
    store = _store("delegated")
    turns = (_HAND_OFF, _WORKSPACE_RETURNS, _PERSONAL_READS)
    async with scripted_inference(store, monkeypatch, turns) as inference:
        async with open_lane_host(store) as host:
            state = host_server_state(host.app)
            personal_id = await personal_context_id(host)
            await post_directed_message(host, personal_id, "Build me a tracker app.")
            await wait_for_context_state(
                state,
                context_id=personal_id,
                predicate=lambda current: len(current.runs) == 2
                and current.runs[-1].phase in _ENDED
                and inference.unserved_turns == 0,
                what="Personal reading the workspace's outcome",
            )
            workspace_ids = [
                str(entry.intent.context_id)
                for entry in state.services.runtime.state.contexts.entries
                if entry.intent.parent_context_id == ContextId(personal_id)
            ]
    _keep(store, "delegated", personal_id=personal_id, workspace_ids=workspace_ids)


async def test_capture_model_never_answered(monkeypatch: pytest.MonkeyPatch) -> None:
    store = _store("model_never_answered")
    async with scripted_inference(store, monkeypatch, ("Never read.",)) as inference:
        inference.hold_first_response()
        async with open_lane_host(store) as host:
            context_id = await permitted_personal_context(host)
            await post_directed_message(host, context_id, "Add up the ledger.")
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                while not inference.received_payloads:
                    await anyio.sleep(0.01)
        inference.release_first_response()
    _keep(store, "model_never_answered", context_id=context_id)


async def test_capture_two_steps(monkeypatch: pytest.MonkeyPatch) -> None:
    store = _store("two_steps")
    turns = (
        execute_python_turn("Add up.", _SUMS),
        execute_python_turn("Report.", _REPLIES),
    )
    async with scripted_inference(store, monkeypatch, turns):
        async with open_lane_host(store) as host:
            context_id = await permitted_personal_context(host)
            await converse(host, context_id, "Add up the ledger.")
    _keep(store, "two_steps", context_id=context_id)


async def test_capture_stopped_between_steps(monkeypatch: pytest.MonkeyPatch) -> None:
    store = _store("stopped_between_steps")
    shutdown = _ShutdownClock()

    async def release_on_stop() -> None:
        await shutdown.provider_stop.wait()
        (mark,) = store.rglob("mark")
        mark.with_name("released").touch()

    turn = execute_python_turn("First part.", _UNTIL_RELEASED)
    async with scripted_inference(store, monkeypatch, (turn,)):
        async with anyio.create_task_group() as stopping:
            async with open_lane_host(store, shutdown_clock=shutdown) as host:
                context_id = await permitted_personal_context(host)
                await post_directed_message(host, context_id, "Add up the ledger.")
                with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    while not _marks(store):
                        await anyio.sleep(0.05)
                stopping.start_soon(release_on_stop)
    _keep(store, "stopped_between_steps", context_id=context_id)


class _ReceiptCut(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    context_id: ContextId
    completion: MessageId


def _crash_between_fact_and_receipt(
    root: Path, connection: Connection, cut: str
) -> None:
    if cut != "before-receipt":
        raise ValueError("Unexpected receipt cut")
    write = sqlite_adapter.write_receipt_work_on

    def write_at_cut(database, position, history) -> None:
        completed = next(
            (item for item in history.items if item.terminal_at is not None), None
        )
        if completed is not None:
            owner = database.execute("SELECT owner_id FROM actor_state_root").fetchone()
            hold_host_at_cut(
                connection,
                _ReceiptCut(
                    context_id=ContextId(owner[0]),
                    completion=completed.activity[-1],
                )
                .model_dump_json()
                .encode(),
            )
        write(database, position, history)

    async def run() -> None:
        with pytest.MonkeyPatch.context() as monkeypatch:
            monkeypatch.setattr(sqlite_adapter, "write_receipt_work_on", write_at_cut)
            await run_and_record(
                root,
                monkeypatch,
                (
                    execute_python_turn(
                        "Complete the receipt exercise.",
                        'item = await work.create("Atomic receipt", done_when="The item is completed.")\n'
                        "await item.start()\nawait item.complete()\nreturn True",
                    ),
                ),
                task="Keep the Work completion with its receipt",
            )
        raise AssertionError("Work completion missed the transaction cut")

    asyncio.run(run())


async def test_capture_work_fact_before_receipt() -> None:
    store = _store("work_fact_before_receipt")
    proposed = _ReceiptCut.model_validate_json(
        await kill_host_at_cut(_crash_between_fact_and_receipt, store, "before-receipt")
    )
    _keep(
        store,
        "work_fact_before_receipt",
        context_id=str(proposed.context_id),
        completion=str(proposed.completion),
    )


async def test_capture_killed_last() -> None:
    await test_capture_killed("last")
```

The copy kept each Instance and Context `domain.db`, with the WAL a killed Host
left checkpointed into it as the next opening would, and each Context's
`namespace`, `shared`, `resources` and `python-values` files. It left out the
API token, credentials, secrets, configuration, traces, caches, Task
environments and diagnostics; a consumer configures its own scripted provider.

```python
import json, shutil, sqlite3, sys
from pathlib import Path
src = Path(sys.argv[1]); dst = Path(sys.argv[2])
if dst.exists():
    shutil.rmtree(dst)
for scenario in sorted(p for p in src.iterdir() if p.is_dir()):
    out = dst / scenario.name
    out.mkdir(parents=True)
    shutil.copy2(scenario / "identities.json", out / "identities.json")
    inst = scenario / "instance"
    dbs = [inst / "_instance/db/domain.db", *sorted((inst / "contexts").glob("*/domain.db"))]
    for db in dbs:
        target = out / db.relative_to(scenario)
        target.parent.mkdir(parents=True, exist_ok=True)
        for suffix in ("", "-wal", "-shm"):
            if Path(str(db) + suffix).exists():
                shutil.copy2(str(db) + suffix, str(target) + suffix)
        connection = sqlite3.connect(target)
        connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        connection.execute("PRAGMA journal_mode=DELETE")
        assert connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 1
        connection.close()
        for suffix in ("-wal", "-shm"):
            Path(str(target) + suffix).unlink(missing_ok=True)
    for context in sorted((inst / "contexts").iterdir()):
        for part in ("namespace", "shared", "resources", "python-values"):
            if (context / part).exists():
                shutil.copytree(context / part, out / context.relative_to(scenario) / part)
for path in sorted(dst.rglob("*")):
    if path.is_file():
        print(path.relative_to(dst), path.stat().st_size)
```
