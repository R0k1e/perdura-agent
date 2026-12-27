"""One damaged row refuses only what needs it, and whoever is refused reads its name.

A real Host runs a Workspace and its helpers; the model's turns are scripted.
One row of the Workspace is damaged while the Host runs or between two Hosts:
code that ended and left the live context, or one delegation, ended or open.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import AsyncExitStack
from pathlib import Path

import anyio
import pytest
from helpers.context_view import ContextView
from helpers.conversation_runs import (
    answered,
    converse,
    permitted_workspace_context,
    post_directed_message,
)
from helpers.damaged_rows import damaged_rows
from helpers.delegated_work import DelegatedWorkInference
from helpers.host_context_observation import parked, wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import (
    LaneHost,
    headers,
    open_lane_host,
    open_served_lane_host,
)
from helpers.queued_inference import (
    ProviderRefusal,
    code_tool_turn,
    configure_local_provider,
    execute_python_turn,
    scripted_inference,
    written_report_return,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.tool_sandbox_lane_support import read_written_json_object
from loguru import logger
from perdura.infra.persistence.context.layout import context_workspace_root
from perdura.kernel.communication.channel_rows import message_row
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.communication.models import TextMessageContent
from perdura.kernel.context.code_run_state import CodeRunOutcome
from perdura.kernel.context.delegation import DELEGATION_SETTLED
from perdura.kernel.context.failed_inference import failed_inference
from perdura.kernel.context.rows import (
    CODE_RUN,
    CODE_RUN_SETTLEMENT,
    DELEGATION,
    INPUT,
)
from perdura.kernel.inbox.lost_input_notice import INPUT_UNREADABLE
from perdura.kernel.messaging.rows import RowReader
from perdura.primitive.identities import ContextId

pytestmark = pytest.mark.anyio

_COUNTS = code_tool_turn("Counting.", "total = 6 * 7", title="Count")
_ADDS = code_tool_turn("Adding.", "total = 40 + 2", title="Add")
_FORGETS = code_tool_turn(
    "Tidying.", "me.context.tail[:] = []\nawait me.maintain('Tidy up')", title="Tidy"
)
_LOOKS_BACK = (
    "agent = me.get(me.context_id)\n"
    "report = {\n"
    "    'history': await me.history(limit=20),\n"
    "    'search': await agent.search('total', plane='code'),\n"
    "}\n" + written_report_return()
)


@pytest.fixture
def warned() -> Iterator[list[str]]:
    said: list[str] = []
    sink = logger.add(said.append, level="WARNING", format="{message}")
    yield said
    logger.remove(sink)


async def _state(host: LaneHost, context_id: str, reached, what: str) -> ContextView:
    return await wait_for_context_state(
        host_server_state(host.app),
        context_id=context_id,
        predicate=reached,
        what=what,
    )


async def _replayed(
    host: LaneHost, context_id: str, cursor: str, last: str
) -> list[dict[str, str]]:
    """Read the Channel from a cursor to a Message; which rows did not read."""

    unreadable: list[dict[str, str]] = []
    event = ""

    channel = operator_channel_id(ContextId(context_id))
    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        async with host.http.stream(
            "GET",
            f"/api/v1/contexts/{context_id}/channels/{channel}/events",
            params={"after_cursor": cursor},
        ) as events:
            assert events.status_code == 200
            async for line in events.aiter_lines():
                if line.startswith("event:"):
                    event = line.removeprefix("event:").strip()
                elif line.startswith("data:") and event == "unreadable":
                    unreadable.append(json.loads(line.removeprefix("data:")))
                if last in line:
                    return unreadable
    raise AssertionError("The replay ended before the last Message")


async def _cursor(host: LaneHost, context_id: str) -> str:
    channel = operator_channel_id(ContextId(context_id))
    page = await host.http.get(
        f"/api/v1/contexts/{context_id}/channels/{channel}/messages"
    )
    assert page.status_code == 200, page.text
    return str(page.json()["stream_cursor"])


@pytest.mark.parametrize("kind", [CODE_RUN.name, CODE_RUN_SETTLEMENT.name])
@pytest.mark.parametrize("restarted", [False, True], ids=("running", "restarted"))
async def test_old_code_that_is_damaged_stops_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, restarted: bool, kind: str
) -> None:
    root = tmp_path / "instance"
    script = [_COUNTS, "Counted.", _ADDS, "Added.", _FORGETS, *["Noted."] * 8]
    async with scripted_inference(root, monkeypatch, script) as inference:
        async with open_lane_host(root) as host:
            workspace = await permitted_workspace_context(host)
            await converse(host, workspace, "Hello")
            before = await _cursor(host, workspace)
            await converse(host, workspace, "Add it")
            await converse(host, workspace, "Tidy up")
            state = await _state(
                host,
                workspace,
                lambda state: state.sections.head.published_version > 0
                and parked(state),
                "Maintenance to publish what the code left of the tail",
            )
            assert len(state.code_run_ends) == 3
            old = str(state.code_runs[1].code_run_id)

        async def works(host: LaneHost) -> None:
            inference.answer_when(
                "Look back",
                code_tool_turn("Looking back.", _LOOKS_BACK),
            )
            await converse(host, workspace, "Look back")
            report = await read_written_json_object(
                root, ContextId(workspace), context="what the Agent reads of its past"
            )
            history = {item["code_run_id"]: item for item in report["history"]["items"]}
            assert len(history) >= 3
            assert repr(old) in history[old]["unreadable"]
            assert "code" not in history[old]
            assert any("total = 6 * 7" == item.get("code") for item in history.values())
            found = {item["code_run_id"]: item for item in report["search"]}
            assert repr(old) in found[old]["unreadable"]
            assert any("total = 6 * 7" == item.get("code") for item in found.values())
            unreadable = await _replayed(host, workspace, before, "Look back")
            assert unreadable
            assert all(row == {"kind": kind, "key": old} for row in unreadable)

        if restarted:
            async with damaged_rows(root, workspace, kind, keys=(old,)):
                async with open_served_lane_host(root) as host:
                    await works(host)
        else:
            async with open_served_lane_host(root) as host:
                await converse(host, workspace, "Still there?")
                async with damaged_rows(root, workspace, kind, keys=(old,)):
                    await works(host)


async def test_a_refusal_names_the_damaged_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, warned: list[str]
) -> None:
    root = tmp_path / "instance"
    async with scripted_inference(root, monkeypatch, [_COUNTS, *["Noted."] * 6]):
        async with open_lane_host(root) as host:
            workspace = await permitted_workspace_context(host)
            await converse(host, workspace, "Count it")
            state = await _state(host, workspace, lambda _: True, "the Context")
            (ran,) = state.code_runs
            key = str(ran.code_run_id)
            async with damaged_rows(root, workspace, CODE_RUN.name, keys=(key,)):
                channel = operator_channel_id(ContextId(workspace))
                refused = await host.http.post(
                    f"/api/v1/contexts/{workspace}/channels/{channel}/messages",
                    json={"message": "Still there?"},
                    headers=headers("ask", "ask"),
                )
            assert refused.status_code == 503, refused.text
            detail = refused.json()["detail"]["detail"]
            assert detail["record"] == {"kind": CODE_RUN.name, "key": key}
            assert any(CODE_RUN.name in said and key in said for said in warned), warned


async def test_the_lists_of_code_show_the_others_beside_a_damaged_settlement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "instance"
    script = [_COUNTS, "Counted.", _ADDS, "Added.", *["Noted."] * 4]
    async with scripted_inference(root, monkeypatch, script):
        async with open_lane_host(root) as host:
            workspace = await permitted_workspace_context(host)
            await converse(host, workspace, "Count it")
            await converse(host, workspace, "Add it")
            state = await _state(host, workspace, lambda _: True, "the Context")
            old, new = (str(run.code_run_id) for run in state.code_runs)
            channel = operator_channel_id(ContextId(workspace))
            base = f"/ui-api/v1/contexts/{workspace}"

            async def shown(path: str) -> dict[str, dict[str, object]]:
                page = await host.http.get(f"{base}/{path}")
                assert page.status_code == 200, page.text
                items = (item.get("code_run") or item for item in page.json()["items"])
                return {
                    item["code_run_id"]: item for item in items if "code_run_id" in item
                }

            async with damaged_rows(
                root, workspace, CODE_RUN_SETTLEMENT.name, keys=(old,)
            ):
                for path in (
                    "code-runs",
                    f"channels/{channel}/activity",
                    "activity?filter=all",
                ):
                    runs = await shown(path)
                    damaged, sound = (
                        runs[key].get("terminal") or runs[key] for key in (old, new)
                    )
                    assert damaged["status"] == "unreadable", path
                    assert old in str(damaged["error"]), path
                    assert sound["status"] == "succeeded", path
                refused = await host.http.get(f"{base}/code-runs/{old}")
                assert refused.status_code == 503, refused.text
                assert refused.json()["detail"]["detail"]["record"] == {
                    "kind": CODE_RUN_SETTLEMENT.name,
                    "key": old,
                }
                sound = await host.http.get(f"{base}/code-runs/{new}")
                assert sound.status_code == 200, sound.text


_OPEN = (
    "first = await agents.create('Do the first')\n"
    "second = await agents.create('Do the second')\n"
    "one = await first.delegate('first-' + 'task')\n"
    "'opened'"
)
_SECOND = "two = await second.delegate('second-' + 'task')\nprint('got', await two)"
_COMPLETES = "await item.complete(result='done')"
_BEGINS = "await item.update(progress='half ' + 'way')"


@pytest.mark.parametrize("ended", [True, False], ids=("ended", "open"))
async def test_a_damaged_delegation_leaves_the_rest_working(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, warned: list[str], ended: bool
) -> None:
    root = tmp_path / "instance"
    with DelegatedWorkInference(
        *("Noted.",) * 24,
        tasks={
            "first-task": _COMPLETES if ended else _BEGINS,
            "second-task": _COMPLETES,
        },
    ) as inference:
        await configure_local_provider(root, inference.port, monkeypatch)
        async with open_lane_host(root) as host:
            inference.answer_when("Open them", execute_python_turn("Opening.", _OPEN))
            workspace = await permitted_workspace_context(host)
            await post_directed_message(host, workspace, "Open them")
            state = await _state(
                host,
                workspace,
                lambda state: len(state.delegations) == 1
                and not state.open_code_runs
                and state.active_inference is None
                and (state.delegations[0].outcome is not None or not ended),
                "the first delegation",
            )
            (first,) = state.delegations
            key = str(first.delegation_id)
            if not ended:
                await _state(
                    host,
                    str(first.receiver_context_id),
                    lambda state: any(item.progress for item in state.work_items)
                    and not state.open_code_runs,
                    "the first helper to begin",
                )
            async with damaged_rows(root, workspace, DELEGATION.name, keys=(key,)):
                message = await post_directed_message(host, workspace, "Still there?")

                def replied(state: ContextView) -> bool:
                    return answered(state, message)

                await _state(host, workspace, replied, "the answer")
                inference.answer_when(
                    "Then the second", execute_python_turn("Going on.", _SECOND)
                )
                await post_directed_message(host, workspace, "Then the second")
                state = await _state(
                    host,
                    workspace,
                    lambda state: len(state.code_run_ends) == 2,
                    "the second delegation to end",
                )
                assert state.code_run_ends[-1].outcome is CodeRunOutcome.SUCCEEDED, (
                    state.code_run_ends[-1].traceback
                )
                if not ended:
                    # What waits for the damaged one is refused by its name.
                    inference.answer_when(
                        "And the first", execute_python_turn("Waiting.", "await one")
                    )
                    await post_directed_message(host, workspace, "And the first")
                    state = await _state(
                        host,
                        workspace,
                        lambda state: len(state.code_run_ends) == 3,
                        "the wait for the damaged delegation to end",
                    )
                    refused = state.code_run_ends[-1]
                    assert refused.outcome is CodeRunOutcome.FAILED
                    assert key in str(refused.traceback), refused.traceback
                    # The person's page names it too, though nothing came back yet.
                    (shown,) = await _waiting_on_the_page(host, workspace)
                    assert shown["subject"] == key
                    left = [said for said in warned if "left alone" in said]
                    assert len(left) == 1 and key in left[0], warned


_OPENS_ONE = (
    "helper = await agents.create('Do it')\n"
    "item = await helper.delegate('first-' + 'task')\n"
    "'opened'"
)
_COMPLETES_WHEN_TOLD = (
    "import asyncio\nfrom pathlib import Path\n"
    "while not Path('finish').exists():\n    await asyncio.sleep(0.05)\n" + _COMPLETES
)


async def _controls(host: LaneHost, context_id: str, action: str) -> None:
    state = await host.http.get(f"/api/v1/contexts/{context_id}/state")
    done = await host.http.post(
        f"/api/v1/contexts/{context_id}:{action}",
        json={"expected_revision": state.json()["control_revision"]},
        headers=headers(action, action),
    )
    assert done.is_success, done.text


async def _waiting_on_the_page(host: LaneHost, context_id: str) -> list[dict]:
    page = await host.http.get(
        "/ui-api/v1/diagnostics/attention", params={"context_id": context_id}
    )
    assert page.status_code == 200, page.text
    return [group for group in page.json() if group["kind"] == "input_waits"]


def _result_waits(state: ContextView) -> bool:
    return any(
        entry.name == DELEGATION_SETTLED
        for entry in state.ask(lambda rows: rows.where(INPUT, "unclaimed", "1"))
    )


async def test_a_result_of_a_damaged_delegation_waits_and_a_person_is_answered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, warned: list[str]
) -> None:
    root = tmp_path / "instance"
    with DelegatedWorkInference(
        *("Noted.",) * 24, tasks={"first-task": _COMPLETES_WHEN_TOLD}
    ) as inference:
        await configure_local_provider(root, inference.port, monkeypatch)
        async with open_lane_host(root) as host:
            inference.answer_when(
                "Open it", execute_python_turn("Opening.", _OPENS_ONE)
            )
            workspace = await permitted_workspace_context(host)
            await post_directed_message(host, workspace, "Open it")
            state = await _state(
                host,
                workspace,
                lambda state: len(state.delegations) == 1
                and not state.open_code_runs
                and state.active_inference is None,
                "the delegation",
            )
            key = str(state.delegations[0].delegation_id)
            # The result arrives while nothing may answer it.
            await _controls(host, workspace, "pause")
            (context_workspace_root(root, ContextId(workspace)) / "finish").touch()
            await _state(host, workspace, _result_waits, "the result to arrive")
            async with damaged_rows(root, workspace, DELEGATION.name, keys=(key,)):
                await _controls(host, workspace, "resume")
                await converse(host, workspace, "Still there?")
                state = await _state(host, workspace, lambda _: True, "the Context")
                assert _result_waits(state)
                assert state.active_inference is None
                assert any(DELEGATION.name in said and key in said for said in warned)
                # The person's page says so once, and so does the Agent's context.
                (shown,) = await _waiting_on_the_page(host, workspace)
                assert shown["subject"] == key
                assert not shown["superseded"]
                prompt = json.dumps(inference.received_payloads[-1])
                assert prompt.count(f"starts no work: delegation {key}") == 1
            await converse(host, workspace, "Readable again?")
            assert await _waiting_on_the_page(host, workspace) == []
            await _state(
                host,
                workspace,
                lambda state: not _result_waits(state),
                "the result to be read",
            )


def _claimed(state: ContextView, *, claimed: bool) -> list[str]:
    """The texts of others that an Inference took, or that still wait for one."""

    def texts(rows: RowReader) -> list[str]:
        held = (
            message_row(rows, entry.source_message_id)
            for entry in rows.all(INPUT)
            if entry.channel_id is not None and entry.claimed is claimed
        )
        return [
            said.content.text
            for said in held
            if isinstance(said.content, TextMessageContent)
        ]

    return state.ask(texts)


_REPLIES_WHEN_TOLD = (
    "import asyncio\nfrom pathlib import Path\n"
    "(kept,) = (await me.history(refs=[item.work_item_id]))['items']\n"
    "asked = kept['work_item']['delegation']['request_message_id']\n"
    "while not Path('finish').exists():\n    await asyncio.sleep(0.05)\n"
    "await me.get(asked).reply('Which one?')\n"
    "await me.parent.send(text='Beside it')"
)


async def test_a_reply_under_a_damaged_delegation_waits_and_the_next_message_is_answered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, warned: list[str]
) -> None:
    root = tmp_path / "instance"
    with DelegatedWorkInference(
        *("Noted.",) * 24, tasks={"first-task": _REPLIES_WHEN_TOLD}
    ) as inference:
        await configure_local_provider(root, inference.port, monkeypatch)
        async with open_lane_host(root) as host:
            inference.answer_when(
                "Open it", execute_python_turn("Opening.", _OPENS_ONE)
            )
            workspace = await permitted_workspace_context(host)
            await post_directed_message(host, workspace, "Open it")
            state = await _state(
                host,
                workspace,
                lambda state: len(state.delegations) == 1
                and not state.open_code_runs
                and state.active_inference is None,
                "the delegation",
            )
            (record,) = state.delegations
            helper = str(record.receiver_context_id)
            await _state(
                host, helper, lambda state: bool(state.open_code_runs), "the helper"
            )
            key = str(record.delegation_id)
            async with damaged_rows(root, workspace, DELEGATION.name, keys=(key,)):
                (context_workspace_root(root, ContextId(workspace)) / "finish").touch()
                state = await _state(
                    host,
                    workspace,
                    lambda state: "Beside it" in _claimed(state, claimed=True),
                    "the message after the reply to be read",
                )
                await converse(host, workspace, "Still there?")
                state = await _state(host, workspace, lambda _: True, "the Context")
                assert _claimed(state, claimed=False) == ["Which one?"]
                assert any(DELEGATION.name in said and key in said for said in warned)
            await converse(host, workspace, "Readable again?")
            await _state(
                host,
                workspace,
                lambda state: "Which one?" in _claimed(state, claimed=True),
                "the reply to be read",
            )


async def _conversation(host: LaneHost, context_id: str) -> dict[str, object]:
    """Which stored row, if any, keeps each Message of a person unanswered."""

    channel = operator_channel_id(ContextId(context_id))
    page = await host.http.get(
        f"/ui-api/v1/contexts/{context_id}/channels/{channel}/messages"
    )
    assert page.status_code == 200, page.text
    return {
        item["data"]["text"]: item["unreadable"]
        for item in page.json()["messages"]
        if item["meta"]["sender_is_user"]
    }


async def _pages(host: LaneHost, context_id: str) -> None:
    for path in ("summary", "state", "activity?filter=all", "inferences", "code-runs"):
        page = await host.http.get(f"/ui-api/v1/contexts/{context_id}/{path}")
        assert page.status_code == 200, (path, page.text)


@pytest.mark.parametrize("restarted", [False, True], ids=("running", "restarted"))
async def test_a_damaged_message_is_left_out_and_everyone_learns_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, warned: list[str], restarted: bool
) -> None:
    root = tmp_path / "instance"
    async with scripted_inference(root, monkeypatch, ["Noted."] * 12) as inference:

        async def goes_on(host: LaneHost, workspace: str, key: str) -> None:
            await _controls(host, workspace, "resume")
            await converse(host, workspace, "Still there?")
            await converse(host, workspace, "And now?")
            row = {"kind": INPUT.name, "key": key}
            assert await _conversation(host, workspace) == {
                "Hello": None,
                "Lost one": row,
                "Still there?": None,
                "And now?": None,
            }
            (shown,) = await _waiting_on_the_page(host, workspace)
            assert shown["subject"] == key
            prompt = json.dumps(inference.received_payloads[-1])
            assert prompt.count(f"message {key} of channel ") == 1
            left = [said for said in warned if "is left out" in said]
            assert len(left) == 1 and key in left[0], warned
            await _pages(host, workspace)

        async with open_lane_host(root) as host:
            workspace = await permitted_workspace_context(host)
            await converse(host, workspace, "Hello")
            await _controls(host, workspace, "pause")
            key = str(await post_directed_message(host, workspace, "Lost one"))
            if not restarted:
                async with damaged_rows(root, workspace, INPUT.name, keys=(key,)):
                    await goes_on(host, workspace, key)
        if restarted:
            async with damaged_rows(root, workspace, INPUT.name, keys=(key,)):
                async with open_lane_host(root) as host:
                    await goes_on(host, workspace, key)
                    # Its row reads again only after the Host stopped.
        async with open_lane_host(root) as host:
            await _state(
                host,
                workspace,
                lambda state: _claimed(state, claimed=False) == [],
                "the message to be answered once it reads again",
            )
            assert (await _conversation(host, workspace))["Lost one"] is None


@pytest.mark.parametrize("restarted", [False, True], ids=("running", "restarted"))
async def test_failed_work_on_a_damaged_message_is_not_tried_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, restarted: bool
) -> None:
    root = tmp_path / "instance"
    refusal = ProviderRefusal(400, {"error": {"message": "refused"}})
    async with scripted_inference(
        root, monkeypatch, ["Noted.", refusal, *["Noted."] * 12]
    ):

        async def goes_on(host: LaneHost, workspace: str, key: str) -> None:
            state = await host.http.get(f"/api/v1/contexts/{workspace}/state")
            refused = await host.http.post(
                f"/ui-api/v1/contexts/{workspace}:retry",
                json={"expected_revision": state.json()["control_revision"]},
                headers=headers("retry", "retry"),
            )
            assert refused.status_code == 409, refused.text
            assert "damaged" in refused.text
            await converse(host, workspace, "Still there?")
            shown = await _conversation(host, workspace)
            assert shown == {
                "Hello": None,
                "Lost one": {"kind": INPUT.name, "key": key},
                "Still there?": None,
            }
            await _pages(host, workspace)

        async with open_lane_host(root) as host:
            workspace = await permitted_workspace_context(host)
            await converse(host, workspace, "Hello")
            key = str(await post_directed_message(host, workspace, "Lost one"))
            await _state(
                host,
                workspace,
                lambda state: _has_failed(state),
                "the refused work to fail",
            )
            if not restarted:
                async with damaged_rows(root, workspace, INPUT.name, keys=(key,)):
                    await goes_on(host, workspace, key)
        if restarted:
            async with damaged_rows(root, workspace, INPUT.name, keys=(key,)):
                async with open_lane_host(root) as host:
                    await goes_on(host, workspace, key)


def _has_failed(state: ContextView) -> bool:
    return state.active_inference is None and state.ask(
        lambda rows: failed_inference(rows) is not None
    )


async def _told_once(host: LaneHost, context_id: str, inferences: int) -> None:
    """The Agent rests after this many Inferences; one of them had the notice."""

    state = await _state(
        host,
        context_id,
        lambda state: (
            len(state.inferences) >= inferences and state.active_inference is None
        ),
        "the Agent at rest",
    )
    assert len(state.inferences) == inferences
    notices = [entry for entry in state.inputs if entry.name == INPUT_UNREADABLE]
    assert [entry.ended for entry in notices] == [True]


@pytest.mark.parametrize("restarted", [False, True], ids=("running", "restarted"))
async def test_a_damaged_message_wakes_the_agent_once_when_nobody_writes_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, restarted: bool
) -> None:
    root = tmp_path / "instance"
    async with scripted_inference(root, monkeypatch, ["Noted."] * 12) as inference:
        async with AsyncExitStack() as damage:
            async with open_lane_host(root) as host:
                workspace = await permitted_workspace_context(host)
                await converse(host, workspace, "Hello")
                await _controls(host, workspace, "pause")
                key = str(await post_directed_message(host, workspace, "Lost one"))
                if not restarted:
                    await damage.enter_async_context(
                        damaged_rows(root, workspace, INPUT.name, keys=(key,))
                    )
                    await _controls(host, workspace, "resume")
                    await _told_once(host, workspace, 2)
            if restarted:
                await damage.enter_async_context(
                    damaged_rows(root, workspace, INPUT.name, keys=(key,))
                )
                async with open_lane_host(root) as host:
                    # A paused Agent stays paused.
                    paused = await _state(
                        host, workspace, lambda _: True, "the Context"
                    )
                    assert len(paused.inferences) == 1
                    await _controls(host, workspace, "resume")
                    await _told_once(host, workspace, 2)
            asked = json.dumps(inference.received_payloads[-1])
            assert INPUT_UNREADABLE in asked
            assert f"message {key} of channel " in asked
            async with open_lane_host(root) as host:
                await _told_once(host, workspace, 2)
                await converse(host, workspace, "Still there?")
                await _told_once(host, workspace, 3)
