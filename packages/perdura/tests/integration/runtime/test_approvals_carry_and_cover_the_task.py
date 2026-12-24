"""Always allow carries across Agents; an approval covers what it was given for.

An approval for the task belongs to the workspace and serves its later
requests. Allow once given to a subscription covers that subscription while it
lives.
"""

from __future__ import annotations

import json
import platform
import socket
import tempfile
import textwrap
import threading
from collections import deque
from collections.abc import Callable, Iterator, Mapping, Sequence
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import anyio
import pytest
from helpers.context_completion import RunOutcomeStatus, run_outcome
from helpers.conversation_runs import personal_context_id, post_directed_message
from helpers.grounded_work_prelude import grounded_programs
from helpers.host_context_observation import (
    latest_inference_phase,
    parked,
    wait_for_context_state,
)
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, headers, open_lane_host
from helpers.queued_inference import (
    ExecutePythonTurn,
    ProviderRequest,
    QueuedInferenceServer,
    ScriptedTurn,
    configure_local_provider,
    execute_python_turn,
    return_expression,
)
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.execution.sandbox_policy import EscalationKind
from perdura.abi.execution.syscall import OperationOutcome, OperationPhase
from perdura.abi.plugin.events import (
    EventSubscriptionOrigin,
    EventSubscriptionStatus,
    FileEventSource,
)
from perdura.abi.plugin.interaction_protocol import ApprovalRequest
from perdura.abi.plugin.permission import (
    NetworkEndpointPermissionObject,
    SubscriptionAction,
)
from perdura.infra.config.paths import instance_runtime_status_path
from perdura.kernel.communication.models import InteractionRequestContent
from perdura.kernel.communication.queries import interaction_response_for
from perdura.kernel.context.inference_reading import inference_read_facts
from perdura.kernel.context.state import ContextState

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = pytest.mark.contract_family("runtime.context")

_ORIGIN_HOST = "0.0.0.0"
_PERSONAL = "You are the user's entry point"
_WATCH_GOAL = "Watch the price page and report each reading."


class _CountingOrigin:
    """A local origin that answers every GET and records the paths it served."""

    def __init__(self, *, host: str = _ORIGIN_HOST) -> None:
        self.host = host
        self.connections = 0
        self.paths: list[str] = []
        outer = self

        class _Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                outer.paths.append(self.path)
                body = b"price=1899"
                self.send_response(200)
                self.send_header("Content-Type", "text/plain")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format: str, *args: object) -> None:
                del format, args

        class _Server(ThreadingHTTPServer):
            def get_request(self):
                connection, address = super().get_request()
                outer.connections += 1
                return connection, address

        self._server = _Server((host, 0), _Handler)
        self.port = int(self._server.server_address[1])
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    @property
    def base_url(self) -> str:
        return f"http://{self.host}:{self.port}"

    def __enter__(self) -> _CountingOrigin:
        self._thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        del exc
        self._server.shutdown()
        self._server.server_close()


class _ByAgentServer(QueuedInferenceServer):
    """Answers each Agent from its own script, told apart by its goal.

    Personal and the workspace it opens run at once, so their turns have no
    order one queue could name. Scripts are tried in order: Personal's goal
    never reaches a workspace's request, while a workspace's goal reaches
    Personal's once Personal opened it.
    """

    def __init__(self, scripts: Mapping[str, Sequence[ScriptedTurn]]) -> None:
        super().__init__(())
        self._scripts = {marker: deque(turns) for marker, turns in scripts.items()}

    @property
    def unserved_script_turns(self) -> int:
        return sum(len(turns) for turns in self._scripts.values())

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


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Only the scripted loopback origin and request path are quoted into this fixed GET-and-permission-observation producer.",
)
def _fetch(base_url: str, path: str) -> str:
    """Read once: the same request waits for any necessary approval."""

    return f"""page = await (web.request("GET", {base_url!r} + {path!r}))
status = page["status_code"]
assert status == 200, page
"""


