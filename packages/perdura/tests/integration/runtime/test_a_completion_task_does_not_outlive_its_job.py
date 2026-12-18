"""A background Handle completion must not outlive the Job it commands.

A real Step starts a `web.download` and returns without awaiting it, so the
transfer is still in flight when its Job departs. Every driver on the shared
async Handle submission path schedules a background `asyncio.Task` that awaits
the operation's own future and then commits `complete_handle_operation`; that
commit reaches `JobActorAccess.submit`, which answers a departed Job with
`JobNotFoundError`. Nothing retrieved that exception, so asyncio's default
handler reported it after the run had already produced its result:

    ERROR asyncio:default_exception_handler - Task exception was never retrieved
    future: <Task-4654 coro=<WebDownloadDriver
      ._complete_download_operation_and_cleanup() ...>
      exception=JobNotFoundError("job_supervisor.py:JobSupervisor._require_actor:
                                  Job does not exist; job_id='...' active_jobs=()")>

Two contracts follow, and this file states both against the same run, because
they are only meaningful together: a released Job's Job-scoped work is killed
rather than left running unobserved, and a completion that still arrives for a
released Job -- cancellation and a resolving future race, so one still can --
commits nothing and reports nothing.

The Step here drives `web`; all four drivers on that path (`shell`, `mcp`,
`web`, `code`) share the one `HandleCompletionTasks` authority where both
halves live, so repeating this traversal per driver would state one mechanism
four times.
"""

from __future__ import annotations

import asyncio
import gc
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import anyio
import pytest
from helpers.context_completion import wait_for_context_completion
from helpers.http_app import open_test_http_client
from helpers.queued_inference import (
    ExecutePythonTurn,
    execute_python_turn,
    scripted_inference,
    written_report_return,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.tool_sandbox_lane_support import network_endpoint_rule
from perdura.abi.plugin.permission import (
    PermissionRulesDraft,
)
from perdura.kernel.actor.state import LOCAL_INSTANCE_ID
from perdura.sdk import (
    Client,
    ContextCreateRequest,
    ContextCreateSpec,
    ContextGoalStatus,
    IdempotencyKey,
)
from perdura.sdk import ContextId as SDKContextIdentity
from perdura.sdk._generated.models import (
    NetworkNamespace,
    PermissionLevel,
)
from returns.result import Success

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

_SETTLED_NAME = "settled.bin"
_HELD_NAME = "held.bin"


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Emit two fixture data downloads with repr-quoted URLs and filenames, read the control handle, and write the two download IDs as JSON; neither transfer is a dependency installation.",
)
def _two_transfers_code(base_url: str) -> ExecutePythonTurn:
    """Start two transfers and await only the control transfer.

    The Step returns while `held.bin` is still in flight, which is the whole
    premise: the Handle's completion is scheduled by the driver's own
    done-callback long after this code has stopped running.
    """

    return execute_python_turn(
        "Starting one transfer that settles and one that outlives this Step.",
        f"""settled = await web.download({base_url + "/" + _SETTLED_NAME!r}, filename={_SETTLED_NAME!r}).handle()
held = await web.download({base_url + "/" + _HELD_NAME!r}, filename={_HELD_NAME!r}).handle()
await settled
report = {{
    "settled_download_id": settled.download_id,
    "held_download_id": held.download_id,
}}
"""
        + written_report_return(),
    )


class _HeldOriginFixture:
    """Local origin that answers one path at once and withholds the other.

    Binds the unspecified address rather than loopback for the same reason
    `test_web_public_lifecycle.py` does: a Task reads every loopback spelling
    as its own network environment, so an endpoint the Web tool must hold a
    Network permission for cannot be one of them.
    """

    ORIGIN_HOST = "0.0.0.0"

    def __init__(self) -> None:
        self.held_request_started = threading.Event()
        self.held_response_finished = threading.Event()
        self._release = threading.Event()
        outer = self

        class _Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                if self.path == f"/{_SETTLED_NAME}":
                    self._respond(b"settled body\n")
                    return
                if self.path == f"/{_HELD_NAME}":
                    outer.held_request_started.set()
                    outer._release.wait(timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS)
                    try:
                        self._respond(b"held body\n")
                    except (BrokenPipeError, ConnectionResetError):
                        pass
                    finally:
                        outer.held_response_finished.set()
                    return
                self.send_error(404, f"unhandled fixture path: {self.path}")

            def _respond(self, body: bytes) -> None:
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format: str, *args: object) -> None:
                del format, args

        self._server = ThreadingHTTPServer((self.ORIGIN_HOST, 0), _Handler)
        self.port = int(self._server.server_address[1])
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    @property
    def base_url(self) -> str:
        return f"http://{self.ORIGIN_HOST}:{self.port}"

    def release_held_response(self) -> None:
        self._release.set()

    def __enter__(self) -> _HeldOriginFixture:
        self._thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        del exc
        self._release.set()
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS)


