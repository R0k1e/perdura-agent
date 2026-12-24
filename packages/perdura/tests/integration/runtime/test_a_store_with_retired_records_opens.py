"""An Agent a released build ran with event actions opens and answers.

A Task the released v0.1.4 ran subscribed to the files of its workspace with
a message action and to a timer with a command action, created a WorkItem
and waited. Its store upgrades when the Host opens it. The Agent learns once
that the command's subscription was cancelled, and what the command was;
each file still hands it the message's text, and it answers after a restart.
"""

from __future__ import annotations

import json
import re
import shutil
from pathlib import Path

import pytest
from helpers.conversation_runs import post_directed_message
from helpers.host_context_observation import (
    latest_inference_phase,
    parked,
    wait_for_context_state,
)
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.queued_inference import scripted_inference
from perdura.abi.execution.run_phase import RunPhase
from perdura.infra.persistence.context.layout import context_workspace_root
from perdura.kernel.context.code_run_state import InferenceAdmission
from perdura.kernel.context.state import ContextState
from perdura.primitive.identities import ContextId

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.execution")]

_RELEASED = (
    Path(__file__).parents[2]
    / "fixtures/persisted/released_step_work_1/retired_subscriptions"
)

# What the person asked for at each file: quotes, lines and other scripts.
_TEXT = """Summarize "yesterday's" mail, then file it under \\inbox.
整理昨天的邮件 — è \t{done}"""


_COMMAND = ["bash", "-c", "echo '早' >> log.txt"]
_SCHEDULE = "3600.0"


def _reads(request: dict[str, object], text: str) -> bool:
    """Whether one model request shows every word of `text`.

    The two paths escape quotes and line ends differently.
    """

    shown = json.dumps(request, ensure_ascii=False)
    return all(word in shown for word in re.split(r'[\\\s"]+', text))


def _agent_subscriptions(state: ContextState) -> dict[str, tuple[int, str]]:
    return {
        record.subscription.source.kind.value: (
            record.fire_count,
            record.status.value,
        )
        for record in state.events.subscriptions
        if record.subscription.origin.value == "agent"
    }


def _inferences(state: ContextState) -> tuple[InferenceAdmission, ...]:
    return tuple(
        item for item in state.code_runs.admissions if item.lifecycle is not None
    )


def _native_inference_count(state: ContextState) -> int:
    """How many Inferences this build ran; the converted one asked nothing."""

    return sum(1 for item in _inferences(state) if item.origin.run_id is None)


def _reads_its_last_settlement(state: ContextState) -> bool:
    """Whether the latest inference read the latest CodeRun's settlement."""

    latest = _inferences(state)[-1]
    return state.code_runs.records[-1].settled_message_id in (
        latest.origin.input_message_id,
        *latest.additional_input_ids,
    )


async def test_an_agent_with_retired_records_opens_hears_its_files_and_answers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "instance"
    shutil.copytree(_RELEASED / "instance", root)
    identities = json.loads((_RELEASED / "identities.json").read_text())
    context = ContextId(identities["context_id"])
    async with scripted_inference(root, monkeypatch, ["Read."] * 12) as inference:
        async with open_lane_host(root) as host:
            server = host_server_state(host.app)
            opened = await wait_for_context_state(
                server,
                context_id=context,
                predicate=lambda state: _agent_subscriptions(state).get("timer")
                == (0, "cancelled")
                and len(_inferences(state)) > 1
                and parked(state)
                and _reads_its_last_settlement(state),
                what="the Agent to read what the upgrade cancelled",
            )
            # The released Task's work is its first Inference, and nothing ran
            # it again: its CodeRuns are the ones the upgrade converted. The
            # cancellation woke the Agent, and so may the WorkItem it left.
            released, *woken = _inferences(opened)
            assert released.origin.run_id is not None
            assert woken
            # The released Task ran one Step.
            assert (
                len(
                    [
                        record
                        for record in opened.code_runs.records
                        if record.inference_id == released.origin.operation_id
                    ]
                )
                == 1
            )
            assert latest_inference_phase(opened) is RunPhase.SUCCEEDED
            cancellation = inference.received_payloads[0]
            assert _reads(cancellation, " ".join((*_COMMAND, _SCHEDULE)))
            assert _agent_subscriptions(opened) == {
                "file": (0, "active"),
                "timer": (0, "cancelled"),
            }
            history = await host.http.get(
                f"/ui-api/v1/contexts/{context}/history/messages"
            )
            assert history.status_code == 200, history.text
            asked = inference.request_count
            workspace = context_workspace_root(root, context)
            (workspace / "order.txt").write_text("new")
            # The WorkItem the Task left may remind the Agent too, and the
            # firing waits while that Inference runs: the Agent has heard the
            # file once a request names it and the Context parks after it. Each
            # native Inference asks once, so a state that holds one for every
            # request is not older than the last request.
            woken = await wait_for_context_state(
                server,
                context_id=context,
                predicate=lambda state: _agent_subscriptions(state)["file"][0] == 1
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
            told = woken.code_runs.settled[-1]
            assert told.decision is not None and told.decision.reason == _TEXT
            await post_directed_message(host, context, "Are you there?")
            answered = await wait_for_context_state(
                server,
                context_id=context,
                predicate=lambda state: len(_inferences(state))
                > len(_inferences(woken))
                and parked(state),
                what="the Agent to answer",
            )
        assert latest_inference_phase(answered) is RunPhase.SUCCEEDED
        async with open_lane_host(root) as host:
            await post_directed_message(host, context, "And after a restart?")
            again = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context,
                predicate=lambda state: len(_inferences(state))
                > len(_inferences(answered))
                and parked(state),
                what="the Agent to answer after a restart",
            )
    assert again.code_runs.settled == answered.code_runs.settled
    assert len(_inferences(again)) == len(_inferences(answered)) + 1
