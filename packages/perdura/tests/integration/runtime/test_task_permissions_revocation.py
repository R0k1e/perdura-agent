"""Per-task permissions can be listed and taken back on a real Host.

Covers commands, network hosts with network off, file writes outside the
workspace, protected file watches, running-code cancellation parity with
always-allow revocation, Host restart persistence, and helper Agent
inheritance before and after revocation.
"""

from __future__ import annotations

import json
import tempfile
from collections import deque
from collections.abc import Callable, Iterator, Mapping, Sequence
from pathlib import Path

import anyio
import pytest
from helpers.context_view import ContextView, view_context
from helpers.conversation_runs import personal_context_id, post_directed_message
from helpers.counting_origin import CountingOrigin
from helpers.host_context_observation import (
    PARK_PROGRAM,
    describe_context_progress,
    parked,
    wait_for_context_state,
)
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, headers, open_lane_host
from helpers.marked_process import IS_THE_MARKED_PROCESS, MARK_THIS_PROCESS
from helpers.queued_inference import (
    ProviderRequest,
    QueuedInferenceServer,
    ScriptedTurn,
    configure_local_provider,
    execute_python_turn,
    return_expression,
)
from helpers.resident_contexts import ObservedResidency, inferences, resident
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.execution.sandbox_policy import AlwaysAllowEntry, EscalationKind
from perdura.abi.plugin.events import (
    EventSubscriptionOrigin,
    EventSubscriptionStatus,
    FileEventSource,
)
from perdura.abi.plugin.interaction_protocol import ApprovalRequest
from perdura.api.http.deps import HostServerState
from perdura.app.context_actor_access import ContextRuntimeUnavailableError
from perdura.kernel.communication.models import (
    InteractionRequestContent,
    PostedCommunicationMessage,
)
from perdura.kernel.context.code_run_state import CodeRunOutcome
from perdura.primitive.identities import ContextId

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.context")]

_FOR_TASK = {"response": {"intent": "approval", "decision": "for_task"}}
_IDLE = ("Waiting.",) * 8


@pytest.fixture
def host_files() -> Iterator[Path]:
    with tempfile.TemporaryDirectory(
        prefix="perdura-task-revoke-",
        # Host files must not live in the Task's private IPC or /tmp views.
        dir="/var/tmp",
    ) as directory:
        yield Path(directory).resolve()


