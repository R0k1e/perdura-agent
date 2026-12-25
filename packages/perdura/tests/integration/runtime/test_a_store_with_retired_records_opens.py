"""An Agent a released build ran with event actions opens and answers.

A Task the released v0.1.4 ran subscribed to the files of its workspace with
a message action and to a timer with a command action, created a WorkItem
and waited. Its store upgrades when the Host opens it. The timer goes on and
runs its command as code; each file still hands the Agent the message's text,
and the Agent answers after a restart.
"""

from __future__ import annotations

import json
import re
import shutil
from pathlib import Path

import pytest
from helpers.context_view import ContextView
from helpers.conversation_runs import post_directed_message
from helpers.host_context_observation import parked, wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.queued_inference import scripted_inference
from perdura.abi.execution.run_phase import RunPhase
from perdura.infra.persistence.context.layout import context_workspace_root
from perdura.kernel.context.code_run_state import (
    CodeRunSettlement,
    InferenceAdmission,
)
from perdura.kernel.context.events.models import EventSubscriptionRecord
from perdura.primitive.identities import ContextId

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.execution")]

_RELEASED = (
    Path(__file__).parents[2]
    / "fixtures/persisted/released_step_work_1/retired_subscriptions"
)

# What the person asked for at each file: quotes, lines and other scripts.
_TEXT = """Summarize "yesterday's" mail, then file it under \\inbox.
整理昨天的邮件 — è \t{done}"""


def _reads(request: dict[str, object], text: str) -> bool:
    """Whether one model request shows every word of `text`.

    The two paths escape quotes and line ends differently.
    """

    shown = json.dumps(request, ensure_ascii=False)
    return all(word in shown for word in re.split(r'[\\\s"]+', text))


def _agent_subscriptions(state: ContextView) -> dict[str, EventSubscriptionRecord]:
    return {
        record.subscription.source.kind.value: record
        for record in state.subscriptions
        if record.subscription.origin.value == "agent"
    }


def _inferences(state: ContextView) -> tuple[InferenceAdmission, ...]:
    return tuple(item for item in state.inferences if item.lifecycle is not None)


def _native_inference_count(state: ContextView) -> int:
    """How many Inferences this build ran; the converted one asked nothing."""

    return sum(1 for item in _inferences(state) if item.origin.run_id is None)


def _told_of_a_file(state: ContextView) -> tuple[CodeRunSettlement, ...]:
    """The code of the file subscription that handed the Agent its text.

    The timer runs its command in code of its own, at any time in its hour.
    """

    return tuple(
        end
        for end in state.code_run_ends
        if end.decision is not None and end.decision.reason == _TEXT
    )


def _readers(state: ContextView, message_id: str) -> int:
    return sum(
        message_id
        in map(str, (item.origin.input_message_id, *item.additional_input_ids))
        for item in _inferences(state)
    )


async def test_an_agent_with_retired_records_opens_hears_its_files_and_answers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "instance"
    shutil.copytree(_RELEASED / "instance", root)
    identities = json.loads((_RELEASED / "identities.json").read_text())
    context = ContextId(identities["context_id"])
    # Git keeps no empty directory, so the fixture lacks this one.
    workspace = context_workspace_root(root, context)
    workspace.mkdir()
    async with scripted_inference(root, monkeypatch, ["Read."] * 12) as inference:
        async with open_lane_host(root) as host:
            server = host_server_state(host.app)
            opened = await wait_for_context_state(
                server,
                context_id=context,
                predicate=lambda state: len(_inferences(state)) > 1 and parked(state),
                what="the Agent to go on with the work the Task left",
            )
            # The released Task's work is its first Inference, and nothing ran
            # it again: its CodeRuns are the ones the upgrade converted. The
            # WorkItem it left wakes the Agent.
            released, *woken = _inferences(opened)
            assert released.origin.run_id is not None
            assert woken
            # The released Task ran one Step.
            assert (
                len(
                    [
                        record
                        for record in opened.code_runs
                        if record.inference_id == released.origin.operation_id
                    ]
                )
                == 1
            )
            assert opened.latest_phase is RunPhase.SUCCEEDED
            held = _agent_subscriptions(opened)
            assert {kind: item.status.value for kind, item in held.items()} == {
                "file": "active",
                "timer": "active",
            }
            assert held["file"].fire_count == 0
            history = await host.http.get(
                f"/ui-api/v1/contexts/{context}/history/messages"
            )
            assert history.status_code == 200, history.text
            asked = inference.request_count
            (workspace / "order.txt").write_text("new")
            # The WorkItem the Task left may remind the Agent too, and the
            # firing waits while that Inference runs: the Agent has heard the
            # file once a request names it and the Context parks after it. Each
            # native Inference asks once, so a state that holds one for every
            # request is not older than the last request.
            woken = await wait_for_context_state(
                server,
                context_id=context,
                predicate=lambda state: _agent_subscriptions(state)["file"].fire_count
                == 1
                and _native_inference_count(state) == inference.request_count
                and any(
                    _reads(request, "order.txt")
                    for request in inference.received_payloads[asked:]
                )
                and parked(state),
                what="the file to wake the Agent",
            )
            firing = next(
                request
                for request in inference.received_payloads[asked:]
                if _reads(request, "order.txt")
            )
            assert _reads(firing, _TEXT)
            assert len(_told_of_a_file(woken)) == 1
            asked_id = await post_directed_message(host, context, "Are you there?")
            answered = await wait_for_context_state(
                server,
                context_id=context,
                predicate=lambda state: _readers(state, asked_id) > 0 and parked(state),
                what="the Agent to answer",
            )
        assert answered.latest_phase is RunPhase.SUCCEEDED
        async with open_lane_host(root) as host:
            last_id = await post_directed_message(host, context, "And after a restart?")
            again = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context,
                predicate=lambda state: _readers(state, last_id) > 0 and parked(state),
                what="the Agent to answer after a restart",
            )
    # The restart neither runs the file's code again nor asks the message twice.
    assert _told_of_a_file(again) == _told_of_a_file(answered)
    assert _readers(again, asked_id) == _readers(again, last_id) == 1
