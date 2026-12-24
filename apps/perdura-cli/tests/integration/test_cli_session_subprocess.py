from __future__ import annotations

import json
import math
import subprocess
import sys
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path

import anyio
import pytest
from anyio.abc import Process
from anyio.streams.memory import MemoryObjectReceiveStream
from anyio.streams.text import TextReceiveStream
from helpers.context_completion import wait_for_context_completion
from helpers.http_app import open_test_http_client
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    QueuedInferenceServer,
    configure_local_provider,
    execute_python_turn,
    reserve_local_port,
    return_expression,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.subprocess_environment import host_subprocess_environment
from perdura.infra.persistence.security.api_token import InstanceApiToken
from perdura.primitive.identities import ContextId
from perdura.sdk import (
    ContextCreateRequest,
    ContextCreateSpec,
    IdempotencyKey,
    PublicWorkspaceArchiveRequest,
    PublicWorkspaceDeleteRequest,
)
from perdura.sdk import ContextId as SdkContextId
from returns.result import Success

# How much of a dead child's stderr a failure quotes.
_STDERR_TAIL_CHARACTERS = 4000

_HOST_READY_LINE = b"[api] resident ApplicationServices ready"


async def test_session_subprocess_keeps_stdout_as_one_structured_ndjson_stream(
    tmp_path: Path,
) -> None:
    InstanceApiToken(tmp_path / "session-instance").ensure()
    completed = await anyio.run_process(
        [
            sys.executable,
            "-m",
            "perdura",
            "session",
            "--connect",
            "http://127.0.0.1:9",
        ],
        input=b'{"kind":"unknown","request_id":"request-bad"}\n',
        env=host_subprocess_environment(
            PERDURA_INSTANCE_DIR=str(tmp_path / "session-instance")
        ),
        check=False,
    )

    stdout_lines = completed.stdout.decode("utf-8").splitlines()
    assert completed.returncode == 0
    assert completed.stderr == b""
    assert len(stdout_lines) == 1
    assert json.loads(stdout_lines[0]) == {
        "protocol_seq": 1,
        "kind": "error",
        "request_id": "request-bad",
        "context_id": None,
        "code": "malformed_input",
        "message": "Input is not a valid session protocol object.",
        "binding_state": None,
    }


async def test_connected_session_rejects_explicit_instance_before_transport(
    tmp_path: Path,
) -> None:
    completed = await anyio.run_process(
        [
            sys.executable,
            "-m",
            "perdura",
            "--instance",
            str(tmp_path / "forbidden-local-instance"),
            "session",
            "--connect",
            "http://127.0.0.1:9",
        ],
        input=b"",
        env=host_subprocess_environment(
            PERDURA_INSTANCE_DIR=str(tmp_path / "session-instance")
        ),
        check=False,
    )

    stdout_lines = completed.stdout.decode("utf-8").splitlines()
    assert completed.returncode == 2
    assert completed.stderr == b""
    assert len(stdout_lines) == 1
    assert json.loads(stdout_lines[0]) == {
        "protocol_seq": 1,
        "kind": "error",
        "request_id": None,
        "context_id": None,
        "code": "invalid_state",
        "message": "--instance cannot be combined with session --connect.",
        "binding_state": None,
    }


type _OutputObject = dict[str, object]


def _is_session_started(output: _OutputObject) -> bool:
    return output["kind"] == "session.started"


async def _next_output(
    outputs: MemoryObjectReceiveStream[str],
    process: Process,
    stderr: bytearray,
    *,
    matching: Callable[[_OutputObject], bool],
    what: str,
) -> _OutputObject:
    """Return the next stdout object ``matching`` accepts.

    The child closing its stdout ends the wait at once: a child that died, or
    finished, before emitting what the test waits for fails here with its own
    account of why, rather than after a deadline.
    """

    async for line in outputs:
        output = json.loads(line)
        if matching(output):
            return output
        if output["kind"] == "error":
            raise AssertionError(f"session error before {what}: {output}")
    returncode = await process.wait()
    stderr_tail = stderr.decode("utf-8", errors="replace")[-_STDERR_TAIL_CHARACTERS:]
    raise AssertionError(
        f"session subprocess closed stdout before {what}; "
        f"returncode={returncode} stderr_tail={stderr_tail!r}"
    )


