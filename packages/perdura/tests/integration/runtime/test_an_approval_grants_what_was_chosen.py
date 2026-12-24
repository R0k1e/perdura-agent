"""An approval admits the item shown, or the scope the person chose for it."""

import tempfile
from collections.abc import Iterator
from pathlib import Path

import pytest
from helpers.conversation_runs import personal_context_id, post_directed_message
from helpers.host_context_observation import (
    describe_context_progress,
    latest_inference_phase,
    wait_for_context_state,
)
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import headers, open_lane_host
from helpers.queued_inference import (
    QueuedInferenceServer,
    configure_local_provider,
    execute_python_turn,
    return_expression,
    scripted_inference,
)
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.execution.sandbox_policy import (
    AlwaysAllowEntry,
    EscalationKind,
    GrantExtent,
    stdin_digest,
)
from perdura.abi.plugin.interaction_protocol import ApprovalRequest
from perdura.abi.plugin.permission import (
    CommandAction,
    CommandRunsAs,
    CommandScriptSource,
)
from perdura.kernel.communication.models import (
    InteractionRequestContent,
    PostedCommunicationMessage,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.run.models import SETTLED_RUN_PHASES

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = pytest.mark.contract_family("runtime.context")


@pytest.fixture
def host_files() -> Iterator[Path]:
    with tempfile.TemporaryDirectory(
        prefix="perdura-approval-scope-",
        # Host files must not live in the Task's private IPC or /tmp views.
        dir="/var/tmp",
    ) as directory:
        yield Path(directory).resolve()


def _cards(state: ContextState) -> list[PostedCommunicationMessage]:
    return [
        message
        for message in state.communication.all_messages()
        if isinstance(message.content, InteractionRequestContent)
        and isinstance(message.content.request, ApprovalRequest)
    ]


def _request(card: PostedCommunicationMessage) -> ApprovalRequest:
    assert isinstance(card.content, InteractionRequestContent)
    request = card.content.request
    assert isinstance(request, ApprovalRequest)
    return request


def _command(card: PostedCommunicationMessage) -> CommandAction:
    (action,) = (
        permission.action
        for permission in _request(card).permissions
        if permission.action is not None
    )
    assert isinstance(action, CommandAction)
    return action


def _settled(state: ContextState) -> bool:
    return latest_inference_phase(state) in SETTLED_RUN_PHASES


async def _respond(
    host,
    context_id: str,
    card: PostedCommunicationMessage,
    decision: str,
    scope: AlwaysAllowEntry | None = None,
) -> None:
    response: dict[str, object] = {"intent": "approval", "decision": decision}
    if scope is not None:
        response["scope"] = scope.model_dump(mode="json")
    key = f"answer-{card.message_id}"
    answered = await host.http.post(
        f"/ui-api/v1/contexts/{context_id}/channels/messages/respond",
        json={
            "channel_id": str(card.channel_id),
            "reply_to_message_id": str(card.message_id),
            "response": response,
        },
        headers=headers(key, key),
    )
    assert answered.status_code == 200, answered.text


async def _cards_or_settled(host, context_id: str, count: int, what: str):
    return await wait_for_context_state(
        host_server_state(host.app),
        context_id=context_id,
        predicate=lambda state: len(_cards(state)) >= count or _settled(state),
        what=what,
    )


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The fixed Agent runs two /bin/echo commands outside the sandbox; neither installs anything.",
)
@pytest.mark.anyio
async def test_allow_once_admits_that_command_and_the_next_one_asks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, host_files: Path
) -> None:
    program = f"""first = shell.external(["/bin/echo", "one"], justification="Print the first word.", cwd={str(host_files)!r})
one = await first
second = shell.external(["/bin/echo", "two"], justification="Print the second word.", cwd={str(host_files)!r})
two = await second
assert [one["stdout"], two["stdout"]] == ["one\\n", "two\\n"], (one, two)
{return_expression()}
"""
    async with scripted_inference(
        tmp_path / "instance",
        monkeypatch,
        (execute_python_turn("Run two host commands.", program),),
    ):
        async with open_lane_host(tmp_path / "instance") as host:
            context_id = await personal_context_id(host)
            await post_directed_message(host, context_id, "Print two words.")
            asked = await _cards_or_settled(host, context_id, 1, "the first command")
            [first] = _cards(asked)
            action = _command(first)
            assert action.argv == ("/bin/echo", "one")
            assert action.cwd == str(host_files)
            assert action.justification == "Print the first word."
            assert action.runs_as is CommandRunsAs.PERSON
            (item,) = _request(first).always_allow
            assert item.command is not None
            assert item.command.argv == ("/bin/echo", "one")
            await _respond(host, context_id, first, "approve")

            again = await _cards_or_settled(
                host, context_id, 2, "the next different command"
            )
            assert len(_cards(again)) == 2, describe_context_progress(again)
            second = _cards(again)[1]
            assert _command(second).argv == ("/bin/echo", "two")
            await _respond(host, context_id, second, "approve")

            final = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context_id,
                predicate=_settled,
                what="both commands to run",
            )
            assert latest_inference_phase(final) is RunPhase.SUCCEEDED, (
                describe_context_progress(final)
            )
            assert len(_cards(final)) == 2


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The fixed Agent runs one /bin/echo command outside the sandbox in two CodeRuns; nothing is installed.",
)
@pytest.mark.anyio
async def test_a_command_allowed_once_asks_again_in_a_later_code_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, host_files: Path
) -> None:
    program = f"""ran = shell.external(["/bin/echo", "one"], justification="Print the word.", cwd={str(host_files)!r})
assert (await ran)["stdout"] == "one\\n"
"""
    async with scripted_inference(
        tmp_path / "instance",
        monkeypatch,
        (
            execute_python_turn("Run the host command.", program),
            execute_python_turn("Run the same host command again.", program),
            execute_python_turn("Done.", return_expression()),
        ),
    ):
        async with open_lane_host(tmp_path / "instance") as host:
            context_id = await personal_context_id(host)
            await post_directed_message(host, context_id, "Print the word twice.")
            asked = await _cards_or_settled(host, context_id, 1, "the first run")
            [first] = _cards(asked)
            await _respond(host, context_id, first, "approve")
            again = await _cards_or_settled(
                host, context_id, 2, "the same command in the next CodeRun"
            )
            assert len(_cards(again)) == 2, describe_context_progress(again)
            second = _cards(again)[1]
            assert _command(second).argv == _command(first).argv
            assert _command(second).cwd == _command(first).cwd
            await _respond(host, context_id, second, "approve")
            final = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context_id,
                predicate=_settled,
                what="both runs of the command",
            )
            assert latest_inference_phase(final) is RunPhase.SUCCEEDED, (
                describe_context_progress(final)
            )
            assert len(_cards(final)) == 2


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The fixed Agent runs /bin/echo outside the sandbox in two temporary directories; nothing is installed.",
)
@pytest.mark.anyio
async def test_always_allow_with_a_prefix_admits_that_prefix_in_that_directory_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, host_files: Path
) -> None:
    here = host_files / "here"
    elsewhere = host_files / "elsewhere"
    here.mkdir()
    elsewhere.mkdir()
    program = f"""first = shell.external(["/bin/echo", "-n", "alpha"], justification="Say alpha.", cwd={str(here)!r})
await first
again = shell.external(["/bin/echo", "-n", "beta"], justification="Say beta.", cwd={str(here)!r})
beta = await again
try:
    other = shell.external(["/bin/echo", "-n", "gamma"], justification="Say gamma.", cwd={str(elsewhere)!r})
    await other
    gamma = "ran"
except OperationFailed as error:
    gamma = error.error.code
assert beta["stdout"] == "beta", beta
assert gamma == "object_permission_denied", gamma
{return_expression()}
"""
    async with scripted_inference(
        tmp_path / "instance",
        monkeypatch,
        (execute_python_turn("Run echo in two places.", program),),
    ):
        async with open_lane_host(tmp_path / "instance") as host:
            context_id = await personal_context_id(host)
            await post_directed_message(host, context_id, "Say three words.")
            asked = await _cards_or_settled(host, context_id, 1, "the first command")
            [first] = _cards(asked)
            (prefix,) = (
                option
                for option in _request(first).scope_options
                if option.command is not None
                and option.command.argv == ("/bin/echo", "-n")
            )
            assert prefix.extent is GrantExtent.CONTAINING
            assert prefix.command is not None
            assert prefix.command.cwd == str(here)
            await _respond(host, context_id, first, "always", prefix)

            outside = await _cards_or_settled(
                host, context_id, 2, "the same prefix in another directory"
            )
            assert len(_cards(outside)) == 2, describe_context_progress(outside)
            second = _cards(outside)[1]
            assert _command(second).argv == ("/bin/echo", "-n", "gamma")
            assert _command(second).cwd == str(elsewhere)
            await _respond(host, context_id, second, "deny")

            final = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context_id,
                predicate=_settled,
                what="the commands to settle",
            )
            assert latest_inference_phase(final) is RunPhase.SUCCEEDED, (
                describe_context_progress(final)
            )
            assert len(_cards(final)) == 2
            settings = await host.http.get("/ui-api/v1/settings/instance")
            assert settings.status_code == 200, settings.text
            [always_allow] = [
                field["effective_value"]
                for field in settings.json()["fields"]
                if field["key"] == "execution.always_allow"
            ]
            assert [
                AlwaysAllowEntry.model_validate(entry) for entry in always_allow
            ] == [prefix]


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The fixed Agent runs one /bin/echo command outside the sandbox; nothing is installed.",
)
@pytest.mark.anyio
async def test_a_revoked_permission_asks_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, host_files: Path
) -> None:
    echo = f"""async def say():
    try:
        ran = await shell.external(["/bin/echo", "one"], justification="Print the word.", cwd={str(host_files)!r})
        return ran["stdout"].strip()
    except OperationFailed as error:
        return error.error.code
"""
    while_running = f"""{echo}
first = await say()
second = await say()
question = await me.dashboard.send(f"{{first}} {{second}}: remove it?")
await question.response()
await me.dashboard.send(f"Then: {{await say()}}")
"""

    @local_launch_effect(
        LaunchEffect.DATA_ONLY,
        reason="One fixed word is quoted into the same /bin/echo program.",
    )
    def later(start: str) -> str:
        return f"{echo}\nawait me.dashboard.send(f'{start} {{await say()}}')\n"

    def said(state: ContextState, start: str) -> PostedCommunicationMessage | None:
        return next(
            (
                message
                for message in state.communication.all_messages()
                if getattr(message.content, "text", "").startswith(start)
            ),
            None,
        )

    async def asks(
        host, context_id: str, cards: int, start: str, answer: str, then: str
    ) -> None:
        """The call asks again, and this answer alone decides it."""

        asked = await wait_for_context_state(
            host_server_state(host.app),
            context_id=context_id,
            predicate=lambda state: len(_cards(state)) >= cards
            or said(state, start) is not None,
            what="the command to ask again",
        )
        assert len(_cards(asked)) == cards, describe_context_progress(asked)
        await _respond(host, context_id, _cards(asked)[-1], answer)
        ended = await wait_for_context_state(
            host_server_state(host.app),
            context_id=context_id,
            predicate=lambda state: said(state, start) is not None,
            what="the answered command",
        )
        message = said(ended, start)
        assert message is not None
        assert message.content.text == f"{start} {then}"

    with QueuedInferenceServer(["Noted."] * 8) as inference:
        await configure_local_provider(tmp_path, inference.port, monkeypatch)
        inference.answer_when("run-it", execute_python_turn("Run it.", while_running))
        for marker, start in (
            ("run-beside", "Beside:"),
            ("run-later", "Later:"),
            ("run-restarted", "Restarted:"),
        ):
            inference.answer_when(marker, execute_python_turn("Run it.", later(start)))
        async with open_lane_host(tmp_path) as host:
            context_id = await personal_context_id(host)
            await post_directed_message(host, context_id, "run-it")
            asked = await _cards_or_settled(host, context_id, 1, "the first command")
            [first] = _cards(asked)
            await _respond(host, context_id, first, "always")
            waiting = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context_id,
                predicate=lambda state: said(state, "one one:") is not None,
                what="both commands to run after one answer",
            )
            question = said(waiting, "one one:")
            assert question is not None
            await post_directed_message(host, context_id, "run-beside")
            beside = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context_id,
                predicate=lambda state: said(state, "Beside:") is not None,
                what="the command in other code to run after one answer",
            )
            assert len(_cards(beside)) == 1
            runtime = host_server_state(host.app).services.runtime
            [held] = runtime.state.settings.always_allow
            assert held.kind is EscalationKind.SHELL_EXTERNAL
            removed = await host.http.patch(
                "/ui-api/v1/settings/instance",
                json={"revoke_always_allow": [held.model_dump(mode="json")]},
                headers=headers("remove-the-grant", "remove-the-grant"),
            )
            assert removed.status_code == 200, removed.text
            assert runtime.state.settings.always_allow == ()
            answered = await host.http.post(
                f"/api/v1/contexts/{context_id}/channels/{question.channel_id}/messages",
                json={
                    "message": "Removed.",
                    "reply_to_message_id": str(question.message_id),
                },
                headers=headers("removed", "removed"),
            )
            assert answered.status_code == 200, answered.text
            await asks(host, context_id, 2, "Then:", "approve", "one")
            await post_directed_message(host, context_id, "run-later")
            await asks(host, context_id, 3, "Later:", "approve", "one")
        async with open_lane_host(tmp_path) as host:
            await post_directed_message(host, context_id, "run-restarted")
            await asks(
                host, context_id, 4, "Restarted:", "deny", "object_permission_denied"
            )


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The fixed Agent pipes three echo scripts to /bin/bash outside the sandbox; nothing is installed.",
)
@pytest.mark.anyio
async def test_a_task_grant_of_a_piped_script_admits_only_that_script(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, host_files: Path
) -> None:
    program = f"""first = shell.external(["/bin/bash"], input="echo one\\n", justification="Print one.", cwd={str(host_files)!r})
one = await first
same = shell.external(["/bin/bash"], input="echo one\\n", justification="Print one again.", cwd={str(host_files)!r})
again = await same
other = shell.external(["/bin/bash"], input="echo two\\n", justification="Print two.", cwd={str(host_files)!r})
two = await other
assert [one["stdout"], again["stdout"], two["stdout"]] == ["one\\n", "one\\n", "two\\n"], (one, again, two)
{return_expression()}
"""
    async with scripted_inference(
        tmp_path / "instance",
        monkeypatch,
        (execute_python_turn("Run three piped scripts.", program),),
    ):
        async with open_lane_host(tmp_path / "instance") as host:
            context_id = await personal_context_id(host)
            await post_directed_message(host, context_id, "Print one, one, two.")
            asked = await _cards_or_settled(host, context_id, 1, "the first script")
            [first] = _cards(asked)
            action = _command(first)
            assert action.argv == ("/bin/bash",)
            assert action.runs_any_code
            assert action.script is not None
            assert action.script.source is CommandScriptSource.STDIN
            assert action.script.text == "echo one\n"
            assert action.script.line_count == 1
            request = _request(first)
            assert request.allow_task
            assert not request.allow_always
            assert request.scope_options == ()
            (item,) = request.always_allow
            assert item.command is not None
            assert item.command.input_digest == stdin_digest("echo one\n")
            await _respond(host, context_id, first, "for_task")

            again = await _cards_or_settled(host, context_id, 2, "the different script")
            assert len(_cards(again)) == 2, describe_context_progress(again)
            second = _cards(again)[1]
            assert _command(second).script is not None
            assert _command(second).script.text == "echo two\n"
            await _respond(host, context_id, second, "approve")

            final = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context_id,
                predicate=_settled,
                what="the three scripts to run",
            )
            assert latest_inference_phase(final) is RunPhase.SUCCEEDED, (
                describe_context_progress(final)
            )
            assert len(_cards(final)) == 2


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The fixed Agent writes four text files in one temporary external folder and launches no commands.",
)
@pytest.mark.anyio
async def test_a_folder_chosen_for_the_task_admits_the_remaining_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, host_files: Path
) -> None:
    home = host_files / "home"
    folder = host_files / "journal"
    home.mkdir()
    folder.mkdir()
    monkeypatch.setenv("HOME", str(home))
    names = ("monday.md", "tuesday.md", "wednesday.md", "thursday.md")
    program = f"""from pathlib import Path
for name in {names!r}:
    Path({str(folder)!r}, name).write_text(name)
{return_expression()}
"""
    async with scripted_inference(
        tmp_path / "instance",
        monkeypatch,
        (execute_python_turn("Write the week's notes.", program),),
    ):
        async with open_lane_host(tmp_path / "instance") as host:
            context_id = await personal_context_id(host)
            await post_directed_message(host, context_id, "Write this week's notes.")
            asked = await _cards_or_settled(host, context_id, 1, "the first write")
            [card] = _cards(asked)
            request = _request(card)
            (item,) = request.always_allow
            assert item.target == str(folder / names[0])
            (chosen,) = (
                option
                for option in request.scope_options
                if option.target == str(folder)
            )
            # Home, a root and a folder that holds protected storage are not offered.
            assert all(
                option.target not in {str(home), "/", str(host_files)}
                for option in request.scope_options
            )
            await _respond(host, context_id, card, "for_task", chosen)
            final = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context_id,
                predicate=_settled,
                what="the remaining writes",
            )
            assert latest_inference_phase(final) is RunPhase.SUCCEEDED, (
                describe_context_progress(final)
            )
            assert len(_cards(final)) == 1
            assert [(folder / name).read_text() for name in names] == list(names)
