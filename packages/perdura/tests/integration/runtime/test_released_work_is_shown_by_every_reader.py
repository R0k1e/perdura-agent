"""Every Dashboard page shows the work a released build did in Steps.

The upgrade turned each Step into a CodeRun of its Agent and each Run into an
Inference. These tests open a copy of a store the released v0.1.4 wrote on
this Host, whose scripted model is never asked, and read the old work through
the pages a person has: the CodeRuns with their code and output, the
Inference, the conversation, the activity and the search.
"""

from __future__ import annotations

import json
import shutil
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from helpers.http_sdk_lane_app import LaneHost, open_lane_host
from helpers.queued_inference import scripted_inference
from perdura.abi.json import is_string_object_dict

pytestmark = pytest.mark.anyio

_RELEASED = Path(__file__).parents[2] / "fixtures/persisted/released_step_work_1"
_ASKED = "Add up the ledger."


@asynccontextmanager
async def _opened(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, scenario: str
) -> AsyncIterator[tuple[LaneHost, dict[str, object]]]:
    root = tmp_path / "instance"
    shutil.copytree(_RELEASED / scenario / "instance", root)
    identities = json.loads((_RELEASED / scenario / "identities.json").read_text())
    assert is_string_object_dict(identities)
    async with scripted_inference(root, monkeypatch, ()) as inference:
        async with open_lane_host(root) as host:
            yield host, identities
        assert inference.request_count == 0


async def _get(host: LaneHost, path: str, **params: str) -> dict[str, object]:
    answer = await host.http.get(f"/ui-api/v1{path}", params=params)
    assert answer.status_code == 200, answer.text
    body = answer.json()
    assert is_string_object_dict(body)
    return body


async def _items(host: LaneHost, path: str, **params: str) -> list[dict[str, object]]:
    items = (await _get(host, path, **params))["items"]
    assert isinstance(items, list)
    return [item for item in items if is_string_object_dict(item)]


async def test_released_steps_are_code_runs_with_their_code_and_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _opened(tmp_path, monkeypatch, "three_steps") as (host, ids):
        owner = f"/contexts/{ids['context_id']}"
        items = await _items(host, f"{owner}/code-runs")
        details = [
            await _get(host, f"{owner}/code-runs/{item['code_run_id']}")
            for item in items
        ]
        prompts = [
            await _get(host, f"{owner}/code-runs/{item['code_run_id']}/prompt")
            for item in items
        ]
        files = await _get(host, f"{owner}/code-runs/{items[0]['code_run_id']}/files")
        assert files["code_run_id"] == items[0]["code_run_id"]
        (inference,) = await _items(host, f"{owner}/inferences")
        address = f"{owner}/inferences/{inference['inference_id']}"
        shown = await _get(host, address)
        turns = await _items(host, f"{address}/turns")
    for prompt in prompts:
        messages = prompt["messages"]
        assert isinstance(messages, list) and messages
        assert all(message["role"] != "system" for message in messages)
    assert _ASKED in str(prompts[0]["messages"])
    inputs = prompts[0]["inputs"]
    assert isinstance(inputs, list)
    assert [item["meta"]["name"] for item in inputs] == [
        "communication.message_posted",
        "run.opening_brief",
        "run.opening_brief",
    ]
    assert inputs[0]["meta"]["authority"] == "user"
    assert inputs[0]["data"]["content"]["text"] == _ASKED
    assert inputs[0]["guide"] == [
        "Reply to this message with await me.mailbox[step][i].reply(text)."
    ]
    assert [prompt["inputs"] for prompt in prompts[1:]] == [[], []]
    assert [(item["number"], item["title"], item["status"]) for item in items] == [
        (0, "Add up.", "succeeded"),
        (1, "Open the ledger.", "failed"),
        (2, "Report.", "succeeded"),
    ]
    assert [detail["code"] for detail in details] == [
        "total = 6 * 7\nprint('the total is', total)",
        "raise ValueError('the ledger is locked')",
        'await me.dashboard.send("Reported.")\nreturn',
    ]
    assert details[0]["stdout"] == {
        "text": "the total is 42\n",
        "omitted_characters": 0,
    }
    failed = details[1]["error"]
    assert is_string_object_dict(failed)
    assert "ValueError: the ledger is locked" in str(failed["summary"])
    assert (inference["name"], inference["phase"]) == (_ASKED, "succeeded")
    assert {item["inference_id"] for item in items} == {inference["inference_id"]}
    assert (shown["turn_count"], shown["code_run_count"]) == (3, 3)
    assert shown["failed_code_run_count"] == 1
    assert [turn["text"] for turn in turns] == [
        "Add up.",
        "Open the ledger.",
        "Report.",
    ]


async def test_released_work_is_found_and_listed_as_activity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _opened(tmp_path, monkeypatch, "three_steps") as (host, ids):
        owner = f"/contexts/{ids['context_id']}"
        found = await _get(host, "/search", q="ledger")
        activity = await _items(host, f"{owner}/activity", filter="all")
        channels = await host.http.get(f"/ui-api/v1{owner}/channels")
    messages = found["messages"]
    assert isinstance(messages, list)
    assert [message["excerpt"] for message in messages] == [_ASKED]
    assert [
        (row["kind"], row.get("title", row.get("inference_title"))) for row in activity
    ] == [
        ("inference_returned", _ASKED),
        ("code_run", "Report."),
        ("code_run_outcome", "Open the ledger."),
        ("code_run", "Open the ledger."),
        ("code_run", "Add up."),
        ("creation", None),
    ]
    (channel,) = channels.json()
    assert channel["last_message"]["preview"] == "Reported."
    assert (channel["message_count"], channel["unread_count"]) == (2, 1)


async def test_a_released_workspace_names_the_request_it_was_opened_for(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _opened(tmp_path, monkeypatch, "delegated") as (host, ids):
        workspaces = ids["workspace_ids"]
        assert isinstance(workspaces, list)
        (workspace,) = workspaces
        summary = await _get(host, f"/contexts/{workspace}/summary")
    requests = summary["originating_requests"]
    assert isinstance(requests, list)
    assert [request["text"] for request in requests] == ["Build me a tracker app."]


async def test_released_workspace_open_calls_stay_succeeded_on_real_host(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _opened(tmp_path, monkeypatch, "children_told") as (host, ids):
        owner = f"/contexts/{ids['personal_id']}"
        code_runs = await _items(host, f"{owner}/code-runs")
        observability = await _get(host, f"{owner}/observability")
    recorded = [
        (op["name"], op["outcome"])
        for run in code_runs
        for op in run["operations"]
        if is_string_object_dict(op)
    ]
    assert recorded == [("workspace.open", "succeeded")] * 3
    ops_stats = observability["operations"]
    assert is_string_object_dict(ops_stats)
    assert ops_stats["call_count"] == 3
    assert ops_stats["succeeded_count"] == 3
    assert ops_stats["failed_count"] == 0
