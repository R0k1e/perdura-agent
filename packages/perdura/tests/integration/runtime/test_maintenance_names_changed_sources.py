"""Context entries keep the source versions they rest on, and Maintenance is told
which of those sources changed."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from helpers.conversation_runs import converse, personal_context_id
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, open_lane_host
from helpers.queued_inference import (
    QueuedInferenceServer,
    code_tool_turn,
    scripted_inference,
)
from perdura.kernel.context.code_run_state import CodeRunOutcome
from perdura.kernel.context.context_sections import ContextEntry
from perdura.kernel.context.state import ContextState
from perdura.kernel.run.maintenance_round import is_idle_maintenance
from perdura.kernel.run.models import SETTLED_RUN_PHASES

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = pytest.mark.contract_family("runtime.execution")

_ASK = (code_tool_turn("Ask.", "await me.maintain('tidy')"), "Asked.")


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Rewords one context entry, with the text as quoted data.",
)
def _reword(text: str) -> str:
    return f"me.context.standing[-1]['text'] = {text!r}\nme.context.tail[:] = []\nNone"


async def _maintain(host: LaneHost, context: str, count: int) -> ContextState:
    await converse(host, context, f"Tidy up, round {count}")
    state = await wait_for_context_state(
        host_server_state(host.app),
        context_id=context,
        predicate=lambda snapshot: sum(
            is_idle_maintenance(run.invocation) and run.phase in SETTLED_RUN_PHASES
            for run in snapshot.runs
        )
        >= count,
        what=f"Maintenance {count} to end",
    )
    for settled in state.code_runs.settled:
        assert settled.outcome is CodeRunOutcome.SUCCEEDED, settled.traceback
    return state


def _changed_sources(inference: QueuedInferenceServer) -> list[dict[str, object]]:
    """What the latest Maintenance inference was told changed."""

    for payload in reversed(inference.received_payloads):
        assert isinstance(payload, dict)
        messages = payload["messages"]
        assert isinstance(messages, list)
        for message in messages:
            content = str(message.get("content"))
            if "[Input]\n" not in content:
                continue
            body = content.rsplit("[Input]\n", 1)[1].strip()
            if body.startswith('{"maintenance"'):
                return json.loads(body).get("changed_sources", [])
    raise AssertionError("no Maintenance inference was sent")


def _standing(state: ContextState) -> ContextEntry:
    (entry,) = state.context_sections.standing
    return entry


@pytest.mark.anyio
async def test_rewrites_keep_the_source_and_its_change_is_named(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    async with scripted_inference(
        tmp_path,
        monkeypatch,
        (
            code_tool_turn(
                "Read the bill.",
                "from pathlib import Path\n"
                "Path('bill.txt').write_text('total 100')\n"
                "Path('bill.txt').read_text()",
            ),
            "Read.",
            *_ASK,
            code_tool_turn(
                "Keep the total.",
                "read = next(e for e in me.context.tail if e['kind'] == 'settlement')\n"
                "me.context.standing.append({'text': 'The bill is 100.', "
                "'sources': read['sources']})\n"
                "me.context.tail[:] = []\nNone",
            ),
            "Kept.",
            *_ASK,
            code_tool_turn("Shorten it.", _reword("Bill: 100.")),
            "Shortened.",
            *_ASK,
            code_tool_turn("Shorten it again.", _reword("100.")),
            "Shortened.",
            *_ASK,
            code_tool_turn(
                "Page the original, read again and correct.",
                "entry = me.context.standing[-1]\n"
                "page = await me.history(refs=entry['sources'])\n"
                "original = page['items'][0]['code']\n"
                "now = Path('bill.txt').read_text()\n"
                "entry['text'] = f'Bill: {now}'\n"
                "me.context.tail[:] = []\noriginal",
            ),
            "Corrected.",
            *_ASK,
            "Nothing to do.",
        ),
    ) as inference:
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            await converse(host, context, "Read the bill")
            kept = _standing(await _maintain(host, context, 1))
            (original,) = [read for read in kept.reads if read.source.startswith("/")]
            for round_number in (2, 3):
                rewritten = _standing(await _maintain(host, context, round_number))
                assert rewritten.id == kept.id
                assert original in rewritten.reads
                assert _changed_sources(inference) == []
            assert rewritten.text == "100."

            Path(original.source).write_text("total 120")
            corrected = await _maintain(host, context, 4)
            (named,) = _changed_sources(inference)
            assert named["source"] == original.source
            assert named["entries"] == [kept.id]
            assert named["read"] == str(original.version)
            assert named["now"] != named["read"]
            paged = corrected.code_runs.settled[-1]
            assert named["read_by"] in kept.sources
            assert "total 100" in (paged.value_excerpt or "")
            entry = _standing(corrected)
            assert entry.text == "Bill: total 120"

            # Reading the source again moved the entry to what it says now.
            await _maintain(host, context, 5)
            assert _changed_sources(inference) == []


@pytest.mark.anyio
async def test_an_entry_rewritten_without_reading_again_stays_named(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    async with scripted_inference(
        tmp_path,
        monkeypatch,
        (
            code_tool_turn(
                "Read the bill.",
                "from pathlib import Path\n"
                "Path('bill.txt').write_text('total 100')\n"
                "Path('bill.txt').read_text()",
            ),
            "Read.",
            *_ASK,
            code_tool_turn(
                "Keep the total.",
                "me.context.history.append({'text': 'The bill is 100.', "
                "'sources': [str(Path('bill.txt').resolve())]})\n"
                "me.context.tail[:] = []\nNone",
            ),
            "Kept.",
            *_ASK,
            code_tool_turn(
                "Reword it.",
                "me.context.history[-1]['text'] = 'Bill 100.'\n"
                "me.context.history[-1]['sources'] = []\n"
                "me.context.tail[:] = []\nNone",
            ),
            "Reworded.",
            *_ASK,
            "Left.",
        ),
    ) as inference:
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            await converse(host, context, "Read the bill")
            state = await _maintain(host, context, 1)
            (entry,) = state.context_sections.history
            (read,) = entry.reads
            Path(read.source).unlink()
            for round_number in (2, 3):
                await _maintain(host, context, round_number)
                (named,) = _changed_sources(inference)
                assert named["entries"] == [entry.id]
                assert named["now"] == "gone"
