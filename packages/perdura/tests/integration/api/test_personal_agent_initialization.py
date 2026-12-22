"""Personal Agent initialization and durable user metadata at the HTTP boundary."""

import ast
import asyncio
import json
import multiprocessing
import shutil
import socket
import sys
import tempfile
from collections.abc import Callable
from contextlib import AsyncExitStack
from hashlib import sha256
from multiprocessing.synchronize import Event as ProcessEvent
from pathlib import Path
from threading import Event

import anyio
import pytest
from helpers.context_completion import RunOutcome, RunOutcomeStatus, run_outcome
from helpers.conversation_runs import (
    converse,
    first_step_full_context,
    personal_context_id,
    recorded_sections,
    run_steps,
)
from helpers.host_context_observation import (
    describe_context_progress,
    wait_for_context_state,
)
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, headers, open_lane_host
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    QueuedInferenceServer,
    ScriptedTurn,
    configure_local_provider,
    execute_python_turn,
    scripted_inference,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.tool_sandbox_lane_support import (
    allow_instance_leavings,
    create_agent_context,
    patch_context_permission_rules,
)
from helpers.wire_recording_origin import WireRecordingOrigin
from perdura.abi.execution.run_inbox_delivery import RunInboxDeliveryPhase
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.notice.agent_context import AgentDataPlaneSectionKind
from perdura.abi.plugin.interaction_protocol import (
    InteractionResponse,
    interaction_answer,
)
from perdura.abi.plugin.permission import (
    ChannelPermissionObject,
    ObjectPermissionRuleDraft,
    PermissionLevel,
    PermissionRequirement,
    PermissionRuleLifetime,
    PermissionRulesDraft,
    PluginBindingPermissionObject,
)
from perdura.app.context_conversation_dispatch import ContextConversationDispatcher
from perdura.app.context_runtime_queries import ContextRuntimeQueries
from perdura.kernel.actor.state import LOCAL_INSTANCE_ID
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.communication.interaction_commands import (
    RESOLVE_INTERACTION,
)
from perdura.kernel.communication.models import InteractionRequestContent
from perdura.kernel.context.state import ContextState
from perdura.kernel.messaging.idempotency import (
    derive_ingress_command_id,
    derive_message_id,
)
from perdura.kernel.run.models import SETTLED_RUN_PHASES, RunRecord
from perdura.primitive.identities import ContextId, MessageId, RunId
from perdura.sdk import (
    ContextCreateRequest,
    ContextCreateSpec,
    IdempotencyKey,
    RunInteractionMode,
)
from pydantic import TypeAdapter
from returns.result import Success

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = pytest.mark.contract_family("public.api")

_OWNED_DEFAULTS = PermissionRulesDraft()