@pytest.fixture
def protected_folder(monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    with tempfile.TemporaryDirectory(
        prefix="perdura-task-watch-",
        dir="/var/tmp",
    ) as directory:
        home = Path(directory).resolve() / "home"
        folder = home / ".ssh" / "drops"
        folder.mkdir(parents=True)
        monkeypatch.setenv("HOME", str(home))
        yield folder


def _cards(state: ContextView) -> list[PostedCommunicationMessage]:
    return [
        message
        for message in state.messages
        if isinstance(message.content, InteractionRequestContent)
        and isinstance(message.content.request, ApprovalRequest)
    ]


def _unanswered_card(state: ContextView) -> PostedCommunicationMessage | None:
    return next(
        (
            card
            for card in reversed(_cards(state))
            if state.answer_to(card.message_id) is None
        ),
        None,
    )


def _has_unanswered(state: ContextView) -> bool:
    return _unanswered_card(state) is not None


def _said(state: ContextView, prefix: str) -> PostedCommunicationMessage | None:
    return next(
        (
            message
            for message in state.messages
            if getattr(message.content, "text", "").startswith(prefix)
        ),
        None,
    )


def _idle(state: ContextView) -> bool:
    return not state.open_code_runs


def _waiting_after(code_runs: int) -> Callable[[ContextView], bool]:
    def waiting(state: ContextView) -> bool:
        return len(state.code_run_ends) >= code_runs and parked(state)

    return waiting


async def _restrict_network(host: LaneHost) -> None:
    response = await host.http.patch(
        "/ui-api/v1/settings/instance",
        json={"execution": {"network": False, "approval": "on-request"}},
        headers=headers("restrict-network", "restrict-network"),
    )
    assert response.status_code == 200, response.text


async def _open_workspace(host: LaneHost, goal: str, key: str) -> str:
    await personal_context_id(host)
    created = await host.http.post(
        "/api/v1/contexts",
        json={
            "instructions": goal,
            "spec": {"model_id": "fake-model", "mcp_servers": []},
        },
        headers=headers(key, key),
    )
    assert created.status_code == 200, created.text
    return str(created.json()["context_id"])


async def _respond(
    host: LaneHost,
    context_id: str,
    card: PostedCommunicationMessage,
    decision: str,
) -> None:
    key = f"answer-{card.message_id}"
    answered = await host.http.post(
        f"/api/v1/contexts/{context_id}/channels/messages/respond",
        json={
            "channel_id": str(card.channel_id),
            "reply_to_message_id": str(card.message_id),
            "response": {"intent": "approval", "decision": decision},
        },
        headers=headers(key, key),
    )
    assert answered.status_code == 200, answered.text


async def _list_task_permissions(host: LaneHost) -> dict[str, object]:
    listed = await host.http.get("/api/v1/task-permissions")
    assert listed.status_code == 200, listed.text
    return dict(listed.json())


async def _revoke_task_permission(
    host: LaneHost,
    context_id: str,
    entry: dict[str, object],
    key: str,
    *,
    plane: str = "public",
) -> dict[str, object]:
    prefix = "/ui-api/v1" if plane == "dashboard" else "/api/v1"
    revoked = await host.http.post(
        f"{prefix}/contexts/{context_id}/task-permissions/revoke",
        json={"entry": entry},
        headers=headers(key, key),
    )
    assert revoked.status_code == 200, revoked.text
    return dict(revoked.json())


async def _asks_and_answers(
    host: LaneHost,
    context_id: str,
    cards: int,
    prefix: str,
    decision: str,
    expected: str,
) -> None:
    asked = await wait_for_context_state(
        host_server_state(host.app),
        context_id=context_id,
        predicate=lambda state: len(_cards(state)) >= cards
        or _said(state, prefix) is not None,
        what=f"card {cards} before {prefix}",
    )
    assert len(_cards(asked)) == cards, describe_context_progress(asked)
    await _respond(host, context_id, _cards(asked)[-1], decision)
    ended = await wait_for_context_state(
        host_server_state(host.app),
        context_id=context_id,
        predicate=lambda state: _said(state, prefix) is not None,
        what=f"output starting with {prefix}",
    )
    message = _said(ended, prefix)
    assert message is not None
    assert message.content.text == f"{prefix} {expected}"


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Only the temporary host folder path is quoted into fixed /bin/echo programs.",
)
async def test_revoked_command_task_permission_asks_again_including_after_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, host_files: Path
) -> None:
    echo = f"""async def say():
    try:
        ran = await shell.external(["/bin/echo", "one"], justification="Print one.", cwd={str(host_files)!r})
        return ran["stdout"].strip()
    except OperationFailed as error:
        return error.error.code
"""
    while_running = f"""{echo}
first = await say()
second = await say()
question = await me.dashboard.send(f"{{first}} {{second}}: revoke?")
await question.response()
await me.dashboard.send(f"Then: {{await say()}}")
"""

    @local_launch_effect(
        LaunchEffect.DATA_ONLY,
        reason="One fixed label is quoted into the same /bin/echo program.",
    )
    def later(start: str) -> str:
        return f"{echo}\nawait me.dashboard.send(f'{start} {{await say()}}')\n"

    root = tmp_path / "command-revoke"
    with QueuedInferenceServer(["Noted."] * 8) as inference:
        await configure_local_provider(root, inference.port, monkeypatch)
        inference.answer_when("run-it", execute_python_turn("Run echo.", while_running))
        for marker, start in (
            ("run-beside", "Beside:"),
            ("run-later", "Later:"),
            ("run-restarted", "Restarted:"),
        ):
            inference.answer_when(
                marker, execute_python_turn("Run echo again.", later(start))
            )
        async with open_lane_host(root) as host:
            context_id = await personal_context_id(host)
            await post_directed_message(host, context_id, "run-it")
            asked = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context_id,
                predicate=_has_unanswered,
                what="the first command card",
            )
            [first] = _cards(asked)
            await _respond(host, context_id, first, "for_task")
            waiting = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context_id,
                predicate=lambda state: _said(state, "one one:") is not None,
                what="both commands running after one task grant",
            )
            question = _said(waiting, "one one:")
            assert question is not None
            await post_directed_message(host, context_id, "run-beside")
            beside = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context_id,
                predicate=lambda state: _said(state, "Beside:") is not None,
                what="second CodeRun using the task grant without asking",
            )
            assert len(_cards(beside)) == 1

            listed = await _list_task_permissions(host)
            groups = listed["contexts"]
            assert isinstance(groups, list) and len(groups) == 1
            assert groups[0]["context_id"] == context_id
            [item] = groups[0]["entries"]
            assert item["entry"]["kind"] == EscalationKind.SHELL_EXTERNAL.value
            assert isinstance(item["granted_at"], (int, float))

            receipt = await _revoke_task_permission(
                host, context_id, item["entry"], "revoke-cmd-1"
            )
            assert receipt["revoked"] is True
            replay_absent = await _revoke_task_permission(
                host, context_id, item["entry"], "revoke-cmd-2"
            )
            assert replay_absent["revoked"] is False
            assert (await _list_task_permissions(host))["contexts"] == []

            answered = await host.http.post(
                f"/api/v1/contexts/{context_id}/channels/{question.channel_id}/messages",
                json={
                    "message": "Revoked.",
                    "reply_to_message_id": str(question.message_id),
                },
                headers=headers("continue-after-revoke", "continue-after-revoke"),
            )
            assert answered.status_code == 200, answered.text
            await _asks_and_answers(host, context_id, 2, "Then:", "approve", "one")
            await post_directed_message(host, context_id, "run-later")
            await _asks_and_answers(host, context_id, 3, "Later:", "approve", "one")

        async with open_lane_host(root) as host:
            await post_directed_message(host, context_id, "run-restarted")
            await _asks_and_answers(
                host,
                context_id,
                4,
                "Restarted:",
                "deny",
                "object_permission_denied",
            )


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Only the scripted loopback origin URL and fixed path are quoted into this GET program.",
)
def _fetch(base_url: str, path: str) -> str:
    return f"""page = await (web.request("GET", {base_url!r} + {path!r}))
assert page["status_code"] == 200, page
"""


