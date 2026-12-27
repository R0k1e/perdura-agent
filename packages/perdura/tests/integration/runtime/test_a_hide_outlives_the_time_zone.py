"""What an Agent hid or rewrote of its current state stays so in any time zone.

On a real Host whose user lives outside UTC, an Agent holds three timers whose
lines state when they fire. Its code hides one and rewrites one. The next prompt
follows, before and after the user's time zone changes, and the third line reads
the same in ``me.context.state`` and in the prompt.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from helpers.conversation_runs import converse, permitted_workspace_context
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, headers, open_lane_host
from helpers.queued_inference import code_tool_turn, scripted_inference
from perdura.kernel.context.code_run_state import CodeRunOutcome

pytestmark = pytest.mark.anyio

_AT = datetime(2099, 1, 2, 3, 4, 5, tzinfo=ZoneInfo("UTC"))
_FIRST, _SECOND = ZoneInfo("Asia/Shanghai"), ZoneInfo("America/New_York")

_SUBSCRIBE = f"""for name in ('hidden-timer', 'rewritten-timer', 'kept-timer'):
    await events.subscribe(
        source=events.source.timer.at({_AT.timestamp()}), name=name
    )"""

_EDIT = """me.context.state[:] = [
    dict(entry, text='The invoice timer is armed.')
    if 'rewritten-timer' in entry['text'] else entry
    for entry in me.context.state
    if 'hidden-timer' not in entry['text']
]
print([e['text'] for e in me.context.state if 'kept-timer' in e['text']][0])"""


async def _lives_in(host: LaneHost, zone: ZoneInfo) -> None:
    changed = await host.http.patch(
        "/ui-api/v1/settings/instance",
        json={"profile": {"user_timezone": zone.key}},
        headers=headers(f"zone-{zone.key[-4:]}", f"zone-{zone.key[-4:]}"),
    )
    assert changed.status_code == 200, changed.text


def _state(payload: object) -> str:
    """The current state of a prompt."""

    assert isinstance(payload, dict)
    volatile = str(payload["messages"][-1]["content"])
    return volatile.split("[Current state]", 1)[1].split("\n\n[", 1)[0]


async def test_a_hidden_and_a_rewritten_timer_stay_so_when_the_zone_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with scripted_inference(
        tmp_path,
        monkeypatch,
        (
            code_tool_turn("Arm the timers.", _SUBSCRIBE),
            "Armed.",
            code_tool_turn("Tidy the state.", _EDIT),
            "Tidied.",
            "Still tidy.",
            "Tidy here too.",
        ),
    ) as inference:
        async with open_lane_host(tmp_path) as host:
            await _lives_in(host, _FIRST)
            context = await permitted_workspace_context(host)
            await converse(host, context, "Arm three timers")
            await converse(host, context, "Tidy your state")
            await converse(host, context, "What is armed?")
            here = _state(inference.received_payloads[-1])
            await _lives_in(host, _SECOND)
            await converse(host, context, "And now?")
            there = _state(inference.received_payloads[-1])
            view = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context,
                predicate=lambda current: len(current.code_run_ends) == 2,
                what="both CodeRuns to settle",
            )

    armed, tidied = view.code_run_ends
    assert armed.outcome is CodeRunOutcome.SUCCEEDED, armed.traceback
    assert tidied.outcome is CodeRunOutcome.SUCCEEDED, tidied.traceback
    assert not tidied.context_notes
    for shown, zone in ((here, _FIRST), (there, _SECOND)):
        assert _AT.astimezone(zone).isoformat() in shown
        assert "hidden-timer" not in shown
        assert "rewritten-timer" not in shown
        assert "The invoice timer is armed." in shown
    assert tidied.stdout_tail.strip() in here