@pytest.mark.anyio
async def test_personal_manual_and_runtime_share_masked_callable_membership(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store_root = tmp_path / "personal-manual"
    isolated_home = tmp_path / "home"
    isolated_home.mkdir()
    monkeypatch.setenv("HOME", str(isolated_home))
    turns = (
        execute_python_turn(
            "Inspect Personal capabilities before choosing an owner.",
            "catalog = await me.capabilities()\n"
            "names = {row['module'] + '.' + row['name'] for row in catalog['tools']['tool_specs']}\n"
            "masked = {'agents.create', 'browser.create', 'shell.new_session'}\n"
            "assert names.isdisjoint(masked)\n"
            "assert {'workspace.open', 'workspace.list'} <= names\n"
            "workspace_info = await man('workspace')",
        ),
        execute_python_turn("Finish after reading the manual results.", "return"),
    )
    async with scripted_inference(store_root, monkeypatch, turns):
        async with open_lane_host(store_root) as host:
            context_id = await personal_context_id(host)
            run_id = await converse(
                host, context_id, "Inspect available work ownership"
            )
            steps = await run_steps(host, context_id, run_id)
            assert all(step.error is None for step in steps), steps


@pytest.mark.anyio
async def test_own_dashboard_reports_need_no_text_specific_grant(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store_root = tmp_path / "owned-reports"
    isolated_home = tmp_path / "home"
    isolated_home.mkdir()
    monkeypatch.setenv("HOME", str(isolated_home))
    turns = (
        execute_python_turn(
            "Report ordinary progress in the owned conversation.",
            'foreign = type(me.dashboard)(channel_id="another-conversation", owner_context_id=me.dashboard.owner_context_id)\n'
            'try:\n    await foreign.send("External report")\n'
            "except OperationFailed:\n    pass\n"
            'else:\n    raise RuntimeError("Other channels still require permission")\n'
            'await me.dashboard.send("Plan recorded")\n'
            'await me.dashboard.send("Deliverable ready")',
        ),
        execute_python_turn("Finish reporting.", "return {}"),
        execute_python_turn(
            "Report a new observation after recovery.",
            'await me.dashboard.send("Later observation")',
        ),
        execute_python_turn("Finish the later report.", "return {}"),
    )
    async with scripted_inference(store_root, monkeypatch, turns):
        async with open_lane_host(store_root) as host:
            result = await host.sdk.contexts.create(
                ContextCreateRequest(
                    instructions="Report progress",
                    spec=ContextCreateSpec(model_id=SCRIPTED_MODEL_ID, mcp_servers=()),
                ),
                idempotency_key=IdempotencyKey("owned-reports"),
            )
            assert isinstance(result, Success), result
            context_id = result.unwrap().context_id
            run_id = await _initial_execution(host, context_id)
            steps = await run_steps(host, context_id, run_id)
            assert all(step.error is None for step in steps), steps
        async with open_lane_host(store_root) as host:
            later_run = await converse(host, context_id, "Report the next observation")
            later_steps = await run_steps(host, context_id, later_run)
            assert all(step.error is None for step in later_steps), later_steps
            channel_id = operator_channel_id(ContextId(context_id))
            history = await host.http.get(
                f"/ui-api/v1/contexts/{context_id}/channels/{channel_id}/messages"
            )
            assert history.status_code == 200, history.text
            reports = [
                row["data"]["text"]
                for row in history.json()["messages"]
                if row["data"].get("text")
                in {"Plan recorded", "Deliverable ready", "Later observation"}
            ]
            assert sorted(reports) == [
                "Deliverable ready",
                "Later observation",
                "Plan recorded",
            ], history.text


@pytest.mark.anyio
async def test_own_dashboard_report_preserves_explicit_object_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store_root = tmp_path / "constrained-report"
    isolated_home = tmp_path / "home"
    isolated_home.mkdir()
    monkeypatch.setenv("HOME", str(isolated_home))
    turn = execute_python_turn(
        "Respect the operator's explicit decision on ordinary reports.",
        'refused = False\ntry:\n    await me.dashboard.send("Blocked report")\n'
        "except OperationFailed:\n    refused = True\nassert refused",
    )
    async with scripted_inference(
        store_root,
        monkeypatch,
        (turn, execute_python_turn("Finish constraint check.", "return {}")),
    ) as inference:
        async with open_lane_host(store_root) as host:

            async def deny_owned_channel(created):
                await patch_context_permission_rules(
                    host.http,
                    created.context_id,
                    PermissionRulesDraft(
                        rules=(
                            ObjectPermissionRuleDraft(
                                object=ChannelPermissionObject(
                                    instance_id=LOCAL_INSTANCE_ID,
                                    context_id=ContextId(created.context_id),
                                    channel_id=operator_channel_id(
                                        ContextId(created.context_id)
                                    ),
                                ),
                                level=PermissionLevel.NONE,
                                lifetime=PermissionRuleLifetime.CONTINUING,
                            ),
                        )
                    ),
                    idempotency_key="deny-owned-report",
                )

            created = await create_agent_context(
                host.sdk,
                "Respect explicit report constraints",
                inference=inference,
                configure_created=deny_owned_channel,
                idempotency_key="constrained-report",
            )
            context_id = created.context_id
            run_id = await _initial_execution(host, context_id)
            steps = await run_steps(host, context_id, run_id)
            assert all(step.error is None for step in steps), steps
            history = await host.http.get(
                f"/ui-api/v1/contexts/{context_id}/channels/{operator_channel_id(ContextId(context_id))}/messages"
            )
            assert history.status_code == 200, history.text
            assert not any(
                row["data"].get("text") == "Blocked report"
                for row in history.json()["messages"]
            )


def _dashboard_history_path(path: str) -> str:
    return path.replace("/api/v1/", "/ui-api/v1/", 1)


async def _initial_execution(
    host: LaneHost, context_id: str, *, settled: bool = True
) -> str:
    await wait_for_context_state(
        host_server_state(host.app),
        context_id=context_id,
        predicate=lambda state: bool(state.runs)
        and (not settled or all(run.phase in SETTLED_RUN_PHASES for run in state.runs)),
        what="the first Context execution" + (" ending" if settled else " admission"),
    )
    page = await host.http.get(f"/ui-api/v1/contexts/{context_id}/inferences")
    assert page.status_code == 200, page.text
    assert len(page.json()["items"]) == 1, page.text
    return str(page.json()["items"][0]["inference_id"])


def _always_allow_entries(document: dict[str, object]) -> list[object]:
    [field] = [
        field
        for field in document["fields"]
        if field["key"] == "execution.always_allow"
    ]
    return field["effective_value"]


async def _set_approval_policy(host: LaneHost, policy: str) -> None:
    response = await host.http.patch(
        "/ui-api/v1/settings/instance",
        json={"execution": {"approval": policy}},
        headers=headers(f"approval-{policy}", f"approval-{policy}"),
    )
    assert response.status_code == 200, response.text


async def _waiting_execution(host: LaneHost, context_id: str) -> str:
    run_id = await _initial_execution(host, context_id, settled=False)
    await wait_for_context_state(
        host_server_state(host.app),
        context_id=context_id,
        predicate=lambda state: state.run(RunId(run_id)).phase is RunPhase.WAITING,
        what="the requesting task explicitly waiting for a human",
    )
    return run_id


async def _reported_value(
    host: LaneHost, context_id: str, execution_id: str, history_path: str
) -> object:
    steps = await run_steps(host, context_id, execution_id)
    step_ids = {str(row.step_id) for row in steps}
    history = await host.http.get(_dashboard_history_path(history_path))
    assert history.status_code == 200, history.text
    reports = [
        row["data"]["text"].removeprefix("answer-report: ")
        for row in history.json()["messages"]
        if (row["meta"].get("origin") or {}).get("code_run_id") in step_ids
        and row["data"].get("text", "").startswith("answer-report: ")
    ]
    assert len(reports) == 1, history.text
    return ast.literal_eval(reports[0])


def _later_runs(snapshot: ContextState, earlier: str) -> tuple[RunRecord, ...]:
    return tuple(run for run in snapshot.runs if str(run.invocation.run_id) != earlier)


def _later_runs_settled(snapshot: ContextState, earlier: str) -> bool:
    later = _later_runs(snapshot, earlier)
    return bool(later) and all(run.phase in SETTLED_RUN_PHASES for run in later)


async def _converse_after_goal(host: LaneHost, context_id: str, text: str) -> str:
    """A completed Goal's conversation uses its exact consumed input receipt."""
    channel = operator_channel_id(ContextId(context_id))
    key = "after-goal-" + sha256(text.encode()).hexdigest()[:32]
    posted = await host.http.post(
        f"/api/v1/contexts/{context_id}/channels/{channel}/messages",
        json={"message": text},
        headers=headers(key, key),
    )
    assert posted.status_code == 200, posted.text
    message_id = MessageId(posted.json()["message_id"])
    state = await wait_for_context_state(
        host_server_state(host.app),
        context_id=context_id,
        predicate=lambda state: any(
            delivery.phase is RunInboxDeliveryPhase.CONSUMED
            and state.run(delivery.run_id).phase in SETTLED_RUN_PHASES
            for delivery in state.inbox.deliveries_of_message(message_id)
        ),
        what="the exact post-Goal input consumed by a settled receiver",
    )
    [delivery] = [
        delivery
        for delivery in state.inbox.deliveries_of_message(message_id)
        if delivery.phase is RunInboxDeliveryPhase.CONSUMED
    ]
    return str(delivery.run_id)


async def _await_later_runs_settled(
    host: LaneHost, context_id: str, earlier: str
) -> list[dict[str, object]]:
    """Await every Run admitted after `earlier` settling, then read their rows."""
    await wait_for_context_state(
        host_server_state(host.app),
        context_id=context_id,
        predicate=lambda snapshot: _later_runs_settled(snapshot, earlier),
        what=f"settlement of the Runs admitted after {earlier}",
    )
    page = await host.http.get(f"/ui-api/v1/contexts/{context_id}/inferences")
    assert page.status_code == 200, page.text
    return [row for row in page.json()["items"] if row["inference_id"] != earlier]


@pytest.mark.anyio
async def test_personal_role_and_user_metadata_survive_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store_root = tmp_path / "personal-instructions"
    async with scripted_inference(store_root, monkeypatch, ()):
        async with open_lane_host(store_root) as host:
            personal = await host.http.get("/ui-api/v1/personal-context")
            assert personal.status_code == 200, personal.text
            context_id = personal.json()["context_id"]
            path = f"/ui-api/v1/contexts/{context_id}"
            initial = await host.http.get(_dashboard_history_path(path))
            assert initial.status_code == 200, initial.text
            role_instructions = initial.json()["instructions"]
            assert role_instructions.strip()
            assert initial.json()["responsible"]["driver"]["description"] == ""
            runs = await host.http.get(f"{path}/inferences")
            assert runs.status_code == 200, runs.text
            assert runs.json()["items"] == []
            changed = await host.http.patch(
                f"/api/v1/contexts/{context_id}",
                json={
                    "expected_revision": initial.json()["revision"],
                    "title": "My assistant",
                },
                headers=headers("personal-metadata", "personal-metadata"),
            )
            assert changed.status_code == 200, changed.text
        async with open_lane_host(store_root) as restarted:
            detail = await restarted.http.get(_dashboard_history_path(path))
            assert detail.status_code == 200, detail.text
            assert (detail.json()["title"], detail.json()["instructions"]) == (
                "My assistant",
                role_instructions,
            )
            runs = await restarted.http.get(f"{path}/inferences")
            assert runs.status_code == 200, runs.text
            assert runs.json()["items"] == []


@pytest.mark.anyio
async def test_directed_message_after_settlement_admits_a_new_run_in_same_agent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store_root = tmp_path / "settled-agent-message"
    initial_turn = execute_python_turn(
        "Disable IM for later work and finish the current request.",
        'await workspace.plugins.disable("weixin")\nawait workspace.plugins.disable("im")\nreturn {"handled": True}',
    )
    follow_up_turn = execute_python_turn(
        "Answer the directed follow-up without the IM package.",
        'await next(item for item in me.mailbox[me.step] if item.meta["authority"] == "user" and isinstance(item.gist, dict) and item.gist.get("content", {}).get("kind") == "text").reply("Follow-up handled without IM")\nreturn {}',
    )
    async with scripted_inference(
        store_root, monkeypatch, (initial_turn, follow_up_turn)
    ) as inference:
        async with open_lane_host(store_root) as host:

            async def configure_plugins(created):
                await patch_context_permission_rules(
                    host.http,
                    created.context_id,
                    PermissionRulesDraft(
                        rules=tuple(
                            ObjectPermissionRuleDraft(
                                object=PluginBindingPermissionObject(
                                    instance_id=LOCAL_INSTANCE_ID,
                                    context_id=ContextId(created.context_id),
                                    package_name=name,
                                ),
                                level=PermissionLevel.READ_WRITE,
                                lifetime=PermissionRuleLifetime.CONTINUING,
                            )
                            for name in ("im", "weixin")
                        )
                    ),
                    idempotency_key="initial-plugin-authority",
                )
                await allow_instance_leavings(
                    host.http,
                    (("plugin-change", "im"), ("plugin-change", "weixin")),
                    idempotency_key="always-allow-im-and-weixin",
                )

            initial = await create_agent_context(
                host.sdk,
                "Complete the initial request",
                inference=inference,
                configure_created=configure_plugins,
                idempotency_key="initial-request",
            )
            context_id = initial.context_id
            initial_run_id = await _initial_execution(host, context_id)
            channel_id = operator_channel_id(ContextId(context_id))
            path = f"/api/v1/contexts/{context_id}/channels/{channel_id}/messages"
            posted = await host.http.post(
                path,
                json={"message": "Handle a follow-up request"},
                headers=headers("follow-up", "follow-up"),
            )
            assert posted.status_code == 200, posted.text
            message_id = posted.json()["message_id"]
            later = await _await_later_runs_settled(host, context_id, initial_run_id)
            if later[0]["phase"] != "succeeded":
                history = await host.http.get(_dashboard_history_path(path))
                run_diagnostics: list[str] = []
                for run in later:
                    outcome = await _outcome(host, context_id)
                    run_diagnostics.append(repr((outcome.status, outcome.error)))
                    run_path = f"/ui-api/v1/contexts/{context_id}/inferences/{run['inference_id']}"
                    run_detail = await host.http.get(run_path)
                    steps = await host.http.get(
                        f"/ui-api/v1/contexts/{context_id}/code-runs?inference_id={run['inference_id']}"
                    )
                    run_diagnostics.extend((run_detail.text, steps.text))
                    if steps.status_code == 200:
                        for step in steps.json()["items"]:
                            step_detail = await host.http.get(
                                f"/ui-api/v1/contexts/{context_id}/code-runs/{step['code_run_id']}"
                            )
                            run_diagnostics.append(repr(step_detail.json()["error"]))
                pytest.fail(
                    f"Follow-up did not succeed: runs={later!r}; "
                    f"messages={history.text}; requests={inference.request_count}; "
                    f"details={run_diagnostics}"
                )
            assert later[0]["context_id"] == context_id
            for run_id, im_disabled in (
                (initial_run_id, False),
                (later[0]["inference_id"], True),
            ):
                configuration = await host.http.get(
                    f"/ui-api/v1/contexts/{context_id}/plugins",
                    params={"inference_id": run_id},
                )
                assert configuration.status_code == 200, configuration.text
                for name in ("im", "weixin"):
                    binding = next(
                        item
                        for item in configuration.json()["bindings"]
                        if item["name"] == name
                    )
                    assert binding["disabled"] is im_disabled
            history = await host.http.get(_dashboard_history_path(path))
            assert history.status_code == 200, history.text
            message = next(
                row
                for row in history.json()["messages"]
                if row["message_id"] == message_id
            )
            assert [
                delivery["inference_id"]
                for delivery in message["inference_inbox_deliveries"]
            ] == [later[0]["inference_id"]]
            assert [
                row["data"]["text"]
                for row in history.json()["messages"]
                if row["data"].get("text") == "Follow-up handled without IM"
            ] == ["Follow-up handled without IM"]
            assert inference.request_count == 2


@pytest.mark.anyio
async def test_a_second_message_continues_the_first_conversation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store_root = tmp_path / "continued-conversation"
    first_turn = execute_python_turn(
        "Answering the first message.",
        'await next(item for item in me.mailbox[me.step] if item.meta["authority"] == "user" and isinstance(item.gist, dict) and item.gist.get("content", {}).get("kind") == "text").reply("Noted your knowledge base")\nreturn',
    )
    second_turn = execute_python_turn(
        "Answering the second message with the first one in view.",
        'await next(item for item in me.mailbox[me.step] if item.meta["authority"] == "user" and isinstance(item.gist, dict) and item.gist.get("content", {}).get("kind") == "text").reply(next(item.gist["content"]["text"] for item in me.mailbox[0] if item.meta["authority"] == "user" and isinstance(item.gist, dict) and item.gist.get("content", {}).get("kind") == "text"))\n'
        "return",
    )
    async with scripted_inference(
        store_root, monkeypatch, (first_turn, second_turn)
    ) as inference:
        async with open_lane_host(store_root) as host:
            context_id = await personal_context_id(host)
            first_run = await converse(host, context_id, "I have a knowledge base")
            settled_first = (
                host_server_state(host.app)
                .services.runtime.resident_state(ContextId(context_id))
                .run(RunId(first_run))
            )
            second_run = await converse(host, context_id, "Create the work first")
            state = host_server_state(host.app).services.runtime.resident_state(
                ContextId(context_id)
            )
            first_steps = await run_steps(host, context_id, first_run)
            second_steps = await run_steps(host, context_id, second_run)
            assert state.run(RunId(second_run)).phase is RunPhase.SUCCEEDED
            boundary = await first_step_full_context(host, context_id, second_run)
            channel = operator_channel_id(ContextId(context_id))
            history_response = await host.http.get(
                f"/api/v1/contexts/{context_id}/channels/{channel}/messages"
            )
            assert history_response.status_code == 200, history_response.text
            history = history_response.json()

    first_request, second_request = (
        payload["messages"]
        for payload in inference.received_payloads
        if isinstance(payload, dict)
    )
    assert len(second_request) > len(first_request)
    assert second_request[: len(first_request)] == first_request
    assert [step.step_seq for step in first_steps] == [0]
    assert [step.step_seq for step in second_steps] == [1]
    assert [
        row["data"]["text"]
        for row in history["messages"]
        if row["data"].get("text") == "I have a knowledge base"
    ] == ["I have a knowledge base"] * 2
    assert state.conversation.head is not None
    assert state.conversation.head.step_id == state.run(RunId(second_run)).step_ids[-1]
    settled_after = state.run(RunId(first_run))
    assert (
        settled_after.phase,
        settled_after.step_ids,
        settled_after.settled_at,
    ) == (
        settled_first.phase,
        settled_first.step_ids,
        settled_first.settled_at,
    )
    assert recorded_sections(boundary, AgentDataPlaneSectionKind.CONTEXT)
    assert boundary.mailbox_items is not None
    assert any(
        item.message.meta.authority.value == "user"
        and item.message.data.get("content")
        == {"kind": "text", "text": "Create the work first"}
        for item in boundary.mailbox_items
    )


# `_late_answer_case` stores the lane here. Writes under /tmp are inside the
# sandbox. A write under /var/tmp is outside it, and `_instance` is unpublished
# host storage, so it never becomes an approval card.
_LATE_ANSWER_STORE = "settled-interaction-answer"


def _outside_root(name: str) -> Path:
    return Path(tempfile.mkdtemp(prefix=f"perdura-{name}-", dir="/var/tmp")).resolve()


async def _outcome(host: LaneHost, context_id: str) -> RunOutcome:
    """How the Context's latest Run stands, read from committed state."""

    return run_outcome(
        await host_server_state(host.app).services.runtime.snapshot(
            ContextId(str(context_id))
        )
    )


def _returned(state: ContextState) -> bool:
    """Whether the Context's latest Run returned."""

    return bool(state.runs) and state.runs[-1].phase is RunPhase.SUCCEEDED


def _first_approval_pending(state: ContextState) -> bool:
    failures = [
        step.terminal
        for step in state.steps
        if step.terminal is not None and step.terminal.error is not None
    ]
    assert not failures, (failures, describe_context_progress(state))
    assert not _returned(state), describe_context_progress(state)
    return any(
        isinstance(message.content, InteractionRequestContent)
        and message.content.request.intent.value == "approval"
        for message in state.communication.messages
    )


async def _answer_inline_cards(host: LaneHost, owner: str, first, response):
    """Join each canonical card; only the exact first request is approved."""
    answered = set()
    card = first
    first_objects = tuple(
        requirement.object
        for permission in first.content.request.permissions
        for requirement in permission.requirements
    )

    def resumed_or_asking(state: ContextState) -> bool:
        failures = [
            step.terminal
            for step in state.steps
            if step.terminal is not None and step.terminal.error is not None
        ]
        assert not failures, (failures, describe_context_progress(state))
        return _returned(state) or any(
            isinstance(message.content, InteractionRequestContent)
            and message.content.request.intent.value == "approval"
            and message.message_id not in answered
            for message in state.communication.messages
        )

    for ordinal in range(8):
        if ordinal:
            assert any(
                requirement.object not in first_objects
                for permission in card.content.request.permissions
                for requirement in permission.requirements
            ), "Allow once must cover repeats of the same object in its Goal"
        answer = await host.http.post(
            f"/api/v1/contexts/{owner}/channels/messages/respond",
            json={
                "channel_id": str(card.channel_id),
                "reply_to_message_id": str(card.message_id),
                "response": response
                if not ordinal
                else {"intent": "approval", "decision": "deny"},
            },
            headers=headers(f"inline-answer-{ordinal}", f"inline-answer-{ordinal}"),
        )
        assert answer.status_code == 200, answer.text
        answered.add(card.message_id)
        state = await wait_for_context_state(
            host_server_state(host.app),
            context_id=owner,
            predicate=resumed_or_asking,
            what="the original effect continuing or another exact approval card",
        )
        if _returned(state):
            return state
        [card] = [
            message
            for message in state.communication.messages
            if isinstance(message.content, InteractionRequestContent)
            and message.content.request.intent.value == "approval"
            and message.message_id not in answered
        ]
    raise AssertionError("The fixed effect exceeded its distinct approval inputs")


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Executes only the fixed temporary-file probes supplied by this module; no dependency acquisition or external program is accepted.",
)
async def _inline_file_approval_case(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    request_code: str,
    responses: tuple[dict[str, object], ...],
    observer_code: str = "",
    expected_output: dict[str, object],
    deny_requested_object: bool = False,
    observation_turns: tuple[ScriptedTurn, ...] | None = None,
    private_markers: tuple[str, ...] = (),
    verify_task_expiry: bool = False,
) -> None:
    """The actual File call waits, then continues in its original Goal and Step."""
    store_root = tmp_path / _LATE_ANSWER_STORE
    if observation_turns is not None:
        assert all(hasattr(turn, "code") for turn in observation_turns)
        observer_code = "\n".join(turn.code for turn in observation_turns)
    turns = (
        execute_python_turn(
            "Continue the original file call after approval.",
            request_code + "\n" + observer_code,
        ),
        execute_python_turn(
            "The completed Goal cannot retain its one-time approval.",
            "try:\n"
            + "\n".join("    " + line for line in request_code.splitlines())
            + "\nexcept Exception:\n    refused = True\nelse:\n    refused = False\nassert refused\nreturn {}",
        ),
    )
    async with scripted_inference(store_root, monkeypatch, turns) as inference:
        async with open_lane_host(store_root) as host:
            created = await host.sdk.contexts.create(
                ContextCreateRequest(
                    instructions="Use the exact approved file",
                    spec=ContextCreateSpec(model_id=SCRIPTED_MODEL_ID, mcp_servers=()),
                ),
                idempotency_key=IdempotencyKey("inline-file-approval"),
            )
            assert isinstance(created, Success), created
            owner = created.unwrap().context_id
            state = await wait_for_context_state(
                host_server_state(host.app),
                context_id=owner,
                predicate=_first_approval_pending,
                what="the original File call's approval card",
            )
            [request] = [
                message
                for message in state.communication.messages
                if isinstance(message.content, InteractionRequestContent)
                and message.content.request.intent.value == "approval"
            ]
            [blocked] = state.steps
            assert blocked.terminal is None
            assert not _returned(state)
            requirements = tuple(
                requirement
                for permission in request.content.request.permissions
                for requirement in permission.requirements
            )
            assert requirements
            if deny_requested_object:
                await patch_context_permission_rules(
                    host.http,
                    owner,
                    PermissionRulesDraft(
                        rules=tuple(
                            ObjectPermissionRuleDraft(
                                object=requirement.object,
                                level=PermissionLevel.NONE,
                                lifetime=PermissionRuleLifetime.CONTINUING,
                            )
                            for requirement in requirements
                        )
                    ),
                    idempotency_key="stored-file-none",
                )
            assert len(responses) == 1
            final = await _answer_inline_cards(host, owner, request, responses[0])
            assert _returned(final)
            assert final.steps[0].step_id == blocked.step_id
            assert final.steps[0].terminal is not None
            assert final.steps[0].terminal.error is None, final.steps[0].terminal
            assert len(final.steps) == 1
            channel = operator_channel_id(ContextId(owner))
            path = f"/ui-api/v1/contexts/{owner}/channels/{channel}/messages"
            received = await _reported_value(host, owner, str(blocked.run_id), path)
            assert received == expected_output
            assert not any(
                rule.approval_message_id == request.message_id
                for rule in final.record.declarations.permissions.rules
            )
            settings = await host.http.get("/ui-api/v1/settings/instance")
            assert settings.status_code == 200, settings.text
            assert _always_allow_entries(settings.json()) == []
            if verify_task_expiry:
                await _set_approval_policy(host, "never")
                later = await _converse_after_goal(
                    host, owner, "Attempt the same write in a later Goal"
                )
                later_steps = await run_steps(host, owner, later)
                assert len(later_steps) == 1, later_steps
                assert all(step.error is None for step in later_steps), later_steps
            for marker in private_markers:
                assert marker not in json.dumps(inference.received_payloads)


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The scripted approval turns use fixed scenario snippets, loopback endpoints and temporary file paths; these inputs do not request dependency acquisition.",
)
async def _late_answer_case(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    request_code: str,
    responses: tuple[dict[str, object], ...],
    observer_code: str = 'report = {"input_count": len(me.mailbox[me.step])}\nawait me.dashboard.send("answer-report: " + repr(report))\nreturn {}',
    expected_output: dict[str, object] | None = None,
    deny_requested_object: bool = False,
    restart_after_consumption: bool = False,
    expected_mailbox_answer: bool = False,
    rules_before_answer: PermissionRulesDraft | None = None,
    verify_task_expiry: bool = False,
    private_markers: tuple[str, ...] = (),
    observation_turns: tuple[ScriptedTurn, ...] | None = None,
) -> None:
    """Keep one task goal live while each canonical answer is consumed once."""
    store_root = tmp_path / _LATE_ANSWER_STORE
    ask = execute_python_turn(
        "Ask the person and finish this invocation.",
        request_code + "\nawait suspend()",
    )
    if observation_turns is not None:
        assert len(responses) == 1, "Scripted observation turns serve one answer"
    turns = (
        ask,
        *(
            observation_turns
            if observation_turns is not None
            else tuple(
                execute_python_turn(
                    "Read the later canonical answer in this invocation.",
                    observer_code
                    if index == len(responses) - 1
                    else observer_code.removesuffix("return {}") + "await suspend()",
                )
                for index in range(len(responses))
            )
        ),
    )
    async with scripted_inference(store_root, monkeypatch, turns) as inference:
        async with AsyncExitStack() as hosts:
            host = await hosts.enter_async_context(open_lane_host(store_root))
            result = await host.sdk.contexts.create(
                ContextCreateRequest(
                    instructions="Ask for confirmation",
                    spec=ContextCreateSpec(
                        model_id=SCRIPTED_MODEL_ID,
                        mcp_servers=(),
                    ),
                ),
                idempotency_key=IdempotencyKey("ask-before-return"),
            )
            assert isinstance(result, Success), result
            initial = result.unwrap()
            context_id = initial.context_id
            initial_run_id = await _initial_execution(host, context_id, settled=False)
            initial_run = RunId(initial_run_id)

            def explicit_human_answer_is_waiting(snapshot: ContextState) -> bool:
                # WAITING is in SETTLED_RUN_PHASES; only an ended run is a miss.
                run = snapshot.run(initial_run)
                if run.phase in SETTLED_RUN_PHASES - {RunPhase.WAITING}:
                    terminals = [
                        (
                            str(step.step_id),
                            step.terminal.kind.value,
                            None
                            if step.terminal.error is None
                            else step.terminal.error.developer.summary,
                        )
                        for step in snapshot.steps
                        if step.run_id == initial_run and step.terminal is not None
                    ]
                    raise AssertionError(
                        "the explicit human-answer suspension settled before an answer; "
                        f"phase={run.phase.value} error={run.error} "
                        f"step_terminals={terminals}; "
                        f"{describe_context_progress(snapshot)}"
                    )
                return run.phase is RunPhase.WAITING

            await wait_for_context_state(
                host_server_state(host.app),
                context_id=context_id,
                predicate=explicit_human_answer_is_waiting,
                what="the explicit human-answer suspension",
            )
            if "request_approval" in request_code:
                await _set_approval_policy(host, "never")
            channel_id = str(operator_channel_id(ContextId(context_id)))
            history_path = (
                f"/api/v1/contexts/{context_id}/channels/{channel_id}/messages"
            )
            history = await host.http.get(_dashboard_history_path(history_path))
            assert history.status_code == 200, history.text
            # Each response answers the earliest unanswered request of its intent.
            pending = sorted(
                (
                    row
                    for row in history.json()["messages"]
                    if row["data"].get("kind") == "interaction_request"
                ),
                key=lambda row: row["created_at"],
            )
            assert len(pending) == len(responses), history.text
            requests = []
            for response in responses:
                request = next(
                    row
                    for row in pending
                    if row["data"]["request"]["intent"] == response["intent"]
                )
                pending.remove(request)
                requests.append(request)
            if deny_requested_object or rules_before_answer is not None:
                current = await host.http.get(
                    f"/ui-api/v1/contexts/{context_id}/permissions"
                )
                assert current.status_code == 200, current.text
                current_draft = PermissionRulesDraft.model_validate(
                    {
                        "rules": [
                            {
                                key: rule[key]
                                for key in ("id", "object", "level", "lifetime")
                            }
                            for rule in current.json()["local_permissions"]["rules"]
                        ]
                    }
                )
                additions = (
                    () if rules_before_answer is None else rules_before_answer.rules
                )
                if deny_requested_object:
                    additions += tuple(
                        ObjectPermissionRuleDraft(
                            object=TypeAdapter(PermissionRequirement)
                            .validate_python(requirement)
                            .object,
                            level=PermissionLevel.NONE,
                            lifetime=PermissionRuleLifetime.CONTINUING,
                        )
                        for request in requests
                        if request["data"]["request"]["intent"] == "approval"
                        for permission in request["data"]["request"]["permissions"]
                        for requirement in permission["requirements"]
                    )
                await patch_context_permission_rules(
                    host.http,
                    context_id,
                    PermissionRulesDraft(rules=(*current_draft.rules, *additions)),
                    idempotency_key="current-object-authority",
                )
            answered_runs = {initial_run_id}
            for index, (request, response) in enumerate(
                zip(requests, responses, strict=True)
            ):
                facet = f"answer {index} ({response['intent']})"
                secret = response["intent"] == "collect_secret"
                answer_key = f"later-answer-{index}"
                payload = {
                    "channel_id": channel_id,
                    "reply_to_message_id": request["message_id"],
                    **(
                        {
                            "scope": "context",
                            "answers": [
                                {
                                    "field_key": "credential",
                                    "value": "disposable-secret-answer",
                                }
                            ],
                        }
                        if secret
                        else {"response": response}
                    ),
                }
                plane, action = (
                    ("ui-api", "respond-secret") if secret else ("api", "respond")
                )
                path = f"/{plane}/v1/contexts/{context_id}/channels/messages/{action}"
                answered = await host.http.post(
                    path, json=payload, headers=headers(answer_key, answer_key)
                )
                assert answered.status_code == 200, (facet, answered.text)
                retried = await host.http.post(
                    path,
                    json=payload,
                    headers=headers(f"{answer_key}-retry", answer_key),
                )
                assert retried.status_code == 200, (facet, retried.text)
                assert retried.json()["message_id"] == answered.json()["message_id"], (
                    facet
                )
                duplicate = await host.http.post(
                    path,
                    json=payload,
                    headers=headers(f"distinct-{answer_key}", f"distinct-{answer_key}"),
                )
                assert duplicate.status_code == 409, (facet, duplicate.text)
                await wait_for_context_state(
                    host_server_state(host.app),
                    context_id=context_id,
                    predicate=lambda snapshot: any(
                        str(run.invocation.run_id) not in answered_runs
                        for run in snapshot.runs
                    )
                    and all(
                        run.phase in {*SETTLED_RUN_PHASES, RunPhase.WAITING}
                        for run in snapshot.runs
                    ),
                    what=f"the Run admitted by {facet} finishing its explicit turn",
                )
                runs = await host.http.get(
                    f"/ui-api/v1/contexts/{context_id}/inferences"
                )
                assert runs.status_code == 200, runs.text
                later = [
                    row
                    for row in runs.json()["items"]
                    if row["inference_id"] not in answered_runs
                ]
                assert len(later) == 1, (facet, runs.text)
                answered_runs.add(later[0]["inference_id"])
                expected_phase = (
                    "succeeded" if index == len(responses) - 1 else "waiting"
                )
                if later[0]["phase"] != expected_phase:
                    run_path = f"/ui-api/v1/contexts/{context_id}/code-runs"
                    step_page = await host.http.get(
                        f"{run_path}?inference_id={later[0]['inference_id']}"
                    )
                    assert step_page.status_code == 200, step_page.text
                    failures = []
                    for step in step_page.json()["items"]:
                        detail = await host.http.get(
                            f"/ui-api/v1/contexts/{context_id}/code-runs/{step['code_run_id']}"
                        )
                        assert detail.status_code == 200, detail.text
                        failures.append(
                            {
                                "code_run_id": step["code_run_id"],
                                "code": detail.json()["code"],
                                "error": detail.json()["error"],
                            }
                        )
                    pytest.fail(f"Later invocation of {facet} failed: {failures!r}")
                final_history = await host.http.get(
                    _dashboard_history_path(history_path)
                )
                assert final_history.status_code == 200, final_history.text
                answer = next(
                    row
                    for row in final_history.json()["messages"]
                    if row["message_id"] == answered.json()["message_id"]
                )
                canonical_response = answer["data"]["response"]
                if secret:
                    _value_to_redact_1 = "disposable-secret-answer"
                    assert _value_to_redact_1 not in final_history.text
                    (binding,) = canonical_response["answers"]
                    assert binding["field_key"] == "credential"
                    assert binding["secret_name"]
                    assert binding["secret_revision"]
                else:
                    assert canonical_response == TypeAdapter(
                        InteractionResponse
                    ).validate_python(response).model_dump(mode="json"), facet
                assert (
                    answer["meta"]["reply_parent"]["message_id"]
                    == request["message_id"]
                ), facet
                assert [
                    (item["inference_id"], item["phase"])
                    for item in answer["inference_inbox_deliveries"]
                ] == [(later[0]["inference_id"], "consumed")], facet
                if expected_output is not None or expected_mailbox_answer:
                    received = await _reported_value(
                        host, context_id, later[0]["inference_id"], history_path
                    )
                    assert received == (
                        {
                            "answer": interaction_answer(
                                response_message_id=answered.json()["message_id"],
                                response=TypeAdapter(
                                    InteractionResponse
                                ).validate_python(canonical_response),
                            )
                        }
                        if expected_mailbox_answer
                        else expected_output
                    ), facet
            for marker in private_markers:
                assert marker not in json.dumps(inference.received_payloads)
            old_result = await _outcome(host, context_id)
            assert old_result.status is RunOutcomeStatus.RETURNED, old_result.error
            if verify_task_expiry:
                policy = await host.http.get(
                    f"/ui-api/v1/contexts/{context_id}/permissions"
                )
                assert policy.status_code == 200, policy.text
                request_ids = {request["message_id"] for request in requests}
                assert not [
                    rule
                    for scope in policy.json()["effective_scopes"]
                    for rule in scope["permissions"]["rules"]
                    if rule["approval_message_id"] in request_ids
                    and rule["lifetime"] == "task"
                ]
            if restart_after_consumption:
                await hosts.aclose()
                host = await hosts.enter_async_context(open_lane_host(store_root))
                replayed = await host.http.post(
                    path,
                    json=payload,
                    headers=headers("restarted-answer", answer_key),
                )
                assert replayed.status_code == 200, replayed.text
                assert replayed.json()["message_id"] == answered.json()["message_id"]
                restored = await host.http.get(_dashboard_history_path(history_path))
                assert restored.status_code == 200, restored.text
                restored_answer = next(
                    row
                    for row in restored.json()["messages"]
                    if row["message_id"] == answered.json()["message_id"]
                )
                assert (
                    restored_answer["inference_inbox_deliveries"]
                    == answer["inference_inbox_deliveries"]
                )
                restored_runs = await host.http.get(
                    f"/ui-api/v1/contexts/{context_id}/inferences"
                )
                assert restored_runs.status_code == 200, restored_runs.text
                assert {
                    row["inference_id"] for row in restored_runs.json()["items"]
                } == {
                    initial_run_id,
                    later[0]["inference_id"],
                }