# The Context execution statuses a finished session reads once its work ended.
_ENDED_STATUSES = frozenset({"idle", "failed"})


async def _start_and_finish(
    store_root: Path,
    *,
    task: str,
    spec: _OutputObject,
    inference: QueuedInferenceServer,
    options: tuple[str, ...] = (),
) -> tuple[_OutputObject, list[str]]:
    """Start one Context through a real `perdura session`, finish it once its
    work ended, and return that `session.finished` output with every stdout line.

    A finish reads the Context's state as it stands. Once the scripted turns
    were served, the session finishes, and while the state still reads
    working it attaches again and finishes again.
    """

    process = await anyio.open_process(
        [sys.executable, "-m", "perdura", "session", *options],
        env=host_subprocess_environment(
            PERDURA_INSTANCE_DIR=str(store_root),
        ),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    assert process.stdin is not None
    assert process.stdout is not None
    assert process.stderr is not None
    stdin = process.stdin
    stdout = process.stdout
    stderr_stream = process.stderr

    stdout_lines: list[str] = []
    stderr = bytearray()
    send_output, receive_output = anyio.create_memory_object_stream[str](math.inf)

    async def _read_stdout() -> None:
        buffered = ""
        async with send_output:
            async for chunk in TextReceiveStream(stdout):
                buffered += chunk
                while "\n" in buffered:
                    line, _, buffered = buffered.partition("\n")
                    stdout_lines.append(line)
                    await send_output.send(line)

    async def _read_stderr() -> None:
        async for chunk in stderr_stream:
            stderr.extend(chunk)

    start_line = json.dumps(
        {
            "kind": "session.start",
            "request_id": "request-start",
            "task": task,
            "spec": spec,
        }
    )
    try:
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            async with receive_output, anyio.create_task_group() as task_group:
                task_group.start_soon(_read_stdout)
                task_group.start_soon(_read_stderr)

                await stdin.send((start_line + "\n").encode())
                started = await _next_output(
                    receive_output,
                    process,
                    stderr,
                    matching=_is_session_started,
                    what="session.started",
                )
                context_id = started["context_id"]
                await inference.await_script_consumed()
                attempt = 0
                while True:
                    attempt += 1
                    finish_line = json.dumps(
                        {
                            "kind": "session.finish",
                            "request_id": f"request-finish-{attempt}",
                            "context_id": context_id,
                        }
                    )
                    await stdin.send((finish_line + "\n").encode())
                    finished = await _next_output(
                        receive_output,
                        process,
                        stderr,
                        matching=lambda output: output["kind"] == "session.finished",
                        what="session.finished",
                    )
                    state = finished["result"]
                    assert isinstance(state, dict)
                    if state["status"] in _ENDED_STATUSES:
                        break
                    await anyio.sleep(0.2)
                    attach_line = json.dumps(
                        {
                            "kind": "session.attach",
                            "request_id": f"request-attach-{attempt}",
                            "context_id": context_id,
                        }
                    )
                    await stdin.send((attach_line + "\n").encode())
                    await _next_output(
                        receive_output,
                        process,
                        stderr,
                        matching=lambda output: output["kind"] == "session.attached",
                        what="session.attached",
                    )
                await stdin.aclose()
                await process.wait()
    finally:
        await process.aclose()
    return finished, stdout_lines


@pytest.mark.usefixtures("dashboard_release_input")
@pytest.mark.parametrize(
    "idle_completion", [False, True], ids=["provider-failure", "completed-idle"]
)
async def test_session_subprocess_stays_clean_ndjson_through_a_real_provider_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    idle_completion: bool,
) -> None:
    """A real Step hitting a real provider failure still leaves stdout as
    one clean NDJSON stream.

    A session consumer requires every stdout line to be valid JSON with a
    monotonically increasing `protocol_seq`. A 400 response (not 5xx -- a 5xx here is retried by the
    inference retry policy for minutes before it fails, which is a real
    footgun `queued_inference.py`'s own module docstring warns about) forces
    litellm's real exception-handling code to run against a malformed error
    body, whatever that code does internally.

    The test addresses the created Context in `session.finish` and reads
    its state once the work ended: idle after a return, failed after the
    provider failure.
    """
    store_root = tmp_path / "session-instance"
    responses = (
        [execute_python_turn("Finish the Run", return_expression("'done'"))]
        if idle_completion
        else [400]
    )

    with QueuedInferenceServer(responses) as inference:
        await configure_local_provider(store_root, inference.port, monkeypatch)
        finished, stdout_lines = await _start_and_finish(
            store_root,
            task="attempt one turn against a failing provider",
            spec={
                "model_id": SCRIPTED_MODEL_ID,
                "mcp_servers": [],
                "interaction_mode": "non_interactive",
                "sandbox": "full-access",
            },
            inference=inference,
        )
        state = finished["result"]
        assert isinstance(state, dict)
        assert state["status"] == ("idle" if idle_completion else "failed")
        assert inference.request_count >= 1

    assert stdout_lines, "expected at least the session.started line on stdout"
    parsed = [json.loads(line) for line in stdout_lines]
    assert [item["protocol_seq"] for item in parsed] == list(range(1, len(parsed) + 1))


