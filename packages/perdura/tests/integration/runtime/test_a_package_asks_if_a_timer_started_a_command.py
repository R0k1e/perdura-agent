"""A package written for v0.1.4 still learns whether a timer started a command.

The same bytes ran on v0.1.4, where the action of a timer was the command. Now
the action is code, and the command is one that this code starts.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from helpers.conversation_runs import first_turn_ends
from helpers.http_sdk_lane_app import open_lane_host
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    execute_python_turn,
    scripted_inference,
)
from helpers.resident_contexts import until
from perdura.infra.persistence.context.layout import context_store_root
from perdura.kernel.context.reads import ContextRows
from perdura.kernel.context.rows import CODE_RUN_RECORD
from perdura.primitive.identities import ContextId
from perdura.sdk import ContextCreateRequest, ContextCreateSpec, IdempotencyKey

pytestmark = pytest.mark.anyio

_PACKAGE = Path(__file__).parents[2] / "fixtures/v0_1_4_plugins/timer_command"
_ASK = """
import json
from pathlib import Path

async def ask(name):
    session = await shell.new_session()
    command = session.spawn(["true"])
    await command.state()
    try:
        answer = await by_a_timer(str(command.operation_id))
    except Exception as error:
        answer = str(error)
    Path(name).write_text(json.dumps(answer))

async def fired(event):
    await ask("of-the-timer.json")

await ask("of-the-agent.json")
await events.subscribe(
    source=events.source.timer.after(1), action=fired, notify="never"
)
"""


def _fired_code_ended(rows: ContextRows) -> bool:
    return any(
        run.fired_message_id is not None and run.settled_at is not None
        for run in rows.all(CODE_RUN_RECORD)
    )


async def test_only_the_command_of_a_timer_is_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "instance"
    async with (
        scripted_inference(
            root, monkeypatch, (execute_python_turn("Ask twice.", _ASK), "Done.")
        ),
        open_lane_host(root) as host,
    ):
        made = await host.sdk.contexts.create(
            ContextCreateRequest(
                instructions="Whose commands are these?",
                spec=ContextCreateSpec(
                    model_id=SCRIPTED_MODEL_ID, mcp_servers=[], plugins=[_PACKAGE]
                ),
            ),
            idempotency_key=IdempotencyKey("timers"),
        )
        context_id = ContextId(str(made.unwrap().context_id))
        await first_turn_ends(host, str(context_id))
        await until(host, context_id, _fired_code_ended, "the end of the timer's code")
        prefix = f"/ui-api/v1/contexts/{context_id}"
        events = (await host.http.get(f"{prefix}/events")).json()
        (timer,) = [row for row in events if row["source"]["kind"] == "timer"]
        summary = timer["command_summary"]
        assert summary["attempts"] == 1 and summary["skipped"] == 0
        assert summary["status"] == "succeeded"
        assert summary["fired_at"] == timer["last_fired_at"]
        assert summary["duration_ms"] >= 0
        activity = (
            await host.http.get(f"{prefix}/activity", params={"filter": "events"})
        ).json()
        (firing,) = [row for row in activity["items"] if row["kind"] == "event_fired"]
        assert firing["command_summary"] == summary
        folder = context_store_root(root, context_id) / "workspace"
        assert json.loads((folder / "of-the-timer.json").read_text()) is True
        refused = json.loads((folder / "of-the-agent.json").read_text())
        assert "No timer or other event started this command" in refused
