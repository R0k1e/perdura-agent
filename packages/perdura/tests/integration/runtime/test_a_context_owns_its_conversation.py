"""A Context's Inferences read and extend one conversation, and name themselves.

Every case drives the public HTTP and SDK boundary of a temporary Instance with
scripted inference. A first Run settles, a later invocation of the same
Context admits the next one, and what the later Run was sent is read back from
the scripted provider's captured requests and the Dashboard's recorded prompt.
"""

from __future__ import annotations

from pathlib import Path

import anyio
import pytest
from helpers.conversation_runs import (
    converse,
    first_step_full_context,
    permitted_workspace_context,
    personal_context_id,
    post_directed_message,
    run_steps,
)
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, headers, open_lane_host
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    SCRIPTED_PROVIDER_API_KEY,
    ExecutePythonTurn,
    NamingAnswer,
    ProviderRefusal,
    QueuedInferenceServer,
    ScriptedModel,
    code_tool_turn,
    scripted_inference,
    write_scripted_models,
)
from helpers.recorded_step import RecordedStepPrompt
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.tool_sandbox_lane_support import owned_context_permissions
from perdura.abi.execution.run_phase import RunPhase
from perdura.infra.persistence.context.layout import context_store_root
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.context.code_run_state import CodeRunOutcome
from perdura.kernel.run.models import SETTLED_RUN_PHASES
from perdura.primitive.identities import ContextId, RunId
from perdura.primitive.text import OBSERVATION_TEXT_CHAR_LIMIT

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = pytest.mark.contract_family("runtime.context")

_OTHER_MODEL_ID = "other-model"


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Insert only fixture message text into a fixed Message lookup and reply program.",
)
def _reply(incoming: str, text: str) -> ExecutePythonTurn:
    return code_tool_turn(
        f"Answering: {text}",
        f"""page = await me.dashboard.messages(limit=20)
request = next(row for row in page["messages"]
               if row["data"].get("text") == {incoming!r})
await me.get(request["message_id"]).reply({text!r})""",
    )


def _recorded_text(prompt: RecordedStepPrompt) -> str:
    return "\n".join(
        message.content
        for message in prompt.full_context
        if isinstance(message.content, str)
    )


def _standing_instructions(prompt: RecordedStepPrompt) -> str:
    lines = _recorded_text(prompt).splitlines()
    (instructions,) = [
        lines[index + 1]
        for index, line in enumerate(lines[:-1])
        if line.startswith("[") and line.endswith(" instructions]")
    ]
    return instructions


def _messages(payload: object) -> list[object]:
    assert isinstance(payload, dict)
    messages = payload["messages"]
    assert isinstance(messages, list)
    return [message for message in messages]


async def _runs(host: LaneHost, context_id: str) -> dict[str, dict[str, object]]:
    page = await host.http.get(f"/ui-api/v1/contexts/{context_id}/inferences")
    assert page.status_code == 200, page.text
    return {str(item["inference_id"]): item for item in page.json()["items"]}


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


async def _await_named(
    host: LaneHost, context_id: str, run_id: str
) -> dict[str, object]:
    await wait_for_context_state(
        host_server_state(host.app),
        context_id=context_id,
        predicate=lambda snapshot: (snapshot.recorded_name(RunId(run_id)) is not None),
        what=f"the recorded name of {run_id}",
    )
    return (await _runs(host, context_id))[run_id]


@pytest.mark.anyio
async def test_a_model_change_continues_the_conversation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    store_root = tmp_path / "model-change"
    turns = (
        _reply("Remember this", "first"),
        "Remembered.",
        _reply("And now this", "second"),
        "Answered.",
    )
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

    assert len(inference.received_payloads) == 4
    first_payload, second_payload = inference.received_payloads[::2]
    assert isinstance(second_payload, dict)
    assert second_payload["model"] == _OTHER_MODEL_ID
    first_request = _messages(first_payload)
    second_request = _messages(second_payload)
    assert second_request[0] == first_request[0]
    assert "Remember this" in str(second_request)
    assert "from you" in str(second_request)
    assert "first" in str(second_request)
    assert len(inference.received_session_ids) == 4
    first_session, second_session = inference.received_session_ids[::2]
    assert first_session is not None and second_session is not None
    assert first_session != second_session
    assert f"# model: {SCRIPTED_MODEL_ID} → {_OTHER_MODEL_ID}" in _recorded_text(
        boundary
    )