async def _restrict_network(host: LaneHost) -> None:
    response = await host.http.patch(
        "/ui-api/v1/settings/instance",
        json={"execution": {"network": False, "approval": "on-request"}},
        headers=headers("restrict-network", "restrict-network"),
    )
    assert response.status_code == 200, response.text


def _turn(summary: str, code: str) -> ExecutePythonTurn:
    return execute_python_turn(summary, code)


# A reply that calls no tool ends the inference.
_DONE = "Done."


def _cards(state: ContextState) -> list[str]:
    return [
        str(message.message_id)
        for message in state.communication.all_messages()
        if isinstance(message.content, InteractionRequestContent)
        and isinstance(message.content.request, ApprovalRequest)
    ]


def _waiting_on_cards(count: int) -> Callable[[ContextState], bool]:
    def waiting(state: ContextState) -> bool:
        return len(_cards(state)) == count and any(
            message.content.kind.value == "interaction_request"
            and interaction_response_for(state.communication, message.message_id)
            is None
            for message in state.communication.all_messages()
        )

    return waiting


def _settled_or_asking(cards: int) -> Callable[[ContextState], bool]:
    def settled(state: ContextState) -> bool:
        # A turn ends when its inference ends.
        return (
            run_outcome(state).status is not RunOutcomeStatus.PENDING
            or len(_cards(state)) > cards
        )

    return settled


def _code_run_open(state: ContextState) -> bool:
    """Whether the latest CodeRun has not settled yet."""

    records = state.code_runs.records
    return bool(records) and state.code_runs.settlement(records[-1].code_run_id) is None


def _failures(state: ContextState) -> list[object]:
    return [fact.error for fact in inference_read_facts(state) if fact.error]


async def _answer(
    host: LaneHost,
    context_id: str,
    state: ContextState,
    body: dict[str, object],
    *,
    port: int,
    destination_host: str = _ORIGIN_HOST,
) -> None:
    card = next(
        message
        for message in reversed(state.communication.all_messages())
        if isinstance(message.content, InteractionRequestContent)
        and isinstance(message.content.request, ApprovalRequest)
        and interaction_response_for(state.communication, message.message_id) is None
    )
    assert any(
        isinstance(requirement.object, NetworkEndpointPermissionObject)
        and requirement.object.host == destination_host
        and requirement.object.port == port
        for permission in card.content.request.permissions
        for requirement in permission.requirements
    )
    answered = await host.http.post(
        f"/api/v1/contexts/{context_id}/channels/messages/respond",
        json={
            "channel_id": str(card.channel_id),
            "reply_to_message_id": str(card.message_id),
            **body,
        },
        headers=headers(f"answer-{card.message_id}", f"answer-{card.message_id}"),
    )
    assert answered.status_code == 200, answered.text


_ALWAYS = {
    "response": {"intent": "approval", "decision": "always"},
}
_ONCE = {"response": {"intent": "approval", "decision": "approve"}}
# Allow, do not ask again in this task, for the item shown.
_FOR_TASK = {"response": {"intent": "approval", "decision": "for_task"}}


