"""Personal operates any of its workspaces as the person does, and no workspace does.

Through a real Host and scripted Agents: Personal renames a workspace the
person created, revises its instructions, reopens it after
the person archived it and deletes it once the person approves a card naming
it; a denied card leaves it intact. A workspace Agent reaching a sibling
workspace is refused each of these.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from helpers.context_completion import RunOutcomeStatus, run_outcome
from helpers.conversation_runs import personal_context_id, post_directed_message
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, headers, open_lane_host
from helpers.phase_inference import PhaseInferenceServer, start_phase_models
from helpers.queued_inference import execute_python_turn, return_expression
from perdura.abi.context import ContextLifecycle
from perdura.abi.plugin.events import RUNTIME_INSTRUCTION_WATCH_ID_PREFIX
from perdura.abi.plugin.interaction_protocol import ApprovalRequest
from perdura.abi.plugin.permission import (
    WORKSPACE_DELETION_RESOURCE,
    RuntimeResourcePermissionObject,
)
from perdura.infra.persistence.context.layout import context_shared_root
from perdura.kernel.communication.models import InteractionRequestContent
from perdura.kernel.communication.queries import interaction_response_for
from perdura.kernel.context.events.models import EventSubscriptionRecord
from perdura.kernel.context.inference_reading import inference_read_facts
from perdura.kernel.context.state import ContextState
from perdura.primitive.identities import ContextId

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = pytest.mark.contract_family("runtime.context")

_PERSONAL = "You are the user's entry point"
_WATCH = "W7-weather"
_INSTRUCTIONS = f"Watch the weather ({_WATCH})."
_REVISED = f"Watch the weather twice a day ({_WATCH})."
_TITLE = "Weather desk"
_SUBSCRIBE = execute_python_turn(
    "Watch hourly.",
    "await events.subscribe(source=events.source.timer.every(3600.0, max_fires=3), "
    ")\n" + return_expression(),
)


def _report_code(name: str) -> str:
    return (
        "import json\n"
        f'(me.agentdir / "{name}.json").write_text(json.dumps(outcomes))\n'
        + return_expression()
    )


def _report(host: LaneHost, context_id: str, name: str) -> dict[str, object]:
    return json.loads(
        (
            context_shared_root(host.store_root, ContextId(context_id)) / f"{name}.json"
        ).read_text()
    )


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Only an already-created workspace identifier and fixed titles are quoted into these Personal programs.",
)
def _personal_turns(workspace_id: str) -> dict[str, object]:
    """Each phase's turn, keyed by the message that starts it."""

    return {
        f"PHASE-{name.upper()}": execute_python_turn(f"Phase {name}.", code)
        for name, code in _personal_programs(workspace_id).items()
    }


def _personal_programs(workspace_id: str) -> dict[str, str]:
    reach = (
        "handles = {h.context_id: h for h in await workspace.list(include_archived=True)}\n"
        f"ws = handles[{workspace_id!r}]\n"
        "outcomes = {}\n"
    )
    return {
        "operate": reach
        + f"outcomes['title'] = (await ws.rename({_TITLE!r}))['title']\n"
        + f"outcomes['instructions'] = (await ws.revise({_REVISED!r}))['instructions']\n"
        + _report_code("operate"),
        "reopen": reach
        + "outcomes['reopened'] = (await ws.reopen())['lifecycle']\n"
        + "outcomes['closing'] = (await ws.close())['lifecycle']\n"
        + _report_code("reopen"),
        "deny": reach
        + "try:\n    await ws.delete()\n    outcomes['deleted'] = True\n"
        + "except Exception as error:\n    outcomes['deleted'] = [type(error).__name__, str(error)]\n"
        + _report_code("deny"),
        "delete": reach
        + "outcomes['deleted'] = await ws.delete()\n"
        + _report_code("delete"),
    }


async def _create(host: LaneHost, instructions: str, key: str) -> str:
    """A workspace the person creates from the Dashboard."""

    created = await host.http.post(
        "/ui-api/v1/contexts",
        json={"instructions": instructions},
        headers=headers(key, key),
    )
    assert created.status_code == 200, created.text
    return str(created.json()["context_id"])


def _timers(state: ContextState) -> list[EventSubscriptionRecord]:
    """The subscriptions the workspace's Agent made, without host-owned watches."""

    return [
        record
        for record in state.events.subscriptions
        if not str(record.subscription.subscription_id).startswith(
            RUNTIME_INSTRUCTION_WATCH_ID_PREFIX
        )
    ]


