"""Shell, browser and MCP sessions of code belong to its Context.

A session one CodeRun opens is there for the next one, an idle one is closed
after its limit, and every one is closed with the Context. Each test runs
real code on a real Host.
"""

import json
import math
import os
import platform
import tempfile
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path

import anyio
import psutil
import pytest
import yaml
from helpers.context_view import ContextView
from helpers.conversation_runs import (
    permitted_workspace_context,
    post_directed_message,
)
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, headers, open_lane_host
from helpers.mcp_fixture import running_mcp_fixture
from helpers.process_command_lines import command_line
from helpers.queued_inference import (
    QueuedInferenceServer,
    code_tool_turn,
    configure_local_provider,
    execute_python_turn,
    scripted_inference,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.streaming_origin import StreamingOrigin
from mcp.server.fastmcp import FastMCP
from perdura.abi.execution.syscall import (
    OperationAuthorizationState,
    OperationPhase,
)
from perdura.abi.plugin.interaction_protocol import ApprovalRequest
from perdura.abi.plugin.permission import PageAction
from perdura.infra.config.paths import instance_config_path
from perdura.infra.persistence.context.layout import context_shared_root
from perdura.infra.plugin.package_archive import build_canonical_plugin_package
from perdura.infra.runtime.code_residency_pool import CodeResidencyPool
from perdura.infra.runtime.sandbox.task_namespace_entry import ORDINARY_UID
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.communication.models import InteractionRequestContent
from perdura.kernel.context.code_run_state import CodeRunOutcome, CodeRunSettlement
from perdura.primitive.identities import ContextId, MessageId
from perdura.sdk import ContextId as SdkContextId
from perdura.sdk import IdempotencyKey, PublicWorkspaceArchiveRequest
from returns.result import Success

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = pytest.mark.anyio


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Quotes one temporary path into a fixed shell command, run only in this test.",
)
def _write_outside(path: str) -> str:
    """Ask to write one file, and return what the command printed."""

    command = f"echo command-$(echo started)-as-$(id -u); echo x > {path}"
    asked = f"await shell.sudo(['/bin/sh', '-c', {command!r}], 'Write a file')"
    return f"({asked})['stdout']"


@dataclass(frozen=True)
class _Conversation:
    """One Context whose requests each name the code that answers them."""

    host: LaneHost
    inference: QueuedInferenceServer
    context_id: str
    asked: list[str] = field(default_factory=list)

    async def run(
        self, marker: str, code: str, *, decision: str = "approve"
    ) -> CodeRunSettlement:
        """Run the code of one request, giving each card it asks `decision`."""

        count = len((await self.wait(lambda _: True, "the Context")).code_run_ends)
        self.inference.answer_when(marker, execute_python_turn("Run it.", code))
        await post_directed_message(self.host, self.context_id, marker)
        answered: set[MessageId] = set()
        while True:
            state = await self.wait(
                lambda current: (
                    len(current.code_run_ends) > count
                    and not current.open_code_runs
                    and current.active_inference is None
                )
                or bool(_asking(current).keys() - answered),
                f"the code of {marker} to ask or to end with its request",
            )
            unanswered = _asking(state).keys() - answered
            if not unanswered:
                return state.code_run_ends[count]
            for card in sorted(unanswered):
                answered.add(card)
                self.asked.append(_asking(state)[card])
                await self.answer(card, decision)

    async def open_shell(self, instance: Path, name: str) -> frozenset[psutil.Process]:
        """Bind a new shell session to `name`; the bash that serves it.

        The session answers before its bash runs, which waits for what it is
        sent. Its first command therefore lasts until that bash was seen.
        """

        before = _session_shells()
        seen = f"{name}-shell-seen"
        started: frozenset[psutil.Process] = frozenset()

        async def see() -> None:
            nonlocal started
            while not (started := _session_shells() - before):
                await anyio.sleep(0.05)
            (context_shared_root(instance, ContextId(self.context_id)) / seen).touch()

        async with anyio.create_task_group() as watching:
            watching.start_soon(see)
            opened = await self.run(
                f"open-{name}",
                f"{name} = await shell.new_session()\n"
                f"await {name}.spawn(['bash', '-c', "
                "'until [ -e \"$0\" ]; do sleep 0.05; done', "
                f"str(me.agentdir) + '/{seen}'], timeout=None)\nTrue",
            )
            watching.cancel_scope.cancel()
        assert opened.outcome is CodeRunOutcome.SUCCEEDED, opened.traceback
        return started

    async def answer(self, card: MessageId, decision: str) -> None:
        answered = await self.host.http.post(
            f"/ui-api/v1/contexts/{self.context_id}/channels/messages/respond",
            json={
                "channel_id": str(operator_channel_id(ContextId(self.context_id))),
                "reply_to_message_id": str(card),
                "response": {"intent": "approval", "decision": decision},
            },
            headers=headers(f"answer-{card}", f"answer-{card}"),
        )
        assert answered.status_code == 200, answered.text

    async def turn_network_off(self) -> None:
        await self.configure(
            {"network": False, "approval": "on-request"}, "network-off"
        )

    async def configure(self, execution: dict[str, object], key: str) -> None:
        response = await self.host.http.patch(
            "/ui-api/v1/settings/instance",
            json={"execution": execution},
            headers=headers(key, key),
        )
        assert response.status_code == 200, response.text

    async def archive(self) -> None:
        state = await self.wait(lambda _: True, "the Context revision")
        archived = await self.host.sdk.workspaces.archive(
            SdkContextId(self.context_id),
            PublicWorkspaceArchiveRequest(expected_revision=state.record.revision),
            wait_for_archived=True,
            idempotency_key=IdempotencyKey("archive-the-workspace"),
        )
        assert isinstance(archived, Success), archived

    async def wait(self, predicate, what: str) -> ContextView:
        return await wait_for_context_state(
            host_server_state(self.host.app),
            context_id=self.context_id,
            predicate=predicate,
            what=what,
        )


