"""An Agent lists and copies the files an Agent it opened delivered.

The work need not be its own: here a person asks the workspace directly, so no
delegation carries the file to Personal. The workspace changes and deletes its
own file afterwards, and Personal still reads what was delivered. The second
store is one the released v0.1.4 wrote, whose workspaces delivered before the
upgrade.
"""

import json
import shutil
from ast import literal_eval
from pathlib import Path

import anyio
import pytest
from helpers.context_view import view_context
from helpers.conversation_runs import (
    converse,
    permitted_workspace_context,
    personal_context_id,
)
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, open_lane_host
from helpers.queued_inference import (
    QueuedInferenceServer,
    configure_local_provider,
    execute_python_turn,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.kernel.context.code_run_state import CodeRunOutcome
from perdura.primitive.identities import ContextId

pytestmark = pytest.mark.anyio

_RELEASED = (
    Path(__file__).parents[2] / "fixtures/persisted/released_step_work_1/children_told"
)
_BODY = "Delivered for the person\n"
_WORKSPACE_DELIVERS = f"""path = me.agentdir / "report.txt"
path.write_text({_BODY!r})
item = await work.create("Write the report", done_when="It is delivered")
await item.complete(files=[path])
path.write_text("changed afterwards")
path.unlink()"""
# The workspace did not open itself, so its own Handle answers neither call.
_WORKSPACE_IS_REFUSED = """refused = []
for ask in (lambda: space.deliveries(), lambda: space.fetch("result:any")):
    try:
        await ask()
        refused.append("answered")
    except Exception as error:
        refused.append(str(error))
refused"""
_PERSONAL_COPIES = """from pathlib import Path
(space,) = await workspace.list()
(row,) = await space.deliveries()
first = await space.fetch(row)
named = await space.fetch(row["id"], to=me.agentdir / "kept" / "copy.txt")
again = await space.fetch(row["id"])
(row["name"], row["kind"], row["size"], Path(first).read_text(),
 Path(named).read_text(), Path(first).parent == me.agentdir / "downloads",
 Path(named) == me.agentdir / "kept" / "copy.txt", again != first)"""
_PERSONAL_READS_RELEASED = """from pathlib import Path
found = []
for space in await workspace.list(include_archived=True):
    for row in await space.deliveries():
        found.append((str(space.context_id), row["name"], len(Path(await space.fetch(row)).read_bytes()) == row["size"]))
sorted(found)"""


async def _value(
    host: LaneHost,
    inference: QueuedInferenceServer,
    context_id: str,
    ask: str,
    code: str,
) -> str:
    """What the Agent's code gave when the person asked for it."""

    inference.answer_when(ask, execute_python_turn("Run it.", code))
    await converse(host, context_id, ask)
    state = await view_context(
        host_server_state(host.app).services.runtime, ContextId(context_id)
    )
    run = state.code_run_ends[-1]
    assert run.outcome is CodeRunOutcome.SUCCEEDED, run.traceback
    return run.value_excerpt or ""


async def test_personal_copies_a_file_of_work_a_person_gave_its_workspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with QueuedInferenceServer(("Noted.",) * 12) as inference:
        await configure_local_provider(tmp_path, inference.port, monkeypatch)
        async with open_lane_host(tmp_path) as host:
            workspace_id = await permitted_workspace_context(host)
            personal_id = await personal_context_id(host)
            await _value(
                host, inference, workspace_id, "report-please", _WORKSPACE_DELIVERS
            )
            refused = await _value(
                host,
                inference,
                workspace_id,
                "list-your-own",
                f"space = me.get({workspace_id!r})\n{_WORKSPACE_IS_REFUSED}",
            )
            copied = await _value(
                host, inference, personal_id, "copy-please", _PERSONAL_COPIES
            )
    assert (
        literal_eval(refused)
        == ["Only the Agent that opened a workspace reads what it delivered"] * 2
    )
    assert literal_eval(copied) == (
        "report.txt",
        "result",
        len(_BODY),
        _BODY,
        _BODY,
        True,
        True,
        True,
    )


async def test_what_a_released_workspace_delivered_is_copied_after_the_upgrade(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "instance"
    shutil.copytree(_RELEASED / "instance", root)
    identities = json.loads((_RELEASED / "identities.json").read_text())
    with QueuedInferenceServer(("Noted.",) * 12) as inference:
        await configure_local_provider(root, inference.port, monkeypatch)
        async with open_lane_host(root) as host:
            runtime = host_server_state(host.app).services.runtime
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await view_context(runtime, ContextId(identities["personal_id"]))
            found = await _value(
                host,
                inference,
                identities["personal_id"],
                "read-them-all",
                _PERSONAL_READS_RELEASED,
            )
    assert literal_eval(found) == sorted(
        (workspace_id, "tracker.html", True)
        for workspace_id in identities["workspace_ids"]
    )