@pytest.mark.anyio
async def test_a_host_personal_allowed_for_good_is_not_asked_again_in_its_workspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "carried"
    with _CountingOrigin() as origin:
        scripts = {
            _PERSONAL: (
                _turn(
                    "Reading the page, and asking for what its refusal names.",
                    _fetch(origin.base_url, "/personal"),
                ),
                _turn(
                    "Reading the page again and handing the watch to a workspace.",
                    _fetch(origin.base_url, "/personal-again")
                    + "assert status == 200\n"
                    + f"watch = await workspace.open({_WATCH_GOAL!r})",
                ),
                _DONE,
            ),
            _WATCH_GOAL: (
                _turn(
                    "Reading the page in the workspace.",
                    _fetch(origin.base_url, "/workspace") + "assert status == 200",
                ),
                _DONE,
            ),
        }
        with _ByAgentServer(scripts) as server:
            await configure_local_provider(root, server.port, monkeypatch)
            async with open_lane_host(root) as host:
                await _restrict_network(host)
                state = host_server_state(host.app)
                personal_id = await personal_context_id(host)
                await post_directed_message(host, personal_id, "Watch the price.")
                asked = await wait_for_context_state(
                    state,
                    context_id=personal_id,
                    predicate=_waiting_on_cards(1),
                    what="Personal asking for the host",
                )
                assert origin.paths == []
                assert _code_run_open(asked)
                await _answer(host, personal_id, asked, _ALWAYS, port=origin.port)
                personal = await wait_for_context_state(
                    state,
                    context_id=personal_id,
                    predicate=_settled_or_asking(1),
                    what="Personal opening the workspace",
                )
                assert latest_inference_phase(personal) is RunPhase.SUCCEEDED, (
                    _failures(personal)
                )
                directory = state.services.runtime.state.contexts
                [workspace_id] = [
                    str(entry.intent.context_id)
                    for entry in directory.entries
                    if str(entry.intent.parent_context_id) == personal_id
                ]
                workspace = await wait_for_context_state(
                    state,
                    context_id=workspace_id,
                    predicate=_settled_or_asking(0),
                    what="the workspace reading the page",
                )
                assert _cards(workspace) == []
                assert run_outcome(workspace).status is not RunOutcomeStatus.PENDING, (
                    _failures(workspace)
                )
                assert origin.paths == ["/personal", "/personal-again", "/workspace"]