def _current(host: LaneHost, context_id: str) -> ContextState:
    return host_server_state(host.app).services.runtime.resident_state(
        ContextId(context_id)
    )


async def _until(host: LaneHost, context_id: str, predicate, what: str) -> ContextState:
    return await wait_for_context_state(
        host_server_state(host.app),
        context_id=context_id,
        predicate=predicate,
        what=what,
    )


def _settled_after(runs: int):
    return lambda state: len(
        inference_read_facts(state)
    ) > runs and inference_read_facts(state)[-1].phase.value in {
        "succeeded",
        "failed",
    }


def _asking(state: ContextState) -> bool:
    return any(
        isinstance(message.content, InteractionRequestContent)
        and isinstance(message.content.request, ApprovalRequest)
        and interaction_response_for(state.communication, message.message_id) is None
        for message in state.communication.all_messages()
    )


async def _answer(
    host: LaneHost, personal_id: str, state: ContextState, decision: str
) -> ApprovalRequest:
    card = next(
        message
        for message in reversed(state.communication.all_messages())
        if isinstance(message.content, InteractionRequestContent)
        and isinstance(message.content.request, ApprovalRequest)
        and interaction_response_for(state.communication, message.message_id) is None
    )
    answered = await host.http.post(
        f"/api/v1/contexts/{personal_id}/channels/messages/respond",
        json={
            "channel_id": str(card.channel_id),
            "reply_to_message_id": str(card.message_id),
            "response": {"intent": "approval", "decision": decision},
        },
        headers=headers(f"answer-{card.message_id}", f"answer-{card.message_id}"),
    )
    assert answered.status_code == 200, answered.text
    request = card.content.request
    assert isinstance(request, ApprovalRequest)
    return request


def _named(request: ApprovalRequest) -> list[tuple[str, str]]:
    return [
        (requirement.object.resource_kind, requirement.object.resource_identity)
        for permission in request.permissions
        for requirement in permission.requirements
        if isinstance(requirement.object, RuntimeResourcePermissionObject)
    ]


async def _phase(host: LaneHost, personal_id: str, text: str) -> None:
    runs = len(inference_read_facts(_current(host, personal_id)))
    await post_directed_message(host, personal_id, text)
    ended = await _until(host, personal_id, _settled_after(runs), f"Personal: {text}")
    assert inference_read_facts(ended)[-1].error is None, inference_read_facts(ended)[
        -1
    ]


