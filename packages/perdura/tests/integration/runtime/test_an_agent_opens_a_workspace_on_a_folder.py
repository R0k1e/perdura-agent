"""Personal opens a workspace on an existing folder only after the person approves it."""

from __future__ import annotations

import json
from collections import deque
from collections.abc import Mapping, Sequence
from pathlib import Path

import pytest
from helpers.context_completion import RunOutcomeStatus, run_outcome
from helpers.conversation_runs import personal_context_id, post_directed_message
from helpers.host_context_observation import (
    describe_context_progress,
    latest_inference_phase,
    wait_for_context_state,
)
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, headers, open_lane_host
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    SCRIPTED_PROVIDER_API_KEY,
    ProviderRequest,
    QueuedInferenceServer,
    ScriptedModel,
    ScriptedTurn,
    execute_python_turn,
    write_scripted_models,
)
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.plugin.interaction_protocol import ApprovalRequest
from perdura.abi.plugin.permission import (
    WORKSPACE_FOLDER_RESOURCE,
    RuntimeResourcePermissionObject,
)
from perdura.infra.persistence.context.layout import context_shared_root
from perdura.kernel.communication.models import InteractionRequestContent
from perdura.kernel.communication.queries import interaction_response_for
from perdura.kernel.context.state import ContextState
from perdura.primitive.identities import ContextId

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = pytest.mark.contract_family("runtime.context")

_PERSONAL = "You are the user's entry point"
_GOAL = "Keep the notes in this project folder tidy."
_SECOND_MODEL = "second-model"
_REPORT = "report.json"


class _ByAgentServer(QueuedInferenceServer):
    """Answers Personal and the workspace from their own scripts, by instructions.

    It records the model each Agent's requests named, in order. A reported
    return gets the base server's reply that ends the inference.
    """

    def __init__(self, scripts: Mapping[str, Sequence[ScriptedTurn]]) -> None:
        super().__init__(())
        self._scripts = {marker: deque(turns) for marker, turns in scripts.items()}
        self.models: dict[str, list[str]] = {marker: [] for marker in scripts}
        self.payloads: dict[str, list[object]] = {marker: [] for marker in scripts}

    def _answer_outside_the_script(
        self, request: ProviderRequest
    ) -> ScriptedTurn | None:
        asked = json.dumps(request.payload)
        for marker, turns in self._scripts.items():
            if marker in asked:
                if isinstance(request.payload, dict):
                    self.models[marker].append(str(request.payload.get("model")))
                self.payloads[marker].append(request.payload)
                ended = super()._answer_outside_the_script(request)
                if ended is not None:
                    return ended
                return turns.popleft() if turns else None
        return None


async def _start(
    store_root: Path, server: _ByAgentServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", SCRIPTED_PROVIDER_API_KEY)
    await write_scripted_models(
        store_root,
        server.port,
        (
            ScriptedModel(),
            ScriptedModel(model_id=_SECOND_MODEL, model_name=_SECOND_MODEL),
        ),
    )


def _open_cards(state: ContextState) -> list[InteractionRequestContent]:
    return [
        message.content
        for message in state.communication.all_messages()
        if isinstance(message.content, InteractionRequestContent)
        and isinstance(message.content.request, ApprovalRequest)
    ]


def _asking(state: ContextState) -> bool:
    return any(
        message.content.kind.value == "interaction_request"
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


def _folder_objects(request: ApprovalRequest) -> list[str]:
    return [
        requirement.object.resource_identity
        for permission in request.permissions
        for requirement in permission.requirements
        if isinstance(requirement.object, RuntimeResourcePermissionObject)
        and requirement.object.resource_kind == WORKSPACE_FOLDER_RESOURCE
    ]


def _turn_ended(state: ContextState) -> bool:
    return latest_inference_phase(state) in {RunPhase.FAILED, RunPhase.SUCCEEDED}


def _workspaces(host: LaneHost, personal_id: str) -> list[str]:
    return [
        str(entry.intent.context_id)
        for entry in host_server_state(host.app).services.runtime.state.contexts.entries
        if str(entry.intent.parent_context_id) == personal_id
    ]


def _report(host: LaneHost, context_id: str) -> dict[str, object]:
    return json.loads(
        (
            context_shared_root(host.store_root, ContextId(context_id)) / _REPORT
        ).read_text()
    )


_WRITE_OUTCOMES = (
    f'import json\n(me.agentdir / "{_REPORT}").write_text(json.dumps(outcomes))\n'
)


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Only the scripted goal, a temporary folder path and a fixed model id are quoted into this workspace.open call.",
)
def _open_on_folder(folder: str) -> str:
    return (
        f"ws = await workspace.open({_GOAL!r}, folder={folder!r}, "
        f"model={_SECOND_MODEL!r})"
    )


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Only the scripted goal and temporary folder paths are quoted into these recorded workspace.open attempts.",
)
def _open_attempts(instance: str, folder: str) -> str:
    """Try each opening and record what it raised, or that it opened."""

    attempts = {
        "system": "folder='/'",
        "instance": f"folder={instance!r}",
        "model": "model='no-such-model'",
        "denied": f"folder={folder!r}",
    }
    return (
        "outcomes = {}\n"
        + "".join(
            f"try:\n    await workspace.open({_GOAL!r}, {options})\n"
            f"    outcomes[{name!r}] = 'opened'\n"
            "except Exception as error:\n"
            f"    outcomes[{name!r}] = [type(error).__name__, str(error)]\n"
            for name, options in attempts.items()
        )
        + _WRITE_OUTCOMES
    )