class _UnhandledLoopErrors:
    """Everything asyncio's default handler would have reported, captured.

    The reported defect *is* this handler firing, so the test observes it
    rather than a private field of the driver.
    """

    def __init__(self) -> None:
        self.contexts: list[dict[str, object]] = []

    def __call__(
        self,
        loop: asyncio.AbstractEventLoop,
        context: dict[str, object],
    ) -> None:
        del loop
        self.contexts.append(context)

    def reports(self) -> tuple[str, ...]:
        return tuple(
            f"{context.get('message')}: {type(error).__qualname__}: {error}"
            if isinstance(error := context.get("exception"), BaseException)
            else f"{context.get('message')}"
            for context in self.contexts
        )


@contextmanager
def _capture_unhandled_loop_errors() -> Iterator[_UnhandledLoopErrors]:
    loop = asyncio.get_running_loop()
    previous = loop.get_exception_handler()
    unhandled = _UnhandledLoopErrors()
    loop.set_exception_handler(unhandled)
    try:
        yield unhandled
    finally:
        loop.set_exception_handler(previous)


def _fixture_endpoint_permissions(port: int) -> PermissionRulesDraft:
    """Authorize only reads from the actual allocated download origin."""
    return PermissionRulesDraft(
        rules=[
            network_endpoint_rule(
                instance_id=str(LOCAL_INSTANCE_ID),
                namespace=NetworkNamespace.TASK,
                host=_HeldOriginFixture.ORIGIN_HOST,
                port=port,
                level=PermissionLevel.READ,
            )
        ]
    )


async def _run(client: Client, task: str, port: int) -> object:
    result_created = await client.contexts.create(
        ContextCreateRequest(
            goal=task,
            spec=ContextCreateSpec(
                model_id="fake-model",
                mcp_servers=(),
                # A permission-rule draft is not a creation field. A stored rule does not grant or deny.
            ),
        ),
        idempotency_key=IdempotencyKey(f"run:{task}"),
    )
    assert isinstance(result_created, Success), result_created
    result = await wait_for_context_completion(
        client, SDKContextIdentity(result_created.unwrap().context_id)
    )
    assert isinstance(result, Success), result
    return result.unwrap()


def _downloaded(store_root: Path, name: str) -> tuple[Path, ...]:
    """Every file this instance actually landed under a Task's downloads dir."""

    return tuple(sorted(store_root.rglob(f"downloads/{name}")))


@pytest.mark.anyio
async def test_a_departed_job_kills_its_transfer_and_commands_nothing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store_root = tmp_path / "instance"
    with _capture_unhandled_loop_errors() as unhandled, _HeldOriginFixture() as origin:
        async with scripted_inference(
            store_root,
            monkeypatch,
            (_two_transfers_code(origin.base_url),),
        ):
            async with open_test_http_client(store_root) as client:
                completed = await _run(
                    client,
                    "start a transfer that outlives its Job",
                    origin.port,
                )
                assert completed.status is ContextGoalStatus.RETURNED, completed.error
                # The control transfer settles while the Job is still
                # resident, so its file is on disk before anything departs.
                (settled_file,) = _downloaded(store_root, _SETTLED_NAME)
                assert await anyio.to_thread.run_sync(
                    origin.held_request_started.wait,
                    RUNTIME_OBSERVATION_BUDGET_SECONDS,
                )

            # Leaving the client closed every Job through the real close path.
            # Only now does the origin answer the held transfer.
            origin.release_held_response()
            assert await anyio.to_thread.run_sync(
                origin.held_response_finished.wait,
                RUNTIME_OBSERVATION_BUDGET_SECONDS,
            )
            # Host shutdown joined the owned completions before releasing its
            # operation ports. Collection now exposes any unretrieved failure.
            gc.collect()

    # A released Job's Job-scoped work is killed, so of the two transfers this
    # run started, exactly the one that settled while its Job was resident is
    # on disk -- and the killed one left no partial behind either.
    assert settled_file.read_bytes() == b"settled body\n"
    everything_the_run_downloaded = {
        path.name for path in store_root.rglob("downloads/*")
    }
    assert everything_the_run_downloaded == {_SETTLED_NAME}
    # And the completion that races that cancellation commands nothing and is
    # never reported by asyncio's default handler.
    completion_reports_reaching_asyncio = unhandled.reports()
    assert completion_reports_reaching_asyncio == ()


pytestmark = pytest.mark.contract_family("runtime.context")
