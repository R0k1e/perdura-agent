"""`perdura run --connect` waits until its Context stopped and states one result.

An Inference ends while code, delegated work and timers it started go on, and
each of them wakes the Agent again, so the run ends after the last of them. A
question to the person, a failed model request and a person's own Agent are the
other ways a run ends. Every run is a real `perdura` process against one
temporary Host.
"""

from __future__ import annotations

import json
import signal
import sys
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from pathlib import Path

import anyio
import httpx
import pytest
from anyio.abc import ByteReceiveStream
from fastapi import FastAPI
from helpers.context_view import ContextView
from helpers.delegated_work import DelegatedWorkInference
from helpers.held_schedule_clock import HeldScheduleClock
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_app import create_test_http_app, http_app_token
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    ExecutePythonTurn,
    QueuedInferenceServer,
    ScriptedTurn,
    code_tool_turn,
    configure_local_provider,
    execute_python_turn,
    return_expression,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.served_http_app import serve_http_app
from helpers.subprocess_environment import host_subprocess_environment
from perdura.abi.tool.availability import AgentRole as RuntimeAgentRole
from perdura.kernel.context.delegation import DELEGATION_SETTLED
from perdura.kernel.instance.context_provisioning import ContextProvisioningPhase
from perdura.sdk import (
    AgentRole,
    ChannelId,
    Client,
    ContextId,
    InteractionIntent,
    MessageRequest,
    PublicContextControlRequest,
    PublicWorkspaceArchiveRequest,
    PublicWorkspaceDeleteRequest,
)
from perdura.sdk import IdempotencyKey as RemoteKey
from returns.result import Success

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = pytest.mark.anyio

_PROVIDER_REJECTS_THE_REQUEST = 401
_RESULT_KEYS = {
    "context_id",
    "outcome",
    "answer",
    "error",
    "question",
    "remaining",
    "summary",
    "missing_delegates",
    "own_usage",
    "usage",
    "model_calls",
    "own_code_run_count",
    "code_run_count",
    "duration_ms",
    "active_duration_ms",
    "retry_count",
    "changed_files",
}
_ASK = (
    "asked = [{'requirements': [{'object': {'kind': 'plugin_binding', "
    "'instance_id': 'local', 'context_id': me.context_id, "
    "'package_name': 'email'}, 'level': 'read_write'}], "
    "'reason': 'Control the optional connection'}]\n"
    "await me.dashboard.request_approval(permissions=asked)"
)


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Emits a fixed message call with a repr-quoted text after fixed literal programs of this file.",
)
def _says(text: str, *, before: str = "") -> ExecutePythonTurn:
    """Code that sends one message and ends its Inference."""

    return execute_python_turn(
        "Say it.",
        f"{before}await me.dashboard.send({text!r})\n" + return_expression("None"),
    )


class _Cli:
    def __init__(
        self, app: FastAPI, store_root: Path, base_url: str, token_file: Path
    ) -> None:
        self.app = app
        self.stderr = ""
        self._store_root = store_root
        self.base_url = base_url
        self._token_file = token_file

    @local_launch_effect(
        LaunchEffect.PREPARED_RUNTIME,
        reason="Run the prepared perdura CLI against the scratch test Host with a synthetic credential; it issues Public API operations and installs nothing.",
    )
    async def run(
        self, *options: str, interrupt_at: str | None = None
    ) -> tuple[int, dict[str, object]]:
        """Run to the end, or to a Ctrl-C once the Agent wrote a file."""

        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            process = await anyio.open_process(
                [
                    sys.executable,
                    "-m",
                    "perdura",
                    "run",
                    "Do the task",
                    "--model",
                    SCRIPTED_MODEL_ID,
                    "--mcp-servers",
                    "[]",
                    *options,
                    "--connect",
                    self.base_url,
                    "--api-token-file",
                    str(self._token_file),
                ],
                env=host_subprocess_environment(
                    PERDURA_INSTANCE_DIR=str(self._store_root)
                ),
            )
            received: dict[str, bytes] = {}

            async def drain(name: str, stream: ByteReceiveStream | None) -> None:
                assert stream is not None
                received[name] = b"".join([part async for part in stream])

            async with process, anyio.create_task_group() as reading:
                reading.start_soon(drain, "stdout", process.stdout)
                reading.start_soon(drain, "stderr", process.stderr)
                if interrupt_at is not None:
                    while not any(
                        self._store_root.glob(f"contexts/*/shared/{interrupt_at}")
                    ):
                        await anyio.sleep(0.1)
                    process.send_signal(signal.SIGINT)
                status = await process.wait()
        self.stderr = received["stderr"].decode()
        assert received["stdout"], received["stderr"].decode("utf-8")[-4000:]
        result = json.loads(received["stdout"])
        assert set(result) == _RESULT_KEYS
        return status, result


