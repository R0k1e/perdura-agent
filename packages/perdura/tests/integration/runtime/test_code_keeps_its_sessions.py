"""Shell, browser and MCP sessions of code belong to its Context.

A session one CodeRun opens is there for the next one, an idle one is closed
after its limit, and every one is closed with the Context. Each test runs
real code on a real Host.
"""

from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path

import anyio
import psutil
import pytest
import yaml
from helpers.builtin_plugins import builtin_plugin_module
from helpers.conversation_runs import (
    permitted_workspace_context,
    post_directed_message,
)
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, headers, open_lane_host
from helpers.mcp_fixture import running_mcp_fixture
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
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.communication.models import InteractionRequestContent
from perdura.kernel.context.code_run_state import CodeRunOutcome, CodeRunSettlement
from perdura.kernel.context.state import ContextState
from perdura.kernel.run.models import SETTLED_RUN_PHASES
from perdura.primitive.identities import ContextId, MessageId
from perdura.sdk import ContextId as SdkContextId
from perdura.sdk import IdempotencyKey, PublicWorkspaceArchiveRequest
from returns.result import Success

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.execution")]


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

        count = len((await self.wait(lambda _: True, "the Context")).code_runs.settled)
        self.inference.answer_when(marker, execute_python_turn("Run it.", code))
        await post_directed_message(self.host, self.context_id, marker)
        answered: set[MessageId] = set()
        while True:
            state = await self.wait(
                lambda current: (
                    len(current.code_runs.settled) > count
                    and not current.code_runs.pending
                    and all(run.phase in SETTLED_RUN_PHASES for run in current.runs)
                )
                or bool(_asking(current).keys() - answered),
                f"the code of {marker} to ask or to end with its request",
            )
            unanswered = _asking(state).keys() - answered
            if not unanswered:
                return state.code_runs.settled[count]
            for card in sorted(unanswered):
                answered.add(card)
                self.asked.append(_asking(state)[card])
                await self._answer(card, decision)

    async def _answer(self, card: MessageId, decision: str) -> None:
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
        response = await self.host.http.patch(
            "/ui-api/v1/settings/instance",
            json={"execution": {"network": False, "approval": "on-request"}},
            headers=headers("network-off", "network-off"),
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

    async def wait(self, predicate, what: str) -> ContextState:
        return await wait_for_context_state(
            host_server_state(self.host.app),
            context_id=self.context_id,
            predicate=predicate,
            what=what,
        )


def _asking(state: ContextState) -> dict[MessageId, str]:
    """The unanswered cards of calls of code, with the operation each is for."""

    return {
        card: str(operation.request.name)
        for operation in state.current_operations.operations
        if operation.authorization is not None
        and operation.authorization.state is OperationAuthorizationState.AWAITING
        and operation.phase is OperationPhase.REQUEST_COMMITTED
        for card in operation.authorization.request_message_ids
    }


def _page_actions(state: ContextState) -> list[PageAction]:
    """What the approval cards of this Context say a page goes to."""

    return [
        permission.action
        for message in state.communication.messages
        if isinstance(message.content, InteractionRequestContent)
        and isinstance(message.content.request, ApprovalRequest)
        for permission in message.content.request.permissions
        if isinstance(permission.action, PageAction)
    ]


def _session_shells() -> frozenset[psutil.Process]:
    """The persistent bash of every shell session this test's Host started."""

    found: set[psutil.Process] = set()
    for process in psutil.Process().children(recursive=True):
        try:
            command = process.cmdline()
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
        if "--norc" in command and "--noprofile" in command:
            found.add(process)
    return frozenset(found)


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


def _idle_after(seconds: float) -> Callable[[Path], None]:
    def write(store_root: Path) -> None:
        store_root.mkdir(parents=True, exist_ok=True)
        instance_config_path(store_root).write_text(
            yaml.safe_dump(
                {"runtime": {"residency": {"code_idle_reclaim_seconds": seconds}}}
            ),
            encoding="utf-8",
        )

    return write


@asynccontextmanager
async def _conversation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    configure: Callable[[Path], None] | None = None,
) -> AsyncIterator[_Conversation]:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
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
        before = _session_shells()
        kept = await conversation.run(
            "keep-a-shell", "kept = await shell.new_session()\nTrue"
        )
        assert kept.outcome is CodeRunOutcome.SUCCEEDED, kept.traceback
        kept_processes = _session_shells() - before
        assert len(kept_processes) == 1
        dropped = await conversation.run(
            "open-another-shell", "dropped = await shell.new_session()\nTrue"
        )
        assert dropped.outcome is CodeRunOutcome.SUCCEEDED, dropped.traceback
        dropped_processes = _session_shells() - before - kept_processes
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
                "async def hold():\n"
                "    session = await shell.new_session()\n"
                "    await asyncio.sleep(20)\n"
                "    return str(await session.spawn(['echo', 'alive']))\n"
                "await hold()",
                background=True,
            ),
            code_tool_turn("Finish beside it.", "42", background=True),
            "Both are running.",
            "Done.",
        ),
    ) as inference:
        async with open_lane_host(tmp_path) as host:
            conversation = _Conversation(
                host, inference, await permitted_workspace_context(host)
            )
            before = _session_shells()
            await post_directed_message(host, conversation.context_id, "Open and wait")
            await conversation.wait(
                lambda state: bool(state.code_runs.settled)
                and bool(state.code_runs.pending)
                and bool(_session_shells() - before),
                "one code run to settle while the session owner is running",
            )
            sessions = _session_shells() - before
            assert len(sessions) == 1
            assert all(process.is_running() for process in sessions)
            finished = await conversation.wait(
                lambda current: len(current.code_runs.settled) >= 2,
                "the code holding the session to finish",
            )
            assert any(
                result.value_excerpt is not None and "alive" in result.value_excerpt
                for result in finished.code_runs.settled
            )
            assert await _still_running(sessions) == []