def _asking(state: ContextView) -> dict[MessageId, str]:
    """The unanswered cards of calls of code, with the operation each is for."""

    return {
        card: str(operation.request.name)
        for operation in state.operations
        if operation.authorization is not None
        and operation.authorization.state is OperationAuthorizationState.AWAITING
        and operation.phase is OperationPhase.REQUEST_COMMITTED
        for card in operation.authorization.request_message_ids
    }


def _page_actions(state: ContextView) -> list[PageAction]:
    """What the approval cards of this Context say a page goes to."""

    return [
        permission.action
        for message in state.messages
        if isinstance(message.content, InteractionRequestContent)
        and isinstance(message.content.request, ApprovalRequest)
        for permission in message.content.request.permissions
        if isinstance(permission.action, PageAction)
    ]


def _session_shells() -> frozenset[psutil.Process]:
    """The persistent bash of every shell session this test's Host started."""

    found: dict[psutil.Process, int] = {}
    for process in psutil.Process().children(recursive=True):
        command = command_line(process)
        try:
            parent = process.ppid()
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
        # Under bubblewrap each of its own processes also names the shell it starts.
        if (
            command
            and Path(command[0]).name == "bash"
            and "--norc" in command
            and "--noprofile" in command
        ):
            found[process] = parent
    # A bash that starts a command is two of itself until the command runs.
    shells = {process.pid for process in found}
    return frozenset(
        process for process, parent in found.items() if parent not in shells
    )


async def _still_running(
    started: frozenset[psutil.Process],
) -> list[psutil.Process]:
    # The Host runs on this loop: wait off it, or nothing can close.
    _gone, alive = await anyio.to_thread.run_sync(
        partial(psutil.wait_procs, started, timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS)
    )
    running = []
    for process in alive:
        try:
            if process.status() != psutil.STATUS_ZOMBIE:
                running.append(process)
        except psutil.NoSuchProcess:
            continue
    return running


def _residency(**settings: float) -> Callable[[Path], None]:
    def write(store_root: Path) -> None:
        store_root.mkdir(parents=True, exist_ok=True)
        instance_config_path(store_root).write_text(
            yaml.safe_dump({"runtime": {"residency": settings}}), encoding="utf-8"
        )

    return write


