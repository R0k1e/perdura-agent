"""An Agent reads what an Agent it opened can use, and what a subscription ran.

A workspace watches a folder with a function. Its subscription Handle lists what
the function did for each file; Personal reads which Plugins the workspace has
and cancels the watch. The other stores are ones the released v0.1.4 wrote,
whose subscriptions ran commands before the upgrade.
"""

import json
import shutil
from ast import literal_eval
from pathlib import Path

import pytest
from helpers.context_view import view_context
from helpers.conversation_runs import (
    converse,
    permitted_workspace_context,
    personal_context_id,
)
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, open_lane_host
from helpers.queued_inference import (
    QueuedInferenceServer,
    configure_local_provider,
    execute_python_turn,
)
from perdura.infra.persistence.context.layout import context_workspace_root
from perdura.kernel.context.code_run_state import CodeRunOrigin, CodeRunOutcome
from perdura.primitive.identities import ContextId

pytestmark = pytest.mark.anyio

_RELEASED = Path(__file__).parents[2] / "fixtures/persisted/released_commands_1"
_WATCH = """(me.workspace / "inbox").mkdir(exist_ok=True)

async def file_mail(event):
    if "bad" in event["path"]:
        raise ValueError("no such drawer")
    return "filed"

watch = await events.subscribe(
    events.source.file.watch(["inbox/*.txt"], changes=["created"]), file_mail
)
watch.subscription_id"""
_READ_ITS_RUNS = """listed = await events.list_subscriptions()
(row,) = [item for item in listed if item["origin"] == "agent"]
(instructions,) = [item for item in listed if item["origin"] == "runtime"]
assert instructions["source"]["paths"] == ["AGENTS.md"]
watch = me.get(row["subscription_id"])
page = await watch.history()
newest = await watch.history(limit=1)
older = await watch.history(limit=1, before=newest["next_before"])
cited = await me.history(refs=[older["items"][0]["code_run_id"]])
([(item["status"], item["result"], "no such drawer" in (item["error"] or "")) for item in page["items"]],
 "next_before" in page, newest["items"] + older["items"] == page["items"][::-1],
 cited["items"][0]["code"] == older["items"][0]["code"])"""
_OWN_CAPABILITIES = """own = await me.capabilities()
same = await me.get({context_id!r}).capabilities()
(own == same, sorted(item["name"] for item in own["plugins"]))"""
_REFUSED = """refused = []
for ask in (lambda: me.get({parent!r}).capabilities(),
            lambda: me.get({own!r}).cancel_subscription({watch!r})):
    try:
        await ask()
        refused.append("answered")
    except Exception as error:
        refused.append(type(error).__name__)
refused"""
_PERSONAL_CANCELS = """(space,) = await workspace.list()
names = sorted(item["name"] for item in (await space.capabilities())["plugins"])
(watch,) = (await space.state())["active_subscriptions"]
first = await space.cancel_subscription(watch)
again = await space.cancel_subscription(watch["subscription_id"])
try:
    await space.cancel_subscription("s_unknown")
    unknown = "answered"
except Exception as error:
    unknown = str(error)
(names, first, again, unknown, (await space.state())["active_subscriptions"])"""
_READ_RELEASED_RUNS = """(row,) = [item for item in await events.list_subscriptions() if item["origin"] == "agent"]
page = await me.get(row["subscription_id"]).history()
[(item["status"], item["error"], item["result"]["exit_code"]) for item in page["items"]]"""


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
    asked = {
        run.code_run_id
        for run in state.code_runs
        if run.origin is not CodeRunOrigin.SUBSCRIPTION
    }
    run = [end for end in state.code_run_ends if end.claim.code_run_id in asked][-1]
    assert run.outcome is CodeRunOutcome.SUCCEEDED, run.traceback
    return run.value_excerpt or ""


async def _filed(host: LaneHost, context_id: str, count: int) -> None:
    await wait_for_context_state(
        host_server_state(host.app),
        context_id=context_id,
        predicate=lambda state: (
            sum(
                run.origin is CodeRunOrigin.SUBSCRIPTION and run.settled_at is not None
                for run in state.code_runs
            )
            >= count
        ),
        what=f"{count} files to be filed",
    )


async def test_an_agent_lists_the_runs_of_a_subscription_and_its_parent_cancels_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with QueuedInferenceServer(("Noted.",) * 16) as inference:
        await configure_local_provider(tmp_path, inference.port, monkeypatch)
        async with open_lane_host(tmp_path) as host:
            workspace_id = await permitted_workspace_context(host)
            personal_id = await personal_context_id(host)
            watch = literal_eval(
                await _value(host, inference, workspace_id, "watch-please", _WATCH)
            )
            inbox = context_workspace_root(tmp_path, ContextId(workspace_id)) / "inbox"
            for count, name in enumerate(("good.txt", "bad.txt"), start=1):
                (inbox / name).write_text("arrived")
                await _filed(host, workspace_id, count)
            listed = await _value(
                host, inference, workspace_id, "list-the-runs", _READ_ITS_RUNS
            )
            own = await _value(
                host,
                inference,
                workspace_id,
                "what-can-you-use",
                _OWN_CAPABILITIES.format(context_id=workspace_id),
            )
            refused = await _value(
                host,
                inference,
                workspace_id,
                "ask-for-others",
                _REFUSED.format(parent=personal_id, own=workspace_id, watch=watch),
            )
            cancelled = await _value(
                host, inference, personal_id, "stop-the-watch", _PERSONAL_CANCELS
            )
    assert literal_eval(listed) == (
        [("succeeded", "'filed'", False), ("failed", None, True)],
        False,
        True,
        True,
    )
    same, names = literal_eval(own)
    assert same and names
    assert "answered" not in literal_eval(refused)
    assert literal_eval(cancelled) == (
        names,
        {"subscription_id": watch, "status": "cancelled"},
        {"subscription_id": watch, "status": "already_ended"},
        "This workspace has no subscription 's_unknown'; its state() lists "
        "active_subscriptions",
        [],
    )


@pytest.mark.parametrize(
    ("scenario", "runs"),
    [
        ("used_up_command", [("succeeded", None, 0)] * 2),
        (
            "paused_trigger",
            [("failed", f"The command exited with {code}", code) for code in (1, 2, 3)],
        ),
    ],
)
async def test_the_commands_a_released_subscription_ran_are_listed_after_the_upgrade(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    scenario: str,
    runs: list[tuple[str, str | None, int]],
) -> None:
    root = tmp_path / "instance"
    shutil.copytree(_RELEASED / scenario / "instance", root)
    identities = json.loads((_RELEASED / scenario / "identities.json").read_text())
    with QueuedInferenceServer(("Noted.",) * 8) as inference:
        await configure_local_provider(root, inference.port, monkeypatch)
        async with open_lane_host(root) as host:
            found = await _value(
                host,
                inference,
                str(identities["context_id"]),
                "what-did-it-run",
                _READ_RELEASED_RUNS,
            )
    assert literal_eval(found) == runs