def _approval_request(plugin: str) -> str:
    return (
        'me.dashboard.request_approval(permissions=[{"requirements": [{"object": {"kind": "plugin_binding", '
        f'"instance_id": {str(LOCAL_INSTANCE_ID)!r}, "context_id": me.context.context_id, "package_name": {plugin!r}'
        '}, "level": "read_write"}], "reason": "Control the optional transport"}])'
    )


@pytest.mark.anyio
async def test_each_typed_answer_reaches_a_later_invocation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # One initial Run raises every typed request; each answer admits its own
    # later Run. The approvals name distinct permissions so that no request
    # joins another's pending one, and the durable "always" answer comes last.
    await _late_answer_case(
        tmp_path,
        monkeypatch,
        request_code="\n".join(
            (
                'me.dashboard.request_input("Input", "Provide it.", fields=[{"key": "name", "label": "Name"}])',
                'me.dashboard.request_choice("Choose", "Pick one.", question="Which?", options=[{"value": "north", "label": "North"}, {"value": "south", "label": "South"}])',
                'me.dashboard.request_choices("Choose", "Pick any.", question="Which?", options=[{"value": "north", "label": "North"}, {"value": "south", "label": "South"}])',
                'me.dashboard.request_secret("Credential", "Provide it.", fields=["credential"], scope="context")',
                _approval_request("email"),
                _approval_request("weixin"),
                _approval_request("telegram"),
            )
        ),
        responses=(
            {
                "intent": "collect_input",
                "answers": [{"field_key": "name", "value": "Ada"}],
            },
            {"intent": "choose_one", "selected_value": "north"},
            {"intent": "choose_many", "selected_values": ["north"]},
            {"intent": "collect_secret"},
            {"intent": "approval", "decision": "approve"},
            {"intent": "approval", "decision": "deny"},
            {"intent": "approval", "decision": "always"},
        ),
        observer_code='report = {"answer": next(item.gist["content"]["answer"] for item in me.mailbox[me.step] if isinstance(item.gist, dict) and item.gist.get("content", {}).get("kind") == "interaction_response")}\nawait me.dashboard.send("answer-report: " + repr(report))\nreturn {}',
        expected_mailbox_answer=True,
    )


