"""Code that opens a workspace on a folder asks the person on a card and waits.

A real Host runs Personal on the CodeRun path with scripted model turns. One
approval opens one workspace, a refusal raises in the waiting code, and a call
whose code a restart interrupted still opens its workspace once approved.
"""

from pathlib import Path

import pytest
from helpers.conversation_runs import personal_context_id, post_directed_message
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, headers, open_lane_host
from helpers.queued_inference import code_tool_turn, scripted_inference
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.plugin.interaction_protocol import ApprovalRequest
from perdura.abi.plugin.permission import (
    WORKSPACE_FOLDER_RESOURCE,
    RuntimeResourcePermissionObject,
)
from perdura.kernel.communication.models import (
    InteractionRequestContent,
    PostedCommunicationMessage,
)
from perdura.kernel.communication.queries import interaction_response_for
from perdura.kernel.context.code_run_state import CodeRunOutcome
from perdura.kernel.context.inference_reading import inference_read_facts
from perdura.kernel.context.state import ContextState

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = pytest.mark.contract_family("runtime.context")


# The input of the turn a new workspace opens with, as a request spells it.
_OPENING = r"{\"opening\": {\"message_id\""


@pytest.fixture
def project(tmp_path: Path) -> Path:
    folder = tmp_path / "project"
    folder.mkdir()
    return folder


def _cards(state: ContextState) -> list[PostedCommunicationMessage]:
    return [
        message
        for message in state.communication.all_messages()
        if isinstance(message.content, InteractionRequestContent)
        and isinstance(message.content.request, ApprovalRequest)
    ]


def _open_cards(state: ContextState) -> list[PostedCommunicationMessage]:
    return [
        card
        for card in _cards(state)
        if interaction_response_for(state.communication, card.message_id) is None
    ]


def _asked_folders(card: PostedCommunicationMessage) -> list[str]:
    content = card.content
    assert isinstance(content, InteractionRequestContent)
    assert isinstance(content.request, ApprovalRequest)
    return [
        requirement.object.resource_identity
        for permission in content.request.permissions
        for requirement in permission.requirements
        if isinstance(requirement.object, RuntimeResourcePermissionObject)
        and requirement.object.resource_kind == WORKSPACE_FOLDER_RESOURCE
    ]


def _folder_workspaces(host: LaneHost, personal_id: str) -> list[str | None]:
    return [
        entry.intent.workspace_folder
        for entry in host_server_state(host.app).services.runtime.state.contexts.entries
        if str(entry.intent.parent_context_id) == personal_id
    ]


async def _answer(
    host: LaneHost,
    personal_id: str,
    card: PostedCommunicationMessage,
    **response: str,
) -> None:
    answered = await host.http.post(
        f"/api/v1/contexts/{personal_id}/channels/messages/respond",
        json={
            "channel_id": str(card.channel_id),
            "reply_to_message_id": str(card.message_id),
            "response": {"intent": "approval", **response},
        },
        headers=headers(f"answer-{card.message_id}", f"answer-{card.message_id}"),
    )
    assert answered.status_code == 200, answered.text


