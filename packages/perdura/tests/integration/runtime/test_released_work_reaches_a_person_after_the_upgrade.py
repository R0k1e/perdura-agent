"""What a released build left waiting reaches the person after the upgrade.

The released v0.1.4 Host was stopped while a Task waited for a person: once
for the approval of a command, once paused with the message it was working
on. The stores upgrade when the Host opens them. The Task that waited goes
on, as it went on after a restart of the released build: its code was
interrupted by the upgrade, which its next model turn reads once. The card
stays open, as it did after a restart of the released build: the Agent reads
the answer, and a second answer is refused. The paused Agent resumes
when the person resumes it, and reads the message it held. Code that reads a
card a released Task kept learns it is unanswerable.
"""

from __future__ import annotations

import json
import shutil
import sqlite3
from collections.abc import Callable
from contextlib import closing
from pathlib import Path

import anyio
import pytest
from helpers.context_view import ContextView, view_context
from helpers.conversation_runs import converse, post_directed_message
from helpers.host_context_observation import parked, wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import headers, open_lane_host
from helpers.queued_inference import (
    code_tool_turn,
    execute_python_turn,
    scripted_inference,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.execution.run_phase import RunPhase
from perdura.api.http.deps import HostServerState
from perdura.infra.persistence.context.layout import context_store_path
from perdura.infra.persistence.message_log.payload_bytes import (
    decode_payload_bytes,
    encode_payload_bytes,
)
from perdura.kernel.communication.models import (
    InteractionRequestContent,
    TextMessageContent,
)
from perdura.kernel.context.code_run_state import (
    CodeRunOutcome,
    InferenceAdmission,
    InferencePhase,
)
from perdura.primitive.identities import ContextId

pytestmark = pytest.mark.anyio

_RELEASED = Path(__file__).parents[2] / "fixtures/persisted/released_step_work_1"
_ASKED = "Add up the ledger."
# How the model reads any CodeRun the Host stopped, a released Step among them.
_STOPPED_STEP = "The Host stopped while this CodeRun ran"


def _released(tmp_path: Path, scenario: str) -> tuple[Path, ContextId]:
    root = tmp_path / "instance"
    shutil.copytree(_RELEASED / scenario / "instance", root)
    identities = json.loads((_RELEASED / scenario / "identities.json").read_text())
    return root, ContextId(identities["context_id"])


async def _reached(
    server: HostServerState,
    *,
    context_id: str,
    predicate: Callable[[ContextView], bool],
    what: str,
) -> ContextView:
    """The Context's state once `predicate` holds, opening it first.

    An upgraded store opens its Contexts when something asks for one.
    """

    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        await view_context(server.services.runtime, ContextId(context_id))
    return await wait_for_context_state(
        server, context_id=context_id, predicate=predicate, what=what
    )


def _inferences(state: ContextView) -> tuple[InferenceAdmission, ...]:
    return tuple(item for item in state.inferences if item.lifecycle is not None)


def _ended(state: ContextView) -> bool:
    """Whether every Inference of the Context has ended."""

    return all(_phase(item) is not InferencePhase.QUEUED for item in _inferences(state))


def _phase(admission: InferenceAdmission) -> InferencePhase | None:
    return None if admission.lifecycle is None else admission.lifecycle.phase


def _reads(request: dict[str, object], text: str) -> bool:
    return text in json.dumps(request, ensure_ascii=False)


async def test_a_conversation_goes_on_after_a_refused_return_with_ready_work(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, context = _released(tmp_path, "three_steps")
    with closing(sqlite3.connect(context_store_path(root, context))) as store:
        exits = store.execute(
            "SELECT seq, data_json FROM message_log WHERE name = 'step.exit_recorded'"
        )
        ((seq, exit_record),) = (
            (seq, record)
            for seq, data in exits
            if (record := json.loads(decode_payload_bytes(data)))["terminal"]["error"]
        )
        exit_record["terminal"]["error"]["boundary_refusal"] = {
            "boundary": "succeed",
            "compliant_open_items": 0,
            "held_by": [
                {
                    "work_item_id": "wabcdefghijab",
                    "goal": "Check the ledger",
                    "phase": "ready",
                    "wait_kind": None,
                    "next_action": "never_started",
                }
            ],
        }
        store.execute(
            "UPDATE message_log SET data_json = ? WHERE seq = ?",
            (encode_payload_bytes(json.dumps(exit_record)), seq),
        )
        store.commit()

    async with scripted_inference(root, monkeypatch, ("Read.",)):
        async with open_lane_host(root) as host:
            await post_directed_message(host, context, "What remains?")


async def test_the_window_counts_released_and_native_answers_together(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, context = _released(tmp_path, "three_steps")
    for folder in ("workspace", "shared", "resources"):
        for directory in (root / "contexts").iterdir():
            (directory / folder).mkdir(exist_ok=True)
    turns = (
        *(code_tool_turn(f"Record {i}", f"print('native-{i}')") for i in range(6)),
        code_tool_turn(
            "Request publication", "await me.maintain('retain recent work')"
        ),
        "Finished.",
        "Published.",
        "Read.",
    )
    async with scripted_inference(root, monkeypatch, turns) as inference:
        async with open_lane_host(root) as host:
            server = host_server_state(host.app)
            opened = await _reached(
                server,
                context_id=context,
                predicate=parked,
                what="the upgraded Context",
            )
            released = [e for e in opened.sections.tail if e.kind == "code"]
            assert len(released) == 3
            await converse(host, context, "Record the figures")
            state = await _reached(
                server,
                context_id=context,
                predicate=lambda view: view.sections.head.published_version > 0
                and parked(view),
                what="publication of the mixed window",
            )
            await converse(host, context, "Review")
    first, last = inference.received_payloads[0], inference.received_payloads[-1]
    assert all(_reads(first, entry.id) for entry in released)
    assert not _reads(last, released[0].id)
    assert all(_reads(last, entry.id) for entry in released[1:])
    assert all(_reads(last, f"native-{i}") for i in range(6))
    assert len([e for e in state.sections.tail if e.kind == "code"]) == 9


async def test_a_task_that_waited_for_a_card_goes_on_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, context = _released(tmp_path, "awaiting_approval")
    async with scripted_inference(root, monkeypatch, ["Here."] * 4) as inference:
        async with open_lane_host(root) as host:
            server = host_server_state(host.app)
            opened = await _reached(
                server,
                context_id=context,
                predicate=lambda state: _ended(state) and parked(state),
                what="the upgraded Task to go on and end",
            )
            (released,) = _inferences(opened)
            assert _phase(released) is InferencePhase.SUCCEEDED
            assert released.continued_from is None
            # It went on with one model turn, which read why its code stopped.
            (went_on,) = inference.received_payloads
            assert _reads(went_on, _STOPPED_STEP)
            (stopped,) = (
                item
                for item in opened.code_run_ends
                if item.outcome is CodeRunOutcome.INTERRUPTED
            )
            shown = await host.http.get(
                f"/ui-api/v1/contexts/{context}/code-runs/{stopped.claim.code_run_id}"
            )
            assert shown.status_code == 200, shown.text
            assert shown.json()["code_run"]["status"] == "interrupted"
            (card,) = (
                message
                for message in opened.messages
                if isinstance(message.content, InteractionRequestContent)
            )
            attention = await host.http.get("/ui-api/v1/attention")
            assert attention.status_code == 200, attention.text
            assert [
                asked["message_id"] for asked in attention.json()["pending_requests"]
            ] == [str(card.message_id)]

            async def answer(decision: str) -> int:
                sent = await host.http.post(
                    f"/api/v1/contexts/{context}/channels/messages/respond",
                    json={
                        "channel_id": str(card.channel_id),
                        "reply_to_message_id": str(card.message_id),
                        "response": {"intent": "approval", "decision": decision},
                    },
                    headers=headers(f"answer-{decision}", f"answer-{decision}"),
                )
                return sent.status_code

            assert await answer("approve") == 200
            answered = await _reached(
                server,
                context_id=context,
                predicate=lambda state: len(_inferences(state)) == 2 and parked(state),
                what="the Agent to read the answer",
            )
            assert await answer("deny") == 409
    assert answered.latest_phase is RunPhase.SUCCEEDED
    _, request = inference.received_payloads
    assert _reads(request, f"replying to {card.message_id}")
    assert _reads(request, "Mark the ledger.")


async def test_a_paused_task_resumes_with_the_message_it_held(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, context = _released(tmp_path, "killed_pause")
    async with scripted_inference(root, monkeypatch, ["Done."] * 4) as inference:
        async with open_lane_host(root) as host:
            server = host_server_state(host.app)
            opened = await _reached(
                server,
                context_id=context,
                predicate=parked,
                what="the upgraded Agent to open",
            )
            (released,) = _inferences(opened)
            assert _phase(released) is InferencePhase.PAUSED
            assert opened.record.paused
            shown = await host.http.get(f"/ui-api/v1/contexts/{context}/state")
            assert shown.status_code == 200, shown.text
            assert shown.json()["status"] == "paused"
            assert inference.request_count == 0
            resumed = await host.http.post(
                f"/ui-api/v1/contexts/{context}:resume",
                json={"expected_revision": shown.json()["control_revision"]},
                headers=headers("resume-released", "resume-released"),
            )
            assert resumed.status_code == 200, resumed.text
            continued = await _reached(
                server,
                context_id=context,
                predicate=lambda state: len(_inferences(state)) == 2 and parked(state),
                what="the resumed Agent to answer",
            )
    assert not continued.record.paused
    _, after = _inferences(continued)
    assert after.continued_from == released.origin.operation_id
    assert _phase(after) is InferencePhase.SUCCEEDED
    (request,) = inference.received_payloads
    assert _reads(request, _ASKED)
    assert not continued.open_inputs


_READS_THE_CARD = execute_python_turn(
    "Read the card the earlier work kept.",
    "import json\n"
    "state = await card.state()\n"
    "await me.dashboard.send('card: ' + json.dumps(state, sort_keys=True))",
)


async def test_code_reads_a_card_a_released_task_kept_as_unanswerable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The released Task asked for a confirmation, kept the card in its
    # namespace and ended. New code that reads the card learns that it can no
    # longer be answered.
    root, context = _released(tmp_path, "card_held")
    turns = (_READS_THE_CARD, "Read.")
    async with scripted_inference(root, monkeypatch, turns):
        async with open_lane_host(root) as host:
            server = host_server_state(host.app)
            await _reached(
                server,
                context_id=context,
                predicate=parked,
                what="the upgraded Agent to open",
            )
            await post_directed_message(host, context, "Has anyone answered it?")
            read = await _reached(
                server,
                context_id=context,
                predicate=lambda state: len(_inferences(state)) == 2 and parked(state),
                what="the Agent to read the card",
            )
    (settled,) = (
        item
        for item in read.code_run_ends
        if item.claim.code_run_id
        not in {r.code_run_id for r in read.archived_code_runs}
    )
    assert settled.outcome is CodeRunOutcome.SUCCEEDED, settled.detail
    (sent,) = (
        message.content.text
        for message in read.messages
        if isinstance(message.content, TextMessageContent)
        and message.content.text.startswith("card: ")
    )
    assert '"unanswerable"' in sent, sent


@pytest.mark.parametrize(
    ("scenario", "interrupted"),
    [
        ("stopped_between_steps", False),
        ("killed_effect", False),
        ("goal_revised", True),
    ],
)
async def test_a_task_a_released_host_stopped_goes_on_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, scenario: str, interrupted: bool
) -> None:
    # A plain restart of the released build went on with the Task; the upgrade
    # does the same, with one model turn and no alarm for the person.
    root, context = _released(tmp_path, scenario)
    async with scripted_inference(root, monkeypatch, ["Done."] * 4) as inference:
        async with open_lane_host(root) as host:
            server = host_server_state(host.app)
            ended = await _reached(
                server,
                context_id=context,
                predicate=lambda state: _ended(state) and parked(state),
                what="the upgraded Task to go on and end",
            )
            attention = await host.http.get("/ui-api/v1/attention")
            assert attention.status_code == 200, attention.text
            assert attention.json()["pending_requests"] == []
    (went_on,) = _inferences(ended)
    assert _phase(went_on) is InferencePhase.SUCCEEDED
    (request,) = inference.received_payloads
    assert _reads(request, _STOPPED_STEP) is interrupted