class _HoldSecondConversationTurn(QueuedInferenceServer):
    def __init__(self, responses: tuple[ScriptedTurn, ...]) -> None:
        super().__init__(responses)
        self.held = Event()
        self.release = Event()

    def _select_response(self) -> ScriptedTurn:
        selected = super()._select_response()
        if self.request_count == 2:
            self.held.set()
            if not self.release.wait(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                raise RuntimeError(
                    "Conversation race driver did not release the held turn"
                )
        return selected


@pytest.mark.anyio
async def test_answer_committing_before_settlement_is_not_stranded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store_root = tmp_path / "answer-settlement-race"
    turns = (
        execute_python_turn(
            "Ask and suspend for a person.",
            'me.dashboard.request_confirmation("Continue?", "Answer when ready.")\nawait suspend()',
        ),
        execute_python_turn("Finish the old invocation.", 'return {"finished": True}'),
        execute_python_turn(
            "Read the answer in its later invocation.",
            'report = {"input_count": len(me.mailbox[me.step])}\nawait me.dashboard.send("answer-report: " + repr(report))\nreturn {}',
        ),
    )
    with _HoldSecondConversationTurn(turns) as inference:
        await configure_local_provider(store_root, inference.port, monkeypatch)
        async with open_lane_host(store_root) as host:
            started = await host.sdk.contexts.create(
                ContextCreateRequest(
                    instructions="Ask for confirmation",
                    spec=ContextCreateSpec(
                        model_id=SCRIPTED_MODEL_ID,
                        mcp_servers=(),
                    ),
                ),
                idempotency_key=IdempotencyKey("race-request"),
            )
            assert isinstance(started, Success), started
            initial = started.unwrap()
            context_id = initial.context_id
            old_run = await _initial_execution(host, context_id, settled=False)
            try:
                channel_id = str(operator_channel_id(ContextId(context_id)))
                history_path = (
                    f"/api/v1/contexts/{context_id}/channels/{channel_id}/messages"
                )
                await wait_for_context_state(
                    host_server_state(host.app),
                    context_id=context_id,
                    predicate=lambda snapshot: any(
                        isinstance(message.content, InteractionRequestContent)
                        for message in snapshot.communication.messages
                    ),
                    what="the recorded interaction request",
                )
                wake = await host.http.post(
                    history_path,
                    json={
                        "message": "Finish the current invocation while I prepare the answer."
                    },
                    headers=headers("race-wake", "race-wake"),
                )
                assert wake.status_code == 200, wake.text
                held = await anyio.to_thread.run_sync(
                    inference.held.wait, RUNTIME_OBSERVATION_BUDGET_SECONDS
                )
                assert held, (
                    "The second Step must reserve its input before the answer commits"
                )
                active = host_server_state(host.app).services.runtime.resident_state(
                    ContextId(context_id)
                )
                receiving_run = next(
                    str(run.invocation.run_id)
                    for run in active.runs
                    if run.phase is RunPhase.RUNNING
                )
                history = await host.http.get(_dashboard_history_path(history_path))
                assert history.status_code == 200, history.text
                request = next(
                    row
                    for row in history.json()["messages"]
                    if row["data"].get("kind") == "interaction_request"
                )
                posted = await host.http.post(
                    f"/api/v1/contexts/{context_id}/channels/messages/respond",
                    json={
                        "channel_id": channel_id,
                        "reply_to_message_id": request["message_id"],
                        "response": {"intent": "confirmation", "confirmed": True},
                    },
                    headers=headers("racing-answer", "racing-answer"),
                )
                assert posted.status_code == 200, posted.text
            finally:
                inference.release.set()
            await wait_for_context_state(
                host_server_state(host.app),
                context_id=context_id,
                predicate=lambda snapshot: any(
                    item.phase is RunInboxDeliveryPhase.CONSUMED
                    and snapshot.run(item.run_id).phase in SETTLED_RUN_PHASES
                    for item in snapshot.inbox.deliveries_of_message(
                        MessageId(posted.json()["message_id"])
                    )
                ),
                what="the exact racing answer consumed by an ended execution",
            )
            later = await _await_later_runs_settled(host, context_id, old_run)
            assert len(later) == 2, later
            answer_run = next(
                row for row in later if row["inference_id"] != receiving_run
            )
            assert all(row["phase"] == "succeeded" for row in later), later
            final_history = await host.http.get(_dashboard_history_path(history_path))
            assert final_history.status_code == 200, final_history.text
            answer = next(
                row
                for row in final_history.json()["messages"]
                if row["message_id"] == posted.json()["message_id"]
            )
            assert [
                (row["inference_id"], row["phase"])
                for row in answer["inference_inbox_deliveries"]
            ] == [
                (receiving_run, "pending"),
                (answer_run["inference_id"], "consumed"),
            ]
            old_steps = await host.http.get(
                f"/ui-api/v1/contexts/{context_id}/code-runs?inference_id={old_run}"
            )
            assert old_steps.status_code == 200, old_steps.text
            assert inference.request_count == 3


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The approval script inserts quoted local instance and fixed email binding identities; its remaining turns only disable that existing binding, inspect the mailbox, send a report or return, with no dependency acquisition.",
)
async def _late_approval_receiver_case(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    spend_before_return: bool,
) -> None:
    store_root = tmp_path / "late-approval-live-receiver"
    turns = (
        execute_python_turn(
            "Request one actual plugin binding and explicitly wait in the same goal.",
            _approval_request("email") + "\nawait suspend()",
        ),
        execute_python_turn(
            "Use the person's approval on the receiving invocation.",
            'effect = await workspace.plugins.disable("email")\nawait me.dashboard.send("answer-report: " + repr(effect))\nreturn {}'
            if spend_before_return
            else "return {}",
        ),
        execute_python_turn(
            "A workspace approval serves the next request too.",
            'try:\n    await workspace.plugins.disable("email")\n    report = {"refused": False}\nexcept Exception:\n    report = {"refused": True}\nawait me.dashboard.send("answer-report: " + repr(report))\nreturn {}',
        ),
    )
    with _HoldSecondConversationTurn(turns) as inference:
        await configure_local_provider(store_root, inference.port, monkeypatch)
        async with open_lane_host(store_root) as host:
            result = await host.sdk.contexts.create(
                ContextCreateRequest(
                    instructions="Ask for approval",
                    spec=ContextCreateSpec(
                        model_id=SCRIPTED_MODEL_ID,
                        mcp_servers=(),
                    ),
                ),
                idempotency_key=IdempotencyKey("old-approval-request"),
            )
            assert isinstance(result, Success), result
            old = result.unwrap()
            context_id = old.context_id
            old_run_id = await _waiting_execution(host, context_id)
            await _set_approval_policy(host, "never")
            channel_id = str(operator_channel_id(ContextId(context_id)))
            history_path = (
                f"/api/v1/contexts/{context_id}/channels/{channel_id}/messages"
            )
            history = await host.http.get(_dashboard_history_path(history_path))
            assert history.status_code == 200, history.text
            request = next(
                row
                for row in history.json()["messages"]
                if row["data"].get("kind") == "interaction_request"
            )
            try:
                fresh = await host.http.post(
                    history_path,
                    json={"message": "Continue current work"},
                    headers=headers("current-work", "current-work"),
                )
                assert fresh.status_code == 200, fresh.text
                assert await anyio.to_thread.run_sync(
                    inference.held.wait, RUNTIME_OBSERVATION_BUDGET_SECONDS
                )
                approved = await host.http.post(
                    f"/api/v1/contexts/{context_id}/channels/messages/respond",
                    json={
                        "channel_id": channel_id,
                        "reply_to_message_id": request["message_id"],
                        "response": {"intent": "approval", "decision": "approve"},
                    },
                    headers=headers("late-approval", "late-approval"),
                )
                assert approved.status_code == 200, approved.text
            finally:
                inference.release.set()

            def receivers_settled(snapshot: ContextState) -> bool:
                if inference.exhausted_requests:
                    pytest.fail(
                        "Unexpected continuation before single-use delivery settled: "
                        f"{[run.phase.value for run in snapshot.runs]}"
                    )
                return inference.request_count == 3 and _later_runs_settled(
                    snapshot, old_run_id
                )

            await wait_for_context_state(
                host_server_state(host.app),
                context_id=context_id,
                predicate=receivers_settled,
                what="settlement of both receiving Runs",
            )
            page = await host.http.get(f"/ui-api/v1/contexts/{context_id}/inferences")
            assert page.status_code == 200, page.text
            later = [
                row for row in page.json()["items"] if row["inference_id"] != old_run_id
            ]
            assert all(row["phase"] == "succeeded" for row in later), page.text
            assert inference.request_count == 3
            for run in later:
                step_page = await host.http.get(
                    f"/ui-api/v1/contexts/{context_id}/code-runs?inference_id={run['inference_id']}"
                )
                assert step_page.status_code == 200, step_page.text
                if len(step_page.json()["items"]) != 1:
                    first_step = step_page.json()["items"][0]
                    detail = await host.http.get(
                        f"/ui-api/v1/contexts/{context_id}/code-runs/{first_step['code_run_id']}"
                    )
                    assert detail.status_code == 200, detail.text
                    pytest.fail(
                        f"Unexpected first Step failure: {detail.json()['error']!r}; code={detail.json()['code']!r}"
                    )
            assert len(later) == 2, page.text
            plugins = await host.http.get(f"/ui-api/v1/contexts/{context_id}/plugins")
            assert plugins.status_code == 200, plugins.text
            assert (
                next(
                    row for row in plugins.json()["bindings"] if row["name"] == "email"
                )["disabled"]
                is True
            )
            history = await host.http.get(_dashboard_history_path(history_path))
            answer = next(
                row
                for row in history.json()["messages"]
                if row["message_id"] == approved.json()["message_id"]
            )
            consumed = next(
                row
                for row in answer["inference_inbox_deliveries"]
                if row["phase"] == "consumed"
            )
            receiving_result = await _reported_value(
                host, context_id, consumed["inference_id"], history_path
            )
            # Once the first request spent it, the plugin is already disabled.
            assert receiving_result == {"refused": spend_before_return}


