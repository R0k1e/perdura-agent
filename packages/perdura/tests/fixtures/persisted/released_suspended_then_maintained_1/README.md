# Suspended Agents whose history v0.1.4 maintained meanwhile

One store the released Perdura v0.1.4 (`b3077220f66d1c591f11afe37a3d3dac3a27e76a`,
revision 1) wrote, packed as `instance.tar.xz`. `identities.json` names the
Contexts.

| Context | What happened in it |
| --- | --- |
| `asleep_id` | Its Agent suspended itself for five days, and v0.1.4 ran its Maintenance; the time is still to come. |
| `busy_id` | Its Agent suspended itself for five days, took a turn for a message and suspended itself without a time; then the Maintenance ran. |
| `missed_id` | Its Agent suspended itself for 45 seconds and the Maintenance ran; the time then passed, and v0.1.4 did not wake it. |

## Capture

A clone of v0.1.4 at `/private/var/tmp/perdura-v014` captured it with the module
of `released_step_work_1/README.md` (its imports, `_store`, `_keep` and
`_reached`), with `ROOT` at `/private/var/tmp/perdura-lived` and the code below.
The databases were then checkpointed and vacuumed, and packed with the files the
upgrade reads.

```python
async def _agent(host: LaneHost, inference, name: str, goal: str, code: str) -> str:
    inference.enqueue_response(execute_python_turn(f"{name}.", code))
    created = await host.sdk.contexts.create(
        ContextCreateRequest(
            goal=goal, spec=ContextCreateSpec(model_id="fake-model", mcp_servers=())
        ),
        idempotency_key=IdempotencyKey(f"slept-{hashlib.sha256(goal.encode()).hexdigest()[:8]}"),
    )
    assert isinstance(created, Success), created
    context_id = str(created.unwrap().context_id)
    await _reached(
        host,
        context_id,
        lambda state: bool(state.runs) and state.runs[-1].phase is RunPhase.WAITING,
        f"{name} waiting",
    )
    return context_id


async def _maintain(host: LaneHost, inference, context_id: str) -> None:
    """Let the Maintenance of an idle Context run, as an hour later."""

    from time import time

    runtime = host_server_state(host.app).services.runtime
    inference.enqueue_response(execute_python_turn("Nothing to shorten.", "maintained = True"))
    await runtime.conversations.reconcile_idle_maintenance(
        ContextId(context_id), OccurredAt(time() + 3600), lambda *_: True
    )
    await _reached(
        host,
        context_id,
        lambda state: str(state.steps[-1].mode) == "maintenance"
        and state.runs[-1].phase is RunPhase.SUCCEEDED,
        "the Maintenance to end",
    )


async def test_capture_suspended_then_maintained(monkeypatch: pytest.MonkeyPatch) -> None:
    """Agents that suspended themselves, and the Maintenance v0.1.4 ran meanwhile."""

    store = _store("suspended_then_maintained")
    async with scripted_inference(store, monkeypatch, ()) as inference:
        async with open_lane_host(store) as host:
            asleep = await _agent(
                host,
                inference,
                "I look at the weather again in five days",
                "Look at the weather in five days.",
                "await suspend(timeout=432000.0)",
            )
            await _maintain(host, inference, asleep)
            busy = await _agent(
                host,
                inference,
                "I rest until the parcel is here",
                "Take in the parcel.",
                "await suspend(timeout=432000.0)",
            )
            inference.enqueue_response(
                execute_python_turn("Read the message.", "await suspend()")
            )
            await post_directed_message(host, busy, "The parcel is here already.")
            await _reached(
                host,
                busy,
                lambda state: len(state.steps) == 2
                and state.runs[-1].phase is RunPhase.WAITING,
                "the busy Agent waiting again",
            )
            await _maintain(host, inference, busy)
            missed = await _agent(
                host,
                inference,
                "I ask for the answer again in a minute",
                "Ask for the answer again in a minute.",
                "await suspend(timeout=45.0)",
            )
            await _maintain(host, inference, missed)
            await _reached(
                host,
                missed,
                lambda state: all(
                    schedule.phase.value == "fired"
                    for schedule in state.schedules.schedules
                ),
                "the time to pass",
            )
            await anyio.sleep(5)
    _keep(
        store,
        "suspended_then_maintained",
        asleep_id=asleep,
        busy_id=busy,
        missed_id=missed,
    )
```
