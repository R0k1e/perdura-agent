"""A Context's inferences read and extend one conversation.

Every case drives the public HTTP and SDK boundary of a temporary Instance with
scripted inference. A first Run settles, a later invocation of the same
Context admits the next one, and what the later Run was sent is read back from
the scripted provider's captured requests and the Dashboard's recorded Step
context.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from helpers.conversation_runs import (
    converse,
    first_step_full_context,
    permitted_workspace_context,
    personal_context_id,
    post_directed_message,
    recorded_sections,
    run_steps,
)
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, headers, open_lane_host
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    SCRIPTED_PROVIDER_API_KEY,
    QueuedInferenceServer,
    ScriptedModel,
    execute_python_turn,
    scripted_inference,
    write_scripted_models,
)
from helpers.tool_sandbox_lane_support import owned_context_permissions
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.notice.agent_context import AgentDataPlaneSectionKind
from perdura.infra.persistence.context.layout import context_store_root
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.run.models import SETTLED_RUN_PHASES
from perdura.primitive.identities import ContextId, RunId
from perdura.primitive.text import OBSERVATION_TEXT_CHAR_LIMIT

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = pytest.mark.contract_family("runtime.context")

_OTHER_MODEL_ID = "other-model"


def _reply_and_return(text: str) -> object:
    return execute_python_turn(
        f"Answering: {text}",
        'request = [item for item in me.mailbox[me.step] if item.meta["authority"] == "user"][-1]\n'
        f"await request.reply({text!r})\nreturn",
    )


def _messages(payload: object) -> list[object]:
    assert isinstance(payload, dict)
    messages = payload["messages"]
    assert isinstance(messages, list)
    return [message for message in messages]


async def _runs(host: LaneHost, context_id: str) -> dict[str, dict[str, object]]:
    page = await host.http.get(f"/ui-api/v1/contexts/{context_id}/inferences")
    assert page.status_code == 200, page.text
    return {str(item["run_id"]): item for item in page.json()["items"]}


async def _context(host: LaneHost, context_id: str) -> dict[str, object]:
    detail = await host.http.get(f"/ui-api/v1/contexts/{context_id}")
    assert detail.status_code == 200, detail.text
    return detail.json()


async def _create_unnamed_context(host: LaneHost, goal: str) -> str:
    created = await host.http.post(
        "/ui-api/v1/contexts",
        json={"instructions": goal},
        headers={"Idempotency-Key": f"create:{goal}"},
    )
    assert created.status_code == 200, created.text
    context_id = str(created.json()["context_id"])
    await wait_for_context_state(
        host_server_state(host.app),
        context_id=context_id,
        predicate=lambda state: bool(state.runs)
        and all(run.phase is RunPhase.SUCCEEDED for run in state.runs),
        what="the creation-admitted execution to settle",
    )
    return context_id


@pytest.mark.anyio
async def test_a_model_change_continues_the_conversation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store_root = tmp_path / "model-change"
    turns = (_reply_and_return("first"), _reply_and_return("second"))
    with QueuedInferenceServer(turns) as inference:
        monkeypatch.setenv("OPENAI_API_KEY", SCRIPTED_PROVIDER_API_KEY)
        await write_scripted_models(
            store_root,
            inference.port,
            (
                ScriptedModel(),
                ScriptedModel(model_id=_OTHER_MODEL_ID, model_name=_OTHER_MODEL_ID),
            ),
        )
        async with open_lane_host(store_root) as host:
            context_id = await personal_context_id(host)
            await converse(host, context_id, "Remember this")
            settings_path = f"/ui-api/v1/contexts/{context_id}/settings"
            current = await host.http.get(settings_path)
            assert current.status_code == 200, current.text
            changed = await host.http.patch(
                settings_path,
                json={
                    "expected_revision": current.json()["revision"],
                    "patch": {"models": {"default_model_id": _OTHER_MODEL_ID}},
                },
                headers=headers("model-change", "model-change"),
            )
            assert changed.status_code == 200, changed.text
            second_run = await converse(host, context_id, "And now this")
            boundary = await first_step_full_context(host, context_id, second_run)

    first_payload, second_payload = inference.received_payloads
    assert isinstance(second_payload, dict)
    assert second_payload["model"] == _OTHER_MODEL_ID
    first_request = _messages(first_payload)
    second_request = _messages(second_payload)
    assert second_request[: len(first_request)] == first_request
    first_session, second_session = inference.received_session_ids
    assert first_session is not None and second_session is not None
    assert first_session != second_session
    (model_change,) = recorded_sections(boundary, "model_change")
    previous, current = model_change.body.removeprefix("# model: ").split(" → ")
    assert (previous, current) == (SCRIPTED_MODEL_ID, _OTHER_MODEL_ID)


@pytest.mark.anyio
async def test_runs_of_one_model_share_one_prompt_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store_root = tmp_path / "one-session"
    async with scripted_inference(
        store_root,
        monkeypatch,
        (_reply_and_return("first"), _reply_and_return("second")),
    ) as inference:
        async with open_lane_host(store_root) as host:
            context_id = await personal_context_id(host)
            await converse(host, context_id, "One")
            await converse(host, context_id, "Two")
    first_session, second_session = inference.received_session_ids
    assert first_session is not None
    assert first_session == second_session


@pytest.mark.anyio
async def test_a_message_keeps_the_context_goal_and_its_own_trigger(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "message-goal"
    async with scripted_inference(root, monkeypatch, (_reply_and_return("hello"),)):
        async with open_lane_host(root) as host:
            context_id = await personal_context_id(host)
            before = await _context(host, context_id)
            execution_id = await converse(host, context_id, "Hello there")
            after = await _context(host, context_id)
            boundary = await first_step_full_context(host, context_id, execution_id)
    assert after["instructions"] == before["instructions"]
    assert boundary.mailbox_items is not None
    assert any(
        item.message.data.get("content") == {"kind": "text", "text": "Hello there"}
        for item in boundary.mailbox_items
    )


_WAKES = 3


@pytest.mark.anyio
async def test_a_context_title_on_either_plane_is_never_overwritten(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "rename"
    async with scripted_inference(
        root, monkeypatch, ("Ready.", "The beans are planned.")
    ) as inference:
        async with open_lane_host(root) as host:
            context_id = await _create_unnamed_context(host, "Plan the garden")
            for plane, title in (("api", "Garden draft"), ("ui-api", "My garden")):
                current = await _context(host, context_id)
                renamed = await host.http.patch(
                    f"/{plane}/v1/contexts/{context_id}",
                    json={"expected_revision": current["revision"], "title": title},
                    headers=headers(f"title-{plane}", f"title-{plane}"),
                )
                assert renamed.status_code == 200, renamed.text
            await converse(host, context_id, "And the beans?")
            rows = await _runs(host, context_id)
            context = await _context(host, context_id)
    assert len(rows) == 2
    assert {row["name_source"] for row in rows.values()} == {None}
    assert (context["title"], context["title_source"]) == ("My garden", "manual")
    assert inference.request_count == 2
    assert inference.exhausted_requests == 0


_LONG_TEXT = "HEAD" + ("y" * OBSERVATION_TEXT_CHAR_LIMIT) + "TAIL"


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Only the fixed long observation text is inserted as a Python literal into a print statement; subsequent Steps read that output.",
)
@pytest.mark.anyio
async def test_a_later_run_reads_what_an_earlier_run_printed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store_root = tmp_path / "printed"
    print_long = execute_python_turn("Printing a long line.", f"print({_LONG_TEXT!r})")
    finish = execute_python_turn(
        "Answering after the print.",
        'await me.mailbox[0][0].reply("printed")\nreturn',
    )
    read_back = execute_python_turn(
        "Reading the earlier Step's folded output.",
        'report = {"length": len((me.agentdir / "stdout" / "0.txt").read_text())}\n'
        'request = [item for item in me.mailbox[me.step] if item.meta["authority"] == "user"][-1]\nawait request.reply(str(report["length"]))\nreturn',
    )
    async with scripted_inference(
        store_root, monkeypatch, (print_long, finish, read_back)
    ):
        async with open_lane_host(store_root) as host:
            context_id = await personal_context_id(host)
            await converse(host, context_id, "Print the long line")
            await converse(host, context_id, "How long was it?")
            from_channel = await host.http.get(
                f"/api/v1/contexts/{context_id}/channels/{operator_channel_id(ContextId(context_id))}/messages"
            )
            assert from_channel.status_code == 200, from_channel.text
            state = host_server_state(host.app).services.runtime.resident_state(
                ContextId(context_id)
            )

    assert {"kind": "text", "text": str(len(_LONG_TEXT) + 1)} in [
        item["data"] for item in from_channel.json()["messages"]
    ]
    assert all(run.phase in SETTLED_RUN_PHASES for run in state.runs)
    context_root = context_store_root(store_root, ContextId(context_id))
    assert not (context_root / "runs").exists()


@pytest.mark.anyio
async def test_the_boundary_step_carries_its_message_beside_the_context(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store_root = tmp_path / "boundary"
    async with scripted_inference(
        store_root,
        monkeypatch,
        (_reply_and_return("first"), _reply_and_return("second")),
    ):
        async with open_lane_host(store_root) as host:
            context_id = await personal_context_id(host)
            first_run = await converse(host, context_id, "First")
            message_id = await post_directed_message(host, context_id, "Second")
            state = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context_id,
                predicate=lambda snapshot: (
                    len(snapshot.runs) == 2
                    and all(run.phase in SETTLED_RUN_PHASES for run in snapshot.runs)
                ),
                what="settlement of the second Run",
            )
            second_run = next(
                str(run.invocation.run_id)
                for run in state.runs
                if str(run.invocation.run_id) != first_run
            )
            first_boundary = await first_step_full_context(host, context_id, first_run)
            second_boundary = await first_step_full_context(
                host, context_id, second_run
            )
            steps = await run_steps(host, context_id, second_run)

    assert second_boundary.mailbox_items is not None
    assert any(
        str(item.message.meta.message_id) == message_id
        and item.message.data.get("content") == {"kind": "text", "text": "Second"}
        for item in second_boundary.mailbox_items
    )
    run = state.run(RunId(second_run))
    origin = run.invocation.communication_origin
    assert origin is not None and str(origin.message_id) == message_id
    assert origin.message_id in state.step(run.step_ids[0]).inbox_message_ids
    assert recorded_sections(second_boundary, AgentDataPlaneSectionKind.CONTEXT)
    assert (
        recorded_sections(second_boundary, AgentDataPlaneSectionKind.NAMESPACE_RECOVERY)
        == ()
    )
    assert recorded_sections(
        first_boundary, AgentDataPlaneSectionKind.CONTEXT
    ) == recorded_sections(second_boundary, AgentDataPlaneSectionKind.CONTEXT)
    assert steps[0].run_id == second_run


@pytest.mark.anyio
async def test_an_event_input_continues_its_context_conversation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "event-conversation"
    subscribe = execute_python_turn(
        "Scheduling a follow-up input.",
        "await events.subscribe(source=events.source.timer.after(0.2))\nawait suspend()",
    )
    follow_up = execute_python_turn(
        "Following up.", 'await me.dashboard.send("followed up")\nreturn'
    )
    async with scripted_inference(
        root, monkeypatch, (subscribe, follow_up)
    ) as inference:
        async with open_lane_host(root) as host:
            context_id = await permitted_workspace_context(host)
            path = f"/ui-api/v1/contexts/{context_id}/permissions"
            permissions = await host.http.get(path)
            changed = await host.http.patch(
                path,
                json={
                    "expected_revision": permissions.json()["revision"],
                    "permissions": owned_context_permissions().model_dump(mode="json"),
                },
                headers=headers("event-permissions", "event-permissions"),
            )
            assert changed.status_code == 200, changed.text
            await post_directed_message(host, context_id, "Schedule a follow-up")
            state = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context_id,
                predicate=lambda snapshot: len(snapshot.runs) == 2
                and all(run.phase in SETTLED_RUN_PHASES for run in snapshot.runs),
                what="the event input's fresh execution to settle",
            )
            agent_events = [
                item
                for item in state.events.subscriptions
                if item.subscription.origin.value == "agent"
            ]
            (event,) = agent_events
            assert event.fire_count == 1
            assert state.runs[1].invocation.wake_message_id is not None
    first_request, event_request = (
        _messages(payload) for payload in inference.received_payloads
    )
    assert event_request[: len(first_request)] == first_request