@pytest.mark.anyio
async def test_runs_of_one_model_share_one_prompt_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    store_root = tmp_path / "one-session"
    async with scripted_inference(
        store_root,
        monkeypatch,
        (
            _reply("One", "first"),
            "First answered.",
            _reply("Two", "second"),
            "Second answered.",
        ),
    ) as inference:
        async with open_lane_host(store_root) as host:
            context_id = await personal_context_id(host)
            await converse(host, context_id, "One")
            await converse(host, context_id, "Two")
    assert len(inference.received_session_ids) == 4
    first_session, second_session = inference.received_session_ids[::2]
    assert first_session is not None
    assert first_session == second_session


@pytest.mark.anyio
async def test_a_message_keeps_the_context_goal_and_its_own_trigger(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    root = tmp_path / "message-goal"
    async with scripted_inference(
        root, monkeypatch, (_reply("Hello there", "hello"), "Greeting sent.")
    ):
        async with open_lane_host(root) as host:
            context_id = await personal_context_id(host)
            before = await _context(host, context_id)
            execution_id = await converse(host, context_id, "Hello there")
            after = await _context(host, context_id)
            boundary = await first_step_full_context(host, context_id, execution_id)
    assert after["instructions"] == before["instructions"]
    assert "Hello there" in _recorded_text(boundary)


@pytest.mark.anyio
async def test_the_first_run_names_itself_and_its_context(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    store_root = tmp_path / "naming"
    goal = "Track every invoice that arrives this quarter and flag late ones"
    async with scripted_inference(
        store_root,
        monkeypatch,
        (
            code_tool_turn("Starting tracking.", "None"),
            "Tracking started.",
            _reply("Which ones are late?", "flagged"),
            "Flagged.",
        ),
    ) as inference:
        inference.naming_released.clear()
        inference.naming_answers.extend(
            (
                NamingAnswer("Invoice intake", "Quarterly invoices"),
                NamingAnswer("Late invoice check", "Ignored second title"),
            )
        )
        async with open_lane_host(store_root) as host:
            context_id = await _create_unnamed_context(host, goal)
            first_run = next(iter(await _runs(host, context_id)))
            before_rows = await _runs(host, context_id)
            before_context = await _context(host, context_id)
            inference.naming_released.set()
            first_named = await _await_named(host, context_id, first_run)
            named_context = await _context(host, context_id)
            first_boundary = await first_step_full_context(host, context_id, first_run)
            second_run = await converse(host, context_id, "Which ones are late?")
            second_named = await _await_named(host, context_id, second_run)
            after_second = await _context(host, context_id)
            second_boundary = await first_step_full_context(
                host, context_id, second_run
            )
            first_detail = await host.http.get(
                f"/ui-api/v1/contexts/{context_id}/inferences/{first_run}"
            )
            assert first_detail.status_code == 200, first_detail.text

    assert before_rows[first_run]["name"] == goal
    assert before_rows[first_run]["name_source"] is None
    assert before_rows[first_run]["phase"] == "succeeded"
    assert goal.startswith(str(before_context["title"]).removesuffix("…"))
    assert before_context["title_source"] == "unknown"
    assert (first_named["name"], first_named["name_source"]) == (
        "Invoice intake",
        "auto",
    )
    assert (named_context["title"], named_context["title_source"]) == (
        "Quarterly invoices",
        "auto",
    )
    assert (second_named["name"], second_named["name_source"]) == (
        "Late invoice check",
        "auto",
    )
    assert (after_second["title"], after_second["title_source"]) == (
        "Quarterly invoices",
        "auto",
    )
    assert len(inference.naming_payloads) == 2
    assert all(
        isinstance(payload, dict) and payload["model"] == SCRIPTED_MODEL_ID
        for payload in inference.naming_payloads
    )
    naming_usage = first_detail.json()["naming_usage"]
    assert naming_usage is not None and naming_usage["input_tokens"] > 0
    assert (
        _standing_instructions(first_boundary)
        == _standing_instructions(second_boundary)
        == goal
    )


_WAKES = 3


@pytest.mark.anyio
async def test_runs_its_own_wakes_start_are_not_named(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An Agent woken by successive one-shot timers pays for its first name only."""
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")

    store_root = tmp_path / "wakes"
    goal = "Poll the build until it is green"
    turns = (
        *(
            turn
            for _ in range(_WAKES)
            for turn in (
                code_tool_turn(
                    "Waiting for the build.",
                    "await events.subscribe(source=events.source.timer.after(0.1))",
                ),
                "The timer is armed.",
            )
        ),
        "The build is green.",
    )
    async with scripted_inference(store_root, monkeypatch, turns) as inference:
        inference.naming_answers.append(NamingAnswer("Build polling", "Green build"))
        async with open_lane_host(store_root) as host:
            created = await host.http.post(
                "/ui-api/v1/contexts",
                json={"instructions": goal},
                headers={"Idempotency-Key": "create:wakes"},
            )
            assert created.status_code == 200, created.text
            context_id = str(created.json()["context_id"])
            settled = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context_id,
                predicate=lambda state: (
                    len(state.runs) == _WAKES + 1
                    and all(run.phase in SETTLED_RUN_PHASES for run in state.runs)
                    and state.recorded_name(state.runs[0].invocation.run_id) is not None
                ),
                what="every woken execution to settle and the first to be named",
            )
            rows = await _runs(host, context_id)

    assert len(inference.naming_payloads) == 1
    first, *woken = (run.invocation.run_id for run in settled.runs)
    assert rows[str(first)]["name"] == "Build polling"
    for run_id in woken:
        assert settled.recorded_name(run_id) is None
        assert str(rows[str(run_id)]["name"]).strip()


@pytest.mark.anyio
async def test_a_failed_naming_leaves_the_trigger_excerpt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    store_root = tmp_path / "failed-naming"
    async with scripted_inference(
        store_root, monkeypatch, (_reply("Please summarise my week", "ok"), "Replied.")
    ) as inference:
        inference.naming_answers.append(
            ProviderRefusal(status=400, body={"error": {"message": "refused"}})
        )
        async with open_lane_host(store_root) as host:
            context_id = await personal_context_id(host)
            run_id = await converse(host, context_id, "Please summarise my week")
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await anyio.to_thread.run_sync(
                    inference.naming_requested.wait, RUNTIME_OBSERVATION_BUDGET_SECONDS
                )
            state = host_server_state(host.app).services.runtime.resident_state(
                ContextId(context_id)
            )
            rows = await _runs(host, context_id)

    assert state.recorded_name(RunId(run_id)) is None
    assert rows[run_id]["name"] == "Please summarise my week"
    assert rows[run_id]["name_source"] is None
    assert len(inference.naming_payloads) == 1


@pytest.mark.anyio
async def test_a_context_title_on_either_plane_is_never_overwritten(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    root = tmp_path / "rename"
    turns = (
        code_tool_turn("Starting.", "None"),
        "Started.",
        _reply("And the beans?", "two"),
        "Answered.",
    )
    async with scripted_inference(root, monkeypatch, turns) as inference:
        inference.naming_released.clear()
        inference.naming_answers.extend(
            (
                NamingAnswer("Automatic execution", "Automatic title"),
                NamingAnswer("Second automatic execution"),
            )
        )
        async with open_lane_host(root) as host:
            context_id = await _create_unnamed_context(host, "Plan the garden")
            first_run = next(iter(await _runs(host, context_id)))
            for plane, title in (("api", "Garden draft"), ("ui-api", "My garden")):
                current = await _context(host, context_id)
                renamed = await host.http.patch(
                    f"/{plane}/v1/contexts/{context_id}",
                    json={"expected_revision": current["revision"], "title": title},
                    headers=headers(f"title-{plane}", f"title-{plane}"),
                )
                assert renamed.status_code == 200, renamed.text
            inference.naming_released.set()
            await _await_named(host, context_id, first_run)
            second_run = await converse(host, context_id, "And the beans?")
            await _await_named(host, context_id, second_run)
            rows = await _runs(host, context_id)
            context = await _context(host, context_id)
    assert {row["name_source"] for row in rows.values()} == {"auto"}
    assert (context["title"], context["title_source"]) == ("My garden", "manual")


_LONG_TEXT = "HEAD" + ("y" * OBSERVATION_TEXT_CHAR_LIMIT) + "TAIL"


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Only the fixed long observation text is inserted as a Python literal into a print statement; subsequent CodeRuns read that output.",
)
@pytest.mark.anyio
async def test_a_later_run_reads_what_an_earlier_run_printed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    store_root = tmp_path / "printed"
    print_long = code_tool_turn("Printing a long line.", f"print({_LONG_TEXT!r})")
    finish = _reply("Print the long line", "printed")
    read_back = code_tool_turn(
        "Reading the earlier CodeRun's folded output.",
        """(output,) = list((me.agentdir / "stdout").glob("*.txt"))
length = len(output.read_text())
page = await me.dashboard.messages(limit=20)
request = next(row for row in page["messages"]
               if row["data"].get("text") == "How long was it?")
await me.get(request["message_id"]).reply(str(length))""",
    )
    async with scripted_inference(
        store_root, monkeypatch, (print_long, finish, "Printed.", read_back, "Read.")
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
    assert all(
        code.outcome is CodeRunOutcome.SUCCEEDED for code in state.code_runs.settled
    )
    context_root = context_store_root(store_root, ContextId(context_id))
    assert not (context_root / "runs").exists()


@pytest.mark.anyio
async def test_the_boundary_step_carries_its_message_beside_the_context(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    store_root = tmp_path / "boundary"
    async with scripted_inference(
        store_root,
        monkeypatch,
        (
            _reply("First", "first"),
            "First answered.",
            _reply("Second", "second"),
            "Second answered.",
        ),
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

    assert all(
        code.outcome is CodeRunOutcome.SUCCEEDED for code in state.code_runs.settled
    )
    assert message_id in _recorded_text(second_boundary)
    assert "Second" in _recorded_text(second_boundary)
    run = state.run(RunId(second_run))
    origin = run.invocation.communication_origin
    assert origin is not None and str(origin.message_id) == message_id
    assert any(
        note.input_message_id == origin.message_id for note in state.code_runs.notes
    )
    assert _standing_instructions(first_boundary) == _standing_instructions(
        second_boundary
    )
    assert steps[0].run_id == second_run


@pytest.mark.anyio
async def test_an_event_input_continues_its_context_conversation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    root = tmp_path / "event-conversation"
    subscribe = code_tool_turn(
        "Scheduling a follow-up input.",
        "await events.subscribe(source=events.source.timer.after(0.2))",
    )
    follow_up = code_tool_turn(
        "Following up.", 'await me.dashboard.send("followed up")'
    )
    async with scripted_inference(
        root, monkeypatch, (subscribe, "Scheduled.", follow_up, "Followed up.")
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
            assert all(
                code.outcome is CodeRunOutcome.SUCCEEDED
                for code in state.code_runs.settled
            )
            assert event.fire_count == 1
            assert state.runs[1].invocation.wake_message_id is not None
    first_request, event_request = (
        _messages(payload) for payload in inference.received_payloads[::2]
    )
    assert event_request[0] == first_request[0]
    assert "Schedule a follow-up" in str(event_request)
    assert "event.fired" in str(event_request)
