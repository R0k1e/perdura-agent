"""Streaming idle and retry settlement of a stalled inference through a Host."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from pathlib import Path

import anyio
import httpx
import pytest
import yaml
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_app import create_test_http_app, http_app_token
from helpers.http_sdk_lane_app import open_lane_host
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    StalledInferenceServer,
    configure_local_provider,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.sandbox_killing_inference import write_runtime_overlay
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.notice.message import Message
from perdura.abi.notice.message_name import MessageName
from perdura.abi.plugin.provider_usage import ProviderErrorCode
from perdura.api.http.deps import SERVER_STATE_KEY, HostServerState
from perdura.infra.config.paths import instance_config_path
from perdura.infra.runtime.context_host import ContextHostRuntime
from perdura.kernel.context.code_run_definitions import (
    INFERENCE_REQUEST_RECORDED,
    InferenceRequestRecorded,
)
from perdura.kernel.context.code_run_state import InferencePhase
from perdura.kernel.context.inference_admission import (
    INFERENCE_TERMINATED,
    InferenceAdmitted,
    InferenceTerminated,
)
from perdura.kernel.messaging.definition_publication_names import INFERENCE_ADMITTED
from perdura.primitive.identities import ContextId, LogPosition
from perdura.sdk import Client, ContextCreateRequest, ContextCreateSpec, IdempotencyKey
from returns.result import Success

_HISTORY_LIMIT = 1024
# The nonstreaming decision budget also supplies a generous observation
# window for sandbox startup, provider preparation and the streamed retry test.
_OPERATION_TIMEOUT_SECONDS = 45.0
_SETTLEMENT_TIMEOUT_SECONDS = 5.0
# The settle after a deadline commits as fast as the machine allows, so the
# observation waits on the shared backstop rather than a margin past it.
_OBSERVATION_TIMEOUT_SECONDS = RUNTIME_OBSERVATION_BUDGET_SECONDS
# A stalled streaming attempt ends at the idle guardrail and yields to retries.
_STREAM_IDLE_TIMEOUT_SECONDS = 3.0
# A second stalled attempt proves that retries execute before the transport
# failure settles the operation.
_RETRY_MAX_ATTEMPTS = 2


async def _patch_retry_settings(
    store_root: Path,
    *,
    stream_idle_timeout_seconds: float,
    max_attempts: int,
    request_key: str,
) -> None:
    """Persist RetryConfig overrides through the Dashboard settings surface.

    `RetryConfig` is message-owned dynamic instance state
    (`FinalBootstrapConfig` explicitly excludes `retry` as a non-bootstrap
    authority), not part of the static `config.yml` overlay
    `_write_runtime_overlay` writes -- so it is set through the same pattern
    other durable instance settings use in tests: one short-lived app patches
    durable instance state before the app that runs the actual Task opens.
    """
    app = create_test_http_app(store_root)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            base_url="http://perdura.test",
            transport=httpx.ASGITransport(app=app),
            headers={"Authorization": f"Bearer {http_app_token(app)}"},
        ) as client:
            response = await client.patch(
                "/ui-api/v1/settings/instance",
                json={
                    "execution": {
                        "retry": {
                            "stream_idle_timeout_seconds": (
                                stream_idle_timeout_seconds
                            ),
                            "max_attempts": max_attempts,
                        }
                    }
                },
                headers={
                    "X-Request-ID": f"{request_key}-request",
                    "Idempotency-Key": f"{request_key}-key",
                },
            )
    if response.status_code != 200:
        raise ValueError(
            "test_unified_inference_deadline._patch_retry_settings: settings "
            f"patch was rejected; status={response.status_code} "
            f"store_root={store_root!s} body={response.text}"
        )


def _write_runtime_overlay(store_root: Path) -> None:
    store_root.mkdir(parents=True, exist_ok=True)
    instance_config_path(store_root).write_text(
        yaml.safe_dump(
            {
                "runtime": {
                    "execution": {
                        # Nonstreaming decision and compute retain separate
                        # finite budgets; streaming uses the persisted idle
                        # and retry settings instead of a total clock.
                        "runtime_operation_timeout_seconds": (
                            _OPERATION_TIMEOUT_SECONDS
                        ),
                        "decision_phase_timeout_seconds": (_OPERATION_TIMEOUT_SECONDS),
                        "settlement_timeout_seconds": (_SETTLEMENT_TIMEOUT_SECONDS),
                        "max_kernel_recovery_attempts": 0,
                    }
                }
            },
            sort_keys=True,
        ),
        encoding="utf-8",
    )


def _runtime_of(app: object) -> ContextHostRuntime:
    state = getattr(app, "state", None)
    server_state = getattr(state, SERVER_STATE_KEY, None)
    if not isinstance(server_state, HostServerState):
        raise AssertionError(
            "location=test_unified_inference_deadline._runtime_of "
            "cause=the test app has no HostServerState "
            f"context=state={state!r} key={SERVER_STATE_KEY!r}"
        )
    runtime = server_state.services.runtime
    if not isinstance(runtime, ContextHostRuntime):
        raise AssertionError(
            "test_unified_inference_deadline._runtime_of: expected native "
            f"ContextHostRuntime, got {runtime!r}"
        )
    return runtime


async def _committed(
    runtime: ContextHostRuntime, context_id: ContextId
) -> tuple[Message, ...]:
    page = await runtime.read_after(context_id, LogPosition(0), limit=_HISTORY_LIMIT)
    return tuple(message for _position, _schema_version, message in page)


def _named(messages: Sequence[Message], name: MessageName) -> tuple[Message, ...]:
    return tuple(message for message in messages if message.meta.name == name)


async def _await_committed_where(
    runtime: ContextHostRuntime,
    context_id: ContextId,
    *,
    expectation: str,
    reached: Callable[[tuple[Message, ...]], bool],
) -> tuple[Message, ...]:
    subscription = runtime.subscribe(context_id)
    try:
        with anyio.fail_after(_OBSERVATION_TIMEOUT_SECONDS):
            while True:
                messages = await _committed(runtime, context_id)
                if reached(messages):
                    return messages
                await subscription.receive()
    except TimeoutError as error:
        messages = await _committed(runtime, context_id)
        raise AssertionError(
            "location=test_unified_inference_deadline._await_committed_where "
            f"cause={expectation} context=context_id={str(context_id)!r} "
            f"messages={[str(message.meta.name) for message in messages]!r}"
        ) from error
    finally:
        await subscription.aclose()


async def _await_second_provider_attempt(
    inference: StalledInferenceServer,
    *,
    timeout_seconds: float,
) -> None:
    """Block until the retry loop has opened a second provider request.

    Proves the retry loop actually consumed a second attempt -- rather than
    only recording that one was theoretically available -- before the
    operation reaches its final terminal fact (STALLED-INFER-005).
    """
    try:
        with anyio.fail_after(timeout_seconds):
            while inference.request_count < _RETRY_MAX_ATTEMPTS:
                await anyio.sleep(0.05)
    except TimeoutError as error:
        raise AssertionError(
            "location=test_unified_inference_deadline._await_second_provider_attempt "
            "cause=the idle guardrail never yielded the retry loop's turn back "
            f"context=request_count={inference.request_count} "
            f"expected={_RETRY_MAX_ATTEMPTS}"
        ) from error


@pytest.mark.anyio
async def test_healthy_stream_finishes_past_the_decision_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "instance"
    write_runtime_overlay(root, {"execution": {"decision_phase_timeout_seconds": 10.0}})
    with StalledInferenceServer(
        chunk_deltas=("one", "two", "three", "four", "five", "six"),
        chunk_interval_seconds=2.5,
        finish=True,
    ) as inference:
        await configure_local_provider(root, inference.port, monkeypatch, stream=True)
        async with open_lane_host(root) as host:
            started = await host.sdk.contexts.create(
                ContextCreateRequest(
                    instructions="Read the whole stream.",
                    spec=ContextCreateSpec(model_id=SCRIPTED_MODEL_ID, mcp_servers=()),
                ),
                idempotency_key=IdempotencyKey("healthy-stream"),
            )
            assert isinstance(started, Success), started
            state = await wait_for_context_state(
                host_server_state(host.app),
                context_id=started.unwrap().context_id,
                predicate=lambda state: bool(state.inference_facts)
                and state.active_inference is None,
                what="the streaming inference to settle",
            )
        assert state.latest_phase is RunPhase.SUCCEEDED, state.inference_facts
    assert inference.request_count == 1


@pytest.mark.anyio
async def test_stalled_provider_reaches_typed_operation_timeout_before_actor_reply_timeout(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stalled attempt yields to a real retry and records its transport failure."""

    store_root = tmp_path / "instance"
    _write_runtime_overlay(store_root)
    await _patch_retry_settings(
        store_root,
        stream_idle_timeout_seconds=_STREAM_IDLE_TIMEOUT_SECONDS,
        max_attempts=_RETRY_MAX_ATTEMPTS,
        request_key="unified-inference-deadline-retry-settings",
    )
    with StalledInferenceServer() as inference:
        await configure_local_provider(store_root, inference.port, monkeypatch)
        app = create_test_http_app(store_root)
        async with app.router.lifespan_context(app):
            runtime = _runtime_of(app)
            transport = httpx.ASGITransport(app=app)
            async with Client.connect(
                "http://perdura.test",
                transport=transport,
                token=http_app_token(app),
            ) as client:
                started = await client.contexts.create(
                    ContextCreateRequest(
                        instructions="run one inference against a provider that never terminates",
                        spec=ContextCreateSpec(
                            model_id=SCRIPTED_MODEL_ID, mcp_servers=()
                        ),
                    ),
                    idempotency_key=IdempotencyKey("run:unified-inference-deadline"),
                )
                assert isinstance(started, Success), started
                started_run = started.unwrap()
                context_id = ContextId(started_run.context_id)

                admitted = await _await_committed_where(
                    runtime,
                    context_id,
                    expectation="inference.admitted",
                    reached=lambda messages: bool(_named(messages, INFERENCE_ADMITTED)),
                )
                (first_admission,) = (
                    message.data
                    for message in _named(admitted, INFERENCE_ADMITTED)
                    if isinstance(message.data, InferenceAdmitted)
                )
                inference_id = first_admission.admission.origin.operation_id
                request_started = await anyio.to_thread.run_sync(
                    inference.request_started.wait,
                    _OPERATION_TIMEOUT_SECONDS,
                )
                if not request_started:
                    raise AssertionError(
                        "location=test_unified_inference_deadline."
                        "test_stalled_provider_reaches_typed_operation_timeout_"
                        "before_actor_reply_timeout cause=the provider request did "
                        "not start inside the operation window "
                        f"context=context_id={str(context_id)!r} "
                        f"timeout_seconds={_OPERATION_TIMEOUT_SECONDS!r}"
                    )

                # The idle guardrail must fail the first attempt, and the
                # retry loop must actually spend a second attempt against the
                # same stalled provider, before the operation settles.
                await _await_second_provider_attempt(
                    inference,
                    # product-budget: the operation deadline this test configures is the behaviour under test
                    timeout_seconds=_OPERATION_TIMEOUT_SECONDS,
                )

                terminal = await _await_committed_where(
                    runtime,
                    context_id,
                    expectation="the stalled inference to settle",
                    reached=lambda messages: any(
                        isinstance(message.data, InferenceTerminated)
                        and message.data.inference_id == inference_id
                        for message in _named(messages, INFERENCE_TERMINATED)
                    ),
                )

    assert inference.request_count >= _RETRY_MAX_ATTEMPTS
    (recorded,) = (
        message.data
        for message in _named(terminal, INFERENCE_REQUEST_RECORDED)
        if isinstance(message.data, InferenceRequestRecorded)
        and message.data.inference_origin.operation_id == inference_id
    )
    # The request failed at the idle guardrail on every attempt the retry loop
    # spent, the failing one last.
    assert recorded.failure is ProviderErrorCode.TIMEOUT, recorded
    terminations = tuple(
        message.data
        for message in _named(terminal, INFERENCE_TERMINATED)
        if isinstance(message.data, InferenceTerminated)
        and message.data.inference_id == inference_id
    )
    assert len(terminations) == 1
    assert terminations[0].phase is InferencePhase.FAILED, terminations[0]
    failure = terminations[0].failure
    assert failure is not None
    assert failure.model_failure is not None, failure
    assert failure.model_failure.code is ProviderErrorCode.TIMEOUT
    assert failure.model_failure.attempts == _RETRY_MAX_ATTEMPTS
