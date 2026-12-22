# Step-era work stores

Stores a real Host wrote while it worked in Steps, each stopped in one state,
at producer commit `fa2c075c8245f7ae513059b6fd5f64ddd6d30a53`. The native tests
in `test_old_work_reaches_a_native_inference.py` and
`test_context_receipt_recovery.py` open copies of them on the fixed CodeRun
runtime. `identities.json` names each store's Context and what its capture
noted.

| Store | State the Host left |
| --- | --- |
| `three_steps` | Three Steps added up, failed to open the ledger and reported. |
| `two_steps` | Two Steps added up and reported. |
| `native_then_steps` | A native inference kept a note, then two Steps added up and reported. `native_tail` is the tail that inference left; it carried no Steps. |
| `awaiting_approval` | Killed while a command outside the sandbox awaited approval. |
| `killed_python`, `killed_last` | Killed while a Step's Python ran. `killed_last` was written with no system recovery left; its consumer writes that setting again. |
| `killed_effect` | Killed while a Step's command outside the sandbox ran. |
| `killed_pause`, `killed_cancel` | Killed after a pause or a cancel reached a Step's running code. |
| `stopped_between_steps` | Stopped while a Step ran; the Step finished its first part as the Host stopped. |
| `model_never_answered` | Stopped while the model of a Step had not answered. |
| `work_fact_before_receipt` | Killed after a Step completed a WorkItem, before its receipt was written. `completion` is the completion it proposed. |

## Capture

This code was added at the producer commit to
`test_old_work_reaches_a_native_inference.py`, and its header with
`test_capture_receipt` to `test_context_receipt_recovery.py`, and run with
`just targeted`. Each calls
the module's own Step scenario, unchanged. On import they fix the Instance
root under `/Users/Shared/perdura-step-era`, the Home of the default File
refusals at `/perdura-fixture-home` and the Host principal at
`posix-euid:1000`, so the stores carry no value of the machine that wrote
them.

```python
import json as _json
import os
import shutil as _shutil

import perdura.bootstrap.application_host as _application_host
import perdura.infra.process.host_cli as _host_cli
from perdura.bootstrap.application_host import ShutdownClock as _ShutdownClock

OUT = Path(os.environ["STEP_ERA_CAPTURE_DIR"])
# A fixed root, Home and Host principal, so the stores keep no value of the
# machine that wrote them. Set on import, so a spawned Host worker has them too.
ROOT = Path("/Users/Shared/perdura-step-era")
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


def _store(name: str) -> Path:
    if (ROOT / name).exists():
        _shutil.rmtree(ROOT / name)
    (ROOT / name).mkdir(parents=True)
    return ROOT / name / "instance"


def _keep(store: Path, name: str, **facts: object) -> None:
    target = OUT / name
    if target.exists():
        _shutil.rmtree(target)
    _shutil.copytree(store, target / "instance", symlinks=True)
    (target / "identities.json").write_text(_json.dumps(facts, sort_keys=True, indent=2) + "\n")


async def test_capture_three_steps(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = _store("three_steps")
    context_id = await _work_in_steps(
        store,
        monkeypatch,
        execute_python_turn("Add up.", _SUMS),
        execute_python_turn("Open the ledger.", _FAILS),
        execute_python_turn("Report.", _REPLIES),
    )
    _keep(store, "three_steps", context_id=context_id)


async def test_capture_two_steps(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = _store("two_steps")
    context_id = await _work_in_steps(
        store,
        monkeypatch,
        execute_python_turn("Add up.", _SUMS),
        execute_python_turn("Report.", _REPLIES),
    )
    _keep(store, "two_steps", context_id=context_id)


async def test_capture_native_then_steps(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = _store("native_then_steps")
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    edits = code_tool_turn(
        "Keep a note.",
        "me.context.tail.append({'kind': 'note', 'text': 'The ledger is blue.'})\nNone",
    )
    async with scripted_inference(store, monkeypatch, (edits, "Kept.")):
        async with open_lane_host(store) as host:
            context_id = await permitted_personal_context(host)
            await converse(host, context_id, "Remember the colour.")
            before = await _reached(host, context_id, lambda _: True, "its state")
    assert before.context_sections.head.carried_steps == 0
    await _work_in_steps(
        store,
        monkeypatch,
        execute_python_turn("Add up.", _SUMS),
        execute_python_turn("Report.", _REPLIES),
        context_id=context_id,
    )
    _keep(
        store,
        "native_then_steps",
        context_id=context_id,
        native_tail=[[entry.id, entry.text] for entry in before.context_sections.tail],
    )


async def test_capture_approval(tmp_path: Path) -> None:
    store = _store("awaiting_approval")
    killed = await kill_host_at_cut(_hold_while_approval_waits, store, "approval")
    _keep(store, "awaiting_approval", context_id=killed.decode())


@pytest.mark.parametrize("cut", ["last", "python", "effect", "pause", "cancel"])
async def test_capture_killed(tmp_path: Path, cut: str) -> None:
    store = _store(f"killed_{cut}")
    killed = await kill_host_at_cut(_hold_while_code_runs, store, cut)
    _keep(store, f"killed_{cut}", context_id=killed.decode())


async def test_capture_between_two_steps(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = _store("stopped_between_steps")
    shutdown = _ShutdownClock()

    async def release_on_stop() -> None:
        await shutdown.provider_stop.wait()
        (mark,) = store.rglob("mark")
        mark.with_name("released").touch()

    monkeypatch.delenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", raising=False)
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


async def test_capture_never_answered(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = _store("model_never_answered")
    monkeypatch.delenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", raising=False)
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


async def test_capture_receipt(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", raising=False)
    store = _store("work_fact_before_receipt")
    proposed = _ReceiptCut.model_validate_json(
        await kill_host_at_cut(
            _crash_between_fact_and_receipt, store, "before-receipt"
        )
    )
    _keep(
        store,
        "work_fact_before_receipt",
        context_id=str(proposed.context_id),
        completion=str(proposed.completion),
    )
```

The copy kept each Instance and Context `domain.db`, with the WAL a killed Host
left checkpointed into it as the next opening would, and each Context's
`namespace` and `shared` files. It left out the API token, credentials,
secrets, configuration, caches, Task environments and diagnostics; a consumer
configures its own scripted provider.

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
        rel = db.relative_to(scenario)
        target = out / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        for suffix in ("", "-wal", "-shm"):
            if Path(str(db) + suffix).exists():
                shutil.copy2(str(db) + suffix, str(target) + suffix)
        connection = sqlite3.connect(target)
        connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        assert connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        connection.close()
        for suffix in ("-wal", "-shm"):
            Path(str(target) + suffix).unlink(missing_ok=True)
    for context in sorted((inst / "contexts").iterdir()):
        for part in ("namespace", "shared"):
            if (context / part).exists():
                shutil.copytree(context / part, out / context.relative_to(scenario) / part)
for path in sorted(dst.rglob("*")):
    if path.is_file():
        print(path.relative_to(dst), path.stat().st_size)
```