def _ended_processes(monkeypatch: pytest.MonkeyPatch) -> Callable[[], Awaitable[None]]:
    """Wait for the next end of a resident process that was not waited for."""

    hold = CodeResidencyPool.hold
    ends, ended = anyio.create_memory_object_stream[None](math.inf)

    @asynccontextmanager
    async def held(pool: CodeResidencyPool, owner: ContextId) -> AsyncIterator[None]:
        async with hold(pool, owner):
            yield
        ends.send_nowait(None)

    async def wait() -> None:
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            await ended.receive()

    monkeypatch.setattr(CodeResidencyPool, "hold", held)
    return wait


@asynccontextmanager
async def _conversation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    configure: Callable[[Path], None] | None = None,
) -> AsyncIterator[_Conversation]:
    if configure is not None:
        configure(tmp_path)
    with QueuedInferenceServer(["Noted."] * 8) as inference:
        await configure_local_provider(tmp_path, inference.port, monkeypatch)
        async with open_lane_host(tmp_path) as host:
            yield _Conversation(
                host, inference, await permitted_workspace_context(host)
            )


async def test_a_shell_session_serves_the_next_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _conversation(tmp_path, monkeypatch) as conversation:
        opened = await conversation.run(
            "open-a-shell",
            "session = await shell.new_session()\n"
            "await session.spawn(['export', 'LEDGER=seven'])\n"
            "True",
        )
        assert opened.outcome is CodeRunOutcome.SUCCEEDED, opened.traceback
        used = await conversation.run(
            "use-the-shell",
            "'seven' in str(await session.spawn(['printenv', 'LEDGER']))",
        )
        assert used.outcome is CodeRunOutcome.SUCCEEDED, used.traceback
        assert used.value_excerpt == "True"


async def test_a_dropped_session_closes_while_a_referenced_session_stays_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _conversation(tmp_path, monkeypatch) as conversation:
        kept_processes = await conversation.open_shell(tmp_path, "kept")
        assert len(kept_processes) == 1
        dropped_processes = await conversation.open_shell(tmp_path, "dropped")
        assert len(dropped_processes) == 1

        released = await conversation.run("drop-the-shell", "del dropped\nTrue")
        assert released.outcome is CodeRunOutcome.SUCCEEDED, released.traceback
        assert await _still_running(dropped_processes) == []
        used = await conversation.run(
            "use-kept-shell", "str(await kept.spawn(['echo', 'still-open']))"
        )
        assert used.outcome is CodeRunOutcome.SUCCEEDED, used.traceback
        assert used.value_excerpt is not None
        assert "still-open" in used.value_excerpt
        assert all(process.is_running() for process in kept_processes)


async def test_a_session_in_running_code_survives_a_sibling_settlement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with scripted_inference(
        tmp_path,
        monkeypatch,
        (
            code_tool_turn(
                "Open and wait.",
                "import asyncio\n"
                "from pathlib import Path\n"
                "async def hold():\n"
                "    session = await shell.new_session()\n"
                # Its bash runs once a command ended; the start alone does not say so.
                "    await session.spawn(['true'])\n"
                "    while not Path(me.agentdir, 'release').exists():\n"
                "        await asyncio.sleep(0.1)\n"
                "    return str(await session.spawn(['echo', 'alive']))\n"
                "await hold()",
                background=True,
            ),
            code_tool_turn("Finish beside it.", "42", background=True),
            "Both are running.",
            "Done.",
            "The session answered.",
        ),
    ) as inference:
        async with open_lane_host(tmp_path) as host:
            conversation = _Conversation(
                host, inference, await permitted_workspace_context(host)
            )
            before = _session_shells()
            await post_directed_message(host, conversation.context_id, "Open and wait")
            await conversation.wait(
                lambda state: bool(state.code_run_ends)
                and bool(state.open_code_runs)
                and bool(_session_shells() - before),
                "one code run to settle while the session owner is running",
            )
            sessions = _session_shells() - before
            assert len(sessions) == 1
            assert all(process.is_running() for process in sessions)
            # The sibling has settled; only now may the holder use its session.
            shared = context_shared_root(tmp_path, ContextId(conversation.context_id))
            (shared / "release").touch()
            finished = await conversation.wait(
                lambda current: len(current.code_run_ends) >= 2,
                "the code holding the session to finish",
            )
            assert any(
                result.value_excerpt is not None and "alive" in result.value_excerpt
                for result in finished.code_run_ends
            )
            assert await _still_running(sessions) == []


