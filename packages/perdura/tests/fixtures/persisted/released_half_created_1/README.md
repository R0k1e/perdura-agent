# Agents a released build had half created

Stores the released Perdura v0.1.4 (`b3077220f66d1c591f11afe37a3d3dac3a27e76a`,
revision 1) left when it was killed while a workspace created an Agent. The
Instance had recorded the creation. `identities.json` names Personal and the
workspace.

| Store | State the Host left |
| --- | --- |
| `stored` | The Agent's store was made, and held nothing of its opening. |
| `opened` | The Agent was opened, and the Instance did not acknowledge it yet. |

They are kept apart from `released_step_work_1`, whose readers expect of each
store that it did work.

## Capture

The clone of `released_step_work_1/README.md` captured them with the same
module and these additions, and its script compacted them:

```python
import perdura.infra.runtime.context_supervisor as _context_supervisor
from helpers.conversation_runs import permitted_workspace_context
from perdura.infra.runtime.context_provisioning import LocalContextProvisioning


def _hold_while_creating(root: Path, connection: Connection, cut: str) -> None:
    async def run(monkeypatch: pytest.MonkeyPatch) -> None:
        turns = (execute_python_turn("Create a helper.", "helper = await agents.create('Keep the log')\nreturn"),)
        async with scripted_inference(root, monkeypatch, turns):
            async with open_lane_host(root) as host:
                personal_id = await personal_context_id(host)
                workspace_id = await permitted_workspace_context(host)

                def held(*_arguments, **_named):
                    hold_host_at_cut(connection, _json.dumps([personal_id, workspace_id]).encode())

                owner, name = {
                    "stored": (_context_supervisor, "make_directories"),
                    "opened": (LocalContextProvisioning, "acknowledge"),
                }[cut]
                monkeypatch.setattr(owner, name, held)
                await post_directed_message(host, workspace_id, "Create the helper.")
                await anyio.sleep_forever()

    with pytest.MonkeyPatch.context() as monkeypatch:
        asyncio.run(run(monkeypatch))


@pytest.mark.parametrize("cut", ["stored", "opened"])
async def test_capture_half_created(cut: str) -> None:
    name = f"half_created_{cut}"
    store = _store(name)
    personal_id, workspace_id = _json.loads(
        await kill_host_at_cut(_hold_while_creating, store, cut)
    )
    _keep(store, name, personal_id=personal_id, workspace_id=workspace_id)
```