@pytest.mark.anyio
async def test_a_watch_allowed_for_its_task_reaches_its_host_on_every_tick(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "watched"
    with _CountingOrigin() as origin:
        scripts = {
            _WATCH_GOAL: (
                _turn(
                    "Reading the price, and asking for what its refusal names.",
                    _fetch(origin.base_url, "/tick-0"),
                ),
                _turn(
                    "Reading the price, then again when the timer fires.",
                    _fetch(origin.base_url, "/tick-1") + "assert status == 200\n"
                    "await events.subscribe(source=events.source.timer.after(0.5), "
                    ")\n" + return_expression(),
                ),
                _turn(
                    "Reading the price on the timer's tick.",
                    _fetch(origin.base_url, "/tick-2") + "assert status == 200",
                ),
                _DONE,
            ),
        }
        with _ByAgentServer(scripts) as server:
            await configure_local_provider(root, server.port, monkeypatch)
            async with open_lane_host(root) as host:
                await _restrict_network(host)
                state = host_server_state(host.app)
                await personal_context_id(host)
                created = await host.http.post(
                    "/api/v1/contexts",
                    json={
                        "instructions": _WATCH_GOAL,
                        "spec": {"model_id": "fake-model", "mcp_servers": []},
                    },
                    headers=headers("watch-workspace", "watch-workspace"),
                )
                assert created.status_code == 200, created.text
                workspace_id = created.json()["context_id"]
                asked = await wait_for_context_state(
                    state,
                    context_id=workspace_id,
                    predicate=_waiting_on_cards(1),
                    what="the watch asking for the host",
                )
                assert origin.paths == []
                assert _code_run_open(asked)
                first_code_run_id = asked.code_runs.records[-1].code_run_id
                await _answer(host, workspace_id, asked, _FOR_TASK, port=origin.port)
                finished = await wait_for_context_state(
                    state,
                    context_id=workspace_id,
                    predicate=lambda snapshot: len(_cards(snapshot)) > 1
                    or ("/tick-2" in origin.paths and parked(snapshot)),
                    what="the watch finishing the current goal without another approval",
                )
                assert len(_cards(finished)) == 1, origin.paths
                assert finished.code_runs.records[0].code_run_id == first_code_run_id
                assert finished.code_runs.settlement(first_code_run_id) is not None
                assert run_outcome(finished).status is not RunOutcomeStatus.PENDING, (
                    origin.paths,
                    _failures(finished),
                )
                assert origin.paths == ["/tick-0", "/tick-1", "/tick-2"]


@pytest.fixture
def protected_folder(monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """A folder under a protected home directory, which a watch asks to read."""

    with tempfile.TemporaryDirectory(
        prefix="perdura-subscription-",
        # Host files must not live in the Task's private IPC or /tmp views.
        dir="/var/tmp",
    ) as directory:
        home = Path(directory).resolve() / "home"
        folder = home / ".ssh" / "drops"
        folder.mkdir(parents=True)
        monkeypatch.setenv("HOME", str(home))
        yield folder


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Only the scripted protected folder path is quoted into this fixed file-watch subscribe producer.",
)
def _subscribe(folder: Path) -> str:
    return (
        "watch = await events.subscribe(\n"
        f"    source=events.source.file.watch([{str(folder)!r}]),\n"
        ")\n"
    )


def _watches(state: ContextState) -> list[tuple[str, EventSubscriptionStatus, int]]:
    return [
        (
            str(record.subscription.subscription_id),
            record.status,
            record.fire_count,
        )
        for record in state.events.subscriptions
        if isinstance(record.subscription.source, FileEventSource)
        and record.subscription.origin is EventSubscriptionOrigin.AGENT
    ]


def _parked_on_watch(fired: int) -> Callable[[ContextState], bool]:
    def parked_on_it(state: ContextState) -> bool:
        watches = _watches(state)
        return bool(watches) and watches[-1][2] >= fired and parked(state)

    return parked_on_it


def _watch_ended(state: ContextState) -> bool:
    watches = _watches(state)
    return (
        bool(watches)
        and watches[-1][1] is EventSubscriptionStatus.CANCELLED
        and parked(state)
    )


async def _answer_watch(
    host: LaneHost,
    context_id: str,
    state: ContextState,
    folder: Path,
    body: dict[str, object],
) -> None:
    """Answer the open card, which names the watch and its folder."""

    card = next(
        message
        for message in reversed(state.communication.all_messages())
        if isinstance(message.content, InteractionRequestContent)
        and isinstance(message.content.request, ApprovalRequest)
        and interaction_response_for(state.communication, message.message_id) is None
    )
    request = card.content.request
    [item] = request.always_allow
    assert (item.kind, item.target) == (EscalationKind.READ_PROTECTED, str(folder))
    [action] = [
        permission.action
        for permission in request.permissions
        if permission.action is not None
    ]
    assert isinstance(action, SubscriptionAction)
    assert action.target == str(folder)
    answered = await host.http.post(
        f"/api/v1/contexts/{context_id}/channels/messages/respond",
        json={
            "channel_id": str(card.channel_id),
            "reply_to_message_id": str(card.message_id),
            **body,
        },
        headers=headers(f"answer-{card.message_id}", f"answer-{card.message_id}"),
    )
    assert answered.status_code == 200, answered.text


async def _workspace(host: LaneHost, goal: str) -> str:
    await personal_context_id(host)
    created = await host.http.post(
        "/api/v1/contexts",
        json={
            "instructions": goal,
            "spec": {"model_id": "fake-model", "mcp_servers": []},
        },
        headers=headers(f"create-{goal}", f"create-{goal}"),
    )
    assert created.status_code == 200, created.text
    return created.json()["context_id"]


_DROPS_GOAL = "Watch the drops folder and note each file that arrives."


_AGAIN = "Watch the drops folder again."
_AFTER_TWO_FIRINGS = """fired = [
    row["fire_count"]
    for row in await events.list_subscriptions()
    if row["subscription_id"] == watch.subscription_id
][0]
if fired >= 2:
    await watch.unsubscribe()
""" + return_expression("fired")


@pytest.mark.anyio
async def test_a_watch_allowed_once_fires_without_asking_and_a_new_watch_asks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, protected_folder: Path
) -> None:
    scripts = {
        # Only the next goal's turns name it; the first goal's never do.
        _AGAIN: (
            _turn(
                "Watching the folder for the next goal.",
                _subscribe(protected_folder) + return_expression(),
            ),
            *(_turn("Waiting for the watch.", return_expression()),) * 4,
        ),
        _DROPS_GOAL: (
            _turn(
                "Watching the folder, and asking for what its refusal names.",
                _subscribe(protected_folder) + return_expression(),
            ),
            # Each wake reads the watch; it ends after its second firing.
            *(_turn("Reading the watch.", _AFTER_TWO_FIRINGS),) * 6,
        ),
    }
    with _ByAgentServer(scripts) as server:
        await configure_local_provider(tmp_path / "watched", server.port, monkeypatch)
        async with open_lane_host(tmp_path / "watched") as host:
            state = host_server_state(host.app)
            workspace_id = await _workspace(host, _DROPS_GOAL)
            asked = await wait_for_context_state(
                state,
                context_id=workspace_id,
                predicate=_waiting_on_cards(1),
                what="the watch asking for its folder",
            )
            assert _watches(asked) == []
            await _answer_watch(host, workspace_id, asked, protected_folder, _ONCE)
            for fired, name in enumerate(("first.txt", "second.txt")):
                waiting = await wait_for_context_state(
                    state,
                    context_id=workspace_id,
                    predicate=_parked_on_watch(fired),
                    what=f"the watch parked after {fired} firings",
                )
                assert len(_cards(waiting)) == 1
                (protected_folder / name).write_text("arrived", encoding="utf-8")
            finished = await wait_for_context_state(
                state,
                context_id=workspace_id,
                predicate=lambda snapshot: len(_cards(snapshot)) > 1
                or _watch_ended(snapshot),
                what="the watch firing twice without another approval",
            )
            assert len(_cards(finished)) == 1
            assert run_outcome(finished).status is not RunOutcomeStatus.PENDING, (
                _failures(finished)
            )
            [(_, status, fire_count)] = _watches(finished)
            assert (status, fire_count) == (EventSubscriptionStatus.CANCELLED, 2)
            # A new watch in the next goal asks again: the grant was its own.
            await post_directed_message(host, workspace_id, _AGAIN)
            again = await wait_for_context_state(
                state,
                context_id=workspace_id,
                predicate=_waiting_on_cards(2),
                what="the next goal's watch asking again",
            )
            assert len(_cards(again)) == 2


