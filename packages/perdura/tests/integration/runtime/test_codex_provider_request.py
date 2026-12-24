"""Codex complete/search request ownership through the public provider boundary."""

from __future__ import annotations

import hashlib
import json
import threading
from collections.abc import AsyncGenerator
from concurrent.futures import Future
from contextlib import asynccontextmanager
from pathlib import Path

import anyio
import httpx
import perdura.plugins.media_renderer as media_renderer
import pytest
from helpers.held_loop_clock import held_loop_clock
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from loguru import logger
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.plugin.provider import (
    PROMPT_SESSION_ID_KEY,
    LLMMessage,
    ProviderErrorCode,
    ProviderInferenceConfig,
    ProviderModelConfig,
)
from perdura.abi.plugin.provider_search import ProviderSearchRequest
from perdura.infra.runtime.inference.retry import RetryWrappedLLMService
from perdura.infra.runtime.sandbox.network_egress import host_configured_egress
from perdura.kernel.execution.profile_config import RetryConfig
from perdura.kernel.messaging.idempotency import derive_resource_id
from perdura.kernel.operation.deadline import create_local_deadline
from perdura.plugins.builtin.openai_codex_provider.search import (
    openai_codex_search,
    prepare_openai_codex_search_credentials,
    prepare_openai_codex_search_route,
)
from perdura.plugins.builtin.openai_codex_provider.service import (
    CodexResponsesClient,
    CodexResponsesEvent,
    CodexResponsesRequestRefused,
    CodexSubscriptionService,
    HttpxCodexResponsesClient,
)
from perdura.primitive.idempotency import IdempotencyKey
from reportlab.pdfgen import canvas
from returns.result import Failure, Success


class _Responses:
    def __init__(
        self,
        *,
        status: int = 0,
        code: str = "",
        truncated: bool = False,
        stream_failure: str = "",
    ):
        self.status = status
        self.code = code
        self.truncated = truncated
        self.stream_failure = stream_failure
        self.credentials: list[tuple[str, str | None]] = []

    async def stream_events(
        self,
        *,
        url: str,
        access_token: str,
        account_id: str | None,
        payload: dict[str, object],
        timeout: float | None,
        session_id: str | None,
    ) -> AsyncGenerator[CodexResponsesEvent]:
        del payload, timeout, session_id
        self.credentials.append((access_token, account_id))
        if self.status:
            raise CodexResponsesRequestRefused(
                status=self.status,
                url=url,
                body=json.dumps(
                    {"error": {"code": self.code, "message": "refused"}}
                ).encode(),
                retry_after=7,
            )
        yield CodexResponsesEvent(
            event="response.created",
            data={"response": {"usage": {"input_tokens": 23, "output_tokens": 4}}},
        )
        if self.truncated:
            return
        if self.stream_failure == "transport":
            raise httpx.ReadError("injected stream disconnect")
        if self.stream_failure == "timeout":
            raise httpx.ReadTimeout("injected idle timeout")
        if self.stream_failure == "echo":
            raise RuntimeError(
                f"injected transport failure token={access_token} account={account_id}"
            )
        yield CodexResponsesEvent(
            event="response.completed", data={"response": {"output_text": "ok"}}
        )


def _service(
    client: CodexResponsesClient, auth_file: Path, *, transport: str = "http"
) -> CodexSubscriptionService:
    return CodexSubscriptionService(
        ProviderInferenceConfig(
            default_model_id="codex",
            seed=0,
            models={
                "codex": ProviderModelConfig(
                    model_name="gpt-test",
                    provider="openai-codex",
                    args={"auth_file": str(auth_file), "transport": transport},
                )
            },
        ),
        "codex",
        client,
    )


async def _complete(
    service: CodexSubscriptionService, messages: list[LLMMessage] | None = None
):
    return await service.complete(
        messages or [{"role": "user", "content": "hello"}],
        deadline=create_local_deadline(RUNTIME_OBSERVATION_BUDGET_SECONDS),
        stream_idle_timeout_seconds=RUNTIME_OBSERVATION_BUDGET_SECONDS,
        model_name="codex",
    )