@asynccontextmanager
async def _host(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, inference: QueuedInferenceServer
) -> AsyncIterator[tuple[_Cli, Client]]:
    store_root = tmp_path / "instance"
    with inference:
        await configure_local_provider(store_root, inference.port, monkeypatch)
        app = create_test_http_app(store_root)
        async with app.router.lifespan_context(app):
            token = http_app_token(app)
            token_file = tmp_path / "api-token"
            token_file.write_text(token)
            token_file.chmod(0o600)
            async with (
                serve_http_app(app) as base_url,
                Client.connect(base_url, token=token) as sdk,
            ):
                yield _Cli(app, store_root, base_url, token_file), sdk


@pytest.mark.parametrize(
    ("turns", "answer"),
    (
        ((_says("Working."), "Nothing more."), "Working."),
        (
            (
                _says(
                    "Waiting.",
                    before="await events.subscribe(events.source.timer.after(1.0))\n",
                ),
                _says("The timer fired."),
            ),
            "The timer fired.",
        ),
        (
            (
                code_tool_turn(
                    "Build.",
                    "await me.dashboard.send('Building.')\n"
                    "await shell.spawn(['sleep', '2'])",
                    background=True,
                ),
                "The build goes on.",
                _says("The build is done."),
            ),
            "The build is done.",
        ),
    ),
    ids=("nothing-left", "timer", "background-command"),
)
async def test_a_run_ends_after_the_last_thing_its_agent_waits_for(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    turns: Sequence[ScriptedTurn],
    answer: str,
) -> None:
    async with _host(tmp_path, monkeypatch, QueuedInferenceServer(turns)) as (cli, _):
        status, result = await cli.run("--idempotency-key", "once")
        repeated = await cli.run("--idempotency-key", "once")
    assert (status, result["outcome"], result["answer"]) == (0, "completed", answer)
    assert result["error"] is None
    assert result["question"] is None
    assert result["remaining"] == []
    assert repeated == (status, result)


async def test_a_run_goes_on_between_the_firings_of_a_counted_timer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Firings that wait together are read in one Inference, so the second time
    # comes only after the Agent answered the first firing.
    clock = HeldScheduleClock(monkeypatch)
    inference = QueuedInferenceServer(
        (
            _says(
                "Waiting.",
                before="await events.subscribe("
                "events.source.timer.every(1.0, max_fires=2))\n",
            ),
            _says("Once."),
            _says("Twice."),
        )
    )
    ended: list[tuple[int, dict[str, object]]] = []
    async with _host(tmp_path, monkeypatch, inference) as (cli, sdk):

        async def run() -> None:
            ended.append(await cli.run())

        async with anyio.create_task_group() as running:
            running.start_soon(run)
            for answered in (1, 2):
                state = await _idle_after(cli, answered)
                (timer,) = state.waiting_timers
                waiting = await sdk.contexts.completion(
                    ContextId(str(state.record.context_id))
                )
                assert isinstance(waiting, Success), waiting
                assert waiting.unwrap().stop is None
                assert ended == []
                clock.move_to(timer.due_at)
    ((status, result),) = ended
    assert (status, result["outcome"], result["answer"]) == (0, "completed", "Twice.")
    assert result["remaining"] == []


async def _idle_after(cli: _Cli, inferences: int) -> ContextView:
    """The Context of the run once this many Inferences of it have ended."""

    host = host_server_state(cli.app)
    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        while not (
            started := [
                entry.intent.context_id
                for entry in host.services.runtime.state.contexts.entries
                if entry.intent.layer is RuntimeAgentRole.WORKSPACE
                and entry.phase is ContextProvisioningPhase.READY
            ]
        ):
            await anyio.sleep(0.05)
    (context_id,) = started
    return await wait_for_context_state(
        host,
        context_id=context_id,
        predicate=lambda state: (
            len(state.inferences) == inferences and state.active_inference is None
        ),
        what=f"{inferences} Inferences to end",
    )