async def _wait_for_card(host: LaneHost, personal_id: str, *, asked: int):
    state = await wait_for_context_state(
        host_server_state(host.app),
        context_id=personal_id,
        predicate=lambda current: bool(current.code_runs.settled)
        or (len(_cards(current)) == asked and bool(_open_cards(current))),
        what=f"folder card {asked} to be asked",
    )
    assert not state.code_runs.settled, [
        (run.outcome, run.detail, run.traceback) for run in state.code_runs.settled
    ]
    (card,) = _open_cards(state)
    return card


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Only the repr-quoted path of the test's own folder is inserted into the fixed program.",
)
@pytest.mark.anyio
async def test_one_approval_opens_one_workspace_on_the_folder(
    tmp_path: Path, project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    instance = tmp_path / "instance"
    async with scripted_inference(
        instance,
        monkeypatch,
        (
            code_tool_turn(
                "Open the folder for two separate workspaces.",
                f"first = await workspace.open('Keep the notes', folder={str(project)!r})\n"
                f"second = await workspace.open('Check the notes', folder={str(project)!r})\n"
                "first.context_id != second.context_id",
                background=True,
            ),
            "I asked about the folder.",
            "Both are open.",
        ),
    ) as inference:
        inference.answer_when(_OPENING, "I keep the notes.")
        inference.answer_when(_OPENING, "I keep the notes.")
        async with open_lane_host(instance) as host:
            personal_id = await personal_context_id(host)
            await post_directed_message(host, personal_id, "Work in my project")
            first = await _wait_for_card(host, personal_id, asked=1)
            assert _asked_folders(first) == [str(project.resolve())]
            assert _folder_workspaces(host, personal_id) == []
            await _answer(host, personal_id, first, decision="approve")

            second = await _wait_for_card(host, personal_id, asked=2)
            assert _folder_workspaces(host, personal_id) == [str(project.resolve())]
            await _answer(host, personal_id, second, decision="approve")

            settled = await wait_for_context_state(
                host_server_state(host.app),
                context_id=personal_id,
                predicate=lambda state: bool(state.code_runs.settled),
                what="the second approval to let the code finish",
            )
            (run,) = settled.code_runs.settled
            assert run.outcome is CodeRunOutcome.SUCCEEDED, run.traceback
            assert run.value_excerpt == "True"
            assert _folder_workspaces(host, personal_id) == [str(project.resolve())] * 2
            # The answers admitted those openings only; no rule stays behind.
            assert not [
                rule
                for rule in settled.record.declarations.permissions.rules
                if isinstance(rule.object, RuntimeResourcePermissionObject)
                and rule.object.resource_kind == WORKSPACE_FOLDER_RESOURCE
            ]


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Only the repr-quoted path of the test's own folder is inserted into the fixed program.",
)
@pytest.mark.anyio
async def test_a_refused_folder_raises_in_the_waiting_code(
    tmp_path: Path, project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    instance = tmp_path / "instance"
    async with scripted_inference(
        instance,
        monkeypatch,
        (
            code_tool_turn(
                "Open the folder, and say so when it is refused.",
                "try:\n"
                f"    await workspace.open('Keep the notes', folder={str(project)!r})\n"
                "    refusal = None\n"
                "except OperationFailed as error:\n"
                "    refusal = str(error)\n"
                f"({str(project.resolve())!r} in refusal, 'use the copy' in refusal)",
                background=True,
            ),
            "I asked about the folder.",
            "The folder was refused.",
        ),
    ):
        async with open_lane_host(instance) as host:
            personal_id = await personal_context_id(host)
            await post_directed_message(host, personal_id, "Work in my project")
            card = await _wait_for_card(host, personal_id, asked=1)
            await _answer(
                host, personal_id, card, decision="deny", comment="use the copy"
            )
            settled = await wait_for_context_state(
                host_server_state(host.app),
                context_id=personal_id,
                predicate=lambda state: bool(state.code_runs.settled),
                what="the refusal to reach the waiting code",
            )
            (run,) = settled.code_runs.settled
            assert run.outcome is CodeRunOutcome.SUCCEEDED, run.traceback
            assert run.value_excerpt == "(True, True)"
            assert len(_cards(settled)) == 1
            assert _folder_workspaces(host, personal_id) == []


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Only the repr-quoted path of the test's own folder is inserted into the fixed program.",
)
@pytest.mark.anyio
async def test_an_approved_folder_opens_after_a_host_restart_ended_its_code(
    tmp_path: Path, project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    instance = tmp_path / "instance"
    opening = f"await workspace.open('Keep the notes', folder={str(project)!r})"
    async with scripted_inference(
        instance,
        monkeypatch,
        (
            code_tool_turn("Open the folder.", opening, background=True),
            "I asked about the folder.",
            "The folder still waits for your answer.",
            "It is open.",
            # The approval may join the inference the interruption woke or
            # start the next one.
            "It stays open.",
        ),
    ) as inference:
        inference.answer_when(_OPENING, "I keep the notes.")
        async with open_lane_host(instance) as host:
            personal_id = await personal_context_id(host)
            await post_directed_message(host, personal_id, "Work in my project")
            card = await _wait_for_card(host, personal_id, asked=1)
        async with open_lane_host(instance) as host:
            server = host_server_state(host.app)
            assert await personal_context_id(host) == personal_id
            await wait_for_context_state(
                server,
                context_id=personal_id,
                predicate=lambda state: bool(state.code_runs.settled),
                what="the interrupted code to be recorded",
            )
            await _answer(host, personal_id, card, decision="approve")
            settled = await wait_for_context_state(
                server,
                context_id=personal_id,
                predicate=lambda state: len(inference_read_facts(state)) == 3
                and all(
                    fact.phase is RunPhase.SUCCEEDED
                    for fact in inference_read_facts(state)
                ),
                what="the Agent to hear that the approved folder is open",
            )
            (interrupted,) = settled.code_runs.settled
            assert interrupted.outcome is CodeRunOutcome.INTERRUPTED
            assert [item.message_id for item in _cards(settled)] == [card.message_id]
            assert _folder_workspaces(host, personal_id) == [str(project.resolve())]


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Only the repr-quoted path of the test's own folder is inserted into the fixed program.",
)
@pytest.mark.anyio
async def test_a_refused_folder_may_be_asked_again_for_the_next_request(
    tmp_path: Path, project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    instance = tmp_path / "instance"
    opening = f"await workspace.open('Keep the notes', folder={str(project)!r})"
    async with scripted_inference(
        instance,
        monkeypatch,
        (
            code_tool_turn("Open the folder.", opening, background=True),
            "I asked about the folder.",
            "The folder was refused.",
            code_tool_turn("Ask for the folder again.", opening, background=True),
            "I asked about the folder again.",
            "It is open.",
        ),
    ) as inference:
        inference.answer_when(_OPENING, "I keep the notes.")
        async with open_lane_host(instance) as host:
            server = host_server_state(host.app)
            personal_id = await personal_context_id(host)
            await post_directed_message(host, personal_id, "Work in my project")
            refused = await _wait_for_card(host, personal_id, asked=1)
            await _answer(host, personal_id, refused, decision="deny")
            await wait_for_context_state(
                server,
                context_id=personal_id,
                predicate=lambda state: len(inference_read_facts(state)) == 2
                and all(
                    fact.phase is RunPhase.SUCCEEDED
                    for fact in inference_read_facts(state)
                ),
                what="the Agent to answer the refusal",
            )
            await post_directed_message(host, personal_id, "You may use it now")
            asked = await wait_for_context_state(
                server,
                context_id=personal_id,
                predicate=lambda state: len(_cards(state)) == 2
                or len(state.code_runs.settled) == 2,
                what="the next request to ask for the folder again",
            )
            assert len(asked.code_runs.settled) == 1, [
                (run.outcome, run.detail, run.traceback)
                for run in asked.code_runs.settled
            ]
            (card,) = _open_cards(asked)
            await _answer(host, personal_id, card, decision="approve")
            settled = await wait_for_context_state(
                server,
                context_id=personal_id,
                predicate=lambda state: len(state.code_runs.settled) == 2,
                what="the approved folder to be opened",
            )
            assert settled.code_runs.settled[-1].outcome is CodeRunOutcome.SUCCEEDED
            assert _folder_workspaces(host, personal_id) == [str(project.resolve())]