def _auth(path: Path, token: str = "token-one", account: str = "account-one") -> None:
    path.write_text(
        json.dumps({"tokens": {"access_token": token, "account_id": account}})
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("renewal", ["accepted", "unchanged", "absent", "rejected"])
async def test_codex_complete_resends_once_with_renewed_sign_in(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, renewal: str
) -> None:
    monkeypatch.delenv("CODEX_ACCESS_TOKEN", raising=False)
    auth_file = tmp_path / "auth.json"
    _auth(auth_file)
    requests: list[httpx.Request] = []

    async def send(
        client: httpx.AsyncClient, request: httpx.Request, **kwargs: object
    ) -> httpx.Response:
        del client, kwargs
        requests.append(request)
        if len(requests) == 1:
            clock.advance(3.0)
            if renewal in {"accepted", "rejected"}:
                _auth(auth_file, "token-two", "account-two")
            elif renewal == "absent":
                auth_file.unlink()
            else:
                _auth(auth_file, "token-one", "account-two")
        elif renewal == "accepted":
            event = {
                "type": "response.completed",
                "response": {
                    "output_text": "renewed",
                    "usage": {
                        "input_tokens": 23,
                        "output_tokens": 4,
                        "total_tokens": 27,
                    },
                },
            }
            return httpx.Response(
                200, text=f"data: {json.dumps(event)}\n\n", request=request
            )
        else:
            _auth(auth_file, "token-three", "account-three")
        return httpx.Response(
            401, json={"error": {"code": "token_expired"}}, request=request
        )

    monkeypatch.setattr(httpx.AsyncClient, "send", send)
    service = _service(HttpxCodexResponsesClient(host_configured_egress), auth_file)
    with held_loop_clock() as clock:
        result = await service.complete(
            [{"role": "user", "content": "hello"}],
            deadline=create_local_deadline(10),
            stream_idle_timeout_seconds=5,
            model_name="codex",
            request_kwargs={PROMPT_SESSION_ID_KEY: "test-session"},
        )
    if renewal == "accepted":
        assert isinstance(result, Success), result
        assert result.unwrap().content == "renewed"
        assert result.unwrap().usage.total_tokens == 27
        attempts = result.unwrap().prior_attempts
    else:
        assert isinstance(result, Failure)
        assert result.failure().code is ProviderErrorCode.AUTHENTICATION_FAILED
        assert result.failure().usage is None
        attempts = result.failure().prior_attempts
    expected = [("Bearer token-one", "account-one")]
    if renewal in {"accepted", "rejected"}:
        expected.append(("Bearer token-two", "account-two"))
    assert [
        (request.headers["Authorization"], request.headers["ChatGPT-Account-Id"])
        for request in requests
    ] == expected
    assert [attempt.code for attempt in attempts] == (
        [ProviderErrorCode.AUTHENTICATION_FAILED] if len(expected) == 2 else []
    )
    assert all(attempt.usage is None for attempt in attempts)
    assert all(request.url == requests[0].url for request in requests)
    assert all(request.content == requests[0].content for request in requests)
    assert all(request.headers["session_id"] == "test-session" for request in requests)
    # The read timeout is the deadline less the loop clock, and that difference
    # rounds with the clock's magnitude (10.000000000000057 on a long-running host).
    assert [
        request.extensions["timeout"]["read"] for request in requests
    ] == pytest.approx([10.0, 7.0] if len(expected) == 2 else [10.0])


@pytest.mark.asyncio
async def test_a_refusal_after_codex_stream_content_is_never_replayed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("CODEX_ACCESS_TOKEN", raising=False)
    auth_file = tmp_path / "auth.json"
    _auth(auth_file)

    class Client(_Responses):
        async def stream_events(
            self, **kwargs: object
        ) -> AsyncGenerator[CodexResponsesEvent]:
            async for event in super().stream_events(**kwargs):
                yield event
                yield CodexResponsesEvent(
                    event="response.output_text.delta", data={"delta": "partial"}
                )
                _auth(auth_file, "token-two", "account-two")
                raise CodexResponsesRequestRefused(
                    status=401, url=str(kwargs["url"]), body=b""
                )

    client = Client()
    result = await _complete(_service(client, auth_file))
    assert isinstance(result, Failure)
    assert result.failure().code is ProviderErrorCode.AUTHENTICATION_FAILED
    usage = result.failure().usage
    assert usage is not None
    assert usage.input_tokens == 23
    assert client.credentials == [("token-one", "account-one")]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "upstream_code", "expected"),
    [
        (401, "", ProviderErrorCode.AUTHENTICATION_FAILED),
        (403, "", ProviderErrorCode.AUTHENTICATION_FAILED),
        (400, "", ProviderErrorCode.INVALID_CONFIGURATION),
        (404, "", ProviderErrorCode.INVALID_CONFIGURATION),
        (422, "", ProviderErrorCode.INVALID_CONFIGURATION),
        (400, "context_length_exceeded", ProviderErrorCode.CONTEXT_OVERFLOW),
        (429, "", ProviderErrorCode.RATE_LIMITED),
        (500, "", ProviderErrorCode.UNAVAILABLE),
        (408, "", ProviderErrorCode.UNAVAILABLE),
    ],
)
async def test_codex_complete_classifies_http_refusal(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    status: int,
    upstream_code: str,
    expected: ProviderErrorCode,
) -> None:
    monkeypatch.delenv("CODEX_ACCESS_TOKEN", raising=False)
    auth_file = tmp_path / "auth.json"
    _auth(auth_file)
    result = await _complete(
        _service(_Responses(status=status, code=upstream_code), auth_file)
    )
    assert isinstance(result, Failure)
    assert result.failure().code == expected
    if status in {408, 429, 500}:
        assert result.failure().retry_after_seconds == 7