async def test_a_trigger_without_an_end_is_named_and_holds_no_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    inference = QueuedInferenceServer(
        (
            _says(
                "Watching.",
                before="await events.subscribe("
                "events.source.timer.every(3600), name='Hourly check')\n",
            ),
        )
    )
    async with _host(tmp_path, monkeypatch, inference) as (cli, _):
        status, result = await cli.run()
    assert (status, result["outcome"], result["answer"]) == (
        0,
        "completed",
        "Watching.",
    )
    assert result["remaining"] == [
        {"kind": "timer", "name": "Hourly check", "stops_with_run": False}
    ]


async def test_an_interrupted_run_states_the_answer_so_far_and_leaves_the_work(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    inference = QueuedInferenceServer(
        (
            code_tool_turn(
                "Serve.",
                "await me.dashboard.send('Serving.')\n"
                "(me.agentdir / 'serving').write_text('')\n"
                "await shell.spawn(['sleep', '3600'])",
                background=True,
            ),
            "The server runs.",
        )
    )
    async with _host(tmp_path, monkeypatch, inference) as (cli, sdk):
        status, result = await cli.run(interrupt_at="serving")
        left = await sdk.contexts.completion(ContextId(str(result["context_id"])))
    assert (status, result["outcome"], result["answer"]) == (
        3,
        "interrupted",
        "Serving.",
    )
    assert isinstance(left, Success), left
    assert left.unwrap().stop is None


@pytest.mark.parametrize("via_cli", [True, False])
async def test_a_worker_runs_below_its_own_empty_workspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, via_cli: bool
) -> None:
    inference = QueuedInferenceServer([_says("Worker done.")])
    async with _host(tmp_path, monkeypatch, inference) as (cli, sdk):
        if via_cli:
            status, result = await cli.run("--worker")
            assert (status, result["answer"]) == (0, "Worker done.")
            worker_id = result["context_id"]
        else:
            request = {
                "instructions": "Do the task",
                "spec": {
                    "layer": "child",
                    "model_id": SCRIPTED_MODEL_ID,
                    "mcp_servers": [],
                },
            }
            async with httpx.AsyncClient(
                base_url=cli.base_url,
                trust_env=False,
                headers={
                    "Authorization": f"Bearer {http_app_token(cli.app)}",
                    "Idempotency-Key": "worker",
                },
            ) as http:
                created = await http.post("/api/v1/contexts", json=request)
                assert created.is_success, created.text
                worker_id = created.json()["context_id"]
                repeated = await http.post("/api/v1/contexts", json=request)
                assert repeated.json() == created.json()
            report = await sdk.contexts.completion(ContextId(worker_id), wait=True)
            assert report.unwrap().summary == "Worker done."
        contexts = {
            row.context_id: row for row in (await sdk.contexts.list()).unwrap().items
        }
        worker = contexts[worker_id]
        assert worker.layer == AgentRole.CHILD
        parent = contexts[worker.parent_context_id.root]
        assert parent.layer == AgentRole.WORKSPACE
        assert parent.instructions == ""
        assert contexts[parent.parent_context_id.root].layer == AgentRole.PERSONAL
        assert sum(row.layer == AgentRole.WORKSPACE for row in contexts.values()) == 1
        workspace = (
            await sdk.contexts.completion(ContextId(parent.context_id))
        ).unwrap()
        assert workspace.model_calls == 0


async def test_a_run_ends_after_the_work_its_agent_delegated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    inference = DelegatedWorkInference(
        503,
        execute_python_turn(
            "Delegate it.",
            "child = await agents.create('Write reports')\n"
            "task = await child.delegate('write-' + 'report')\n"
            + return_expression("None"),
        ),
        *("Noted.",) * 8,
        tasks={
            "write-report": "(me.workspace / 'report.txt').write_text('Written')\nawait item.complete(result='Written')"
        },
    )
    inference.answer_when(str(DELEGATION_SETTLED), _says("The report is written."))
    async with _host(tmp_path, monkeypatch, inference) as (cli, sdk):
        status, result = await cli.run()
        report = (
            (await sdk.contexts.completion(ContextId(str(result["context_id"]))))
            .unwrap()
            .model_dump(mode="json")
        )
    assert (status, result["outcome"], result["answer"]) == (
        0,
        "completed",
        "The report is written.",
    )
    assert result["usage"]["output_tokens"] == 5 * (inference.request_count - 1)
    assert result["retry_count"] == 1
    assert result["own_code_run_count"] == 2
    assert result["code_run_count"] == 3
    assert result["duration_ms"] > 0
    assert result["active_duration_ms"] > 0
    assert result["summary"] == result["answer"]
    assert any(
        change["path"].endswith("/report.txt") for change in result["changed_files"]
    )
    for field in (
        "usage",
        "retry_count",
        "own_code_run_count",
        "code_run_count",
        "duration_ms",
        "active_duration_ms",
        "summary",
        "changed_files",
    ):
        assert result[field] == report[field]