async def test_revoked_network_task_permission_stops_running_code_and_asks_again_after_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "network-revoke"
    with CountingOrigin() as origin:
        with QueuedInferenceServer(["Noted."] * 8) as inference:
            await configure_local_provider(root, inference.port, monkeypatch)
            inference.answer_when(
                "grant-and-wait",
                execute_python_turn(
                    "Fetch twice, mark process, and wait.",
                    _fetch(origin.base_url, "/first")
                    + _fetch(origin.base_url, "/second")
                    + MARK_THIS_PROCESS
                    + "\nquestion = await me.dashboard.send('Ready?')\n"
                    "(await question.response())['text']",
                ),
            )
            inference.answer_when(
                "same-process",
                execute_python_turn("Check process.", IS_THE_MARKED_PROCESS),
            )
            inference.answer_when(
                "fetch-after-revoke",
                execute_python_turn(
                    "Fetch after revoke.",
                    _fetch(origin.base_url, "/after") + PARK_PROGRAM,
                ),
            )
            inference.answer_when(
                "fetch-after-restart",
                execute_python_turn(
                    "Fetch after restart.",
                    _fetch(origin.base_url, "/restarted") + PARK_PROGRAM,
                ),
            )
            async with open_lane_host(root) as host:
                await _restrict_network(host)
                state = host_server_state(host.app)
                workspace_id = await _open_workspace(
                    host, "Network revoke workspace", "net-ws"
                )
                await post_directed_message(host, workspace_id, "grant-and-wait")
                asked = await wait_for_context_state(
                    state,
                    context_id=workspace_id,
                    predicate=_has_unanswered,
                    what="the workspace asking for the host",
                )
                [first] = _cards(asked)
                await _respond(host, workspace_id, first, "for_task")
                await wait_for_context_state(
                    state,
                    context_id=workspace_id,
                    predicate=lambda current: _said(current, "Ready?") is not None,
                    what="both fetches to succeed and code to wait",
                )
                assert origin.paths == ["/first", "/second"]
                assert (
                    len(
                        _cards(
                            await view_context(
                                state.services.runtime, ContextId(workspace_id)
                            )
                        )
                    )
                    == 1
                )

                entry = AlwaysAllowEntry(
                    kind=EscalationKind.NETWORK,
                    target=f"{origin.host}:{origin.port}",
                ).model_dump(mode="json")
                receipt = await _revoke_task_permission(
                    host, workspace_id, entry, "revoke-net-1"
                )
                assert receipt["revoked"] is True

                cancelled = await wait_for_context_state(
                    state,
                    context_id=workspace_id,
                    predicate=lambda current: len(current.code_run_ends) == 1
                    and _idle(current),
                    what="running code cancelled after network task permission revoke",
                )
                assert cancelled.code_run_ends[0].outcome is CodeRunOutcome.CANCELLED

                await post_directed_message(host, workspace_id, "same-process")
                checked = await wait_for_context_state(
                    state,
                    context_id=workspace_id,
                    predicate=lambda current: len(current.code_run_ends) == 2
                    and _idle(current),
                    what="next code checking whether the process was replaced",
                )
                assert checked.code_run_ends[1].outcome is CodeRunOutcome.SUCCEEDED
                assert checked.code_run_ends[1].value_excerpt == "False"

                await post_directed_message(host, workspace_id, "fetch-after-revoke")
                asked_again = await wait_for_context_state(
                    state,
                    context_id=workspace_id,
                    predicate=lambda current: len(_cards(current)) >= 2,
                    what="network call asking again after revoke",
                )
                assert len(_cards(asked_again)) == 2
                await _respond(host, workspace_id, _cards(asked_again)[-1], "approve")
                await wait_for_context_state(
                    state,
                    context_id=workspace_id,
                    predicate=_waiting_after(3),
                    what="approved-once fetch completing",
                )
                assert origin.paths == ["/first", "/second", "/after"]

            async with open_lane_host(root) as host:
                state = host_server_state(host.app)
                await post_directed_message(host, workspace_id, "fetch-after-restart")
                restarted = await wait_for_context_state(
                    state,
                    context_id=workspace_id,
                    predicate=lambda current: len(_cards(current)) >= 3,
                    what="network call still asking after Host restart",
                )
                assert len(_cards(restarted)) == 3


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Only a temporary host folder path is quoted into fixed Path.write_text programs.",
)
async def test_revoked_file_write_task_permission_asks_again_including_after_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, host_files: Path
) -> None:
    target = host_files / "outside.txt"
    root = tmp_path / "file-revoke"

    @local_launch_effect(
        LaunchEffect.DATA_ONLY,
        reason="Only the fixed temporary file path and short literal text are quoted.",
    )
    def write_file(content: str) -> str:
        return (
            "from pathlib import Path\n"
            f"Path({str(target)!r}).write_text({content!r}, encoding='utf-8')\n"
            + return_expression(repr(content))
        )

    with QueuedInferenceServer(["Noted."] * 8) as inference:
        await configure_local_provider(root, inference.port, monkeypatch)
        inference.answer_when(
            "write-first",
            execute_python_turn(
                "Write twice.",
                "from pathlib import Path\n"
                f"Path({str(target)!r}).write_text('one', encoding='utf-8')\n"
                f"Path({str(target)!r}).write_text('two', encoding='utf-8')\n"
                + return_expression("'two'"),
            ),
        )
        inference.answer_when(
            "write-after-revoke",
            execute_python_turn("Write after revoke.", write_file("three")),
        )
        inference.answer_when(
            "write-after-restart",
            execute_python_turn("Write after restart.", write_file("four")),
        )
        async with open_lane_host(root) as host:
            state = host_server_state(host.app)
            context_id = await personal_context_id(host)
            await post_directed_message(host, context_id, "write-first")
            asked = await wait_for_context_state(
                state,
                context_id=context_id,
                predicate=_has_unanswered,
                what="first file write card",
            )
            [first] = _cards(asked)
            await _respond(host, context_id, first, "for_task")
            wrote = await wait_for_context_state(
                state,
                context_id=context_id,
                predicate=lambda current: len(current.code_run_ends) == 1
                and _idle(current),
                what="both writes succeeding with one card",
            )
            assert len(_cards(wrote)) == 1
            assert target.read_text(encoding="utf-8") == "two"

            entry = AlwaysAllowEntry(
                kind=EscalationKind.WRITE_OUTSIDE,
                target=str(target),
            ).model_dump(mode="json")
            receipt = await _revoke_task_permission(
                host, context_id, entry, "revoke-file-1", plane="dashboard"
            )
            assert receipt["revoked"] is True

            await post_directed_message(host, context_id, "write-after-revoke")
            again = await wait_for_context_state(
                state,
                context_id=context_id,
                predicate=lambda current: len(_cards(current)) >= 2,
                what="file write asking again after revoke",
            )
            assert len(_cards(again)) == 2
            await _respond(host, context_id, _cards(again)[-1], "approve")
            await wait_for_context_state(
                state,
                context_id=context_id,
                predicate=lambda current: len(current.code_run_ends) == 2
                and _idle(current),
                what="approved-once write completing",
            )
            assert target.read_text(encoding="utf-8") == "three"

        async with open_lane_host(root) as host:
            state = host_server_state(host.app)
            await post_directed_message(host, context_id, "write-after-restart")
            restarted = await wait_for_context_state(
                state,
                context_id=context_id,
                predicate=lambda current: len(_cards(current)) >= 3,
                what="file write asking again after Host restart",
            )
            assert len(_cards(restarted)) == 3


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Only the scripted protected folder path is quoted into this file-watch subscribe program.",
)
def _subscribe(folder: Path) -> str:
    return (
        "watch = await events.subscribe(\n"
        f"    source=events.source.file.watch([{str(folder)!r}]),\n"
        ")\n"
    )


