# A workspace a person deleted

A store the released Perdura v0.1.4 (`b3077220f66d1c591f11afe37a3d3dac3a27e76a`,
revision 1) left. The person created the workspaces Ledger and Trip, archived
and deleted Trip, and asked Personal for a tracker, which Personal handed to a
third workspace that waits. The directory keeps only the identities of Trip:
its record has no intent. `identities.json` names the Contexts.

| Store | State |
| --- | --- |
| `deleted_workspace` | One workspace deleted, one kept, one opened by Personal and waiting. |

## Capture

The clone of `released_step_work_1/README.md` captured it with the same module,
its Instance root at `/private/var/tmp/perdura-lived` and this test:

```python
_ENDED = (RunPhase.SUCCEEDED, RunPhase.FAILED, RunPhase.CANCELLED, RunPhase.WAITING)


async def _workspace(host: LaneHost, name: str) -> str:
    created = await host.http.post(
        "/ui-api/v1/contexts",
        json={"name": name},
        headers=headers(f"create-{name}", f"create-{name}"),
    )
    assert created.status_code == 200, created.text
    return str(created.json()["context_id"])


async def _change(host: LaneHost, workspace_id: str, action: str) -> None:
    """Archive, restore or delete a workspace as the Dashboard does."""

    path = f"/ui-api/v1/workspaces/{workspace_id}"
    key = f"{action}-{workspace_id[-12:]}"
    body = {}
    if action != "delete":
        lifecycle = await host.http.get(f"{path}/lifecycle", headers=headers(key, key))
        assert lifecycle.status_code == 200, lifecycle.text
        body = {"expected_revision": lifecycle.json()["revision"]}
    answer = await host.http.post(
        f"{path}:{action}",
        params={"wait_for_archived": "true"} if action == "archive" else {},
        json=body,
        headers=headers(key, key),
    )
    assert answer.status_code == 200, answer.text


async def test_capture_deleted_workspace(monkeypatch: pytest.MonkeyPatch) -> None:
    """A person deleted one workspace; Personal still waits for another."""

    store = _store("deleted_workspace")
    turns = (
        execute_python_turn(
            "Hand it off.", "ws = await workspace.open('Build a tracker.')\nreturn"
        ),
        execute_python_turn("Begin.", "await suspend()"),
    )
    async with scripted_inference(store, monkeypatch, turns) as inference:
        async with open_lane_host(store) as host:
            personal_id = await personal_context_id(host)
            kept = await _workspace(host, "Ledger")
            deleted = await _workspace(host, "Trip")
            await _change(host, deleted, "archive")
            await _change(host, deleted, "delete")
            await post_directed_message(host, personal_id, "Build me a tracker.")
            entries = lambda: host_server_state(  # noqa: E731
                host.app
            ).services.runtime.state.contexts.entries
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                while len(entries()) != 3 or entries()[-1].opened_message_id is None:
                    await anyio.sleep(0.05)
            opened = str(entries()[-1].intent.context_id)
            await _reached(
                host,
                opened,
                lambda state: bool(state.runs)
                and state.runs[-1].phase in _ENDED
                and inference.unserved_turns == 0,
                "the opened workspace waiting",
            )
    _keep(
        store,
        "deleted_workspace",
        personal_id=personal_id,
        kept_id=kept,
        deleted_id=deleted,
        opened_id=opened,
    )
```

Each store was extracted with WAL checkpointed, `journal_mode=DELETE`, `VACUUM`
and the namespace, shared, resources and python-values directories kept.