@pytest.mark.parametrize(
    "before",
    (
        (),
        (
            code_tool_turn(
                "Build.", "await shell.spawn(['sleep', '3600'])", background=True
            ),
        ),
    ),
    ids=("alone", "with-a-command-running"),
)
async def test_a_failed_model_request_ends_the_run_with_a_failure_status(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, before: Sequence[ScriptedTurn]
) -> None:
    inference = QueuedInferenceServer((*before, _PROVIDER_REJECTS_THE_REQUEST))
    async with _host(tmp_path, monkeypatch, inference) as (cli, _):
        status, result = await cli.run()
    assert (status, result["outcome"], result["answer"]) == (1, "failed", None)
    error = result["error"]
    assert isinstance(error, dict)
    assert error["message"]
    assert error["provider_category"] == "authentication"
    assert error["provider_code"] == "authentication_failed"


async def test_an_unattended_run_ends_at_a_question_it_cannot_answer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    inference = QueuedInferenceServer(
        (code_tool_turn("Ask.", _ASK, background=True), "Waiting for the approval.")
    )
    async with _host(tmp_path, monkeypatch, inference) as (cli, sdk):
        status, result = await cli.run("--non-interactive")
        # Without that flag the question is something the run waits for.
        attended = await sdk.contexts.completion(ContextId(str(result["context_id"])))
    assert (status, result["outcome"]) == (3, "awaiting_answer")
    question = result["question"]
    assert isinstance(question, dict)
    assert question["intent"] == InteractionIntent.APPROVAL.value
    assert question["title"]
    assert isinstance(attended, Success), attended
    assert attended.unwrap().stop is None
    assert attended.unwrap().question is not None


async def test_an_unattended_run_confirms_a_plain_confirmation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    inference = QueuedInferenceServer(
        (
            execute_python_turn(
                "Confirm the booking.",
                "answer = await me.dashboard.request_confirmation("
                "'Confirm booking', body='Book the selected room.')\n"
                "await me.dashboard.send(str(answer['confirmed']))\n"
                + return_expression("None"),
            ),
        )
    )
    async with _host(tmp_path, monkeypatch, inference) as (cli, _):
        status, result = await cli.run("--non-interactive")
    assert (status, result["outcome"], result["answer"]) == (0, "completed", "True")
    assert result["question"] is None


async def test_a_paused_context_ends_the_run_before_its_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    inference = QueuedInferenceServer((_says("Never sent."),))
    inference.hold_first_response()
    ended: list[tuple[int, dict[str, object]]] = []
    async with _host(tmp_path, monkeypatch, inference) as (cli, sdk):

        async def run() -> None:
            ended.append(await cli.run())

        async with anyio.create_task_group() as running:
            running.start_soon(run)
            assert await anyio.to_thread.run_sync(
                inference.first_response_requested.wait,
                RUNTIME_OBSERVATION_BUDGET_SECONDS,
            )
            listed = (await sdk.contexts.list()).unwrap()
            (context_id,) = (
                item.context_id
                for item in listed.items
                if item.layer is AgentRole.WORKSPACE
            )
            state = (await sdk.contexts.state(ContextId(context_id))).unwrap()
            paused = await sdk.contexts.pause(
                ContextId(context_id),
                PublicContextControlRequest(expected_revision=state.control_revision),
                idempotency_key=RemoteKey("pause-it"),
            )
            assert isinstance(paused, Success), paused
        inference.release_first_response()
    ((status, result),) = ended
    assert (status, result["outcome"], result["answer"]) == (3, "paused", None)


def _ledger() -> DelegatedWorkInference:
    inference = DelegatedWorkInference(
        execute_python_turn(
            "Delegate.",
            "ledger = await workspace.open('Keep the ledger')\n"
            "task = await ledger.delegate('write-' + 'ledger')\n"
            "await task\n"
            "await me.dashboard.send('Written.')\n" + return_expression("None"),
        ),
        *("Noted.",) * 6,
        tasks={
            "write-ledger": "(me.workspace / 'old.txt').write_text('Old')\nawait item.complete(result='Written')"
        },
    )
    inference.answer_when("Keep the ledger", "Ready.")
    return inference