def _watches(state: ContextView) -> list[tuple[str, EventSubscriptionStatus, int]]:
    return [
        (
            str(record.subscription.subscription_id),
            record.status,
            record.fire_count,
        )
        for record in state.subscriptions
        if isinstance(record.subscription.source, FileEventSource)
        and record.subscription.origin is EventSubscriptionOrigin.AGENT
    ]


def _parked_on_watch(fired: int) -> Callable[[ContextView], bool]:
    def parked_on_it(state: ContextView) -> bool:
        watches = _watches(state)
        return bool(watches) and watches[-1][2] >= fired and parked(state)

    return parked_on_it


class _ByAgentServer(QueuedInferenceServer):
    def __init__(self, scripts: Mapping[str, Sequence[ScriptedTurn]]) -> None:
        super().__init__(())
        self._scripts = {marker: deque(turns) for marker, turns in scripts.items()}

    def _answer_outside_the_script(
        self, request: ProviderRequest
    ) -> ScriptedTurn | None:
        ended = super()._answer_outside_the_script(request)
        if ended is not None:
            return ended
        asked = json.dumps(request.payload)
        for marker, turns in self._scripts.items():
            if marker in asked:
                return turns.popleft() if turns else None
        return None


_WATCH_QUIET_SECONDS = 3