@pytest.mark.anyio
async def test_an_approved_folder_becomes_the_workspace_and_its_model_runs_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store_root = tmp_path / "instance"
    folder = tmp_path / "project"
    folder.mkdir()
    (folder / "notes.txt").write_text("kept\n")
    resolved = str(folder.resolve())
    scripts: dict[str, Sequence[ScriptedTurn]] = {
        _PERSONAL: (
            execute_python_turn(
                "Opening the workspace on the person's folder.",
                _open_on_folder(str(folder)),
            ),
            execute_python_turn("Done.", "None  # perdura-test: report returned"),
            execute_python_turn("Done.", "None  # perdura-test: report returned"),
        ),
        _GOAL: (
            execute_python_turn(
                "Looking at the folder and remembering it.",
                "import os\n"
                'await wiki.write("folder.md", type="insight", title="Folder note", '
                'content="folder-marker", description="Folder memory")\n'
                + "outcomes = {'workspace': str(me.workspace), 'cwd': os.getcwd(), "
                "'notes': (me.workspace / 'notes.txt').read_text()}\n"
                + _WRITE_OUTCOMES,
            ),
            execute_python_turn("Done.", "None  # perdura-test: report returned"),
        ),
    }
    with _ByAgentServer(scripts) as server:
        await _start(store_root, server, monkeypatch)
        async with open_lane_host(store_root) as host:
            state = host_server_state(host.app)
            personal_id = await personal_context_id(host)
            await post_directed_message(host, personal_id, "Work in my project.")
            asked = await wait_for_context_state(
                state,
                context_id=personal_id,
                predicate=_asking,
                what="Personal asking to open a workspace on the folder",
            )
            assert _workspaces(host, personal_id) == []
            card = await _answer(host, personal_id, asked, "approve")
            assert _folder_objects(card) == [resolved]
            assert card.title is not None and resolved in card.title
            await wait_for_context_state(
                state,
                context_id=personal_id,
                predicate=_turn_ended,
                what="Personal opening the workspace",
            )
            [workspace_id] = _workspaces(host, personal_id)
            workspace = await wait_for_context_state(
                state,
                context_id=workspace_id,
                predicate=lambda current: run_outcome(current).status
                is not RunOutcomeStatus.PENDING,
                what="the folder workspace finishing its inference",
            )
            assert run_outcome(workspace).status is not RunOutcomeStatus.PENDING, (
                describe_context_progress(workspace)
            )
            report = _report(host, workspace_id)
            assert report == {"workspace": resolved, "cwd": resolved, "notes": "kept\n"}
            assert (folder / ".perdura" / "memory" / "folder.md").is_file()
            assert server.models[_GOAL][0] == _SECOND_MODEL
            assert set(server.models[_PERSONAL]) == {SCRIPTED_MODEL_ID}
            assert len(_open_cards(workspace)) == 0


@pytest.mark.anyio
async def test_a_refused_folder_an_unknown_model_and_a_denied_card_open_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store_root = tmp_path / "instance"
    folder = tmp_path / "project"
    folder.mkdir()
    scripts: dict[str, Sequence[ScriptedTurn]] = {
        _PERSONAL: (
            execute_python_turn(
                "Trying to open the workspace three ways.",
                _open_attempts(str(store_root), str(folder)),
            ),
            execute_python_turn("Done.", "None  # perdura-test: report returned"),
        ),
        _GOAL: (),
    }
    with _ByAgentServer(scripts) as server:
        await _start(store_root, server, monkeypatch)
        async with open_lane_host(store_root) as host:
            state = host_server_state(host.app)
            personal_id = await personal_context_id(host)
            await post_directed_message(host, personal_id, "Work in my project.")
            asked = await wait_for_context_state(
                state,
                context_id=personal_id,
                predicate=_asking,
                what="Personal asking to open a workspace on the folder",
            )
            # Only the admitted folder reaches the person.
            assert len(_open_cards(asked)) == 1
            card = await _answer(host, personal_id, asked, "deny")
            assert _folder_objects(card) == [str(folder.resolve())]
            ended = await wait_for_context_state(
                state,
                context_id=personal_id,
                predicate=_turn_ended,
                what="Personal's turn ending after the denial",
            )
            assert latest_inference_phase(ended) is RunPhase.SUCCEEDED, (
                describe_context_progress(ended)
            )
            outcomes = _report(host, personal_id)
            for name in ("system", "instance", "model", "denied"):
                assert isinstance(outcomes[name], list), (name, outcomes)
            assert "system" in outcomes["system"][1]
            assert "instance" in outcomes["instance"][1]
            assert SCRIPTED_MODEL_ID in outcomes["model"][1]
            assert _SECOND_MODEL in outcomes["model"][1]
            assert str(folder.resolve()) in outcomes["denied"][1]
            assert _workspaces(host, personal_id) == []
            assert not (folder / ".perdura").exists()
            assert server.models[_GOAL] == []
