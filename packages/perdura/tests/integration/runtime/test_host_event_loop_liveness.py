"""A slow Host operation must not monopolize the served event loop.

Four unique slow paths, one contract: while account-usage, a populated Actor
command, a pending inference stream, or first Run-environment provisioning is
in flight, the Host must still answer health and keep Step admission ahead of
volatile runtime construction.
"""

from __future__ import annotations

import gc
import json
import statistics
import time
import tomllib
from collections.abc import AsyncGenerator, Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass, field
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Event, Thread
from urllib.parse import urlsplit

import anyio
import httpx
import pytest
from anyio.lowlevel import checkpoint
from helpers.http_app import create_test_http_app, http_app_token
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.served_http_app import serve_http_app, served_app_client
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.notice.message import Message
from perdura.abi.plugin.provider import (
    ModelCompletion,
    ProviderError,
    ProviderErrorCode,
    ProviderInferenceConfig,
    ProviderModelConfig,
)
from perdura.api.http.deps import SERVER_STATE_KEY, HostServerState
from perdura.infra.runtime.context_host import ContextHostRuntime
from perdura.infra.runtime.execution.task_environment import TaskEnvironmentManager
from perdura.kernel.operation.deadline import create_local_deadline
from perdura.kernel.run.messages import (
    RUN_FAILED,
    RUN_STARTED,
    STEP_EXIT_RECORDED,
    STEP_STARTED,
)
from perdura.plugins.builtin.openai_codex_provider.credentials import CodexCredentials
from perdura.plugins.builtin.openai_codex_provider.service import (
    CodexResponsesEvent,
    CodexSubscriptionService,
)
from perdura.primitive.identities import ContextId, LogPosition, MessageId, RunId
from perdura.sdk import Client, ContextCreateRequest, ContextCreateSpec, IdempotencyKey
from pydantic import BaseModel
from returns.pipeline import is_successful
from returns.result import Result, Success

_USAGE_PATH = "/api/codex/usage"
_POPULATING_MESSAGE_COUNT = 400
# The ordered Actor path deep-validates the populated state once, at its final
# pre-commit boundary. Revalidating it at every stage instead held the loop for
# several such validations at this population. One loop turn costing a few of
# them is that monopolization, whatever the host load.
_DEEP_VALIDATION_SAMPLES = 5
# Each acknowledges one newer Message; the verdict is their median.
_PROBED_ACKNOWLEDGEMENTS = 5
_HISTORY_LIMIT = 256


@dataclass
class _UsageObservation:
    started: Event = field(default_factory=Event)
    finished: Event = field(default_factory=Event)
    release: Event = field(default_factory=Event)
    authorization: str | None = None
    account_id: str | None = None
    started_at: float | None = None
    finished_at: float | None = None


@contextmanager
def _slow_codex_usage_server() -> Iterator[tuple[str, _UsageObservation]]:
    observation = _UsageObservation()

    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if self.path != _USAGE_PATH:
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return

            observation.authorization = self.headers.get("Authorization")
            observation.account_id = self.headers.get("ChatGPT-Account-Id")
            observation.started_at = time.monotonic()
            observation.started.set()
            observation.release.wait(RUNTIME_OBSERVATION_BUDGET_SECONDS)
            payload = {
                "plan_type": "pro",
                "rate_limit": {
                    "primary_window": {
                        "used_percent": 12,
                        "reset_at": 1_900_000_000,
                    },
                    "secondary_window": None,
                },
                "credits": {
                    "has_credits": True,
                    "balance": "7.5",
                    "unlimited": False,
                },
            }
            body = json.dumps(payload).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            observation.finished_at = time.monotonic()
            observation.finished.set()

        def log_message(self, format: str, *args: object) -> None:
            del format, args

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = int(server.server_address[1])
    server_thread = Thread(
        target=server.serve_forever,
        name="test-codex-usage-server",
        daemon=True,
    )
    server_thread.start()
    try:
        yield f"http://127.0.0.1:{port}", observation
    finally:
        observation.release.set()
        server.shutdown()
        server.server_close()
        server_thread.join(timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS)