@pytest.mark.anyio
async def test_a_watch_allowed_for_good_stops_once_settings_no_longer_hold_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, protected_folder: Path
) -> None:
    scripts = {
        _AGAIN: (
            _turn("Watching anew.", _subscribe(protected_folder) + return_expression()),
            *(_turn("Waiting for the watch.", return_expression()),) * 4,
        ),
        _DROPS_GOAL: (
            _turn("Watching.", _subscribe(protected_folder) + return_expression()),
            *(_turn("A file arrived.", return_expression()),) * 4,
        ),
    }
    with _ByAgentServer(scripts) as server:
        await configure_local_provider(tmp_path / "watched", server.port, monkeypatch)
        async with open_lane_host(tmp_path / "watched") as host:
            state = host_server_state(host.app)
            workspace_id = await _workspace(host, _DROPS_GOAL)
            asked = await wait_for_context_state(
                state,
                context_id=workspace_id,
                predicate=_waiting_on_cards(1),
                what="the watch asking for its folder",
            )
            await _answer_watch(host, workspace_id, asked, protected_folder, _ALWAYS)
            for fired, name in enumerate(("first.txt", "second.txt")):
                await wait_for_context_state(
                    state,
                    context_id=workspace_id,
                    predicate=_parked_on_watch(fired),
                    what=f"the watch parked after {fired} firings",
                )
                (protected_folder / name).write_text("arrived", encoding="utf-8")
            fired_twice = await wait_for_context_state(
                state,
                context_id=workspace_id,
                predicate=_parked_on_watch(2),
                what="the watch firing for both files",
            )
            assert len(_cards(fired_twice)) == 1
            removed = await host.http.patch(
                "/ui-api/v1/settings/instance",
                json={"execution": {"always_allow": []}},
                headers=headers("remove-the-grant", "remove-the-grant"),
            )
            assert removed.status_code == 200, removed.text
            (protected_folder / "third.txt").write_text("arrived", encoding="utf-8")
            # A watch that may still read its folder fires well within this.
            await anyio.sleep(3)
            stopped = await state.services.runtime.snapshot(workspace_id)
            assert [count for *_, count in _watches(stopped)] == [2]
        async with open_lane_host(tmp_path / "watched") as host:
            state = host_server_state(host.app)
            await post_directed_message(host, workspace_id, _AGAIN)
            again = await wait_for_context_state(
                state,
                context_id=workspace_id,
                predicate=_waiting_on_cards(2),
                what="a new watch asking again after a restart",
            )
            assert [count for *_, count in _watches(again)] == [2]


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Only the scripted protected folder path is quoted into this fixed cancel-and-subscribe-again producer.",
)
def _renew(folder: Path) -> str:
    """Once the first watch fired, cancel it and watch the folder anew."""

    return (
        "fired = [\n"
        "    row['fire_count']\n"
        "    for row in await events.list_subscriptions()\n"
        "    if row['subscription_id'] == first_id\n"
        "][0]\n"
        "if fired >= 1 and not renewed:\n"
        "    renewed = True\n"
        "    await watch.unsubscribe()\n"
        + textwrap.indent(_subscribe(folder), "    ")
        + return_expression()
    )


