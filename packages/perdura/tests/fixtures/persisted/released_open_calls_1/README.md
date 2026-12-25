# Opening calls whose Step a kill cut off

Stores the released Perdura v0.1.4 (`b3077220f66d1c591f11afe37a3d3dac3a27e76a`,
revision 1) left when its Host was killed in a Step that had opened a Context
and ran on. The Step records nothing yet, the call's own `tool.result` states
that it succeeded, and the call itself is open, as v0.1.4 ended it only with
the goal of the opened Context. `identities.json` names the Context that made
the call.

| Store | What the Step had opened |
| --- | --- |
| `opened_workspace` | Personal opened a workspace (`workspace.open`). |
| `opened_helper` | A workspace created a helper Agent (`agents.create`). |

## Capture

The clone of `released_step_work_1/README.md` captured them with the same
module, its Instance root at `/private/var/tmp/perdura-released-ends` and this
test:

```python
_OPENS = {
    "workspace": "ws = await workspace.open('Build a tracker app.')\n",
    "helper": "helper = await agents.create('Look up the ledger.')\n",
}


def _hold_after_an_opening_call(root: Path, connection: Connection, cut: str) -> None:
    async def run(monkeypatch: pytest.MonkeyPatch) -> None:
        turns = (execute_python_turn("Hand it off.", _OPENS[cut] + _UNTIL_RELEASED),)
        async with scripted_inference(root, monkeypatch, turns):
            async with open_lane_host(root) as host:
                if cut == "workspace":
                    parent = await personal_context_id(host)
                    await post_directed_message(host, parent, "Build me a tracker app.")
                else:
                    created = await host.sdk.contexts.create(
                        ContextCreateRequest(
                            goal="Look it up.",
                            spec=ContextCreateSpec(model_id="fake-model", mcp_servers=()),
                        ),
                        idempotency_key=IdempotencyKey("opener"),
                    )
                    parent = str(created.unwrap().context_id)
                with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    while not _marks(root):
                        await anyio.sleep(0.05)
                hold_host_at_cut(connection, parent.encode())

    with pytest.MonkeyPatch.context() as monkeypatch:
        asyncio.run(run(monkeypatch))


@pytest.mark.parametrize("cut", ["workspace", "helper"])
async def test_capture_open(cut: str) -> None:
    store = _store("opened_" + cut)
    parent = (await kill_host_at_cut(_hold_after_an_opening_call, store, cut)).decode()
    _keep(store, "opened_" + cut, context_id=parent)
```

Each store was extracted with WAL checkpointed, `journal_mode=DELETE`, `VACUUM`
and the namespace, shared, resources and python-values directories kept.