async def test_a_deleted_delegate_is_missing_from_the_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _host(tmp_path, monkeypatch, _ledger()) as (cli, sdk):
        status, first = await cli.run("--in", "personal")
        assert status == 0
        personal = ContextId(str(first["context_id"]))
        (workspace,) = (
            ContextId(row.context_id)
            for row in (await sdk.contexts.list()).unwrap().items
            if row.layer == AgentRole.WORKSPACE
        )
        contexts = host_server_state(cli.app).services.runtime.contexts
        assert await contexts.release(workspace)
        rested = (await sdk.contexts.completion(personal)).unwrap()
        assert rested.code_run_count == first["code_run_count"]
        assert rested.changed_files
        assert contexts.open_position(workspace) is None
        lifecycle = (await sdk.workspaces.lifecycle(workspace)).unwrap()
        archived = await sdk.workspaces.archive(
            workspace,
            PublicWorkspaceArchiveRequest(expected_revision=lifecycle.revision),
            wait_for_archived=True,
            idempotency_key=RemoteKey("archive-ledger"),
        )
        assert isinstance(archived, Success), archived
        deleted = await sdk.workspaces.delete(
            workspace,
            PublicWorkspaceDeleteRequest(),
            idempotency_key=RemoteKey("delete-ledger"),
        )
        assert isinstance(deleted, Success), deleted
        report = (await sdk.contexts.completion(personal)).unwrap()
        assert [delegate.root for delegate in report.missing_delegates] == [
            workspace.root
        ]
        assert report.usage == report.own_usage
        assert report.own_usage == rested.own_usage
        assert report.code_run_count == rested.own_code_run_count


async def test_personal_reports_only_the_current_request_and_its_delegations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    inference = _ledger()
    async with _host(tmp_path, monkeypatch, inference) as (cli, sdk):
        status, first = await cli.run("--in", "personal")
        assert (status, first["answer"]) == (0, "Written.")
        assert first["changed_files"]
        inference.load([_says("New request.")])
        status, second = await cli.run("--in", "personal")
        assert (status, second["answer"]) == (0, "New request.")
        report = (
            await sdk.contexts.completion(ContextId(str(second["context_id"])))
        ).unwrap()
    assert second["changed_files"] == []
    assert second["code_run_count"] == 1
    assert second["usage"]["output_tokens"] == 5 * inference.request_count
    assert report.changed_files == []
    assert report.usage.output_tokens.root == 5 * inference.request_count


async def test_a_second_message_starts_a_fresh_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    inference = QueuedInferenceServer(
        [
            _says("First.", before="(me.workspace / 'first.txt').write_text('One')\n"),
            _says(
                "Second.", before="(me.workspace / 'second.txt').write_text('Two')\n"
            ),
        ]
    )
    async with _host(tmp_path, monkeypatch, inference) as (cli, sdk):
        status, first = await cli.run()
        assert status == 0
        owner = ContextId(str(first["context_id"]))
        channels = (await sdk.channels.list_channels(owner)).unwrap()
        channel = next(row for row in channels.root if row.is_default)
        sent = await sdk.channels.send_message(
            owner,
            ChannelId(channel.channel_id),
            MessageRequest(message="Second task"),
            idempotency_key=RemoteKey("second-task"),
        )
        assert isinstance(sent, Success)
        report = (
            await sdk.contexts.completion(
                owner, wait=True, message_id=sent.unwrap().message_id
            )
        ).unwrap()
    assert report.summary == "Second."
    assert [Path(change.path).name for change in report.changed_files] == ["second.txt"]
    assert report.code_run_count == 1
    assert report.usage.output_tokens.root == first["usage"]["output_tokens"]


async def test_a_run_hands_its_task_to_personal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    inference = QueuedInferenceServer((_says("Hello."), _says("Hello again.")))
    async with _host(tmp_path, monkeypatch, inference) as (cli, sdk):
        before = (await sdk.contexts.list()).unwrap()
        first = await cli.run("--in", "personal")
        second = await cli.run("--in", "personal")
        notices = [
            line
            for line in cli.stderr.splitlines()
            if "Personal" in line and "--model" in line
        ]
        assert len(notices) == 1
        after = (await sdk.contexts.list()).unwrap()
    (personal,) = (item for item in before.items if item.layer is AgentRole.PERSONAL)
    assert [(status, result["answer"]) for status, result in (first, second)] == [
        (0, "Hello."),
        (0, "Hello again."),
    ]
    assert first[1]["context_id"] == second[1]["context_id"] == personal.context_id
    assert after == before
