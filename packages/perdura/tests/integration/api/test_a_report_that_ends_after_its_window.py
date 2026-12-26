"""What a person and the model read of a report that ends after its window.

A scripted call waits for its code, so no other test meets a report whose Agent
answered before it ended. Here the report runs on until the Agent has answered,
its end asks the Agent once more, and the person writes again. Each test keeps
one reader of those facts: the receipt, the activity, the history, the prompt.
"""

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path

import pytest
from helpers.conversation_runs import (
    answered,
    personal_context_id,
    post_directed_message,
)
from helpers.host_context_observation import parked, wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, open_lane_host
from helpers.queued_inference import (
    code_tool_turn,
    return_expression,
    scripted_inference,
)
from perdura.kernel.context.code_run_state import CodeRunOutcome

pytestmark = pytest.mark.anyio


@dataclass(frozen=True)
class _Conversation:
    """One Agent after its late report and the message that followed."""

    host: LaneHost
    context_id: str
    code_run_id: str
    prompts: tuple[str, ...]

    async def read(self, path: str) -> dict[str, object]:
        response = await self.host.http.get(
            f"/ui-api/v1/contexts/{self.context_id}/{path}"
        )
        assert response.status_code == 200, response.text
        return response.json()

    async def rows(self, path: str, name: str) -> list[dict]:
        rows = (await self.read(path))[name]
        assert isinstance(rows, list), rows
        return rows


@asynccontextmanager
async def _after_a_late_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[_Conversation]:
    root, release = tmp_path / "instance", tmp_path / "release"
    report = code_tool_turn(
        "Add them.",
        "import asyncio\nfrom pathlib import Path\n"
        f"while not Path({str(release)!r}).exists():\n"
        "    await asyncio.sleep(0.05)\n"
        f"total = 41\n{return_expression('total')}",
        background=True,
    )
    async with (
        scripted_inference(root, monkeypatch, (report, "It was 41.")) as inference,
        open_lane_host(root) as host,
    ):
        server = host_server_state(host.app)
        context = await personal_context_id(host)
        first = await post_directed_message(host, context, "Add them")
        await wait_for_context_state(
            server,
            context_id=context,
            predicate=lambda view: answered(view, first),
            what="the answer beside the report",
        )
        release.touch()
        ended = await wait_for_context_state(
            server,
            context_id=context,
            predicate=lambda view: bool(view.code_run_ends) and parked(view),
            what="the end of the report and its answer",
        )
        second = await post_directed_message(host, context, "What was it?")
        await wait_for_context_state(
            server,
            context_id=context,
            predicate=lambda view: answered(view, second) and parked(view),
            what="the answer to the later message",
        )
        (settled,) = ended.code_run_ends
        assert settled.outcome is CodeRunOutcome.SUCCEEDED, settled.detail
        yield _Conversation(
            host,
            context,
            str(settled.claim.code_run_id),
            tuple(
                payload["messages"][-1]["content"]
                for payload in map(_object, inference.received_payloads)
            ),
        )


def _object(payload: object) -> dict:
    assert isinstance(payload, dict), payload
    return payload


async def test_the_receipt_counts_the_report_and_its_answers_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _after_a_late_report(tmp_path, monkeypatch) as told:
        (code_run,) = await told.rows("code-runs", "items")
        totals = _object((await told.read("receipts"))["totals"])
        ran = code_run["settled_at"] - code_run["started_at"]
        assert totals["code_run_count"] == 1
        # The answer inside that time takes nothing from it and adds nothing.
        assert ran <= totals["active_seconds"] <= totals["elapsed_seconds"]


async def test_the_activity_lists_each_request_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _after_a_late_report(tmp_path, monkeypatch) as told:
        items = await told.rows("activity", "items")
        assert [item.get("inference_title") for item in items] == [
            "What was it?",
            "Add them",
            None,
        ]
        assert [item["kind"] for item in items] == [
            "inference_returned",
            "inference_returned",
            "creation",
        ]


async def test_the_history_keeps_the_order_in_which_it_happened(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _after_a_late_report(tmp_path, monkeypatch) as told:
        records = await told.rows("history/messages?limit=200", "records")
        followed = {
            "communication.message_posted",
            "code_run.submitted",
            "inference.reply_recorded",
            "code_run.settled",
        }
        assert [
            record["message_name"]
            for record in records
            if record["message_name"] in followed
        ] == [
            "communication.message_posted",
            "code_run.submitted",
            "inference.reply_recorded",
            "code_run.settled",
            "inference.reply_recorded",
            "communication.message_posted",
            "inference.reply_recorded",
        ]


async def test_the_prompt_tells_the_end_once_and_keeps_its_value(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _after_a_late_report(tmp_path, monkeypatch) as told:
        _, beside, of_its_end, later = told.prompts
        assert "running in the background" in beside
        settled = f"{told.code_run_id} succeeded\nvalue: 41"
        current = [
            json.loads(prompt.rpartition("[Input]\n")[2])
            for prompt in (of_its_end, later)
        ]
        assert current[0]["code_run_settled"] == told.code_run_id
        assert "code_run_settled" not in current[1]
        assert [prompt.count(settled) for prompt in (of_its_end, later)] == [1, 1]