@pytest.mark.anyio
async def test_task_approval_covers_the_existing_receiver_until_goal_return(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _late_approval_receiver_case(tmp_path, monkeypatch, spend_before_return=True)


@pytest.mark.anyio
async def test_an_unused_late_approval_serves_the_next_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _late_approval_receiver_case(tmp_path, monkeypatch, spend_before_return=False)


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The selected observer is a fixed show/read permission probe over temporary files; removing its report suffix does not add executable requests.",
)
@pytest.mark.anyio
async def test_file_approval_keeps_the_actual_requested_file_and_read_access(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # An ordinary read is inside the sandbox. A write outside it asks, and
    # Allow once names that path: the other file stays unchanged.
    root = _outside_root("file-grant")
    try:
        selected = root / "selected.txt"
        other = root / "other.txt"
        private_marker = "unapproved-report-content-7c4e"
        selected.write_text("selected evidence", encoding="utf-8")
        other.write_text(private_marker, encoding="utf-8")
        request_code = _automatic_permission_attempt(
            "from pathlib import Path\n"
            f"Path({str(selected)!r}).read_text(encoding='utf-8')\n"
            f"Path({str(selected)!r}).write_text('granted bytes', encoding='utf-8')",
            write=True,
        )
        observer = f"""from pathlib import Path
shown = Path({str(selected)!r}).read_text(encoding="utf-8")
Path({str(selected)!r}).write_text("granted bytes", encoding="utf-8")
try:
    Path({str(other)!r}).write_text("unexpected overwrite", encoding="utf-8")
    other_write_refused = False
except Exception:
    other_write_refused = True
report = {{"selected_shown": shown == "granted bytes", "other_write_refused": other_write_refused}}
await me.dashboard.send("answer-report: " + repr(report))
return {{}}"""
        await _inline_file_approval_case(
            tmp_path,
            monkeypatch,
            request_code=request_code,
            responses=({"intent": "approval", "decision": "approve"},),
            observation_turns=(
                execute_python_turn(
                    "Explicitly retry the requested file after its actual approval.",
                    observer.removesuffix(
                        '\nawait me.dashboard.send("answer-report: " + repr(report))\nreturn {}'
                    ),
                ),
                execute_python_turn(
                    "Read the shown file observation, then return the held report.",
                    'await me.dashboard.send("answer-report: " + repr(report))\nreturn {}',
                ),
            ),
            private_markers=(private_marker,),
            verify_task_expiry=True,
            expected_output={
                "selected_shown": True,
                "other_write_refused": True,
            },
        )
        assert selected.read_text(encoding="utf-8") == "granted bytes"
        assert other.read_text(encoding="utf-8") == private_marker
    finally:
        shutil.rmtree(root)


@pytest.mark.anyio
async def test_actual_directory_approval_reuses_reads_without_write_or_symlink_escape(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Listing an ordinary directory is inside the sandbox. A write outside it
    # asks for that path. Allow once does not cover a sibling or a symlink
    # whose canonical path is a different file.
    root = _outside_root("directory-grant")
    try:
        directory = root / "requested-directory"
        directory.mkdir()
        first = directory / "first.txt"
        second = directory / "second.txt"
        first.write_text("first evidence", encoding="utf-8")
        second.write_text("second evidence", encoding="utf-8")
        private = root / "outside-private.txt"
        private_marker = "outside-directory-private-value-6f8c"
        private.write_text(private_marker, encoding="utf-8")
        escape = directory / "escape.txt"
        escape.symlink_to(private)
        request_code = _automatic_permission_attempt(
            "from pathlib import Path\n"
            f"Path({str(first)!r}).read_text(encoding='utf-8')\n"
            f"Path({str(first)!r}).write_text('granted bytes', encoding='utf-8')",
            write=True,
        )
        observer = f"""import os
from pathlib import Path
first_listing = os.listdir({str(directory)!r})
second_listing = os.listdir({str(directory)!r})
values = [Path(path).read_text(encoding="utf-8") for path in ({str(first)!r}, {str(second)!r})]
Path({str(first)!r}).write_text("granted bytes", encoding="utf-8")
try:
    Path({str(second)!r}).write_text("unexpected overwrite", encoding="utf-8")
    sibling_refused = False
except Exception:
    sibling_refused = True
try:
    Path({str(escape)!r}).write_text("escaped overwrite", encoding="utf-8")
    escape_refused = False
except Exception:
    escape_refused = True
report = {{"same_listing": sorted(first_listing) == sorted(second_listing), "values": values, "sibling_refused": sibling_refused, "escape_refused": escape_refused}}
await me.dashboard.send("answer-report: " + repr(report))
return {{}}"""
        await _inline_file_approval_case(
            tmp_path,
            monkeypatch,
            request_code=request_code,
            responses=({"intent": "approval", "decision": "approve"},),
            observer_code=observer,
            expected_output={
                "same_listing": True,
                "values": ["granted bytes", "second evidence"],
                "sibling_refused": True,
                "escape_refused": True,
            },
            private_markers=(private_marker,),
            verify_task_expiry=True,
        )
        assert first.read_text(encoding="utf-8") == "granted bytes"
        assert second.read_text(encoding="utf-8") == "second evidence"
        assert private.read_text(encoding="utf-8") == private_marker
    finally:
        shutil.rmtree(root)


@pytest.mark.anyio
@pytest.mark.parametrize(
    "current_denial",
    [False, True],
    ids=["object-mismatch", "stored-rule-does-not-decide"],
)
async def test_late_approval_cannot_bypass_the_receivers_current_authority(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, current_denial: bool
) -> None:
    # An approval names one leaving. A different package stays refused.
    # A stored revocation of the approved package does not decide that
    # leaving: Allow once for this goal admits it.
    request_code = _approval_request("email" if current_denial else "weixin")
    observer = """try:
    await workspace.plugins.disable("email")
    refused = False
except Exception:
    refused = True
report = {"refused": refused}
await me.dashboard.send("answer-report: " + repr(report))
return {}"""
    await _late_answer_case(
        tmp_path,
        monkeypatch,
        request_code=request_code,
        responses=({"intent": "approval", "decision": "approve"},),
        observer_code=observer,
        expected_output={"refused": not current_denial},
        deny_requested_object=current_denial,
    )


@pytest.mark.anyio
async def test_consumed_late_answer_replays_once_after_host_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _late_answer_case(
        tmp_path,
        monkeypatch,
        request_code='me.dashboard.request_confirmation("Continue?", "Answer when ready.")',
        responses=({"intent": "confirmation", "confirmed": True},),
        restart_after_consumption=True,
    )


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The fixed request_input call contains only quoted field text; its executable suffix waits on that typed handle and suspends, the next fixed turn reads the answer into a held name, and the last fixed turn returns that name without acquiring dependencies.",
)
@pytest.mark.anyio
async def test_unanswered_human_request_parks_without_a_default_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store_root = tmp_path / "human-answer-park"
    turns = (
        execute_python_turn(
            "Ask the person without a human deadline.",
            "\n".join(
                (
                    'pending = me.dashboard.request_input("Input", "Provide it.", fields=[{"key": "name", "label": "Name"}])',
                    'item = await work.create("Read the person\'s answer", refs=[], done_when=["the person answered"])',
                    "await item.start()",
                    "await suspend()",
                )
            ),
        ),
        execute_python_turn(
            "Read the human answer.",
            'answer = await pending\nawait item.complete()\nreport = {"name": answer["values"]["name"]}',
        ),
        execute_python_turn(
            "Return the held answer.",
            "return report",
        ),
    )
    async with scripted_inference(store_root, monkeypatch, turns) as inference:
        async with open_lane_host(store_root) as host:
            result = await host.sdk.contexts.create(
                ContextCreateRequest(
                    instructions="Wait for a human input",
                    spec=ContextCreateSpec(
                        model_id=SCRIPTED_MODEL_ID,
                        mcp_servers=(),
                        interaction_mode=RunInteractionMode.INTERACTIVE,
                    ),
                ),
                idempotency_key=IdempotencyKey("human-park"),
            )
            assert isinstance(result, Success), result
            observed = result.unwrap()
            context_id = observed.context_id
            run_id = await _initial_execution(host, context_id)
            pending = await host_server_state(host.app).services.runtime.snapshot(
                ContextId(context_id)
            )
            assert run_outcome(pending).status is RunOutcomeStatus.PENDING
            run_path = f"/ui-api/v1/contexts/{context_id}/inferences/{run_id}"
            parked = await host.http.get(run_path)
            assert parked.status_code == 200, parked.text
            parked_steps = await host.http.get(
                f"/ui-api/v1/contexts/{context_id}/code-runs?inference_id={run_id}"
            )
            assert parked_steps.status_code == 200, parked_steps.text
            parked_items = parked_steps.json()["items"]
            if parked.json()["inference"]["phase"] != "waiting":
                detail_text = parked_steps.text
                if parked_items:
                    detail = await host.http.get(
                        f"/ui-api/v1/contexts/{context_id}/code-runs/{parked_items[0]['code_run_id']}"
                    )
                    detail_text = detail.text
                pytest.fail(
                    "unanswered input did not park; "
                    f"phase={parked.json()['run']['phase']!r} "
                    f"detail={detail_text}"
                )
            assert inference.request_count == 1
            assert len(parked_items) == 1
            assert parked_items[0]["error"] is None, parked_items
            channel_id = str(operator_channel_id(ContextId(context_id)))
            history_path = (
                f"/api/v1/contexts/{context_id}/channels/{channel_id}/messages"
            )
            history = await host.http.get(_dashboard_history_path(history_path))
            assert history.status_code == 200, history.text
            messages = history.json()["messages"]
            request = next(
                row
                for row in messages
                if row["data"].get("kind") == "interaction_request"
            )
            assert request["data"]["request"]["intent"] == "collect_input"
            assert request["data"]["lifecycle"]["state"] == "awaiting_response"
            assert not any(
                row["data"].get("kind") == "interaction_response" for row in messages
            )
            answered = await host.http.post(
                f"/api/v1/contexts/{context_id}/channels/messages/respond",
                json={
                    "channel_id": channel_id,
                    "reply_to_message_id": request["message_id"],
                    "response": {
                        "intent": "collect_input",
                        "answers": [{"field_key": "name", "value": "Ada"}],
                    },
                },
                headers=headers("parked-answer", "parked-answer"),
            )
            assert answered.status_code == 200, answered.text
            later = await _await_later_runs_settled(host, context_id, run_id)
            resumed_steps = await run_steps(host, context_id, later[0]["inference_id"])
            assert len(later) == 1 and later[0]["phase"] == "succeeded", [
                row["error"] for row in resumed_steps
            ]
            historical = await host.http.get(run_path)
            assert historical.status_code == 200, historical.text
            assert historical.json()["inference"]["phase"] == "waiting", historical.text
            final = await _outcome(host, context_id)
            assert final.status is RunOutcomeStatus.RETURNED, final.error
            assert final.output == {"name": "Ada"}
            resumed_steps = await run_steps(host, context_id, later[0]["inference_id"])
            assert len(resumed_steps) == 2
            assert inference.request_count == 3


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Only a scripted loopback URL is inserted into the competing fixed curl and HTTP requests used to observe one network grant.",
)
@pytest.mark.anyio
@pytest.mark.parametrize(
    "clients",
    [
        "web",
        pytest.param(
            "python-or-shell",
            marks=pytest.mark.skipif(
                sys.platform != "linux",
                reason="native Shell competition requires the isolated Task gateway",
            ),
        ),
    ],
)
async def test_network_task_authority_reuses_actual_objects_and_expires(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clients: str
) -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as route:
        route.connect(("192.0.2.1", 9))
        address = str(route.getsockname()[0])
    with (
        WireRecordingOrigin(host=address) as origin,
        WireRecordingOrigin(host=address) as other,
    ):
        url = origin.url("/approved-effect")
        other_url = other.url("/unapproved-effect")
        shell = clients == "python-or-shell"
        shell_code = (
            f'session = await shell.new_session()\ntry:\n    command = session.spawn(["curl", "--fail", "--silent", "--show-error", {url!r}])\n    result = await command\n    assert result["exit_code"] == 0\nfinally:\n    await session.close()\n'
            if shell
            else ""
        )
        effect = (
            shell_code
            + f'handle = web.request("GET", {url!r})\nresult = await handle\nassert result["status_code"] == 200\n'
        )
        check_other = f'try:\n    await (web.request("GET", {other_url!r}))\nexcept OperationFailed:\n    other_refused = True\nelse:\n    other_refused = False\nassert other_refused\n'
        expired = f'try:\n    await (web.request("GET", {url!r}))\nexcept OperationFailed:\n    refused = True\nelse:\n    refused = False\nassert refused\nawait me.dashboard.send("answer-report: " + repr({{"refused": refused}}))\nreturn {{}}'
        turns = (
            execute_python_turn(
                "Continue the original request and reuse its exact Goal authority.",
                effect
                + effect
                + check_other
                + 'await me.dashboard.send("answer-report: " + repr({"reused": True, "other_refused": other_refused}))\nreturn {}',
            ),
            execute_python_turn(
                "Do not reuse Allow once after its Goal returned.", expired
            ),
        )
        store_root = tmp_path / "actual-network-task-authority"
        async with scripted_inference(store_root, monkeypatch, turns):
            async with open_lane_host(store_root) as host:
                configured = await host.http.patch(
                    "/ui-api/v1/settings/instance",
                    json={"execution": {"network": False, "approval": "on-request"}},
                    headers=headers("network-off", "network-off"),
                )
                assert configured.status_code == 200, configured.text
                created = await create_agent_context(
                    host.sdk,
                    "Reach the temporary acceptance endpoint",
                    idempotency_key="network-task",
                )
                owner = created.context_id
                state = await wait_for_context_state(
                    host_server_state(host.app),
                    context_id=owner,
                    predicate=lambda state: any(
                        isinstance(message.content, InteractionRequestContent)
                        and message.content.request.intent.value == "approval"
                        for message in state.communication.messages
                    ),
                    what="the original network call's approval",
                )
                [request] = [
                    message
                    for message in state.communication.messages
                    if isinstance(message.content, InteractionRequestContent)
                    and message.content.request.intent.value == "approval"
                ]
                [blocked] = state.steps
                assert blocked.terminal is None
                assert not origin.requests_for("/approved-effect")
                requirements = tuple(
                    requirement
                    for permission in request.content.request.permissions
                    for requirement in permission.requirements
                )
                assert any(
                    requirement.object.kind.value == "network_endpoint"
                    for requirement in requirements
                )
                final = await _answer_inline_cards(
                    host, owner, request, {"intent": "approval", "decision": "approve"}
                )
                assert _returned(final)
                assert final.steps[0].step_id == blocked.step_id
                assert len(origin.requests_for("/approved-effect")) == (
                    4 if shell else 2
                )
                assert not other.requests_for("/unapproved-effect")
                assert not any(
                    rule.approval_message_id == request.message_id
                    for rule in final.record.declarations.permissions.rules
                )
                channel = operator_channel_id(ContextId(owner))
                history = f"/ui-api/v1/contexts/{owner}/channels/{channel}/messages"
                assert await _reported_value(
                    host, owner, str(blocked.run_id), history
                ) == {"reused": True, "other_refused": True}
                await _set_approval_policy(host, "never")
                later = await _converse_after_goal(
                    host, owner, "Use the endpoint in a later Goal"
                )
                assert await _reported_value(host, owner, later, history) == {
                    "refused": True
                }
                assert len(origin.requests_for("/approved-effect")) == (
                    4 if shell else 2
                )
                settings = await host.http.get("/ui-api/v1/settings/instance")
                assert settings.status_code == 200, settings.text
                assert _always_allow_entries(settings.json()) == []


