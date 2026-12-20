"""An Agent written before the waits and event actions went opens and answers.

A Run executed, the runtime watched its `AGENTS.md`, and the Agent subscribed
to a folder and to a timer. In the store the folder's action is a message and
the timer's is a command. The Agent opens with its history. Each file still
hands it the message's text, and it learns once that the command's
subscription was cancelled, and what the command was.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
from helpers.conversation_runs import post_directed_message
from helpers.first_version_store import write_as_first_version
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, headers, open_lane_host
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    execute_python_turn,
    scripted_inference,
)
from perdura.abi.execution.run_phase import RunPhase
from perdura.infra.persistence.context.layout import (
    context_store_root,
    context_workspace_root,
)
from perdura.kernel.context.state import ContextState
from perdura.primitive.identities import ContextId
from perdura.sdk import ContextCreateRequest, ContextCreateSpec, IdempotencyKey
from returns.result import Success

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.execution")]

_SUBSCRIBE = """from pathlib import Path
(Path(me.workspace) / "inbox").mkdir(exist_ok=True)
await events.subscribe(source=events.source.file.watch(["inbox/*.txt"]))
await events.subscribe(source=events.source.timer.every(3600.0, max_fires=3))
return"""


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


def _is_idle(state: ContextState) -> bool:
    return bool(state.runs) and all(run.settled_at is not None for run in state.runs)


async def _revise_instructions(host: LaneHost, context: str) -> None:
    path = f"/ui-api/v1/contexts/{context}"
    current = await host.http.get(path)
    assert current.status_code == 200, current.text
    changed = await host.http.patch(
        path,
        json={
            "expected_revision": current.json()["revision"],
            "instructions": "Watch the inbox and keep the log",
        },
        headers=headers("revise", "revise"),
    )
    assert changed.status_code == 200, changed.text


@pytest.mark.parametrize("asynchronous", [False, True], ids=["step", "native"])
async def test_an_agent_with_retired_records_opens_hears_its_folder_and_answers(
    asynchronous: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", raising=False)
    done = execute_python_turn("Done.", "return")
    async with scripted_inference(
        tmp_path,
        monkeypatch,
        (execute_python_turn("Subscribe.", _SUBSCRIBE), *(done for _ in range(2))),
    ) as inference:
        async with open_lane_host(tmp_path) as host:
            created = await host.sdk.contexts.create(
                ContextCreateRequest(
                    instructions="Watch the inbox",
                    spec=ContextCreateSpec(model_id=SCRIPTED_MODEL_ID, mcp_servers=[]),
                ),
                idempotency_key=IdempotencyKey("inbox"),
            )
            assert isinstance(created, Success), created
            context = created.unwrap().context_id
            await wait_for_context_state(
                host_server_state(host.app),
                context_id=context,
                predicate=lambda state: len(_agent_subscriptions(state)) == 2
                and _is_idle(state),
                what="the Agent to subscribe",
            )
            # A later goal does not end what the person had set up.
            await _revise_instructions(host, str(context))
            await wait_for_context_state(
                host_server_state(host.app),
                context_id=context,
                predicate=lambda state: state.code_runs.goal_revision.value == 1
                and len(state.runs) == 2
                and _is_idle(state),
                what="the Agent to read its revised instructions",
            )
        database = context_store_root(tmp_path, ContextId(str(context))) / "domain.db"
        assert write_as_first_version(
            database,
            actions={
                "file": {"kind": "msg", "text": _TEXT},
                "timer": {
                    "kind": "spawn",
                    "call": {
                        "command": _COMMAND,
                        "env": [],
                        "input": None,
                        "timeout": 30,
                    },
                },
            },
        )
        if asynchronous:
            monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
        inference.load(["Read." if asynchronous else done for _ in range(12)])
        asked = inference.request_count
        async with open_lane_host(tmp_path) as host:
            server = host_server_state(host.app)
            opened = await wait_for_context_state(
                server,
                context_id=context,
                predicate=lambda state: len(state.code_runs.settled) == 1
                and _is_idle(state)
                and state.runs[-1].invocation.wake_message_id
                == state.code_runs.records[0].settled_message_id,
                what="the Agent to read what the upgrade cancelled",
            )
            cancellation = inference.received_payloads[asked]
            assert _reads(cancellation, " ".join((*_COMMAND, _SCHEDULE)))
            assert _agent_subscriptions(opened) == {
                "file": (0, "active"),
                "timer": (0, "cancelled"),
            }
            history = await host.http.get(
                f"/ui-api/v1/contexts/{context}/history/messages"
            )
            assert history.status_code == 200, history.text
            inbox = context_workspace_root(tmp_path, ContextId(str(context))) / "inbox"
            asked = inference.request_count
            (inbox / "order.txt").write_text("new")
            woken = await wait_for_context_state(
                server,
                context_id=context,
                predicate=lambda state: _agent_subscriptions(state)["file"][0] == 1
                and len(state.runs) > len(opened.runs)
                and _is_idle(state),
                what="the folder to wake the Agent",
            )
            firing = inference.received_payloads[asked]
            assert _reads(firing, _TEXT)
            assert _reads(firing, "order.txt")
            told = woken.code_runs.settled[-1]
            assert told.decision is not None and told.decision.reason == _TEXT
            # Steps own the namespace on their Host; an event leaves it alone.
            assert (told.namespace_commit is not None) is asynchronous
            await post_directed_message(host, context, "Are you there?")
            answered = await wait_for_context_state(
                server,
                context_id=context,
                predicate=lambda state: len(state.runs) > len(woken.runs)
                and _is_idle(state),
                what="the Agent to answer",
            )
        assert answered.runs[-1].phase is RunPhase.SUCCEEDED
        async with open_lane_host(tmp_path) as host:
            await post_directed_message(host, context, "And after a restart?")
            again = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context,
                predicate=lambda state: len(state.runs) > len(answered.runs)
                and _is_idle(state),
                what="the Agent to answer after a restart",
            )
    assert again.code_runs.settled == answered.code_runs.settled
    assert len(again.runs) == len(answered.runs) + 1