@pytest.mark.anyio
async def test_personal_operates_a_workspace_the_person_created(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store_root = tmp_path / "instance"
    phases: dict[str, dict[str, object]] = {}
    server = PhaseInferenceServer({_PERSONAL: phases, _WATCH: {_WATCH: _SUBSCRIBE}})
    with server:
        await start_phase_models(store_root, server, monkeypatch)
        async with open_lane_host(store_root) as host:
            personal_id = await personal_context_id(host)
            workspace_id = await _create(host, _INSTRUCTIONS, "person-workspace")
            subscribed = await _until(
                host,
                workspace_id,
                lambda state: bool(state.events.subscriptions)
                and run_outcome(state).status is not RunOutcomeStatus.PENDING,
                "the person's workspace subscribed",
            )
            assert subscribed.record.lifecycle is ContextLifecycle.OPEN
            phases.update(_personal_turns(workspace_id))

            await _phase(host, personal_id, "PHASE-OPERATE")
            operated = _report(host, personal_id, "operate")
            assert operated["title"] == _TITLE
            assert operated["instructions"] == _REVISED
            workspace = _current(host, workspace_id)
            assert workspace.record.title == _TITLE
            assert workspace.record.instructions == _REVISED

            lifecycle = await host.http.get(
                f"/api/v1/workspaces/{workspace_id}/lifecycle"
            )
            archived = await host.http.post(
                f"/api/v1/workspaces/{workspace_id}:archive",
                json={"expected_revision": int(lifecycle.json()["revision"])},
                headers=headers("archive-person-workspace", "archive-person-workspace"),
            )
            assert archived.status_code == 200, archived.text
            await _until(
                host,
                workspace_id,
                lambda state: state.record.lifecycle is ContextLifecycle.CLOSED,
                "the person archived the workspace",
            )

            await _phase(host, personal_id, "PHASE-REOPEN")
            assert _report(host, personal_id, "reopen")["reopened"] == "open"
            await _until(
                host,
                workspace_id,
                lambda state: state.record.lifecycle is ContextLifecycle.CLOSED,
                "Personal closed the reopened workspace",
            )

            runs = len(inference_read_facts(_current(host, personal_id)))
            await post_directed_message(host, personal_id, "PHASE-DENY")
            asked = await _until(
                host, personal_id, _asking, "Personal asking to delete"
            )
            denied = await _answer(host, personal_id, asked, "deny")
            assert _named(denied) == [(WORKSPACE_DELETION_RESOURCE, workspace_id)]
            assert denied.title is not None and _TITLE in denied.title
            await _until(host, personal_id, _settled_after(runs), "denied deletion")
            refused = _report(host, personal_id, "deny")["deleted"]
            assert isinstance(refused, list), refused
            directory = host_server_state(host.app).services.runtime.state.contexts
            assert directory.tombstone(ContextId(workspace_id)) is None
            assert context_shared_root(store_root, ContextId(workspace_id)).exists()

            runs = len(inference_read_facts(_current(host, personal_id)))
            await post_directed_message(host, personal_id, "PHASE-DELETE")
            asked = await _until(
                host, personal_id, _asking, "Personal asking to delete again"
            )
            approved = await _answer(host, personal_id, asked, "approve")
            assert _named(approved) == [(WORKSPACE_DELETION_RESOURCE, workspace_id)]
            ended = await _until(
                host, personal_id, _settled_after(runs), "approved deletion"
            )
            assert inference_read_facts(ended)[-1].error is None, inference_read_facts(
                ended
            )[-1]
            deleted = _report(host, personal_id, "delete")["deleted"]
            assert isinstance(deleted, dict), deleted
            assert workspace_id in deleted["deleted_context_ids"]
            directory = host_server_state(host.app).services.runtime.state.contexts
            assert directory.tombstone(ContextId(workspace_id)) is not None


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Only an already-created sibling workspace identifier is quoted into this refusal program.",
)
def _sibling_attempts(sibling_id: str) -> str:
    attempts = {
        "rename": "await sibling().rename('Taken over')",
        "revise": "await sibling().revise('Other instructions')",
        "reopen": "await sibling().reopen()",
        "delete": "await sibling().delete()",
    }
    return (
        f"def sibling():\n    return me.get({sibling_id!r})\n"
        "outcomes = {}\n"
        + "".join(
            f"try:\n    {call}\n    outcomes[{name!r}] = 'done'\n"
            "except Exception as error:\n"
            f"    outcomes[{name!r}] = type(error).__name__\n"
            for name, call in attempts.items()
        )
        + _report_code("attempts")
    )


@pytest.mark.anyio
async def test_a_workspace_agent_does_not_operate_another_workspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store_root = tmp_path / "instance"
    intruder: dict[str, object] = {}
    server = PhaseInferenceServer(
        {"R5-intruder": intruder, _WATCH: {_WATCH: _SUBSCRIBE}}
    )
    with server:
        await start_phase_models(store_root, server, monkeypatch)
        async with open_lane_host(store_root) as host:
            sibling_id = await _create(host, _INSTRUCTIONS, "sibling-workspace")
            await _until(
                host,
                sibling_id,
                lambda state: run_outcome(state).status is not RunOutcomeStatus.PENDING,
                "the sibling settled",
            )
            before = _current(host, sibling_id).record
            intruder["R5-intruder"] = execute_python_turn(
                "Reach the sibling.", _sibling_attempts(sibling_id)
            )
            intruder_id = await _create(
                host, "Tidy the notes (R5-intruder).", "intruder-workspace"
            )
            await _until(
                host,
                intruder_id,
                lambda state: run_outcome(state).status is not RunOutcomeStatus.PENDING
                or any(run.error is not None for run in inference_read_facts(state)),
                "the intruder tried",
            )
            outcomes = _report(host, intruder_id, "attempts")
            assert set(outcomes) == {
                "rename",
                "revise",
                "reopen",
                "delete",
            }
            assert "done" not in outcomes.values(), outcomes
            after = _current(host, sibling_id)
            assert (after.record.title, after.record.instructions) == (
                before.title,
                before.instructions,
            )
            assert [record.cancelled for record in _timers(after)] == [False]
            directory = host_server_state(host.app).services.runtime.state.contexts
            assert directory.tombstone(ContextId(sibling_id)) is None