@pytest.mark.usefixtures("dashboard_release_input")
async def test_session_start_works_in_its_prepared_folder(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store_root = tmp_path / "session-instance"
    folder = tmp_path / "prepared"
    folder.mkdir()
    (folder / "input.txt").write_text("prepared before the start")
    responses = [
        execute_python_turn(
            "Read the prepared input",
            "import json\n"
            "import os\n"
            'seen = {"input": (me.workspace / "input.txt").read_text(), "cwd": os.getcwd()}\n'
            '(me.workspace / "seen.json").write_text(json.dumps(seen))',
        ),
        execute_python_turn("Finish after reading", return_expression("True")),
    ]

    with QueuedInferenceServer(responses) as inference:
        await configure_local_provider(store_root, inference.port, monkeypatch)
        finished, _ = await _start_and_finish(
            store_root,
            task="read the prepared input",
            spec={
                "model_id": SCRIPTED_MODEL_ID,
                "mcp_servers": [],
                "interaction_mode": "non_interactive",
                "sandbox": "full-access",
                "folder": str(folder),
            },
            inference=inference,
        )

    state = finished["result"]
    assert isinstance(state, dict)
    assert state["status"] == "idle"
    assert json.loads((folder / "seen.json").read_text()) == {
        "input": "prepared before the start",
        "cwd": str(folder.resolve()),
    }


@asynccontextmanager
async def _supervised_host(store_root: Path) -> AsyncIterator[str]:
    """Serve ``store_root`` through `perdura start`, and stop it with `perdura stop`."""

    port = reserve_local_port()
    environment = host_subprocess_environment(PERDURA_INSTANCE_DIR=str(store_root))
    process = await anyio.open_process(
        [sys.executable, "-m", "perdura", "start", "--no-open", "--port", str(port)],
        env=environment,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    output = bytearray()
    ready = anyio.Event()

    async def _drain() -> None:
        assert process.stdout is not None
        async for chunk in process.stdout:
            output.extend(chunk)
            if _HOST_READY_LINE in output:
                ready.set()
        ready.set()

    try:
        async with anyio.create_task_group() as drain:
            drain.start_soon(_drain)
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await ready.wait()
            assert _HOST_READY_LINE in output, output.decode(errors="replace")
            yield f"http://127.0.0.1:{port}"
            stopped = await anyio.run_process(
                [sys.executable, "-m", "perdura", "stop"], env=environment, check=False
            )
            assert stopped.returncode == 0, stopped.stderr.decode()
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                assert await process.wait() == 0, output.decode(errors="replace")
    finally:
        await process.aclose()


@pytest.mark.usefixtures("dashboard_release_input")
async def test_a_connected_session_starts_and_finishes_on_a_supervised_host(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store_root = tmp_path / "session-instance"
    with QueuedInferenceServer(
        [execute_python_turn("Finish", return_expression("'done'"))]
    ) as inference:
        await configure_local_provider(store_root, inference.port, monkeypatch)
        async with _supervised_host(store_root) as address:
            finished, stdout_lines = await _start_and_finish(
                store_root,
                task="finish at once",
                spec={"model_id": SCRIPTED_MODEL_ID, "mcp_servers": []},
                inference=inference,
                options=("--connect", address),
            )

    state = finished["result"]
    assert isinstance(state, dict)
    assert state["status"] == "idle"
    parsed = [json.loads(line) for line in stdout_lines]
    assert [item["protocol_seq"] for item in parsed] == list(range(1, len(parsed) + 1))


async def _deleted_context(store_root: Path) -> str:
    """Create, archive and delete one workspace on a Host that then stops."""

    async with open_test_http_client(store_root) as client:
        created = await client.contexts.create(
            ContextCreateRequest(
                instructions="finish at once",
                spec=ContextCreateSpec(model_id=SCRIPTED_MODEL_ID, mcp_servers=[]),
            ),
            idempotency_key=IdempotencyKey("create"),
        )
        assert isinstance(created, Success), created
        context_id = str(created.unwrap().context_id)
        await wait_for_context_completion(client, ContextId(context_id))
        workspace = SdkContextId(context_id)
        lifecycle = await client.workspaces.lifecycle(workspace)
        assert isinstance(lifecycle, Success), lifecycle
        archived = await client.workspaces.archive(
            workspace,
            PublicWorkspaceArchiveRequest(
                expected_revision=lifecycle.unwrap().revision
            ),
            wait_for_archived=True,
            idempotency_key=IdempotencyKey("archive"),
        )
        assert isinstance(archived, Success), archived
        deleted = await client.workspaces.delete(
            workspace,
            PublicWorkspaceDeleteRequest(),
            idempotency_key=IdempotencyKey("delete"),
        )
        assert isinstance(deleted, Success), deleted
    return context_id


@pytest.mark.usefixtures("dashboard_release_input")
async def test_a_local_session_answers_an_attach_to_a_deleted_context(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The refusal is one output line, and the session reads its next request."""

    store_root = tmp_path / "session-instance"
    with QueuedInferenceServer(
        [execute_python_turn("Finish", return_expression("'done'"))]
    ) as inference:
        await configure_local_provider(store_root, inference.port, monkeypatch)
        context_id = await _deleted_context(store_root)

    attach = {
        "kind": "session.attach",
        "request_id": "attach-deleted",
        "context_id": context_id,
    }
    completed = await anyio.run_process(
        [sys.executable, "-m", "perdura", "session"],
        input=f'{json.dumps(attach)}\n{{"kind":"unknown","request_id":"next"}}\n'.encode(),
        env=host_subprocess_environment(PERDURA_INSTANCE_DIR=str(store_root)),
        check=False,
    )

    assert completed.returncode == 0, completed.stderr.decode()[
        -_STDERR_TAIL_CHARACTERS:
    ]
    refused, following = map(json.loads, completed.stdout.splitlines())
    assert refused["request_id"] == "attach-deleted"
    assert refused["context_id"] == context_id
    assert refused["code"] == "application_failure"
    assert refused["message"].startswith("context_deleted: ")
    assert following["request_id"] == "next"
    assert following["code"] == "malformed_input"


pytestmark = pytest.mark.contract_family("cli.public")
