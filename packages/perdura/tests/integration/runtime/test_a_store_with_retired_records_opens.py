"""An Agent written before the waits and event actions went opens and answers.

A Run executed, the runtime watched its `AGENTS.md`, and the Agent subscribed
to a folder and to a timer. In the store the folder's action is a message and
the timer's is a command. The Agent opens with its history, the folder still
reaches it, and the command's subscription is cancelled rather than run.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from helpers.conversation_runs import post_directed_message
from helpers.first_version_store import write_as_first_version
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_lane_host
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


@pytest.mark.parametrize("asynchronous", [False, True], ids=["step", "native"])
async def test_an_agent_with_retired_records_opens_hears_its_folder_and_answers(
    asynchronous: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", raising=False)
    done = execute_python_turn("Done.", "return")
    async with scripted_inference(
        tmp_path, monkeypatch, (execute_python_turn("Subscribe.", _SUBSCRIBE),)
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
        database = context_store_root(tmp_path, ContextId(str(context))) / "domain.db"
        assert write_as_first_version(
            database,
            actions={
                "file": {"kind": "msg", "text": "A file arrived."},
                "timer": {
                    "kind": "spawn",
                    "call": {
                        "command": ["true"],
                        "env": [],
                        "input": None,
                        "timeout": 30,
                    },
                },
            },
        )
        if asynchronous:
            monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
        for _ in range(4):
            inference.enqueue_response("Read." if asynchronous else done)
        async with open_lane_host(tmp_path) as host:
            server = host_server_state(host.app)
            opened = await wait_for_context_state(
                server,
                context_id=context,
                predicate=_is_idle,
                what="the Agent to open",
            )
            assert _agent_subscriptions(opened) == {
                "file": (0, "active"),
                "timer": (0, "cancelled"),
            }
            history = await host.http.get(
                f"/ui-api/v1/contexts/{context}/history/messages"
            )
            assert history.status_code == 200, history.text
            inbox = context_workspace_root(tmp_path, ContextId(str(context))) / "inbox"
            (inbox / "order.txt").write_text("new")
            woken = await wait_for_context_state(
                server,
                context_id=context,
                predicate=lambda state: _agent_subscriptions(state)["file"][0] == 1
                and len(state.runs) > len(opened.runs)
                and _is_idle(state),
                what="the folder to wake the Agent",
            )
            await post_directed_message(host, context, "Are you there?")
            answered = await wait_for_context_state(
                server,
                context_id=context,
                predicate=lambda state: len(state.runs) > len(woken.runs)
                and _is_idle(state),
                what="the Agent to answer",
            )
    assert answered.runs[-1].phase is RunPhase.SUCCEEDED