@pytest.mark.anyio
async def test_a_watch_registered_again_after_cancelling_asks_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, protected_folder: Path
) -> None:
    scripts = {
        _DROPS_GOAL: (
            _turn(
                "Watching the folder.",
                _subscribe(protected_folder)
                + "first_id = watch.subscription_id\nrenewed = False\n"
                + return_expression(),
            ),
            # Any later wake parks again.
            *(_turn("Reading the watch.", _renew(protected_folder)),) * 8,
        ),
    }
    with _ByAgentServer(scripts) as server:
        await configure_local_provider(tmp_path / "renew", server.port, monkeypatch)
        async with open_lane_host(tmp_path / "renew") as host:
            state = host_server_state(host.app)
            workspace_id = await _workspace(host, _DROPS_GOAL)
            asked = await wait_for_context_state(
                state,
                context_id=workspace_id,
                predicate=_waiting_on_cards(1),
                what="the first watch asking for its folder",
            )
            await _answer_watch(host, workspace_id, asked, protected_folder, _ONCE)
            await wait_for_context_state(
                state,
                context_id=workspace_id,
                predicate=_parked_on_watch(0),
                what="the first watch parked",
            )
            (protected_folder / "first.txt").write_text("arrived", encoding="utf-8")
            renewed = await wait_for_context_state(
                state,
                context_id=workspace_id,
                predicate=_waiting_on_cards(2),
                what="the watch registered after cancelling asking again",
            )
            [(_, status, fire_count)] = _watches(renewed)
            assert (status, fire_count) == (EventSubscriptionStatus.CANCELLED, 1)


@pytest.mark.anyio
async def test_an_approval_for_the_task_serves_the_next_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "ended"
    with _CountingOrigin() as origin:
        scripts = {
            _PERSONAL: (
                _turn(
                    "Reading the page, and asking for what its refusal names.",
                    _fetch(origin.base_url, "/first"),
                ),
                _turn(
                    "Read the approved endpoint again within this goal.",
                    _fetch(origin.base_url, "/first-again"),
                ),
                _DONE,
                _turn(
                    "Reading the page for the next request.",
                    _fetch(origin.base_url, "/second"),
                ),
                _DONE,
            ),
        }
        with _ByAgentServer(scripts) as server:
            await configure_local_provider(root, server.port, monkeypatch)
            async with open_lane_host(root) as host:
                await _restrict_network(host)
                state = host_server_state(host.app)
                personal_id = await personal_context_id(host)
                await post_directed_message(host, personal_id, "Read the page.")
                asked = await wait_for_context_state(
                    state,
                    context_id=personal_id,
                    predicate=_waiting_on_cards(1),
                    what="Personal asking for the host",
                )
                assert origin.paths == []
                assert _code_run_open(asked)
                await _answer(host, personal_id, asked, _FOR_TASK, port=origin.port)
                done = await wait_for_context_state(
                    state,
                    context_id=personal_id,
                    predicate=_settled_or_asking(1),
                    what="the first request ending",
                )
                assert latest_inference_phase(done) is RunPhase.SUCCEEDED, _failures(
                    done
                )
                await post_directed_message(host, personal_id, "Read it again.")
                again = await wait_for_context_state(
                    state,
                    context_id=personal_id,
                    predicate=lambda snapshot: len(inference_read_facts(snapshot))
                    > len(inference_read_facts(done))
                    and _settled_or_asking(1)(snapshot),
                    what="the next request ending",
                )
                assert len(_cards(again)) == 1
                assert origin.paths == ["/first", "/first-again", "/second"]