async def test_cancelled_code_waits_for_its_opening_session_operation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    opened = anyio.Event()
    finish_opening = anyio.Event()
    driver = builtin_plugin_module("tool-shell", "driver").ShellDriver
    original = driver.shell_new_session

    async def gated_open(driver, args, ctx):
        result = await original(driver, args, ctx)
        opened.set()
        await finish_opening.wait()
        return result

    monkeypatch.setattr(driver, "shell_new_session", gated_open)
    async with _conversation(tmp_path, monkeypatch) as conversation:
        before = _session_shells()
        conversation.inference.answer_when(
            "open-before-cancel",
            execute_python_turn("Open.", "await shell.new_session()"),
        )
        await post_directed_message(
            conversation.host, conversation.context_id, "open-before-cancel"
        )
        try:
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await opened.wait()
            sessions = _session_shells() - before
            assert len(sessions) == 1
            state = await conversation.wait(
                lambda _: True, "the current control revision"
            )
            response = await conversation.host.http.post(
                f"/api/v1/contexts/{conversation.context_id}:cancel",
                headers={"Idempotency-Key": "cancel-opening-session"},
                json={"expected_revision": state.record.control_revision},
            )
            assert response.status_code == 200, response.text
            await conversation.wait(
                lambda current: bool(current.code_runs.settled)
                and any(
                    op.request.name == "shell.new_session"
                    and op.phase is OperationPhase.EXECUTING
                    for op in current.current_operations.operations
                ),
                "cancelled code to settle while its opening operation is executing",
            )
            assert all(process.is_running() for process in sessions)
        finally:
            finish_opening.set()
        assert await _still_running(sessions) == []


async def test_an_idle_shell_session_is_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The session's own bash ending is the observation that the limit passed.
    async with _conversation(tmp_path, monkeypatch, _idle_after(1)) as conversation:
        before = _session_shells()
        opened = await conversation.run(
            "open-a-shell", "session = await shell.new_session()\nTrue"
        )
        assert opened.outcome is CodeRunOutcome.SUCCEEDED, opened.traceback
        started = _session_shells() - before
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
        before = _session_shells()
        opened = await conversation.run(
            "open-a-shell", "session = await shell.new_session()\nTrue"
        )
        assert opened.outcome is CodeRunOutcome.SUCCEEDED, opened.traceback
        started = _session_shells() - before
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
