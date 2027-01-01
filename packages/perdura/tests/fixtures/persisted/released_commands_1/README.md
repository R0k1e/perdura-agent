# Command subscriptions a released build ran on a timer

Stores the released Perdura v0.1.4 (`b3077220f66d1c591f11afe37a3d3dac3a27e76a`,
revision 1) left with an Agent's timer subscription whose action is `spawn`.
`identities.json` names the Context and, where recorded, the subscription.

| Store | State the Host left |
| --- | --- |
| `live_command` | `timer.every(3.0, max_fires=3)` named `Mark the ledger`, running `bash -c 'echo x >> marks.txt'`; one firing ran, the next time is pending. |
| `used_up_command` | The same command with `max_fires=2`; both firings ran. |
| `cancelled_command` | The same command with `max_fires=20`, cancelled by the Agent (`events.unsubscribe`) after three firings. |
| `pending_command` | The same command with `timer.every(2.0, max_fires=5)`. After the first firing ran the Context was paused; the second firing is selected (`pending_spawn_fire_id`) and not started. |
| `paused_trigger` | `timer.every(1.0, max_fires=20)` whose command exits with its run count; after three failed runs v0.1.4 stored `spawn_hold = "consecutive_failures"`. The timer had counted 15 firings. |

The command's files (`marks.txt`, `runs.txt`) were written to the Context's
workspace, which is not part of the stores. Each Host stopped normally.

## Capture

The clone and module of `released_step_work_1/README.md` (core batch) captured
them, with these tests added to the module:

```python
def _marking(every: float, max_fires: int, then: str = "await suspend()") -> str:
    return (
        "runs = await events.subscribe("
        f"source=events.source.timer.every({every}, max_fires={max_fires}), "
        "action=events.action.spawn(['bash', '-c', 'echo x >> marks.txt']), "
        "name='Mark the ledger')\n" + then
    )


def _command(state: ContextState):
    found = [
        item
        for item in state.events.subscriptions
        if getattr(item.subscription.action, "kind", None) == "spawn"
    ]
    return found[0] if found else None


def _has(check):
    return lambda state: _command(state) is not None and check(state)


def _quiet(state: ContextState) -> bool:
    item = _command(state)
    return (
        item.active_spawn_operation_id is None
        and item.pending_spawn_fire_id is None
        and bool(state.runs)
        and state.runs[-1].phase in _ENDED
    )


async def _capture_command(monkeypatch, name, code, predicate, *, pause_when=None, then=()):
    store = _store(name)
    turns = (
        execute_python_turn("Mark the ledger on a timer.", code),
        *then,
        *(execute_python_turn("Waiting.", "await suspend()"),) * 8,
    )
    async with scripted_inference(store, monkeypatch, turns):
        async with open_lane_host(store) as host:
            created = await host.sdk.contexts.create(
                ContextCreateRequest(
                    goal="Mark the ledger on a timer.",
                    spec=ContextCreateSpec(model_id="fake-model", mcp_servers=()),
                ),
                idempotency_key=IdempotencyKey(name),
            )
            assert isinstance(created, Success), created
            context_id = str(created.unwrap().context_id)
            if pause_when is not None:
                await _reached(host, context_id, _has(pause_when), "the first command to end")
                await _control(host, context_id, "pause")
            state = await _reached(host, context_id, _has(predicate), f"{name} to be reached")
            subscription_id = str(_command(state).subscription.subscription_id)
    _keep(store, name, context_id=context_id, subscription_id=subscription_id)


async def test_capture_live_command(monkeypatch):
    await _capture_command(monkeypatch, "live_command", _marking(3.0, 3),
        lambda state: _command(state).fire_count == 1 and _quiet(state))


async def test_capture_used_up_command(monkeypatch):
    await _capture_command(monkeypatch, "used_up_command", _marking(1.0, 2),
        lambda state: _command(state).fire_count == 2 and _quiet(state))


async def test_capture_cancelled_command(monkeypatch):
    await _capture_command(
        monkeypatch, "cancelled_command", _marking(1.0, 20, "await suspend(timeout=2)"),
        lambda state: _command(state).cancelled and _command(state).fire_count >= 1 and _quiet(state),
        then=(execute_python_turn(
            "Stop it.", "await events.unsubscribe(runs.subscription_id)\nawait suspend()"),),
    )


async def test_capture_pending_command(monkeypatch):
    await _capture_command(
        monkeypatch, "pending_command", _marking(2.0, 5),
        lambda state: _command(state).pending_spawn_fire_id is not None
        and _command(state).active_spawn_operation_id is None,
        pause_when=lambda state: _command(state).fire_count == 1 and _quiet(state),
    )
```

`paused_trigger` is the store of `test_capture_paused_trigger`:

```python
_FAILS_THRICE = (
    "runs = await events.subscribe(source=events.source.timer.every(1.0, max_fires=20), "
    "action=events.action.spawn(['bash', '-c', "
    "'n=$(( $(cat runs.txt 2>/dev/null || echo 0) + 1 )); echo $n > runs.txt; exit $n']))\n"
    "await suspend()"
)
```

with the Task waiting (`await suspend()`) until a subscription had `spawn_hold`.
Each store was extracted with WAL checkpointed, `journal_mode=DELETE`, `VACUUM`
and the namespace, shared, resources and python-values directories kept.