@local_launch_effect(
    LaunchEffect.PREPARED_RUNTIME,
    reason="A real temporary Host runs one fixed curl command through its existing native Shell gateway; the only inserted data is the allocated local origin URL.",
)
@pytest.mark.anyio
@pytest.mark.skipif(
    platform.system() != "Linux", reason="Requires the native Linux Task gateway"
)
async def test_a_native_shell_network_approval_continues_the_original_invocation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "native-shell"
    # A raw Task socket must address the Host's routable origin, not its own
    # isolated loopback. UDP connect selects the existing route without sending.
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as route:
        route.connect(("192.0.2.1", 9))
        origin_host = str(route.getsockname()[0])
    goal = "Read the native Shell approval fixture once."
    with _CountingOrigin(host=origin_host) as origin:
        command = [
            "curl",
            "--noproxy",
            "*",
            "--silent",
            "--show-error",
            "--fail",
            origin.base_url + "/native",
        ]
        scripts = {
            goal: grounded_programs(
                _turn(
                    "Start the native command and wait on its original Handle.",
                    "session = await shell.new_session()\n"
                    f"invocation = session.spawn({command!r}, timeout=60)\n"
                    + return_expression(),
                ),
                _turn(
                    "Read the approved invocation without spawning another command.",
                    "result = await invocation\n"
                    "assert result['exit_code'] == 0, result\n"
                    "await session.close()\nawait scenario_work.complete()\n"
                    + return_expression("result"),
                ),
            ),
        }
        with _ByAgentServer(scripts) as server:
            await configure_local_provider(root, server.port, monkeypatch)
            async with open_lane_host(root) as host:
                await _restrict_network(host)
                status = json.loads(instance_runtime_status_path(root).read_text())
                assert status["sandbox"]["state"] == "available", status
                state = host_server_state(host.app)
                await personal_context_id(host)
                created = await host.http.post(
                    "/api/v1/contexts",
                    json={
                        "instructions": goal,
                        "spec": {"model_id": "fake-model", "mcp_servers": []},
                    },
                    headers=headers("native-shell:create", "native-shell:create"),
                )
                assert created.status_code == 200, created.text
                context_id = created.json()["context_id"]
                asked = await wait_for_context_state(
                    state,
                    context_id=context_id,
                    predicate=_waiting_on_cards(1),
                    what="the real native Shell request to wait for its network approval",
                )
                assert origin.connections == 0
                assert origin.paths == []
                (original,) = tuple(
                    operation
                    for operation in asked.operations.operations
                    if str(operation.request.name) == "shell.invocation"
                )
                assert original.phase is OperationPhase.EXECUTING
                await _answer(
                    host,
                    context_id,
                    asked,
                    _ONCE,
                    port=origin.port,
                    destination_host=origin_host,
                )
                finished = await wait_for_context_state(
                    state,
                    context_id=context_id,
                    predicate=lambda snapshot: len(_cards(snapshot)) > 1
                    or (server.unserved_script_turns == 0 and parked(snapshot)),
                    what="the same approved native invocation to finish without retry",
                )
                assert len(_cards(finished)) == 1
                assert run_outcome(finished).status is not RunOutcomeStatus.PENDING
                assert _failures(finished) == []
                (completed,) = tuple(
                    operation
                    for operation in finished.operations.operations
                    if str(operation.request.name) == "shell.invocation"
                )
                assert completed.operation_id == original.operation_id
                assert completed.origin == original.origin
                assert completed.phase is OperationPhase.SETTLED
                assert completed.outcome is OperationOutcome.SUCCEEDED
                assert origin.connections == 1
                assert origin.paths == ["/native"]