async def test_revoked_file_watch_task_permission_stops_watch_and_asks_again_after_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, protected_folder: Path
) -> None:
    goal = "Watch the drops folder for task permission revoke."
    again_prompt = "Watch the drops folder anew."
    scripts = {
        again_prompt: (
            execute_python_turn(
                "Watching anew.", _subscribe(protected_folder) + return_expression()
            ),
            *(execute_python_turn("Waiting.", return_expression()),) * 4,
        ),
        goal: (
            execute_python_turn(
                "Watching.", _subscribe(protected_folder) + return_expression()
            ),
            *(execute_python_turn("A file arrived.", return_expression()),) * 4,
        ),
    }
    root = tmp_path / "watch-revoke"
    with _ByAgentServer(scripts) as server:
        await configure_local_provider(root, server.port, monkeypatch)
        async with open_lane_host(root) as host:
            state = host_server_state(host.app)
            workspace_id = await _open_workspace(host, goal, "watch-ws")
            asked = await wait_for_context_state(
                state,
                context_id=workspace_id,
                predicate=_has_unanswered,
                what="watch asking for its protected folder",
            )
            await _respond(host, workspace_id, _cards(asked)[-1], "for_task")
            for fired, name in enumerate(("first.txt", "second.txt")):
                await wait_for_context_state(
                    state,
                    context_id=workspace_id,
                    predicate=_parked_on_watch(fired),
                    what=f"watch parked after {fired} firings",
                )
                (protected_folder / name).write_text("arrived", encoding="utf-8")
            fired_twice = await wait_for_context_state(
                state,
                context_id=workspace_id,
                predicate=_parked_on_watch(2),
                what="watch firing twice under the task grant",
            )
            assert len(_cards(fired_twice)) == 1

            entry = AlwaysAllowEntry(
                kind=EscalationKind.READ_PROTECTED,
                target=str(protected_folder),
            ).model_dump(mode="json")
            receipt = await _revoke_task_permission(
                host, workspace_id, entry, "revoke-watch-1"
            )
            assert receipt["revoked"] is True

            (protected_folder / "third.txt").write_text("arrived", encoding="utf-8")
            await anyio.sleep(_WATCH_QUIET_SECONDS)
            stopped = await view_context(
                state.services.runtime, ContextId(workspace_id)
            )
            assert [count for *_, count in _watches(stopped)] == [2]

        async with open_lane_host(root) as host:
            state = host_server_state(host.app)
            await post_directed_message(host, workspace_id, again_prompt)
            again = await wait_for_context_state(
                state,
                context_id=workspace_id,
                predicate=lambda current: len(_cards(current)) >= 2,
                what="new watch asking again after Host restart",
            )
            assert len(_cards(again)) == 2