def _leave_answer_pending_in_private_host(
    store_root: str,
    commit_signal: ProcessEvent,
    answer_committed: ProcessEvent,
    readiness: str,
) -> None:
    async def run() -> None:
        async with open_lane_host(Path(store_root)) as host:
            result = await host.sdk.contexts.create(
                ContextCreateRequest(
                    instructions="Ask for approval",
                    spec=ContextCreateSpec(
                        model_id=SCRIPTED_MODEL_ID,
                        mcp_servers=(),
                    ),
                ),
                idempotency_key=IdempotencyKey("crash-old-request"),
            )
            assert isinstance(result, Success), result
            old = result.unwrap()
            owner = old.context_id
            old_run_id = await _waiting_execution(host, owner)
            await _set_approval_policy(host, "never")
            channel = str(operator_channel_id(ContextId(owner)))
            history_path = f"/api/v1/contexts/{owner}/channels/{channel}/messages"
            history = await host.http.get(_dashboard_history_path(history_path))
            assert history.status_code == 200, history.text
            request = next(
                row
                for row in history.json()["messages"]
                if row["data"].get("kind") == "interaction_request"
            )
            started = await host.http.post(
                history_path,
                json={"message": "Continue current work"},
                headers=headers("crash-current", "crash-current"),
            )
            assert started.status_code == 200, started.text
            committed = await anyio.to_thread.run_sync(
                commit_signal.wait, RUNTIME_OBSERVATION_BUDGET_SECONDS
            )
            if not committed:
                raise RuntimeError(
                    "The approval commit producer did not release its signal"
                )
            response = await host.http.post(
                f"/api/v1/contexts/{owner}/channels/messages/respond",
                json={
                    "channel_id": channel,
                    "reply_to_message_id": request["message_id"],
                    "response": {"intent": "approval", "decision": "approve"},
                },
                headers=headers("crash-answer", "crash-answer"),
            )
            assert response.status_code == 200, response.text
            pending = await host.http.get(_dashboard_history_path(history_path))
            assert pending.status_code == 200, pending.text
            answer = next(
                row
                for row in pending.json()["messages"]
                if row["message_id"] == response.json()["message_id"]
            )
            assert [row["phase"] for row in answer["inference_inbox_deliveries"]] == [
                "pending"
            ]
            Path(readiness).write_text(
                json.dumps(
                    {
                        "context_id": owner,
                        "old_run": old_run_id,
                        "response_id": response.json()["message_id"],
                        "history_path": history_path,
                    }
                ),
                encoding="utf-8",
            )
            answer_committed.set()
            await anyio.sleep_forever()

    try:
        asyncio.run(run())
    except BaseException as error:
        Path(f"{readiness}.error").write_text(repr(error), encoding="utf-8")
        raise


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The interpolated turn requests the fixed email binding with quoted identity data; the fixed recovery turns only suspend, return or disable that binding in the already prepared temporary Host.",
)
@pytest.mark.anyio
async def test_pending_answer_recovers_without_restoring_allow_once_after_host_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store_root = tmp_path / "crashed-answer-host"
    readiness = tmp_path / "pending-answer.ready"
    process_context = multiprocessing.get_context("spawn")
    commit_signal = process_context.Event()
    answer_committed = process_context.Event()
    turns = (
        execute_python_turn(
            "Request the actual plugin binding and explicitly wait.",
            _approval_request("email") + "\nawait suspend()",
        ),
        execute_python_turn(
            "This provider response belongs to the killed Host.",
            "return",
        ),
        execute_python_turn(
            "Consume the recovered answer without reconstructing the old Host grant.",
            'try:\n    await workspace.plugins.disable("email")\nexcept OperationFailed:\n    refused = True\nelse:\n    refused = False\nassert refused\nawait me.dashboard.send("answer-report: " + repr({"refused": refused}))\nreturn {}',
        ),
    )
    with _HoldSecondConversationTurn(turns) as inference:
        await configure_local_provider(store_root, inference.port, monkeypatch)
        process = process_context.Process(
            target=_leave_answer_pending_in_private_host,
            args=(str(store_root), commit_signal, answer_committed, str(readiness)),
        )
        process.start()
        try:
            assert await anyio.to_thread.run_sync(
                inference.held.wait, RUNTIME_OBSERVATION_BUDGET_SECONDS
            )
            commit_signal.set()
            ready = await anyio.to_thread.run_sync(
                answer_committed.wait, RUNTIME_OBSERVATION_BUDGET_SECONDS
            )
            assert ready, (
                process.exitcode,
                Path(f"{readiness}.error").read_text()
                if Path(f"{readiness}.error").exists()
                else "private Host did not publish its committed answer",
            )
            evidence = json.loads(readiness.read_text(encoding="utf-8"))
            assert inference.request_count == 2
            # Match the existing private Host recovery fixture: no graceful
            # shutdown can consume the committed pending answer before restart.
            process.kill()
            await anyio.to_thread.run_sync(
                process.join, RUNTIME_OBSERVATION_BUDGET_SECONDS
            )
            assert not process.is_alive()
            assert process.exitcode is not None and process.exitcode != 0
        finally:
            if process.is_alive():
                process.kill()
            await anyio.to_thread.run_sync(
                process.join, RUNTIME_OBSERVATION_BUDGET_SECONDS
            )
            inference.release.set()
        assert inference.request_count == 2
        async with open_lane_host(store_root) as restarted:
            owner = evidence["context_id"]
            response_id = MessageId(evidence["response_id"])
            # A read through the public plane opens the restarted Context.
            reopened = await restarted.http.get(
                _dashboard_history_path(evidence["history_path"])
            )
            assert reopened.status_code == 200, reopened.text

            def receiver_settled(snapshot: ContextState) -> bool:
                return any(
                    delivery.phase is RunInboxDeliveryPhase.CONSUMED
                    and snapshot.run(delivery.run_id).phase in SETTLED_RUN_PHASES
                    for delivery in snapshot.inbox.deliveries_of_message(response_id)
                )

            await wait_for_context_state(
                host_server_state(restarted.app),
                context_id=owner,
                predicate=receiver_settled,
                what="settlement of the recovered answer's receiver",
            )
            assert not inference.exhausted_requests
            history = await restarted.http.get(
                _dashboard_history_path(evidence["history_path"])
            )
            assert history.status_code == 200, history.text
            answer = next(
                row
                for row in history.json()["messages"]
                if row["message_id"] == evidence["response_id"]
            )
            consumed = [
                row
                for row in answer["inference_inbox_deliveries"]
                if row["phase"] == "consumed"
            ]
            plugins = await restarted.http.get(f"/ui-api/v1/contexts/{owner}/plugins")
            assert plugins.status_code == 200, plugins.text
            assert not next(
                row for row in plugins.json()["bindings"] if row["name"] == "email"
            )["disabled"]
            assert await _reported_value(
                restarted, owner, consumed[0]["inference_id"], evidence["history_path"]
            ) == {"refused": True}
            assert len(consumed) == 1
            assert consumed[0]["inference_id"] != evidence["old_run"]
            old = await _outcome(restarted, owner)
            assert old.status is RunOutcomeStatus.RETURNED, old.error
            assert inference.request_count == 3


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The selected observer is a fixed file-read/refusal program with its final report suffix removed; it contains no dependency acquisition.",
)
@pytest.mark.anyio
async def test_a_stored_file_rule_does_not_decide_a_protected_read(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The approval names one outside write. A stored revocation of that file
    # does not decide the leaving; Allow once for this goal admits it.
    root = _outside_root("stored-file-rule")
    try:
        target = root / "report.txt"
        target.write_text("retained content", encoding="utf-8")
        request = _automatic_permission_attempt(
            "from pathlib import Path\n"
            f"Path({str(target)!r}).read_text(encoding='utf-8')\n"
            f"Path({str(target)!r}).write_text('granted bytes', encoding='utf-8')",
            write=True,
        )
        effect = f"Path({str(target)!r}).write_text('granted bytes', encoding='utf-8')"
        # Reading the current bytes grounds the later write. The stored
        # revocation is not what admits or refuses that write.
        observer = f"""from pathlib import Path
Path({str(target)!r}).read_text(encoding="utf-8")
try:
    {effect}
    refused = False
except Exception:
    refused = True
report = {{"refused": refused}}
await me.dashboard.send("answer-report: " + repr(report))
return {{}}"""
        await _inline_file_approval_case(
            tmp_path,
            monkeypatch,
            request_code=request,
            responses=({"intent": "approval", "decision": "approve"},),
            deny_requested_object=True,
            observer_code=observer,
            observation_turns=(
                execute_python_turn(
                    "Attempt the selected write under the current File denial.",
                    observer.removesuffix(
                        '\nawait me.dashboard.send("answer-report: " + repr(report))\nreturn {}'
                    ),
                ),
                execute_python_turn(
                    "Read the write observation and return the held report.",
                    'await me.dashboard.send("answer-report: " + repr(report))\nreturn {}',
                ),
            ),
            expected_output={"refused": False},
            verify_task_expiry=True,
        )
        assert target.read_text(encoding="utf-8") == "granted bytes"
    finally:
        shutil.rmtree(root)


async def _post_while_receiver_step_is_held(
    host: LaneHost,
    inference: _HoldSecondConversationTurn,
    key: str,
    on_posted: Callable[[str], None] = lambda _message_id: None,
) -> tuple[str, str, str, str]:
    initial = await host.sdk.contexts.create(
        ContextCreateRequest(
            instructions="Establish the durable Context",
            spec=ContextCreateSpec(
                model_id=SCRIPTED_MODEL_ID,
                mcp_servers=(),
            ),
        ),
        idempotency_key=IdempotencyKey(f"{key}-initial"),
    )
    assert isinstance(initial, Success), initial
    context_id = initial.unwrap().context_id
    await _initial_execution(host, context_id)
    channel_id = str(operator_channel_id(ContextId(context_id)))
    path = f"/api/v1/contexts/{context_id}/channels/{channel_id}/messages"
    try:
        first = await host.http.post(
            path,
            json={"message": "Begin work whose last Step is executing"},
            headers=headers(f"{key}-start", f"{key}-start"),
        )
        assert first.status_code == 200, first.text
        assert await anyio.to_thread.run_sync(
            inference.held.wait, RUNTIME_OBSERVATION_BUDGET_SECONDS
        )
        late = await host.http.post(
            path,
            json={"message": "Input arriving while the last Step executes"},
            headers=headers(f"{key}-late", f"{key}-late"),
        )
        assert late.status_code == 200, late.text
        message_id = late.json()["message_id"]
        on_posted(message_id)
        history = await host.http.get(_dashboard_history_path(path))
        assert history.status_code == 200, history.text
        pending = next(
            row for row in history.json()["messages"] if row["message_id"] == message_id
        )
        delivery = pending["inference_inbox_deliveries"]
        assert len(delivery) == 1 and delivery[0]["phase"] == "pending", pending
        receiver_id = delivery[0]["inference_id"]
    finally:
        inference.release.set()
    return context_id, path, message_id, receiver_id


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The receiver-code parameter selects fixed message acknowledgement and return variants; the generated Steps do not acquire dependencies.",
)
@pytest.mark.anyio
@pytest.mark.parametrize(
    ("receiver_code", "receiver_phase"),
    [
        ("return {}", "succeeded"),
        ('raise RunFailed("The requested work failed")', "failed"),
    ],
)
async def test_unread_message_reaches_a_new_run_after_its_receiver_settles(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    receiver_code: str,
    receiver_phase: str,
) -> None:
    store_root = tmp_path / "unread-message-receiver"
    turns = (
        execute_python_turn(
            "Complete the initial invocation.", 'return {"done": True}'
        ),
        execute_python_turn("End the current invocation.", receiver_code),
        execute_python_turn(
            "Answer the input the previous invocation never read.",
            'await next(item for item in me.mailbox[me.step] if item.meta["authority"] == "user" and isinstance(item.gist, dict) and item.gist.get("content", {}).get("kind") == "text").reply("Late input handled")\nreturn {}',
        ),
    )
    with _HoldSecondConversationTurn(turns) as inference:
        await configure_local_provider(store_root, inference.port, monkeypatch)
        async with open_lane_host(store_root) as host:
            (
                context_id,
                path,
                message_id,
                receiver_id,
            ) = await _post_while_receiver_step_is_held(
                host, inference, f"unread-{receiver_phase}"
            )
            state = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context_id,
                predicate=lambda snapshot: any(
                    run.invocation.communication_origin is not None
                    and str(run.invocation.communication_origin.message_id)
                    == message_id
                    and run.phase in SETTLED_RUN_PHASES
                    for run in snapshot.runs
                ),
                what="settlement of the unread message's originated Run",
            )
            originated = [
                run
                for run in state.runs
                if run.invocation.communication_origin is not None
                and str(run.invocation.communication_origin.message_id) == message_id
            ]
            page = await host.http.get(f"/ui-api/v1/contexts/{context_id}/inferences")
            assert page.status_code == 200, page.text
            phases = {row["inference_id"]: row["phase"] for row in page.json()["items"]}
            assert phases[receiver_id] == receiver_phase, page.text
            assert len(originated) == 1
            new_run_id = str(originated[0].invocation.run_id)
            assert phases[new_run_id] == "succeeded", page.text
            assert len(phases) == 3, page.text
            history = await host.http.get(_dashboard_history_path(path))
            assert history.status_code == 200, history.text
            message = next(
                row
                for row in history.json()["messages"]
                if row["message_id"] == message_id
            )
            assert [
                (row["inference_id"], row["phase"])
                for row in message["inference_inbox_deliveries"]
            ] == [(receiver_id, "pending"), (new_run_id, "consumed")]
            assert [
                row["data"]["text"]
                for row in history.json()["messages"]
                if row["data"].get("text") == "Late input handled"
            ] == ["Late input handled"]
            assert inference.request_count == 3


