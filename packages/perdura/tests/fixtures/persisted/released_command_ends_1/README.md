# Command ends a released build had given to no Run

Stores the released Perdura v0.1.4 (`b3077220f66d1c591f11afe37a3d3dac3a27e76a`,
revision 1) left with the end of a command an Agent's timer subscription ran,
and no Run to read it. The subscription is `timer.every(1.0, max_fires=1)`
named `Check the ledger`, whose `spawn` action exits with 3.
`identities.json` names the Context.

| Store | State the Host left | What v0.1.4 does with it |
| --- | --- | --- |
| `ended_before_its_run` | Killed after the command ended and before the Run it starts was admitted. | Starts a Run at the next start, which reads the end. |
| `ended_while_paused` | The Context was paused once the command was selected, and v0.1.4 ended it without launching it. The Host stopped normally. | Starts nothing until the Context is resumed; then a Run reads the end. |
| `ended_for_a_failed_run` | Killed while the Run that was given the end was busy. v0.1.4 started again, failed that Run and took the end back, then stopped normally. | Starts nothing; the Run the next message starts is given the end. |

The third column was observed by starting v0.1.4 again on a copy of each store
and, for the last, posting a message.

## Capture

The clone of `released_step_work_1/README.md` captured them with the same
module, its Instance root at `/private/var/tmp/perdura-released-ends` and these
tests:

```python
from perdura.app.context_conversation_dispatch import ContextConversationDispatcher as _Dispatch


def _watching(command: str, then: str = "await suspend()") -> str:
    return (
        "runs = await events.subscribe("
        "source=events.source.timer.every(1.0, max_fires=1), "
        f"action=events.action.spawn(['bash', '-c', {command!r}]), "
        "name='Check the ledger')\n" + then
    )


def _command(state: ContextState):
    found = [
        item
        for item in state.events.subscriptions
        if getattr(item.subscription.action, "kind", None) == "spawn"
    ]
    return found[0] if found else None


def _end(state: ContextState):
    """The input the end of the command left, if it ended."""

    for item in state.conversation_inputs:
        if state.inbox.frame(item.message_id).payload.get("spawn_notice"):
            return item
    return None


async def _watched_context(host: LaneHost) -> str:
    created = await host.sdk.contexts.create(
        ContextCreateRequest(
            goal="Check the ledger on a timer.",
            spec=ContextCreateSpec(model_id="fake-model", mcp_servers=()),
        ),
        idempotency_key=IdempotencyKey("command-end"),
    )
    assert isinstance(created, Success), created
    return str(created.unwrap().context_id)


async def test_capture_ended_while_paused(monkeypatch: pytest.MonkeyPatch) -> None:
    store = _store("ended_while_paused")
    turn = execute_python_turn("Check it.", _watching("sleep 3; echo gone >&2; exit 3"))
    async with scripted_inference(store, monkeypatch, (turn,)):
        async with open_lane_host(store) as host:
            context_id = await _watched_context(host)
            await _reached(
                host,
                context_id,
                lambda state: _command(state) is not None
                and _command(state).active_spawn_operation_id is not None,
                "the command to run",
            )
            await _control(host, context_id, "pause")
            state = await _reached(
                host, context_id, lambda state: _end(state) is not None, "its end"
            )
            assert _end(state).assigned_run_id is None
    _keep(store, "ended_while_paused", context_id=context_id)


def _hold_before_the_run(root: Path, connection: Connection, cut: str) -> None:
    async def run(monkeypatch: pytest.MonkeyPatch) -> None:
        admit = _Dispatch._admit_wake

        async def held(self, state, message_id, *args, **kwargs):
            item = _end(state)
            if item is not None and item.message_id == message_id:
                assert item.assigned_run_id is None
                hold_host_at_cut(connection, str(state.record.context_id).encode())
            return await admit(self, state, message_id, *args, **kwargs)

        monkeypatch.setattr(_Dispatch, "_admit_wake", held)
        turn = execute_python_turn("Check it.", _watching("echo gone >&2; exit 3"))
        async with scripted_inference(root, monkeypatch, (turn,)):
            async with open_lane_host(root) as host:
                context_id = await _watched_context(host)
                await _reached(host, context_id, lambda state: False, "the cut")

    with pytest.MonkeyPatch.context() as monkeypatch:
        asyncio.run(run(monkeypatch))


async def test_capture_ended_before_its_run() -> None:
    store = _store("ended_before_its_run")
    killed = await kill_host_at_cut(_hold_before_the_run, store, "end")
    _keep(store, "ended_before_its_run", context_id=killed.decode())


def _hold_while_the_run_is_busy(root: Path, connection: Connection, cut: str) -> None:
    del cut

    async def run(monkeypatch: pytest.MonkeyPatch) -> None:
        write_runtime_overlay(
            root, {"step_execution": {"max_system_recovery_restarts": 0}}
        )
        turn = execute_python_turn(
            "Check it.", _watching("echo gone >&2; exit 3", _UNTIL_RELEASED)
        )
        async with scripted_inference(root, monkeypatch, (turn,)):
            async with open_lane_host(root) as host:
                context_id = await _watched_context(host)
                state = await _reached(
                    host, context_id, lambda state: _end(state) is not None, "its end"
                )
                assert _end(state).assigned_run_id == state.runs[-1].invocation.run_id
                hold_host_at_cut(connection, context_id.encode())

    with pytest.MonkeyPatch.context() as monkeypatch:
        asyncio.run(run(monkeypatch))


async def test_capture_ended_for_a_failed_run(monkeypatch: pytest.MonkeyPatch) -> None:
    store = _store("ended_for_a_failed_run")
    killed = await kill_host_at_cut(_hold_while_the_run_is_busy, store, "busy")
    context_id = killed.decode()
    async with scripted_inference(store, monkeypatch, ()) as inference:
        async with open_lane_host(store) as host:
            state = await _reached(
                host,
                context_id,
                lambda state: state.runs[-1].phase is RunPhase.FAILED,
                "the killed Run to fail",
            )
            assert _end(state).assigned_run_id is None
        assert inference.request_count == 0
    _keep(store, "ended_for_a_failed_run", context_id=context_id)
```

Each store was extracted with WAL checkpointed, `journal_mode=DELETE`, `VACUUM`
and the namespace, shared, resources and python-values directories kept.
