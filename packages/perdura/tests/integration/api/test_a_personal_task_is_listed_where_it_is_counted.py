"""A request Personal answers itself is listed wherever Receipts count it."""

from __future__ import annotations

import time
from pathlib import Path

import pytest
from helpers.conversation_runs import converse, personal_context_id
from helpers.http_sdk_lane_app import open_lane_host
from helpers.queued_inference import (
    execute_python_turn,
    return_expression,
    scripted_inference,
)

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("public.api")]

_TURNS = (
    execute_python_turn(
        "Write the note.",
        "from pathlib import Path\n"
        "(Path(me.workspace) / 'note.txt').write_text('One line.')",
    ),
    execute_python_turn("Report that it is done.", return_expression()),
)


async def test_a_finished_personal_task_is_counted_and_listed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with scripted_inference(tmp_path / "instance", monkeypatch, _TURNS):
        async with open_lane_host(tmp_path / "instance") as host:
            personal = await personal_context_id(host)
            await converse(host, personal, "Write one line into note.txt.")
            bounds = {"since": 0, "until": time.time() + 60}

            period = await host.http.get("/ui-api/v1/receipts/period", params=bounds)
            assert period.status_code == 200, period.text
            counted = period.json()
            assert counted["code_run_count"] > 0

            for params in (bounds, {**bounds, "include_open": False}, {}):
                listed = await host.http.get(
                    f"/ui-api/v1/contexts/{personal}/receipts", params=params
                )
                assert listed.status_code == 200, listed.text
                page = listed.json()
                # Personal answered without a Work item, so its whole share of
                # the period is the part no item owns, and the page lists it.
                assert page["items"] == []
                assert (
                    page["unattributed"]["code_run_count"] == counted["code_run_count"]
                )
                assert page["unattributed"]["active_seconds"] == pytest.approx(
                    counted["active_seconds"]
                )

            before = await host.http.get(
                f"/ui-api/v1/contexts/{personal}/receipts",
                params={"since": 0, "until": 1},
            )
            assert before.status_code == 200, before.text
            assert before.json()["unattributed"]["code_run_count"] == 0