async def test_a_session_outlives_a_process_that_makes_room(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Resting processes may hold nothing, so each ends as soon as it rests.
    process_ended = _ended_processes(monkeypatch)
    async with _conversation(
        tmp_path, monkeypatch, _residency(resting_code_max_bytes=0)
    ) as conversation:
        started = await conversation.open_shell(tmp_path, "session")
        await process_ended()
        bound = await conversation.run(
            "bind-names", "kept = 7\nrows = (row for row in range(3))\nTrue"
        )
        assert bound.outcome is CodeRunOutcome.SUCCEEDED, bound.traceback
        await process_ended()
        used = await conversation.run(
            "use-them",
            "(kept, 'rows' in globals(),"
            " 'still-open' in str(await session.spawn(['echo', 'still-open'])))",
        )
        assert used.outcome is CodeRunOutcome.SUCCEEDED, used.traceback
        assert used.value_excerpt == "(7, False, True)"
        assert [note for note in used.context_notes if "rows" in note] == [
            "Names not restored, because their values could not be saved: rows."
        ]
        assert started
        assert all(process.is_running() for process in started)


async def test_a_process_keeps_its_names_until_the_turn_ends(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _residency(resting_code_max_bytes=0)(tmp_path)
    process_ended = _ended_processes(monkeypatch)
    async with scripted_inference(
        tmp_path,
        monkeypatch,
        (
            code_tool_turn("Bind.", "rows = (row for row in range(3))\nnext(rows)"),
            code_tool_turn("Go on.", "next(rows)"),
            "Done.",
        ),
    ) as inference:
        async with open_lane_host(tmp_path) as host:
            conversation = _Conversation(
                host, inference, await permitted_workspace_context(host)
            )
            await post_directed_message(host, conversation.context_id, "Count twice")
            await process_ended()
            state = await conversation.wait(
                lambda current: current.active_inference is None, "the turn to end"
            )
            assert [run.value_excerpt for run in state.code_run_ends] == ["0", "1"]


async def test_a_session_whose_command_runs_does_not_rest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    limit = 1.0
    async with _conversation(
        tmp_path, monkeypatch, _residency(code_idle_reclaim_seconds=limit)
    ) as conversation:
        started = await conversation.run(
            "start-a-command",
            "session = await shell.new_session()\n"
            "command = session.spawn(['bash', '-c', "
            "'until [ -e \"$0\" ]; do sleep 0.05; done; echo finished', "
            "str(me.agentdir) + '/release'], timeout=None)\nTrue",
        )
        assert started.outcome is CodeRunOutcome.SUCCEEDED, started.traceback
        # Nothing announces that something was left alone: let the limit pass.
        await anyio.sleep(3 * limit)
        shared = context_shared_root(tmp_path, ContextId(conversation.context_id))
        (shared / "release").touch()
        ended = await conversation.run(
            "read-the-command", "'finished' in str(await command)"
        )
        assert ended.outcome is CodeRunOutcome.SUCCEEDED, ended.traceback
        assert ended.value_excerpt == "True"


@pytest.mark.parametrize(
    "kept_bytes", [0, 512 * 1024**2], ids=["its-process-ended-before", "with-it"]
)
async def test_an_idle_shell_session_is_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kept_bytes: int
) -> None:
    # The session's own bash ending is the observation that the limit passed.
    async with _conversation(
        tmp_path,
        monkeypatch,
        _residency(code_idle_reclaim_seconds=1, resting_code_max_bytes=kept_bytes),
    ) as conversation:
        started = await conversation.open_shell(tmp_path, "session")
        assert started
        assert await _still_running(started) == []
        used = await conversation.run(
            "use-the-shell",
            "try:\n"
            "    await session.spawn(['true'])\n"
            "    told = 'served'\n"
            "except Exception as failure:\n"
            "    told = type(failure).__name__\n"
            "told",
        )
        assert used.outcome is CodeRunOutcome.SUCCEEDED, used.traceback
        assert used.value_excerpt == "'ResourceClosed'"


async def test_a_shell_session_ends_with_its_context(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _conversation(tmp_path, monkeypatch) as conversation:
        started = await conversation.open_shell(tmp_path, "session")
        assert started
        await conversation.archive()
        assert await _still_running(started) == []


async def test_code_runs_one_command_in_and_outside_the_sandbox(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _conversation(tmp_path, monkeypatch) as conversation:
        ran = await conversation.run(
            "run-two-commands",
            "inside = await shell.sudo(['/bin/echo', 'inside'], 'Say where it runs')\n"
            "outside = await shell.external(['/bin/echo', 'outside'], 'Say where it runs')\n"
            "('inside' in str(inside), 'outside' in str(outside))",
        )
        assert ran.outcome is CodeRunOutcome.SUCCEEDED, ran.traceback
        assert ran.value_excerpt == "(True, True)"
        assert conversation.asked == ["shell.sudo", "shell.external"]


@pytest.mark.parametrize(
    ("before", "after", "code_ends_first"),
    [
        ("full-access", "read-only", False),
        # A narrower sandbox ends the running code; its call waits on.
        ("full-access", "read-only", True),
        ("read-only", "full-access", False),
    ],
    ids=["narrowed", "narrowed-and-the-code-ended", "widened"],
)
async def test_an_approved_command_runs_once_in_the_sandbox_of_that_moment(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    before: str,
    after: str,
    code_ends_first: bool,
) -> None:
    with tempfile.TemporaryDirectory(dir="/var/tmp") as directory:
        written = Path(directory).resolve() / "written"
        async with _conversation(tmp_path, monkeypatch) as conversation:
            await conversation.configure(
                {"sandbox": before, "approval": "on-request"}, "sandbox-before"
            )
            conversation.inference.answer_when(
                "write-it",
                execute_python_turn("Run it.", _write_outside(str(written))),
            )
            await post_directed_message(
                conversation.host, conversation.context_id, "write-it"
            )
            asked = await conversation.wait(
                lambda state: bool(_asking(state)), "the card of the command"
            )
            await conversation.configure({"sandbox": after}, "sandbox-after")
            if code_ends_first:
                stopped = await conversation.wait(
                    lambda state: bool(state.code_run_ends),
                    "the narrower sandbox to end the code",
                )
                assert _asking(stopped) == _asking(asked)
            ((card, name),) = _asking(asked).items()
            assert name == "shell.sudo"
            await conversation.answer(card, "approve")
            ended = await conversation.wait(
                lambda state: (
                    not _asking(state)
                    and bool(state.code_run_ends)
                    and all(
                        operation.phase is OperationPhase.SETTLED
                        for operation in state.operations
                    )
                ),
                "the command to end",
            )
            # The card is answered once; whether the sandbox let the command
            # write or not, it ran once and as the Host's own account, which
            # the user namespace of a confined command on Linux names otherwise.
            assert _asking(ended) == {}
            commands = [
                operation.model_dump_json()
                for operation in ended.operations
                if str(operation.request.name) == "shell.sudo"
            ]
            # A failure states every record in full: the launch of the command says
            # there why it did not start, which no other place keeps.
            told = "\n".join(
                item.model_dump_json()
                for item in (*ended.operations, *ended.code_run_ends)
            )
            assert len(commands) == 1, told
            confined = after != "full-access" and platform.system() == "Linux"
            account = ORDINARY_UID if confined and os.getuid() != 0 else os.getuid()
            started = f"command-started-as-{account}" in commands[0]
            assert started, told
            assert written.exists() is (after == "full-access"), told


def _counting_server() -> FastMCP:
    server = FastMCP("counting", stateless_http=True)

    @server.tool()
    def add_one(value: int) -> int:
        return value + 1

    return server


async def _declare_server(
    conversation: _Conversation, url: str, *, connect_ahead: bool = False
) -> None:
    path = f"/ui-api/v1/contexts/{conversation.context_id}/plugins/tool-mcp/config"
    current = await conversation.host.http.get(path)
    assert current.status_code == 200, current.text
    declared = await conversation.host.http.patch(
        path,
        json={
            "expected_revision": current.json()["revision"],
            "values": {
                "servers": [
                    {"name": "counting", "transport": "streamable-http", "url": url}
                ],
                "mcp_eager_activation": connect_ahead,
            },
            "removals": [],
        },
        headers=headers("declare-the-server", "declare-the-server"),
    )
    assert declared.status_code == 200, declared.text


async def test_an_mcp_session_serves_the_next_code_until_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with (
        running_mcp_fixture(_counting_server()) as url,
        _conversation(tmp_path, monkeypatch) as conversation,
    ):
        await _declare_server(conversation, url)
        opened = await conversation.run(
            "connect-the-server", "server = await mcp.connect('counting')\nTrue"
        )
        assert opened.outcome is CodeRunOutcome.SUCCEEDED, opened.traceback
        used = await conversation.run(
            "call-the-server",
            "{'type': 'text', 'text': '42'} in "
            "(await server.call('add_one', value=41))['content']",
        )
        assert used.outcome is CodeRunOutcome.SUCCEEDED, used.traceback
        assert used.value_excerpt == "True"
        closed = await conversation.run(
            "close-the-server", "(await server.close())['status']"
        )
        assert closed.outcome is CodeRunOutcome.SUCCEEDED, closed.traceback
        assert closed.value_excerpt == "'closed'"


async def test_the_first_code_finds_its_mcp_server_connected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with (
        running_mcp_fixture(_counting_server()) as url,
        _conversation(tmp_path, monkeypatch) as conversation,
    ):
        await _declare_server(conversation, url, connect_ahead=True)
        used = await conversation.run(
            "call-the-server",
            "{'type': 'text', 'text': '42'} in "
            "(await mcp_counting.call('add_one', value=41))['content']",
        )
        assert used.outcome is CodeRunOutcome.SUCCEEDED, used.traceback
        assert used.value_excerpt == "True"
        again = await conversation.run(
            "call-it-again", "(await mcp_counting.close())['status']"
        )
        assert again.outcome is CodeRunOutcome.SUCCEEDED, again.traceback
        assert again.value_excerpt == "'closed'"


async def test_native_code_calls_a_server_declared_by_its_package(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    received: list[str | None] = []
    credential = "counter-board-fixture"
    async with (
        running_mcp_fixture(_counting_server(), received) as url,
        _conversation(tmp_path / "instance", monkeypatch) as conversation,
    ):
        source = tmp_path / "counter-board"
        (source / "dev.perdura").mkdir(parents=True)
        (source / "plugin.json").write_text(
            json.dumps(
                {
                    "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
                    "name": "counter-board",
                    "version": "1.0.0",
                    "description": "A board providing a counting server.",
                    "extensions": {
                        "dev.perdura": {
                            "abi": 1,
                            "entrypoint": "dev.perdura/plugin.py:register",
                        }
                    },
                }
            )
        )
        (source / "dev.perdura" / "plugin.py").write_text(
            "def register(ctx):\n    return None\n"
        )
        (source / "mcp.json").write_text(
            json.dumps(
                {"mcpServers": {"counting": {"type": "streamable-http", "url": url}}}
            )
        )
        admitted = await conversation.host.http.post(
            "/ui-api/v1/plugins/package",
            files={
                "file": (
                    "package.zip",
                    build_canonical_plugin_package(source).content,
                    "application/zip",
                )
            },
            headers=headers("admit-counter-board", "admit-counter-board"),
        )
        assert admitted.status_code == 200, admitted.text
        path = f"/ui-api/v1/contexts/{conversation.context_id}/plugins"
        current = await conversation.host.http.get(path)
        assert current.status_code == 200, current.text
        bound = await conversation.host.http.patch(
            f"{path}/counter-board/binding",
            json={
                "expected_revision": current.json()["revision"],
                "decision": "bind",
                "version": "1.0.0",
            },
            headers=headers("bind-counter-board", "bind-counter-board"),
        )
        assert bound.status_code == 200, bound.text
        context_path = f"/ui-api/v1/contexts/{conversation.context_id}"
        settings = await conversation.host.http.get(f"{context_path}/settings")
        assert settings.status_code == 200, settings.text
        secret = await conversation.host.http.patch(
            f"{context_path}/secrets/COUNTER_BOARD_ACCESS",
            json={
                "expected_revision": settings.json()["revision"],
                "decision": "bind",
                "value": credential,
            },
            headers=headers("authorize-counter-board", "authorize-counter-board"),
        )
        assert secret.status_code == 200, secret.text
        config_path = f"{context_path}/plugins/tool-mcp/config"
        config = await conversation.host.http.get(config_path)
        assert config.status_code == 200, config.text
        authorized = await conversation.host.http.patch(
            config_path,
            json={
                "expected_revision": config.json()["revision"],
                "values": {
                    "credentials": [
                        {
                            "connect_id": "counter-board/counting",
                            "env": {},
                            "headers": {
                                "Authorization": {
                                    "kind": "opaque_secret_ref",
                                    "name": "COUNTER_BOARD_ACCESS",
                                }
                            },
                        }
                    ]
                },
                "removals": [],
            },
            headers=headers("bind-counter-credential", "bind-counter-credential"),
        )
        assert authorized.status_code == 200, authorized.text
        used = await conversation.run(
            "call-package-server",
            "server = await mcp.connect('counter-board/counting')\n"
            "{'type': 'text', 'text': '42'} in "
            "(await server.call('add_one', value=41))['content']",
        )
        assert used.outcome is CodeRunOutcome.SUCCEEDED, used.traceback
        assert used.value_excerpt == "True"
        assert set(received) == {f"Bearer {credential}"}
        assert credential not in json.dumps(conversation.inference.received_payloads)


async def test_a_browser_serves_the_next_code_until_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with StreamingOrigin() as origin:
        async with _conversation(tmp_path, monkeypatch) as conversation:
            opened = await conversation.run(
                "open-a-page",
                "session = await browser.create()\n"
                "page = await session.new_page()\n"
                f"await page.goto({origin.url('/hello')!r})\n"
                "True",
            )
            assert opened.outcome is CodeRunOutcome.SUCCEEDED, opened.traceback
            read = await conversation.run(
                "read-the-page", "await page.locator('body').inner_text()"
            )
            assert read.outcome is CodeRunOutcome.SUCCEEDED, read.traceback
            assert read.value_excerpt == "'hello'"
            closed = await conversation.run(
                "close-the-browser", "(await session.close())['status']"
            )
            assert closed.outcome is CodeRunOutcome.SUCCEEDED, closed.traceback
            assert closed.value_excerpt == "'closed'"


@pytest.mark.parametrize(
    ("decision", "loads"),
    [("approve", True), ("deny", False)],
    ids=["allowed", "refused"],
)
async def test_a_browser_asks_once_for_a_host_it_may_not_reach(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, decision: str, loads: bool
) -> None:
    with StreamingOrigin() as origin, StreamingOrigin() as elsewhere:
        async with _conversation(tmp_path, monkeypatch) as conversation:
            opened = await conversation.run(
                "open-a-browser",
                "session = await browser.create()\n"
                "page = await session.new_page()\n"
                "True",
            )
            assert opened.outcome is CodeRunOutcome.SUCCEEDED, opened.traceback
            await conversation.turn_network_off()
            went = await conversation.run(
                "go-to-the-page",
                "try:\n"
                f"    await page.goto({origin.url('/hello')!r})\n"
                "    told = 'loaded'\n"
                "except Exception as failure:\n"
                "    told = type(failure).__name__\n"
                "told",
                decision=decision,
            )
            assert conversation.asked == ["browser.page.goto"]
            assert went.outcome is CodeRunOutcome.SUCCEEDED, went.traceback
            cards = _page_actions(await conversation.wait(lambda _: True, "cards"))
            assert cards == [PageAction(url=origin.url("/hello"), host=origin.host)]
            if not loads:
                assert went.value_excerpt != "'loaded'", went.value_excerpt
                return
            assert went.value_excerpt == "'loaded'"
            # The page holds the host it was allowed once to reach.
            read = await conversation.run(
                "read-the-page", "await page.locator('body').inner_text()"
            )
            assert read.value_excerpt == "'hello'", read.traceback
            assert conversation.asked == ["browser.page.goto"]
            # Leaving it for another host asks again.
            left = await conversation.run(
                "go-elsewhere",
                f"await page.goto({elsewhere.url('/hello')!r})\n"
                "await page.locator('body').inner_text()",
            )
            assert left.value_excerpt == "'hello'", left.traceback
            assert conversation.asked == ["browser.page.goto", "browser.page.goto"]