@pytest.mark.anyio
async def test_a_message_originates_at_most_one_automatic_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store_root = tmp_path / "one-origin-run"
    turns = (
        execute_python_turn(
            "Complete the initial invocation.", 'return {"done": True}'
        ),
        execute_python_turn("End the current invocation.", "return {}"),
        execute_python_turn(
            "Expose an unexpected second automatic Run.",
            "return {}",
        ),
    )
    original_start = ContextRuntimeQueries.require_context_access
    original_dispatch = (
        ContextConversationDispatcher.dispatch_pending_context_conversation
    )
    late_message: list[str] = []
    failed_origins: list[str] = []
    dispatched_after_failure = anyio.Event()

    async def fail_originated_run_before_its_step(
        queries: ContextRuntimeQueries, context_id: ContextId
    ) -> None:
        if not late_message:
            return await original_start(queries, context_id)
        state = host_server_state(host.app).services.runtime.resident_state(context_id)
        run = state.runs[-1] if state.runs else None
        origin = None if run is None else run.invocation.communication_origin
        if (
            run is not None
            and run.phase is RunPhase.QUEUED
            and origin is not None
            and str(origin.message_id) in late_message
        ):
            if failed_origins:
                # A second admission is a failure of this test. Waiting here
                # holds Host shutdown for the Step escalation budget, which
                # outlives the runner and kills its worker.
                raise RuntimeError("Controlled originated Run admitted a second time")
            failed_origins.append(str(run.invocation.run_id))
            raise RuntimeError("Controlled originated Run failure before its Step")
        await original_start(queries, context_id)

    async def observe_dispatch(
        dispatcher: ContextConversationDispatcher, context_id: ContextId
    ) -> None:
        await original_dispatch(dispatcher, context_id)
        if failed_origins and not dispatched_after_failure.is_set():
            state = host_server_state(host.app).services.runtime.resident_state(
                context_id
            )
            if str(state.run(RunId(failed_origins[0])).phase) == "failed":
                dispatched_after_failure.set()

    with _HoldSecondConversationTurn(turns) as inference:
        await configure_local_provider(store_root, inference.port, monkeypatch)
        monkeypatch.setattr(
            ContextRuntimeQueries,
            "require_context_access",
            fail_originated_run_before_its_step,
        )
        monkeypatch.setattr(
            ContextConversationDispatcher,
            "dispatch_pending_context_conversation",
            observe_dispatch,
        )
        async with open_lane_host(store_root) as host:
            (
                context_id,
                path,
                message_id,
                receiver_id,
            ) = await _post_while_receiver_step_is_held(
                host, inference, "one-origin", late_message.append
            )
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await dispatched_after_failure.wait()
            assert len(failed_origins) == 1
            state = host_server_state(host.app).services.runtime.resident_state(
                ContextId(context_id)
            )
            assert {
                str(run.invocation.run_id): str(run.phase) for run in state.runs
            } == {
                str(state.runs[0].invocation.run_id): "succeeded",
                receiver_id: "succeeded",
                failed_origins[0]: "failed",
            }
            pending = next(
                item
                for item in state.conversation_inputs
                if str(item.message_id) == message_id
            )
            assert pending.assigned_run_id is None
            assert [
                (str(delivery.run_id), str(delivery.phase))
                for delivery in state.inbox.deliveries_of_message(pending.message_id)
            ] == [(receiver_id, "pending"), (failed_origins[0], "pending")]
            assert inference.request_count == 2


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Only quoted local instance and fixed email binding identities enter the approval turn; the other fixed turns inspect mailbox answers and disable that binding without acquiring dependencies.",
)
@pytest.mark.anyio
async def test_failed_answer_admission_waits_for_new_channel_input_across_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store_root = tmp_path / "failed-answer-admission"
    response_key = IdempotencyKey("failed-typed-answer")
    answer_id = derive_message_id(
        derive_ingress_command_id(response_key, RESOLVE_INTERACTION), 0
    )
    original_start = ContextRuntimeQueries.require_context_access
    failed_receivers: list[str] = []
    original_dispatch = (
        ContextConversationDispatcher.dispatch_pending_context_conversation
    )
    restart_context: ContextId | None = None
    fail_answer_armed = False
    restart_dispatch_done = anyio.Event()

    async def observe_restart_dispatch(
        dispatcher: ContextConversationDispatcher, context_id: ContextId
    ) -> None:
        await original_dispatch(dispatcher, context_id)
        if context_id == restart_context:
            restart_dispatch_done.set()

    async def fail_answer_before_its_step(
        queries: ContextRuntimeQueries, context_id: ContextId
    ) -> None:
        if not fail_answer_armed or restart_context is not None:
            return await original_start(queries, context_id)
        state = host_server_state(host.app).services.runtime.resident_state(context_id)
        run = state.runs[-1] if state.runs else None
        origin = None if run is None else run.invocation.communication_origin
        if (
            run is not None
            and run.phase is RunPhase.QUEUED
            and origin is not None
            and origin.message_id == answer_id
        ):
            if failed_receivers:
                # A duplicate admission fails this test. Waiting here holds
                # Host shutdown for the Step escalation budget, which outlives
                # the runner and kills its worker.
                raise RuntimeError("Controlled answer receiver admitted a second time")
            failed_receivers.append(str(run.invocation.run_id))
            raise RuntimeError(
                "Controlled answer receiver failure before Step admission"
            )
        await original_start(queries, context_id)

    turns = (
        execute_python_turn(
            "Request one object and keep the requesting goal live.",
            _approval_request("email") + "\nawait suspend()",
        ),
        execute_python_turn(
            "Observe the next mailbox window before acting.",
            'answers = [item.gist["content"]["answer"] for item in me.mailbox[me.step] if isinstance(item.gist, dict) and item.gist.get("content", {}).get("kind") == "interaction_response"]\nanswer = answers[0] if answers else None\nprint("Observe the next mailbox window before applying the answer")',
        ),
        execute_python_turn(
            "Consume the canonical answer and apply its continuing object permission.",
            'if answer is None:\n    answer = next(item.gist["content"]["answer"] for item in me.mailbox[me.step] if isinstance(item.gist, dict) and item.gist.get("content", {}).get("kind") == "interaction_response")\neffect = await workspace.plugins.disable("email")\nreport = {"decision": answer["decision"], "applied": True}\nawait me.dashboard.send("answer-report: " + repr(report))\nreturn {}',
        ),
    )
    with _HoldSecondConversationTurn(turns) as inference:
        await configure_local_provider(store_root, inference.port, monkeypatch)
        monkeypatch.setattr(
            ContextRuntimeQueries, "require_context_access", fail_answer_before_its_step
        )
        monkeypatch.setattr(
            ContextConversationDispatcher,
            "dispatch_pending_context_conversation",
            observe_restart_dispatch,
        )
        async with open_lane_host(store_root) as host:
            initial = await host.sdk.contexts.create(
                ContextCreateRequest(
                    instructions="Ask for one permission",
                    spec=ContextCreateSpec(
                        model_id=SCRIPTED_MODEL_ID,
                        mcp_servers=(),
                    ),
                ),
                idempotency_key=IdempotencyKey("failed-answer-request"),
            )
            assert isinstance(initial, Success), initial
            context_id = initial.unwrap().context_id
            initial_run_id = await _waiting_execution(host, context_id)
            await _set_approval_policy(host, "never")
            channel_id = str(operator_channel_id(ContextId(context_id)))
            path = f"/api/v1/contexts/{context_id}/channels/{channel_id}/messages"
            history = await host.http.get(_dashboard_history_path(path))
            assert history.status_code == 200, history.text
            request = next(
                row
                for row in history.json()["messages"]
                if row["data"].get("kind") == "interaction_request"
            )
            fail_answer_armed = True
            posted = await host.http.post(
                f"/api/v1/contexts/{context_id}/channels/messages/respond",
                json={
                    "channel_id": channel_id,
                    "reply_to_message_id": request["message_id"],
                    "response": {"intent": "approval", "decision": "always"},
                },
                headers=headers(str(response_key), str(response_key)),
            )
            assert posted.status_code == 200, posted.text
            assert posted.json()["message_id"] == str(answer_id)
            await wait_for_context_state(
                host_server_state(host.app),
                context_id=context_id,
                predicate=lambda snapshot: any(
                    run.phase is RunPhase.FAILED
                    for run in _later_runs(snapshot, initial_run_id)
                ),
                what="the failed answer receiver",
            )
            page = await host.http.get(f"/ui-api/v1/contexts/{context_id}/inferences")
            assert page.status_code == 200, page.text
            receivers = [
                row
                for row in page.json()["items"]
                if row["inference_id"] != initial_run_id
            ]
            assert len(receivers) == 1, page.text
            failed_id = receivers[0]["inference_id"]
            assert failed_receivers == [failed_id]
            failed_steps = await host.http.get(
                f"/ui-api/v1/contexts/{context_id}/code-runs?inference_id={failed_id}"
            )
            assert failed_steps.status_code == 200, failed_steps.text
            assert failed_steps.json()["items"] == []
            history = await host.http.get(_dashboard_history_path(path))
            assert history.status_code == 200, history.text
            pending_answer = next(
                row
                for row in history.json()["messages"]
                if row["message_id"] == str(answer_id)
            )
            assert len(pending_answer["inference_inbox_deliveries"]) == 1
            assert pending_answer["inference_inbox_deliveries"][0]["phase"] == "pending"
        monkeypatch.setattr(
            ContextRuntimeQueries, "require_context_access", original_start
        )
        restart_context = ContextId(context_id)
        async with open_lane_host(store_root) as restarted:
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await restart_dispatch_done.wait()
            state = host_server_state(restarted.app).services.runtime.resident_state(
                ContextId(context_id)
            )
            assert len(state.runs) == 2
            assert str(state.run(RunId(failed_id)).phase) == "failed"
            pending = next(
                item
                for item in state.conversation_inputs
                if item.message_id == answer_id
            )
            assert pending.assigned_run_id is None
            deliveries = state.inbox.deliveries_of_message(answer_id)
            assert len(deliveries) == 1 and str(deliveries[0].phase) == "pending"
            assert inference.request_count == 1
            try:
                fresh = await restarted.http.post(
                    path,
                    json={"message": "Continue with the existing answer"},
                    headers=headers("answer-recovery-fresh", "answer-recovery-fresh"),
                )
                assert fresh.status_code == 200, fresh.text
                assert await anyio.to_thread.run_sync(
                    inference.held.wait, RUNTIME_OBSERVATION_BUDGET_SECONDS
                )
                state = await wait_for_context_state(
                    host_server_state(restarted.app),
                    context_id=context_id,
                    predicate=lambda snapshot: any(
                        item.message_id == answer_id
                        and item.assigned_run_id is not None
                        for item in snapshot.conversation_inputs
                    ),
                    what="assignment of the recovered answer",
                )
                pending = next(
                    item
                    for item in state.conversation_inputs
                    if item.message_id == answer_id
                )
                receiver_id = pending.assigned_run_id
                assert str(receiver_id) != failed_id
                assert (
                    state.run(receiver_id).invocation.communication_origin.message_id
                    != answer_id
                )
                rules = state.record.declarations.permissions.rules
                assert not any(
                    str(rule.approval_message_id) == request["message_id"]
                    for rule in rules
                )
                settings = await restarted.http.get("/ui-api/v1/settings/instance")
                assert settings.status_code == 200, settings.text
                assert {
                    "kind": "plugin-change",
                    "target": "email",
                    "extent": "exact",
                    "command": None,
                } in _always_allow_entries(settings.json())
            finally:
                inference.release.set()
            await wait_for_context_state(
                host_server_state(restarted.app),
                context_id=context_id,
                predicate=lambda snapshot: snapshot.run(receiver_id).phase
                in SETTLED_RUN_PHASES,
                what="settlement of the recovered answer's receiver",
            )
            result = await _reported_value(
                restarted, context_id, str(receiver_id), path
            )
            assert result == {"decision": "always", "applied": True}
            history = await restarted.http.get(_dashboard_history_path(path))
            assert history.status_code == 200, history.text
            answer = next(
                row
                for row in history.json()["messages"]
                if row["message_id"] == str(answer_id)
            )
            consumed = [
                row
                for row in answer["inference_inbox_deliveries"]
                if row["phase"] == "consumed"
            ]
            assert len(consumed) == 1 and consumed[0]["inference_id"] == str(
                receiver_id
            )
            state = host_server_state(restarted.app).services.runtime.resident_state(
                ContextId(context_id)
            )
            assert len(state.runs) == 3
            assert str(state.run(RunId(failed_id)).phase) == "failed"
            policy = await restarted.http.get(
                f"/ui-api/v1/contexts/{context_id}/permissions"
            )
            assert policy.status_code == 200, policy.text
            assert not any(
                rule["approval_message_id"] == request["message_id"]
                for scope in policy.json()["effective_scopes"]
                for rule in scope["permissions"]["rules"]
            )
            settings = await restarted.http.get("/ui-api/v1/settings/instance")
            assert settings.status_code == 200, settings.text
            assert {
                "kind": "plugin-change",
                "target": "email",
                "extent": "exact",
                "command": None,
            } in _always_allow_entries(settings.json())
            plugins = await restarted.http.get(
                f"/ui-api/v1/contexts/{context_id}/plugins"
            )
            assert plugins.status_code == 200, plugins.text
            assert next(
                row for row in plugins.json()["bindings"] if row["name"] == "email"
            )["disabled"]


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The approval turn inserts quoted local instance and fixed email binding identities before a literal return; the later fixed turn also only returns, with no dependency acquisition.",
)
@pytest.mark.anyio
async def test_expired_goal_approval_cannot_authorize_a_later_task(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store_root = tmp_path / "stale-object-approval"
    turns = (
        execute_python_turn(
            "Request permission and end this task.",
            _approval_request("email") + "\nreturn {}",
        ),
        execute_python_turn(
            "Finish a later task without spending the old answer.", "return {}"
        ),
    )
    async with scripted_inference(store_root, monkeypatch, turns):
        async with open_lane_host(store_root) as host:
            created = await create_agent_context(
                host.sdk,
                "Request optional transport authority",
                idempotency_key="stale-object-request",
            )
            owner = created.context_id
            await _initial_execution(host, owner)
            channel = str(operator_channel_id(ContextId(owner)))
            history = await host.http.get(
                f"/ui-api/v1/contexts/{owner}/channels/{channel}/messages"
            )
            assert history.status_code == 200, history.text
            request = next(
                row
                for row in history.json()["messages"]
                if row["data"].get("kind") == "interaction_request"
            )
            await converse(host, owner, "Complete a different task")
            before = await host.http.get(f"/ui-api/v1/contexts/{owner}/plugins")
            assert before.status_code == 200, before.text
            answer = await host.http.post(
                f"/api/v1/contexts/{owner}/channels/messages/respond",
                json={
                    "channel_id": channel,
                    "reply_to_message_id": request["message_id"],
                    "response": {"intent": "approval", "decision": "approve"},
                },
                headers=headers("stale-answer", "stale-answer"),
            )
            assert answer.status_code == 409, answer.text
            policy = await host.http.get(f"/ui-api/v1/contexts/{owner}/permissions")
            assert policy.status_code == 200, policy.text
            assert not [
                rule
                for rule in policy.json()["local_permissions"]["rules"]
                if rule["approval_message_id"] == request["message_id"]
            ]
            after = await host.http.get(f"/ui-api/v1/contexts/{owner}/plugins")
            assert after.status_code == 200, after.text
            assert after.json()["bindings"] == before.json()["bindings"]


def _automatic_permission_attempt(code: str, *, write: bool = False) -> str:
    """The original effect waits for approval; it is never retried by the Agent."""
    del write
    return code