def _timed_get(
    base_url: str, path: str, token: str | None = None
) -> tuple[httpx.Response, float]:
    with httpx.Client(
        base_url=base_url,
        timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS,
    ) as client:
        headers = {"Authorization": f"Bearer {token}"} if token is not None else {}
        response = client.get(path, headers=headers)
    return response, time.monotonic()


@pytest.mark.anyio
async def test_slow_account_usage_does_not_block_live_host_requests(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    codex_home = tmp_path / "codex"
    codex_home.mkdir()
    (codex_home / "auth.json").write_text(
        json.dumps(
            {
                "tokens": {
                    "access_token": "codex-test-token",
                    "account_id": "codex-test-account",
                }
            }
        ),
        encoding="utf-8",
    )
    selected_auth = tmp_path / "selected-auth.json"
    selected_auth.write_text(
        json.dumps(
            {
                "tokens": {
                    "access_token": "selected-token",
                    "account_id": "selected-account",
                }
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    monkeypatch.delenv("CODEX_ACCESS_TOKEN", raising=False)

    with _slow_codex_usage_server() as (provider_url, usage):
        app = create_test_http_app(tmp_path / "instance")
        async with app.router.lifespan_context(app):
            async with serve_http_app(app) as base_url:
                async with served_app_client(
                    base_url, token=http_app_token(app)
                ) as client:
                    setup_response = await client.post(
                        "/ui-api/v1/setup/config",
                        headers={"Idempotency-Key": "account-usage-liveness-setup"},
                        json={
                            "models": {
                                "default_model_id": "codex-slow",
                                "models": [
                                    {
                                        "model_id": "codex-slow",
                                        "model_name": "codex-slow",
                                        "protocol": "openai-codex",
                                        "api_base": provider_url,
                                        "args": {"auth_file": str(selected_auth)},
                                    }
                                ],
                            }
                        },
                    )
                    assert setup_response.status_code == 200, setup_response.text

                with ThreadPoolExecutor(max_workers=2) as executor:
                    backend_future = executor.submit(
                        _timed_get,
                        base_url,
                        "/ui-api/v1/backend/section?surface_kind=web-browser",
                        http_app_token(app),
                    )
                    usage_started = await anyio.to_thread.run_sync(
                        usage.started.wait,
                        RUNTIME_OBSERVATION_BUDGET_SECONDS,
                    )
                    if not usage_started:
                        raise RuntimeError(
                            "test_host_event_loop_liveness: provider request "
                            "did not start; expected the backend section to fetch "
                            "account usage; provider_url="
                            f"{provider_url!r}"
                        )

                    health_future = executor.submit(_timed_get, base_url, "/health")
                    (
                        health_response,
                        health_finished_at,
                    ) = await anyio.to_thread.run_sync(
                        health_future.result,
                        RUNTIME_OBSERVATION_BUDGET_SECONDS,
                    )
                    # The provider is still held: /health answered while the
                    # account usage read was in flight, not after it.
                    usage_pending_at_health = not usage.finished.is_set()
                    usage.release.set()
                    (
                        backend_response,
                        _backend_finished_at,
                    ) = await anyio.to_thread.run_sync(
                        backend_future.result,
                        RUNTIME_OBSERVATION_BUDGET_SECONDS,
                    )

                if usage.finished_at is None or usage.started_at is None:
                    raise RuntimeError(
                        "test_host_event_loop_liveness: provider request "
                        "did not publish complete timing evidence; "
                        f"started_at={usage.started_at!r} "
                        f"finished_at={usage.finished_at!r}"
                    )
                assert health_response.status_code == 200, health_response.text
                assert backend_response.status_code == 200, backend_response.text
                assert usage.authorization == "Bearer selected-token"
                assert usage.account_id == "selected-account"
                assert usage_pending_at_health
                assert health_finished_at < usage.finished_at
                assert (
                    backend_response.json()["account_usage"]["provider"]
                    == "openai-codex"
                )


def _request_seen(
    client: httpx.Client,
    path: str,
    through_message_id: MessageId,
    ordinal: int,
) -> httpx.Response:
    return client.post(
        path,
        json={"through_message_id": str(through_message_id)},
        headers={
            "Idempotency-Key": f"actor-validation-liveness-seen-{ordinal}",
            "X-Request-ID": f"actor-validation-liveness-seen-request-{ordinal}",
        },
    )


def _request_health(base_url: str) -> int:
    parsed_url = urlsplit(base_url)
    if parsed_url.hostname is None or parsed_url.port is None:
        raise RuntimeError(
            "test_host_event_loop_liveness._request_health: "
            f"served URL must contain host and port; base_url={base_url!r}"
        )
    connection = HTTPConnection(
        parsed_url.hostname,
        parsed_url.port,
        timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS,
    )
    try:
        connection.request(
            "GET",
            "/health",
            headers={"X-Request-ID": "actor-validation-liveness-health-request"},
        )
        response = connection.getresponse()
        response.read()
        return response.status
    finally:
        connection.close()


def _deep_validation_cpu_seconds(state: BaseModel) -> float:
    """Loop-thread CPU time of one whole-state deep validation of ``state``."""

    samples: list[float] = []
    for _ in range(_DEEP_VALIDATION_SAMPLES):
        started = time.thread_time()
        type(state).model_validate(state.model_dump())
        samples.append(time.thread_time() - started)
    return statistics.median(samples)


@dataclass
class _LoopTurnProbe:
    """The longest loop-thread CPU run between two turns of the served loop.

    Thread CPU time leaves out the time the host spends running other
    processes, so it follows the work the loop does without yielding rather
    than the load around it.
    """

    stopped: bool = False
    longest_turn_cpu_seconds: float = 0.0

    async def run(self) -> None:
        while not self.stopped:
            started = time.thread_time()
            await checkpoint()
            self.longest_turn_cpu_seconds = max(
                self.longest_turn_cpu_seconds,
                time.thread_time() - started,
            )


def _warm_http_client(client: httpx.Client) -> None:
    response = client.get(
        "/health",
        headers={"X-Request-ID": "actor-validation-liveness-health-warmup"},
    )
    if response.status_code != 200:
        raise RuntimeError(
            "test_host_event_loop_liveness._warm_http_client: "
            f"health warmup failed; status={response.status_code} body={response.text!r}"
        )


async def _create_context(client: httpx.AsyncClient) -> ContextId:
    created = await client.post(
        "/api/v1/contexts",
        json={
            "instructions": "Populate one Context for Actor validation liveness",
            "spec": {"model_id": "fake-model", "mcp_servers": []},
        },
        headers={
            "Idempotency-Key": "actor-validation-liveness-create",
            "X-Request-ID": "actor-validation-liveness-create-request",
        },
    )
    if created.status_code != 200:
        raise RuntimeError(
            "test_host_event_loop_liveness._create_context_and_run: "
            "Run creation failed; "
            f"status={created.status_code} body={created.text!r}"
        )
    return ContextId(created.json()["context_id"])


async def _populate_context(
    client: httpx.AsyncClient,
    context_id: ContextId,
    channel_id: str,
    *,
    first_index: int,
    count: int,
) -> MessageId:
    latest_message_id: MessageId | None = None
    for index in range(first_index, first_index + count):
        response = await client.post(
            f"/api/v1/contexts/{context_id}/channels/{channel_id}/messages",
            json={"message": f"liveness message {index}"},
            headers={
                "Idempotency-Key": f"actor-validation-liveness-message-{index}",
                "X-Request-ID": f"actor-validation-liveness-message-request-{index}",
            },
        )
        if response.status_code != 200:
            raise RuntimeError(
                "test_host_event_loop_liveness._populate_context: "
                "message creation failed; "
                f"index={index} context_id={context_id!r} channel_id={channel_id!r} "
                f"status={response.status_code} body={response.text!r}"
            )
        latest_message_id = MessageId(str(response.json()["message_id"]))
    if latest_message_id is None:
        raise RuntimeError(
            "test_host_event_loop_liveness._populate_context: "
            "population must commit at least one canonical message; "
            f"requested_count={count}"
        )
    return latest_message_id


async def _default_channel_id(
    client: httpx.AsyncClient,
    context_id: ContextId,
) -> str:
    response = await client.get(
        f"/api/v1/contexts/{context_id}/channels",
        headers={"X-Request-ID": "actor-validation-liveness-channel-list"},
    )
    if response.status_code != 200:
        raise RuntimeError(
            "test_host_event_loop_liveness._default_channel_id: "
            "channel listing failed; "
            f"context_id={context_id!r} status={response.status_code} body={response.text!r}"
        )
    channels = response.json()
    default = next((channel for channel in channels if channel["is_default"]), None)
    if default is None:
        raise RuntimeError(
            "test_host_event_loop_liveness._default_channel_id: "
            f"Context has no default communication channel; context_id={context_id!r}"
        )
    return str(default["channel_id"])


@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.performance
async def test_populated_actor_command_does_not_block_served_host_liveness(
    tmp_path: Path,
) -> None:
    app = create_test_http_app(tmp_path / "instance")
    async with app.router.lifespan_context(app):
        runtime = _runtime_of(app)
        async with serve_http_app(app) as base_url:
            async with served_app_client(base_url, token=http_app_token(app)) as client:
                context_id = await _create_context(client)
                channel_id = await _default_channel_id(client, context_id)
                populated_message_id = await _populate_context(
                    client,
                    context_id,
                    channel_id,
                    first_index=0,
                    count=_POPULATING_MESSAGE_COUNT,
                )
                seen_path = f"/api/v1/contexts/{context_id}/channels/{channel_id}/seen"
                # The first acknowledgement builds what every later one reuses;
                # the measured one acknowledges a newer Message on a warm path.
                warm_seen = await client.post(
                    seen_path,
                    json={"through_message_id": str(populated_message_id)},
                    headers={
                        "Idempotency-Key": "actor-validation-liveness-warm-seen",
                        "X-Request-ID": "actor-validation-liveness-warm-seen-request",
                    },
                )
                if warm_seen.status_code != 200:
                    raise RuntimeError(
                        "test_host_event_loop_liveness: warm seen request "
                        f"failed; status={warm_seen.status_code} "
                        f"body={warm_seen.text!r}"
                    )
                ratios: list[float] = []
                evidence: list[str] = []
                with httpx.Client(
                    base_url=base_url,
                    timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS,
                    headers={"Authorization": f"Bearer {http_app_token(app)}"},
                ) as seen_client:
                    await anyio.to_thread.run_sync(_warm_http_client, seen_client)
                    for ordinal in range(_PROBED_ACKNOWLEDGEMENTS):
                        latest_message_id = await _populate_context(
                            client,
                            context_id,
                            channel_id,
                            first_index=_POPULATING_MESSAGE_COUNT + ordinal,
                            count=1,
                        )
                        deep_validation_cpu_seconds = _deep_validation_cpu_seconds(
                            runtime.resident_state(context_id)
                        )
                        longest_turn_cpu_seconds = await _probed_acknowledgement(
                            base_url,
                            seen_client,
                            seen_path,
                            latest_message_id,
                            ordinal,
                        )
                        ratios.append(
                            longest_turn_cpu_seconds / deep_validation_cpu_seconds
                        )
                        evidence.append(
                            f"{longest_turn_cpu_seconds:.6f}/"
                            f"{deep_validation_cpu_seconds:.6f}"
                        )

                # A path that validates the whole state several times without
                # yielding costs that in every acknowledgement. A host spike
                # inflates one turn of one acknowledgement, so the median of
                # several is the loop's own behavior rather than the load's.
                with (
                    Path(__file__).resolve().parents[5]
                    / "tools/perdura_development/config/budgets.toml"
                ).open("rb") as stream:
                    limit = tomllib.load(stream)["actor_loop"][
                        "deep_validation_multiple"
                    ]
                median = statistics.median(ratios)
                print(
                    f"actor_loop median={median:.3f} limit={limit:.3f} samples={evidence}"
                )
                if median >= limit:
                    raise AssertionError(
                        "location=test_host_event_loop_liveness cause=a served "
                        "loop turn during the populated command typically cost "
                        "several whole-state deep validations "
                        f"context=longest_turn/deep_validation_cpu_seconds="
                        f"{evidence} "
                        f"monopolizing_multiple={limit}"
                    )


async def _probed_acknowledgement(
    base_url: str,
    seen_client: httpx.Client,
    seen_path: str,
    through_message_id: MessageId,
    ordinal: int,
) -> float:
    """One acknowledgement beside a health probe; the loop's longest CPU turn."""

    probe = _LoopTurnProbe()
    # A collector pause is not the command's work; keep it out of the turns
    # the probe attributes to the served loop.
    gc.disable()
    try:
        async with anyio.create_task_group() as task_group:
            task_group.start_soon(probe.run)
            with ThreadPoolExecutor(max_workers=2) as executor:
                seen_future = executor.submit(
                    _request_seen,
                    seen_client,
                    seen_path,
                    through_message_id,
                    ordinal,
                )
                health_future = executor.submit(_request_health, base_url)
                health_status_code = await anyio.to_thread.run_sync(
                    health_future.result,
                    abandon_on_cancel=False,
                )
                seen_response = await anyio.to_thread.run_sync(
                    seen_future.result,
                    abandon_on_cancel=False,
                )
            probe.stopped = True
    finally:
        gc.enable()
    if health_status_code != 200:
        raise AssertionError(
            "test_host_event_loop_liveness: health request "
            f"failed; status={health_status_code}"
        )
    if seen_response.status_code != 200:
        raise AssertionError(
            "test_host_event_loop_liveness: seen request "
            f"failed; status={seen_response.status_code} "
            f"body={seen_response.text!r}"
        )
    return probe.longest_turn_cpu_seconds


class _StartedNeverEndingStream:
    """A provider stream that starts, then stays silent until released.

    Released, it fails its next read as an upstream read timeout, so the
    attempt ends as a transport timeout only after the test lets it.
    """

    def __init__(self) -> None:
        self.started = anyio.Event()
        self.release = anyio.Event()
        self.closed = False

    async def stream_events(
        self,
        *,
        url: str,
        access_token: str,
        account_id: str | None,
        payload: dict[str, object],
        timeout: float,
        session_id: str | None,
    ) -> AsyncGenerator[CodexResponsesEvent]:
        del url, access_token, account_id, payload, timeout, session_id
        try:
            self.started.set()
            yield CodexResponsesEvent(
                event="response.output_text.delta",
                data={"delta": "pending"},
            )
            await self.release.wait()
            raise TimeoutError("released test stream: upstream read timed out")
        finally:
            self.closed = True


class _StaticTokenProvider:
    def resolve_credentials(
        self, model_config: ProviderModelConfig
    ) -> CodexCredentials:
        del model_config
        return CodexCredentials(access_token="test-token")


def _provider_config() -> ProviderInferenceConfig:
    return ProviderInferenceConfig(
        default_model_id="codex-test",
        seed=1,
        models={
            "codex-test": ProviderModelConfig(
                model_name="codex-test",
                provider="openai_codex_subscription",
                args={"transport": "http"},
                stream=True,
            )
        },
    )


@pytest.mark.anyio
async def test_pending_inference_does_not_block_live_host_http_requests(
    tmp_path: Path,
) -> None:
    app = create_test_http_app(tmp_path / "instance")
    stream = _StartedNeverEndingStream()
    inference = CodexSubscriptionService(
        _provider_config(),
        "codex-test",
        client=stream,
        credentials_provider=_StaticTokenProvider(),
    )
    inference_result: Result[ModelCompletion, ProviderError] | None = None

    async def run_inference() -> None:
        nonlocal inference_result
        inference_result = await inference.complete(
            [{"role": "user", "content": "wait for the provider"}],
            deadline=create_local_deadline(RUNTIME_OBSERVATION_BUDGET_SECONDS),
            stream_idle_timeout_seconds=RUNTIME_OBSERVATION_BUDGET_SECONDS,
            model_name=inference.model_name,
        )

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            base_url="http://perdura.test",
            transport=transport,
            headers={"Authorization": f"Bearer {http_app_token(app)}"},
        ) as client:
            async with anyio.create_task_group() as task_group:
                task_group.start_soon(run_inference)
                await stream.started.wait()

                responses: dict[str, httpx.Response] = {}
                inference_pending_at_response: dict[str, bool] = {}

                async def get_health() -> None:
                    responses["health"] = await client.get("/health")
                    inference_pending_at_response["health"] = (
                        inference_result is None and not stream.closed
                    )

                async def get_dashboard_snapshot() -> None:
                    responses["dashboard"] = await client.get("/ui-api/v1/workspaces")
                    inference_pending_at_response["dashboard"] = (
                        inference_result is None and not stream.closed
                    )

                # The provider stays pending until both probes have answered;
                # a loop the pending stream blocked could not answer them.
                async with anyio.create_task_group() as probes:
                    probes.start_soon(get_health)
                    probes.start_soon(get_dashboard_snapshot)
                stream.release.set()

            assert responses["health"].status_code == 200
            assert responses["dashboard"].status_code == 200
            assert inference_pending_at_response == {"health": True, "dashboard": True}

    assert inference_result is not None
    assert not is_successful(inference_result)
    assert inference_result.failure().code is ProviderErrorCode.TIMEOUT
    assert stream.closed is True


def _runtime_of(app: object) -> ContextHostRuntime:
    state = getattr(app, "state", None)
    server_state = getattr(state, SERVER_STATE_KEY, None)
    if not isinstance(server_state, HostServerState):
        raise AssertionError(
            "location=test_host_event_loop_liveness._runtime_of "
            "cause=the HTTP app has no live HostServerState "
            f"context=app={app!r} state_key={SERVER_STATE_KEY!r}"
        )
    runtime = server_state.services.runtime
    if not isinstance(runtime, ContextHostRuntime):
        raise AssertionError(f"expected native Context host runtime, got {runtime!r}")
    return runtime


async def _committed(
    runtime: ContextHostRuntime,
    context_id: ContextId,
) -> tuple[Message, ...]:
    page = await runtime.read_after(
        context_id,
        LogPosition(0),
        limit=_HISTORY_LIMIT,
    )
    return tuple(message for _position, _schema_version, message in page)


def _names(messages: Sequence[Message]) -> tuple[str, ...]:
    return tuple(str(message.meta.name) for message in messages)


async def _await_message(
    runtime: ContextHostRuntime,
    context_id: ContextId,
    expected_name: str,
) -> tuple[Message, ...]:
    subscription = runtime.subscribe(context_id)
    try:
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            while True:
                committed = await _committed(runtime, context_id)
                if expected_name in _names(committed):
                    return committed
                await subscription.receive()
    except TimeoutError as error:
        committed = await _committed(runtime, context_id)
        raise AssertionError(
            "location=test_host_event_loop_liveness._await_message "
            f"cause={expected_name!r} did not commit within "
            f"{RUNTIME_OBSERVATION_BUDGET_SECONDS}s "
            f"context=context_id={str(context_id)!r} committed={_names(committed)!r}"
        ) from error
    finally:
        await subscription.aclose()


@pytest.mark.anyio
async def test_step_commits_before_run_environment_provisioning_can_block(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The durable Step exists before first-attempt runtime construction starts."""

    runtime_holder: list[ContextHostRuntime] = []
    active_step_seen_at_provisioning: list[bool] = []
    observed_identity: list[tuple[ContextId, RunId]] = []

    async def _blocked_environment(
        self: TaskEnvironmentManager,
        *,
        context_id: ContextId,
        shared_dir: Path,
    ) -> None:
        del self, shared_dir
        if len(runtime_holder) != 1:
            raise AssertionError(
                "location=test_step_commits_before_run_environment_"
                "provisioning_can_block cause=the runtime observation owner was "
                f"not bound context=runtime_count={len(runtime_holder)}"
            )
        runtime = runtime_holder[0]
        running_contexts = []
        for candidate_id in runtime.context_ids():
            state = runtime.resident_state(candidate_id)
            running_contexts.extend(
                (candidate_id, state, run)
                for run in state.runs
                if run.phase is RunPhase.RUNNING
            )
        if len(running_contexts) != 1:
            raise AssertionError(
                "location=test_step_commits_before_run_environment_"
                "provisioning_can_block cause=the provisioning boundary did not "
                "observe exactly one running Run "
                f"context=running_contexts={running_contexts!r}"
            )
        observed_context_id, context_state, run = running_contexts[0]
        assert observed_context_id == context_id
        steps = context_state.steps_of(run.invocation.run_id)
        if len(steps) != 1:
            raise AssertionError(
                "location=test_step_commits_before_run_environment_"
                "provisioning_can_block cause=the provisioning boundary did not "
                "observe exactly one Step "
                f"context=step_count={len(steps)}"
            )
        active_step_seen_at_provisioning.append(steps[0].terminal is None)
        observed_identity.append((context_id, run.invocation.run_id))
        raise RuntimeError("controlled Run-environment provisioning failure")

    monkeypatch.setattr(TaskEnvironmentManager, "ensure", _blocked_environment)
    app = create_test_http_app(tmp_path / "instance")
    async with app.router.lifespan_context(app):
        runtime = _runtime_of(app)
        runtime_holder.append(runtime)
        async with Client.connect(
            "http://perdura.test",
            transport=httpx.ASGITransport(app=app),
            token=http_app_token(app),
        ) as client:
            started_result = await client.contexts.create(
                ContextCreateRequest(
                    instructions="format bibliography",
                    spec=ContextCreateSpec(model_id="fake-model", mcp_servers=()),
                ),
                idempotency_key=IdempotencyKey("run:step-before-runtime-provisioning"),
            )
            if not isinstance(started_result, Success):
                raise AssertionError(
                    "location=test_step_commits_before_run_environment_"
                    "provisioning_can_block cause=the public Run did not start "
                    f"context=result={started_result!r}"
                )
            run = started_result.unwrap()
            context_id = ContextId(run.context_id)
            terminal = await _await_message(runtime, context_id, str(RUN_FAILED))
            execution_id = runtime.resident_state(context_id).runs[0].invocation.run_id

    assert active_step_seen_at_provisioning == [True], (
        "location=test_step_commits_before_run_environment_provisioning_can_block "
        "cause=volatile Run-runtime activation started before canonical Step "
        "admission "
        f"context=active_step_seen={active_step_seen_at_provisioning!r} "
        f"committed={_names(terminal)!r} expected_active_step=True"
    )
    terminal_names = _names(terminal)
    assert terminal_names.count(str(RUN_STARTED)) == 1
    assert terminal_names.count(str(STEP_STARTED)) == 1
    assert terminal_names.count(str(STEP_EXIT_RECORDED)) == 1
    assert terminal_names.count(str(RUN_FAILED)) == 1
    assert observed_identity == [(context_id, execution_id)]


pytestmark = pytest.mark.contract_family("runtime.events")