_PARENT = "COORDINATOR-9a4"
_BEFORE = "BEFORE-HELPER-9a4"
_AFTER = "AFTER-HELPER-9a4"


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Only a fixed child marker split in two and a variable name are quoted into agents.create.",
)
def _create_child(marker: str, variable: str) -> str:
    head, tail = marker.split("-", 1)
    return (
        f"{variable} = await agents.create({head!r} + '-' + {tail!r} + ': helper.')\n"
    )


async def _children(
    state: HostServerState, parent_id: str, count: int
) -> tuple[str, ...]:
    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        while True:
            found = tuple(
                str(entry.intent.context_id)
                for entry in state.services.runtime.state.contexts.entries
                if str(entry.intent.parent_context_id) == parent_id
            )
            if len(found) >= count:
                opened = True
                for child in found:
                    try:
                        current = await view_context(
                            state.services.runtime, ContextId(child)
                        )
                    except ContextRuntimeUnavailableError:
                        opened = False
                        break
                    if current.record.opened_message_id is None:
                        opened = False
                        break
                if opened:
                    return found
            await anyio.sleep(0.01)


async def test_helper_agent_keeps_inherited_grant_while_later_helper_does_not(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "helper-inheritance"
    start_second = "START-AFTER-HELPER-9a4"
    with CountingOrigin() as origin:
        scripts = {
            start_second: (
                execute_python_turn(
                    "Create helper after revocation.",
                    _create_child(_AFTER, "after_helper"),
                ),
                *_IDLE,
            ),
            _PARENT: (
                execute_python_turn(
                    "Fetch and create helper before revocation.",
                    _fetch(origin.base_url, "/parent")
                    + _create_child(_BEFORE, "before_helper"),
                ),
                *_IDLE,
            ),
            _BEFORE: (
                execute_python_turn(
                    "Fetch with inherited grant, wait, and fetch again.",
                    _fetch(origin.base_url, "/before-1")
                    + "question = await me.dashboard.send('Helper ready?')\n"
                    + "await question.response()\n"
                    + _fetch(origin.base_url, "/before-2")
                    + "await me.dashboard.send('Helper done!')\n",
                ),
                *_IDLE,
            ),
            _AFTER: (
                execute_python_turn(
                    "Try to fetch without inherited grant.",
                    _fetch(origin.base_url, "/after"),
                ),
                *_IDLE,
            ),
        }
        with _ByAgentServer(scripts) as server:
            await configure_local_provider(root, server.port, monkeypatch)
            async with open_lane_host(root) as host:
                await _restrict_network(host)
                state = host_server_state(host.app)
                parent_id = await _open_workspace(
                    host, f"{_PARENT}: coordinate helpers.", "helper-parent"
                )
                asked = await wait_for_context_state(
                    state,
                    context_id=parent_id,
                    predicate=_has_unanswered,
                    what="parent asking for the host",
                )
                await _respond(host, parent_id, _cards(asked)[-1], "for_task")
                (before_id,) = await _children(state, parent_id, 1)
                before_waiting = await wait_for_context_state(
                    state,
                    context_id=before_id,
                    predicate=lambda current: _said(current, "Helper ready?")
                    is not None,
                    what="earlier helper completing its first read without a card",
                )
                assert _cards(before_waiting) == []
                assert origin.paths == ["/parent", "/before-1"]
                question = _said(before_waiting, "Helper ready?")
                assert question is not None

                listed = await _list_task_permissions(host)
                listed_ids = {group["context_id"] for group in listed["contexts"]}
                assert listed_ids == {parent_id, before_id}

                entry = AlwaysAllowEntry(
                    kind=EscalationKind.NETWORK,
                    target=f"{origin.host}:{origin.port}",
                ).model_dump(mode="json")
                receipt = await _revoke_task_permission(
                    host, parent_id, entry, "revoke-parent-only"
                )
                assert receipt["revoked"] is True

                listed_after = await _list_task_permissions(host)
                assert [group["context_id"] for group in listed_after["contexts"]] == [
                    before_id
                ]

                replied = await host.http.post(
                    f"/api/v1/contexts/{before_id}/channels/{question.channel_id}/messages",
                    json={
                        "message": "Continue.",
                        "reply_to_message_id": str(question.message_id),
                    },
                    headers=headers("resume-before-helper", "resume-before-helper"),
                )
                assert replied.status_code == 200, replied.text
                before_again = await wait_for_context_state(
                    state,
                    context_id=before_id,
                    predicate=lambda current: _said(current, "Helper done!")
                    is not None,
                    what="earlier helper still reading without a card",
                )
                assert _cards(before_again) == []
                assert origin.paths == ["/parent", "/before-1", "/before-2"]

                await post_directed_message(host, parent_id, start_second)
                after_id = next(
                    child
                    for child in await _children(state, parent_id, 2)
                    if child != before_id
                )
                after_asked = await wait_for_context_state(
                    state,
                    context_id=after_id,
                    predicate=_has_unanswered,
                    what="later helper asking because parent grant was revoked",
                )
                assert len(_cards(after_asked)) == 1
                assert origin.paths == ["/parent", "/before-1", "/before-2"]

                parent_view = await view_context(
                    state.services.runtime, ContextId(parent_id)
                )
                archived = await host.http.post(
                    f"/ui-api/v1/workspaces/{parent_id}:archive?wait_for_archived=true",
                    json={"expected_revision": parent_view.record.revision},
                    headers=headers("archive-parent", "archive-parent"),
                )
                assert archived.status_code == 200, archived.text
                listed_closed = await _list_task_permissions(host)
                assert listed_closed["contexts"] == []


async def test_listing_task_permissions_does_not_wake_idle_or_asleep_context(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "idle-listing"
    residency = ObservedResidency(monkeypatch)
    with CountingOrigin() as origin:
        with QueuedInferenceServer(["Noted."] * 4) as inference:
            await configure_local_provider(root, inference.port, monkeypatch)
            inference.answer_when(
                "grant-and-finish",
                execute_python_turn(
                    "Fetch once and finish.",
                    _fetch(origin.base_url, "/once") + return_expression("'done'"),
                ),
            )
            async with open_lane_host(root) as host:
                await _restrict_network(host)
                state = host_server_state(host.app)
                workspace_id = await _open_workspace(
                    host, "Idle workspace listing test", "idle-ws"
                )
                await post_directed_message(host, workspace_id, "grant-and-finish")
                asked = await wait_for_context_state(
                    state,
                    context_id=workspace_id,
                    predicate=_has_unanswered,
                    what="workspace asking for the host",
                )
                await _respond(host, workspace_id, _cards(asked)[-1], "for_task")
                await wait_for_context_state(
                    state,
                    context_id=workspace_id,
                    predicate=lambda current: len(current.code_run_ends) == 1
                    and _idle(current)
                    and parked(current),
                    what="workspace finishing its code run and parking",
                )

            residency.next_host()
            requests_before = inference.request_count
            async with open_lane_host(root) as host:
                await residency.started()
                ws_id = ContextId(workspace_id)
                assert not resident(host, ws_id)
                assert residency.opened[ws_id] == 0
                inferences_before = await inferences(host, ws_id)

                public_listed = await _list_task_permissions(host)
                dash_listed = await host.http.get(
                    "/ui-api/v1/settings/instance/task-permissions"
                )
                assert dash_listed.status_code == 200, dash_listed.text
                assert dash_listed.json() == public_listed

                groups = public_listed["contexts"]
                assert isinstance(groups, list) and len(groups) == 1
                assert groups[0]["context_id"] == workspace_id
                assert groups[0]["entries"][0]["entry"]["target"] == (
                    f"{origin.host}:{origin.port}"
                )

                # Listing must not open the Context owner, start its scheduler
                # or process, or wake its Agent.
                assert not resident(host, ws_id)
                assert residency.opened[ws_id] == 0
                assert await inferences(host, ws_id) == inferences_before
                assert inference.request_count == requests_before