@pytest.mark.asyncio
@pytest.mark.parametrize("stream_failure", ["eof", "transport", "timeout"])
async def test_codex_complete_retains_usage_before_eof(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    stream_failure: str,
) -> None:
    monkeypatch.delenv("CODEX_ACCESS_TOKEN", raising=False)
    auth_file = tmp_path / "auth.json"
    _auth(auth_file)
    result = await _complete(
        _service(
            _Responses(
                truncated=stream_failure == "eof", stream_failure=stream_failure
            ),
            auth_file,
        )
    )
    assert isinstance(result, Failure)
    assert result.failure().usage is not None
    assert result.failure().usage.input_tokens == 23
    assert result.failure().usage.output_tokens == 4


@pytest.mark.asyncio
async def test_codex_complete_uses_one_login_snapshot_during_external_replacement(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("CODEX_ACCESS_TOKEN", raising=False)
    auth_file = tmp_path / "selected.json"
    _auth(auth_file)
    read_text = Path.read_text

    def replace_after_read(path: Path, *args: object, **kwargs: object) -> str:
        contents = read_text(path, *args, **kwargs)
        if path == auth_file:
            replacement = auth_file.with_name("replacement.json")
            _auth(replacement, "token-two", "account-two")
            replacement.replace(auth_file)
        return contents

    monkeypatch.setattr(Path, "read_text", replace_after_read)
    client = _Responses()
    assert isinstance(await _complete(_service(client, auth_file)), Success)
    assert client.credentials == [("token-one", "account-one")]


@pytest.mark.asyncio
@pytest.mark.parametrize("refuse_original", [False, True])
@pytest.mark.parametrize("prepared", [False, True])
async def test_codex_search_uses_selected_login_snapshot(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    refuse_original: bool,
    prepared: bool,
) -> None:
    monkeypatch.delenv("CODEX_ACCESS_TOKEN", raising=False)
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    _auth(tmp_path / "auth.json", "default-token", "default-account")
    auth_file = tmp_path / ("auth.json" if prepared else "selected.json")
    _auth(auth_file)
    requests: list[httpx.Request] = []
    read_text = Path.read_text

    def replace_after_read(path: Path, *args: object, **kwargs: object) -> str:
        contents = read_text(path, *args, **kwargs)
        if path == auth_file:
            replacement = auth_file.with_name("replacement.json")
            _auth(replacement, "token-two", "account-two")
            replacement.replace(auth_file)
        return contents

    monkeypatch.setattr(Path, "read_text", replace_after_read)

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if refuse_original:
            if len(requests) == 1:
                return httpx.Response(400)
            if len(requests) == 2:
                return httpx.Response(401)
        events = [
            {
                "type": "response.output_item.done",
                "item": {
                    "type": "web_search_call",
                    "action": {
                        "sources": [
                            {"title": "Result", "url": "https://example.test/result"}
                        ]
                    },
                },
            },
            {"type": "response.completed"},
        ]
        return httpx.Response(
            200, text="".join(f"data: {json.dumps(event)}\n\n" for event in events)
        )

    @asynccontextmanager
    async def client_context(*args: object, **kwargs: object):
        del args, kwargs
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            yield client

    monkeypatch.setattr(
        "perdura.plugins.builtin.openai_codex_provider.search.host_configured_client",
        client_context,
    )
    execute = openai_codex_search
    api_base = None
    if prepared:
        model = ProviderModelConfig(model_name="gpt-test", provider="openai-codex")
        materialized = await prepare_openai_codex_search_credentials(model)
        api_base = prepare_openai_codex_search_route(model).api_base
        execute = materialized.executor
    rows = await execute(
        ProviderSearchRequest(
            query="query",
            num_results=1,
            model="gpt-test",
            auth_file=None if prepared else auth_file,
            api_base=api_base,
            egress=host_configured_egress,
        )
    )
    assert rows[0].url == "https://example.test/result"
    original = ("Bearer token-one", "account-one")
    expected = (
        [original, original, ("Bearer token-two", "account-two")]
        if refuse_original
        else [original]
    )
    assert [
        (request.headers["Authorization"], request.headers["ChatGPT-Account-Id"])
        for request in requests
    ] == expected
    if refuse_original:
        assert requests[1].content == requests[2].content


@pytest.mark.asyncio
@pytest.mark.parametrize("preparation_outcome", ["success", "failure", "cancellation"])
async def test_codex_complete_prepares_media_off_loop_and_reuses_immutable_bytes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    preparation_outcome: str,
) -> None:
    monkeypatch.delenv("CODEX_ACCESS_TOKEN", raising=False)
    auth_file = tmp_path / "auth.json"
    _auth(auth_file)
    image = tmp_path / "image.png"
    content = b"immutable-image-wire-bytes"
    image.write_bytes(content)
    messages: list[LLMMessage] = [
        {
            "role": "user",
            "content": [
                {
                    "type": "media_ref",
                    "path": str(image),
                    "resource_id": str(
                        derive_resource_id(IdempotencyKey(f"provider-media:{image}"))
                    ),
                    "filename": image.name,
                    "source_path": str(image),
                    "media_type": "image/png",
                    "sha256": hashlib.sha256(content).hexdigest(),
                }
            ],
        }
    ]
    loop_thread = threading.get_ident()
    read_bytes = Path.read_bytes
    entered = anyio.Event()
    release = threading.Event()
    reads = 0
    admitted = 0
    competitors_admitted = anyio.Event()
    competitors_joined = anyio.Event()
    joined_count = 0
    join_lock = threading.Lock()
    owner_scope = anyio.CancelScope()

    class ObservedPreparation(Future):
        def result(self, timeout=None):
            nonlocal joined_count
            with join_lock:
                joined_count += 1
                all_joined = joined_count == 7
            if all_joined:
                anyio.from_thread.run_sync(competitors_joined.set)
            return super().result(timeout)

    def gated_read(path: Path) -> bytes:
        nonlocal reads
        if path == image:
            if threading.get_ident() == loop_thread:
                raise RuntimeError("media preparation blocked the event loop")
            reads += 1
            anyio.from_thread.run_sync(entered.set)
            if not release.wait(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                raise RuntimeError("media preparation release was not observed")
            if preparation_outcome == "failure" and reads == 1:
                raise RuntimeError("injected preparation failure")
        return read_bytes(path)

    monkeypatch.setattr(Path, "read_bytes", gated_read)
    monkeypatch.setattr(media_renderer, "Future", ObservedPreparation)
    service = _service(_Responses(), auth_file)
    outcomes = []

    async def invoke() -> None:
        nonlocal admitted
        admitted += 1
        if admitted == 8:
            competitors_admitted.set()
        outcome = await _complete(service, messages)
        outcomes.append(outcome)
        if isinstance(outcome, Failure):
            entered.set()

    async def invoke_owner() -> None:
        with owner_scope:
            await invoke()

    async with anyio.create_task_group() as tasks:
        tasks.start_soon(invoke_owner)
        await entered.wait()
        for _ in range(7):
            tasks.start_soon(invoke)
        await competitors_admitted.wait()
        try:
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await competitors_joined.wait()
            if preparation_outcome == "cancellation":
                owner_scope.cancel()
        finally:
            release.set()
    outcomes.append(await _complete(service, messages))
    failures = [outcome for outcome in outcomes if isinstance(outcome, Failure)]
    if preparation_outcome == "failure":
        assert len(failures) == 8
        assert all(not outcome.failure().provider_called for outcome in failures)
        assert len(outcomes) == 9
        assert isinstance(outcomes[-1], Success)
    else:
        assert len(failures) == 0
        assert len(outcomes) == (8 if preparation_outcome == "cancellation" else 9)
    assert reads == (2 if preparation_outcome == "failure" else 1)


pytestmark = pytest.mark.contract_family("runtime.provider")


@pytest.mark.asyncio
@pytest.mark.parametrize("local_failure", ["auth", "deadline", "configuration"])
async def test_codex_local_failure_does_not_invent_provider_call(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    local_failure: str,
) -> None:
    monkeypatch.delenv("CODEX_ACCESS_TOKEN", raising=False)
    auth_file = tmp_path / "auth.json"
    if local_failure != "auth":
        _auth(auth_file)
    client = _Responses()
    service = _service(
        client,
        auth_file,
        transport="removed" if local_failure == "configuration" else "http",
    )
    result = await service.complete(
        [{"role": "user", "content": "hello"}],
        deadline=LocalDeadline(anyio.current_time())
        if local_failure == "deadline"
        else create_local_deadline(RUNTIME_OBSERVATION_BUDGET_SECONDS),
        stream_idle_timeout_seconds=RUNTIME_OBSERVATION_BUDGET_SECONDS,
        model_name="codex",
    )
    assert isinstance(result, Failure)
    assert client.credentials == []
    assert result.failure().provider_called is False


@pytest.mark.asyncio
async def test_codex_transport_error_masks_carried_credentials_before_retry_logs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("CODEX_ACCESS_TOKEN", raising=False)
    auth_file = tmp_path / "auth.json"
    _auth(auth_file)
    provider = _service(_Responses(stream_failure="echo"), auth_file)
    service = RetryWrappedLLMService(
        provider, RetryConfig(max_attempts=2, wait_min=0, wait_max=0, wait_multiplier=0)
    )
    logs: list[str] = []
    sink = logger.add(logs.append, format="{message}")
    try:
        result = await service.complete(
            [{"role": "user", "content": "hello"}],
            deadline=create_local_deadline(RUNTIME_OBSERVATION_BUDGET_SECONDS),
            stream_idle_timeout_seconds=RUNTIME_OBSERVATION_BUDGET_SECONDS,
            model_name="codex",
        )
    finally:
        logger.remove(sink)
    assert isinstance(result, Failure)
    assert len(result.failure().prior_attempts) == 1
    credential_values_that_must_remain_private = ("token-one", "account-one")
    for credential in credential_values_that_must_remain_private:
        assert credential not in str(result)
        assert credential not in "\n".join(logs)


@pytest.mark.asyncio
async def test_codex_media_preparation_of_distinct_sources_progresses_independently(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("CODEX_ACCESS_TOKEN", raising=False)
    auth_file = tmp_path / "auth.json"
    _auth(auth_file)
    first = tmp_path / "first.png"
    second = tmp_path / "second.png"
    first.write_bytes(b"first immutable image")
    second.write_bytes(b"second immutable image")
    entered = anyio.Event()
    release = threading.Event()
    read_bytes = Path.read_bytes

    def read(path: Path) -> bytes:
        if path == first:
            anyio.from_thread.run_sync(entered.set)
            if not release.wait(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                raise RuntimeError("unrelated preparation could not progress")
        return read_bytes(path)

    def messages(path: Path) -> list[LLMMessage]:
        return [
            {
                "role": "user",
                "content": [
                    {
                        "type": "media_ref",
                        "path": str(path),
                        "source_path": str(path),
                        "resource_id": str(
                            derive_resource_id(IdempotencyKey(f"provider-media:{path}"))
                        ),
                        "media_type": "image/png",
                        "sha256": hashlib.sha256(read_bytes(path)).hexdigest(),
                    }
                ],
            }
        ]

    first_messages = messages(first)
    second_messages = messages(second)
    monkeypatch.setattr(Path, "read_bytes", read)
    service = _service(_Responses(), auth_file)
    outcomes = []

    async def invoke_first() -> None:
        outcomes.append(await _complete(service, first_messages))

    async with anyio.create_task_group() as tasks:
        tasks.start_soon(invoke_first)
        await entered.wait()
        try:
            outcomes.append(await _complete(service, second_messages))
        finally:
            release.set()
    assert all(isinstance(outcome, Success) for outcome in outcomes)


@pytest.mark.asyncio
async def test_codex_pdf_preparation_shares_failure_then_allows_retry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("CODEX_ACCESS_TOKEN", raising=False)
    auth_file = tmp_path / "auth.json"
    _auth(auth_file)
    workdir = tmp_path / "workdir"
    workdir.mkdir()
    pdf_path = workdir / "retained.pdf"
    document = canvas.Canvas(str(pdf_path))
    document.drawString(72, 700, "Retained provider presentation")
    document.save()
    messages: list[LLMMessage] = [
        {
            "role": "user",
            "content": [
                {
                    "type": "media_ref",
                    "path": str(pdf_path),
                    "resource_id": str(
                        derive_resource_id(IdempotencyKey(f"provider-media:{pdf_path}"))
                    ),
                    "filename": pdf_path.name,
                    "source_path": str(pdf_path),
                    "media_type": "application/pdf",
                    "sha256": hashlib.sha256(pdf_path.read_bytes()).hexdigest(),
                    "page_count": 1,
                }
            ],
        }
    ]
    started = anyio.Event()
    joined = threading.Event()
    pdf_document = media_renderer.pdfium.PdfDocument
    opens = 0
    fail_attempt = True

    class ObservedPreparation(Future):
        def result(self, timeout=None):
            joined.set()
            return super().result(timeout)

    def open_document(path: Path):
        nonlocal opens
        opens += 1
        if fail_attempt:
            anyio.from_thread.run_sync(started.set)
            joined.wait(RUNTIME_OBSERVATION_BUDGET_SECONDS)
            raise ValueError("injected PDF preparation failure")
        return pdf_document(path)

    monkeypatch.setattr(media_renderer, "Future", ObservedPreparation)
    monkeypatch.setattr(media_renderer.pdfium, "PdfDocument", open_document)
    service = _service(_Responses(), auth_file)
    outcomes = []

    async def invoke() -> None:
        outcomes.append(await _complete(service, messages))

    async with anyio.create_task_group() as tasks:
        tasks.start_soon(invoke)
        await started.wait()
        tasks.start_soon(invoke)
    assert all(isinstance(outcome, Failure) for outcome in outcomes)
    assert opens == 1
    fail_attempt = False
    assert isinstance(await _complete(service, messages), Success)
    assert isinstance(await _complete(service, messages), Success)
    assert opens == 2
