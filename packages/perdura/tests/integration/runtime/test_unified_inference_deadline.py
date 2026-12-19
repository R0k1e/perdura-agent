"""Canonical decision deadlines and streaming idle/retry settlement through a Host."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from pathlib import Path

import anyio
import httpx
import pytest
import yaml
from helpers.http_app import create_test_http_app, http_app_token
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    StalledInferenceServer,
    configure_local_provider,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.execution.syscall import SyscallErrorCategory
from perdura.abi.notice.message import Message
from perdura.abi.notice.message_name import MessageName
from perdura.api.http.deps import SERVER_STATE_KEY, HostServerState
from perdura.infra.config.paths import instance_config_path
from perdura.infra.runtime.context_host import ContextHostRuntime
from perdura.kernel.execution.models import (
    ErrorCategory,
)
from perdura.kernel.run.messages import (
    STEP_EXIT_RECORDED,
    STEP_STARTED,
    StepExitRecorded,
)
from perdura.kernel.syscall.messages import (
    SYSCALL_FAILED,
    SYSCALL_REQUESTED,
    SyscallRequested,
)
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
                    "step_execution": {
                        # Nonstreaming decision and compute retain separate
                        # finite budgets; streaming uses the persisted idle
                        # and retry settings instead of a total clock.
                        "runtime_operation_timeout_seconds": (
                            _OPERATION_TIMEOUT_SECONDS
                        ),
                        "decision_phase_timeout_seconds": (_OPERATION_TIMEOUT_SECONDS),
                        "step_settlement_timeout_seconds": (
                            _SETTLEMENT_TIMEOUT_SECONDS
                        ),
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
@pytest.mark.parametrize("stream", (True, False))
async def test_pending_decision_records_the_in_force_total_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stream: bool
) -> None:
    store_root = tmp_path / "instance"
    _write_runtime_overlay(store_root)
    await _patch_retry_settings(
        store_root,
        stream_idle_timeout_seconds=_STREAM_IDLE_TIMEOUT_SECONDS,
        max_attempts=1,
        request_key="recorded-decision-deadline-retry-settings",
    )
    with StalledInferenceServer() as inference:
        await configure_local_provider(
            store_root, inference.port, monkeypatch, stream=stream
        )
        app = create_test_http_app(store_root)
        async with app.router.lifespan_context(app):
            runtime = _runtime_of(app)
            async with Client.connect(
                "http://perdura.test",
                transport=httpx.ASGITransport(app=app),
                token=http_app_token(app),
            ) as client:
                started = await client.contexts.create(
                    ContextCreateRequest(
                        instructions="wait for a provider completion",
                        spec=ContextCreateSpec(
                            model_id=SCRIPTED_MODEL_ID, mcp_servers=()
                        ),
                    ),
                    idempotency_key=IdempotencyKey("run:recorded-decision-deadline"),
                )
                assert isinstance(started, Success), started
                context_id = ContextId(started.unwrap().context_id)
                messages = await _await_committed_where(
                    runtime,
                    context_id,
                    expectation="the committed decision request",
                    reached=lambda messages: any(
                        isinstance(message.data, SyscallRequested)
                        and message.data.prompt is not None
                        for message in _named(messages, SYSCALL_REQUESTED)
                    ),
                )
                with anyio.fail_after(_OBSERVATION_TIMEOUT_SECONDS):
                    assert await anyio.to_thread.run_sync(
                        inference.request_started.wait, _OPERATION_TIMEOUT_SECONDS
                    )
                requested = next(
                    message.data
                    for message in _named(messages, SYSCALL_REQUESTED)
                    if isinstance(message.data, SyscallRequested)
                    and message.data.prompt is not None
                )
                operation = runtime.resident_state(context_id).operations.get(
                    requested.operation_id
                )
                assert operation is not None
                assert operation.outcome is None
                assert operation.deadline_at == requested.deadline_at
                if stream:
                    assert requested.deadline_at is None
                else:
                    assert requested.deadline_at is not None
                    assert (
                        0
                        < float(requested.deadline_at) - float(operation.requested_at)
                        <= _OPERATION_TIMEOUT_SECONDS
                    )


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

                await _await_committed_where(
                    runtime,
                    context_id,
                    expectation="step.started",
                    reached=lambda messages: bool(_named(messages, STEP_STARTED)),
                )
                run_id = runtime.resident_state(context_id).steps[0].run_id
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
                    expectation="the stalled model.infer operation and Step to settle",
                    reached=lambda messages: bool(
                        _named(messages, SYSCALL_FAILED)
                        and any(
                            isinstance(message.data, StepExitRecorded)
                            and message.data.run_id == run_id
                            and message.data.phase is RunPhase.FAILED
                            for message in _named(messages, STEP_EXIT_RECORDED)
                        )
                    ),
                )

    assert inference.request_count >= _RETRY_MAX_ATTEMPTS
    assert len(_named(terminal, SYSCALL_FAILED)) == 1
    step_exits = tuple(
        message.data
        for message in _named(terminal, STEP_EXIT_RECORDED)
        if isinstance(message.data, StepExitRecorded) and message.data.run_id == run_id
    )
    assert len(step_exits) == 1
    assert step_exits[0].phase is RunPhase.FAILED
    step_error = step_exits[0].terminal.error
    assert step_error is not None
    assert step_error.category is ErrorCategory.EXECUTION_FAILED
    assert [
        message.data.error.category for message in _named(terminal, SYSCALL_FAILED)
    ] == [SyscallErrorCategory.TIMEOUT]
    assert all(
        message.data.error.details.get("provider_code") == "timeout"
        for message in _named(terminal, SYSCALL_FAILED)
    )
    # The exhausted retry loop preserves the idle transport cause.
    assert all(
        message.data.error.details.get("timeout_owner") == "transport"
        for message in _named(terminal, SYSCALL_FAILED)
    )
    assert all(
        message.data.error.details.get("transport_phase") == "idle"
        for message in _named(terminal, SYSCALL_FAILED)
    )
    assert all(
        message.data.error.details.get("timeout_seconds")
        == _STREAM_IDLE_TIMEOUT_SECONDS
        for message in _named(terminal, SYSCALL_FAILED)
    )
    assert all(
        message.data.error.details.get("retry_attempts") == _RETRY_MAX_ATTEMPTS
        for message in _named(terminal, SYSCALL_FAILED)
    )


pytestmark = pytest.mark.contract_family("runtime.provider")
