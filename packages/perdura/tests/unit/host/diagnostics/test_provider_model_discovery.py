from __future__ import annotations

import json
import socket
import threading
from collections.abc import Callable, Iterator, Mapping
from contextlib import closing, contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import anyio
import pytest
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.plugin.provider import (
    ModelListSource,
    ProviderCapability,
    ProviderErrorCode,
    ProviderModelListRequest,
    ProviderModelListResult,
    ProviderModelOption,
    ReasoningEffort,
    WireProtocol,
)
from perdura.infra.runtime.config.provider_models import list_provider_models
from perdura.infra.runtime.sandbox.network_egress import host_configured_egress
from perdura.plugins.builtin.claude_code_provider import (
    model_discovery as claude_discovery,
)
from perdura.plugins.builtin.claude_code_provider.model_discovery import (
    list_claude_code_models,
    parse_models_payload,
)
from perdura.plugins.builtin.openai_codex_provider import (
    model_discovery as codex_discovery,
)
from perdura.plugins.builtin.openai_codex_provider.credentials import CodexCredentials
from perdura.plugins.builtin.openai_codex_provider.model_discovery import (
    list_codex_models,
    parse_codex_models_payload,
)


@contextmanager
def _serving(
    status_code: int,
    payload: object,
    *,
    observed_headers: dict[str, str] | None = None,
) -> Iterator[str]:
    """Answer every GET with `status_code`/`payload` on a loopback port.

    ``observed_headers`` receives the request headers as they arrived on the
    wire, keyed by their lower-cased names.
    """

    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if observed_headers is not None:
                observed_headers.update(
                    {name.lower(): value for name, value in self.headers.items()}
                )
            body = json.dumps(payload).encode("utf-8")
            self.send_response(status_code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:
            del format, args

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5.0)


@contextmanager
def _unbound_loopback_base_url() -> Iterator[str]:
    """A loopback address with nothing listening: connecting is refused at once."""
    with closing(socket.socket(socket.AF_INET, socket.SOCK_STREAM)) as probe:
        probe.bind(("127.0.0.1", 0))
        yield f"http://127.0.0.1:{probe.getsockname()[1]}"


def _registry_with_lister(provider: str, lister):
    return SimpleNamespace(
        resolve_provider_capability=lambda requested: (
            ProviderCapability(
                provider_name=requested,
                model_lister=lister,
                wire_protocol=WireProtocol.ANTHROPIC_MESSAGES,
            )
            if requested == provider
            else None
        )
    )


def _registry_without_lister(provider: str):
    return SimpleNamespace(
        resolve_provider_capability=lambda requested: (
            ProviderCapability(
                provider_name=requested,
                wire_protocol=WireProtocol.ANTHROPIC_MESSAGES,
            )
            if requested == provider
            else None
        )
    )


def test_parse_models_payload_extracts_models_and_effort_levels() -> None:
    payload = {
        "data": [
            {
                "id": "claude-opus-4-8",
                "display_name": "Claude Opus 4.8",
                "capabilities": {
                    "effort": {
                        "supported": True,
                        "low": {"supported": True},
                        "medium": {"supported": True},
                        "high": {"supported": True},
                        "xhigh": {"supported": True},
                        "max": {"supported": True},
                    }
                },
            },
            {
                "id": "claude-sonnet-4-6",
                "display_name": "Claude Sonnet 4.6",
                "capabilities": {
                    "effort": {
                        "supported": True,
                        "low": {"supported": True},
                        "medium": {"supported": True},
                        "high": {"supported": True},
                        "xhigh": {"supported": False},
                        "max": {"supported": True},
                    }
                },
            },
            {
                "id": "claude-haiku-4-5-20251001",
                "display_name": "Claude Haiku 4.5",
                "capabilities": {"effort": {"supported": False}},
            },
        ]
    }

    models = parse_models_payload(payload)

    by_name = {option.model_name: option for option in models}
    assert by_name["claude-opus-4-8"].supported_efforts == (
        ReasoningEffort.LOW,
        ReasoningEffort.MEDIUM,
        ReasoningEffort.HIGH,
        ReasoningEffort.XHIGH,
        ReasoningEffort.MAX,
    )
    assert by_name["claude-sonnet-4-6"].supported_efforts == (
        ReasoningEffort.LOW,
        ReasoningEffort.MEDIUM,
        ReasoningEffort.HIGH,
        ReasoningEffort.MAX,
    )
    assert by_name["claude-haiku-4-5-20251001"].supported_efforts == ()
    assert by_name["claude-opus-4-8"].display_name == "Claude Opus 4.8"


@pytest.mark.parametrize("model_id", [None, "", "   "])
def test_parse_models_payload_rejects_blank_or_missing_ids(
    model_id: object,
) -> None:
    with pytest.raises(ValueError, match=r"data\[\]\.id"):
        parse_models_payload({"data": [{"id": model_id}]})


@pytest.mark.parametrize("payload", [{}, {"data": "not-a-list"}])
def test_parse_models_payload_rejects_missing_or_malformed_data(
    payload: dict[str, object],
) -> None:
    with pytest.raises(ValueError, match=r"parse_models_payload\.data"):
        parse_models_payload(payload)


def test_claude_lister_reports_unavailable_when_token_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(claude_discovery, "resolve_claude_code_token", lambda: None)

    result = list_claude_code_models(
        host_configured_egress, ProviderModelListRequest(provider="claude-code")
    )

    assert result.source.value == ModelListSource.UNAVAILABLE.value
    assert result.error is not None
    assert result.error_code is ProviderErrorCode.INVALID_CONFIGURATION
    assert result.models == ()


def test_claude_lister_does_not_call_an_unreadable_sign_in_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def unreadable() -> str:
        raise OSError("the Keychain is locked")

    monkeypatch.setattr(claude_discovery, "resolve_claude_code_token", unreadable)

    result = list_claude_code_models(
        host_configured_egress, ProviderModelListRequest(provider="claude-code")
    )

    assert result.error_code is ProviderErrorCode.UNAVAILABLE
    assert "the Keychain is locked" in str(result.error)
    assert "claude login" not in str(result.error)


def test_claude_lister_reports_transport_failure_when_request_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(claude_discovery, "resolve_claude_code_token", lambda: "token")
    with _unbound_loopback_base_url() as base_url:
        monkeypatch.setattr(
            claude_discovery, "ANTHROPIC_MODELS_URL", f"{base_url}/v1/models"
        )
        result = list_claude_code_models(
            host_configured_egress, ProviderModelListRequest(provider="claude-code")
        )

    assert result.source.value == ModelListSource.UNAVAILABLE.value
    assert result.error_code is ProviderErrorCode.TRANSPORT_FAILED
    assert result.models == ()


def test_claude_lister_reports_unavailable_for_non_auth_http_status(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(claude_discovery, "resolve_claude_code_token", lambda: "token")

    with _serving(500, {}) as base_url:
        monkeypatch.setattr(
            claude_discovery, "ANTHROPIC_MODELS_URL", f"{base_url}/v1/models"
        )
        result = list_claude_code_models(
            host_configured_egress, ProviderModelListRequest(provider="claude-code")
        )

    assert result.source.value == ModelListSource.UNAVAILABLE.value
    assert result.error_code is ProviderErrorCode.UNAVAILABLE
    assert result.models == ()


def test_claude_lister_sends_cli_fingerprint_headers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured_headers: dict[str, str] = {}

    monkeypatch.setattr(claude_discovery, "resolve_claude_code_token", lambda: "token")

    with _serving(401, {}, observed_headers=captured_headers) as base_url:
        monkeypatch.setattr(
            claude_discovery, "ANTHROPIC_MODELS_URL", f"{base_url}/v1/models"
        )
        result = list_claude_code_models(
            host_configured_egress, ProviderModelListRequest(provider="claude-code")
        )

    assert captured_headers["x-app"] == "cli"
    assert result.source.value == ModelListSource.UNAVAILABLE.value
    assert result.models == ()
    assert result.error_code is ProviderErrorCode.AUTHENTICATION_FAILED


def test_parse_codex_models_payload_keeps_listed_api_models_with_efforts() -> None:
    payload = {
        "models": [
            {
                "slug": "gpt-5.5",
                "display_name": "GPT-5.5",
                "visibility": "list",
                "supported_in_api": True,
                "supported_reasoning_levels": [
                    {"effort": "low"},
                    {"effort": "medium"},
                    {"effort": "high"},
                    {"effort": "xhigh"},
                ],
            },
            {
                "slug": "gpt-5.3-codex-spark",
                "display_name": "Spark",
                "visibility": "list",
                "supported_in_api": False,
                "supported_reasoning_levels": [{"effort": "low"}],
            },
            {
                "slug": "codex-auto-review",
                "display_name": "Auto Review",
                "visibility": "hide",
                "supported_in_api": True,
                "supported_reasoning_levels": [{"effort": "low"}],
            },
        ]
    }

    models = parse_codex_models_payload(payload)

    assert [option.model_name for option in models] == ["gpt-5.5"]
    assert models[0].supported_efforts == (
        ReasoningEffort.LOW,
        ReasoningEffort.MEDIUM,
        ReasoningEffort.HIGH,
        ReasoningEffort.XHIGH,
    )


@pytest.mark.parametrize(
    ("parser", "payload", "location"),
    [
        (parse_models_payload, {"data": ["bad"]}, "parse_models_payload.data[0]"),
        (
            parse_codex_models_payload,
            {"models": ["bad"]},
            "parse_codex_models_payload.models[0]",
        ),
    ],
)
def test_model_discovery_parsers_reject_invalid_object_members(
    parser: Callable[
        [Mapping[str, object]],
        tuple[ProviderModelOption, ...],
    ],
    payload: dict[str, object],
    location: str,
) -> None:
    with pytest.raises(ValueError) as raised:
        parser(payload)
    assert location in str(raised.value)


def test_codex_lister_reports_unavailable_when_credentials_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _raise(auth_file: Path | None = None) -> CodexCredentials:
        del auth_file
        raise RuntimeError("no codex auth")

    monkeypatch.setattr(codex_discovery, "resolve_codex_credentials", _raise)

    result = list_codex_models(
        host_configured_egress, ProviderModelListRequest(provider="openai-codex")
    )

    assert result.source.value == ModelListSource.UNAVAILABLE.value
    assert result.error is not None
    assert result.error_code is ProviderErrorCode.INVALID_CONFIGURATION
    assert result.models == ()


def test_codex_lister_reports_authentication_failure_on_rejected_credential(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _serving(401, {}) as base_url:
        monkeypatch.setattr(
            codex_discovery,
            "resolve_codex_credentials",
            lambda auth_file: CodexCredentials(access_token="token"),
        )
        monkeypatch.setattr(
            codex_discovery, "resolve_codex_api_base", lambda _: base_url
        )
        result = list_codex_models(
            host_configured_egress, ProviderModelListRequest(provider="openai-codex")
        )

    assert result.source.value == ModelListSource.UNAVAILABLE.value
    assert result.error_code is ProviderErrorCode.AUTHENTICATION_FAILED
    assert result.models == ()


def test_codex_lister_reports_transport_failure_when_request_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _unbound_loopback_base_url() as base_url:
        monkeypatch.setattr(
            codex_discovery,
            "resolve_codex_credentials",
            lambda auth_file: CodexCredentials(access_token="token"),
        )
        monkeypatch.setattr(
            codex_discovery, "resolve_codex_api_base", lambda _: base_url
        )
        result = list_codex_models(
            host_configured_egress, ProviderModelListRequest(provider="openai-codex")
        )

    assert result.source.value == ModelListSource.UNAVAILABLE.value
    assert result.error_code is ProviderErrorCode.TRANSPORT_FAILED
    assert result.models == ()


@pytest.mark.anyio
async def test_list_provider_models_delegates_to_capability_lister() -> None:
    sentinel = ProviderModelListResult(
        models=(ProviderModelOption(model_name="x"),),
        source=ModelListSource.DYNAMIC,
    )
    registry = _registry_with_lister("claude-code", lambda _request: sentinel)

    result = await list_provider_models(
        "claude-code",
        resolve_capability=registry.resolve_provider_capability,
    )

    assert result is sentinel


@pytest.mark.anyio
async def test_list_provider_models_keeps_event_loop_schedulable() -> None:
    loop_progressed = threading.Event()
    lister_observed_progress = threading.Event()
    invocation_count = 0
    sentinel = ProviderModelListResult(
        models=(ProviderModelOption(model_name="x"),),
        source=ModelListSource.DYNAMIC,
    )

    def blocking_lister(_request: ProviderModelListRequest) -> ProviderModelListResult:
        nonlocal invocation_count
        invocation_count += 1
        if loop_progressed.wait(timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS):
            lister_observed_progress.set()
        return sentinel

    async def mark_loop_progress() -> None:
        await anyio.sleep(0)
        loop_progressed.set()

    registry = _registry_with_lister("claude-code", blocking_lister)
    async with anyio.create_task_group() as task_group:
        task_group.start_soon(mark_loop_progress)
        result = await list_provider_models(
            "claude-code",
            resolve_capability=registry.resolve_provider_capability,
        )

    assert result is sentinel
    assert lister_observed_progress.is_set()
    assert invocation_count == 1


@pytest.mark.anyio
async def test_list_provider_models_cancellation_does_not_abandon_lister() -> None:
    lister_started = threading.Event()
    release_lister = threading.Event()
    operation_finished = anyio.Event()
    cancel_scope = anyio.CancelScope()

    def blocking_lister(_request: ProviderModelListRequest) -> ProviderModelListResult:
        lister_started.set()
        if not release_lister.wait(timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS):
            raise TimeoutError("blocking_lister: release signal was not received")
        return ProviderModelListResult(source=ModelListSource.DYNAMIC)

    async def run_discovery() -> None:
        with cancel_scope:
            await list_provider_models(
                "claude-code",
                resolve_capability=_registry_with_lister(
                    "claude-code",
                    blocking_lister,
                ).resolve_provider_capability,
            )
        operation_finished.set()

    async with anyio.create_task_group() as task_group:
        task_group.start_soon(run_discovery)
        try:
            await anyio.to_thread.run_sync(lister_started.wait)
            cancel_scope.cancel()
            await anyio.sleep(0)
            assert not operation_finished.is_set()
        finally:
            release_lister.set()

    assert operation_finished.is_set()


@pytest.mark.anyio
async def test_list_provider_models_reports_unavailable_when_no_lister() -> None:
    registry = _registry_without_lister("custom")

    result = await list_provider_models(
        "custom",
        resolve_capability=registry.resolve_provider_capability,
    )

    assert result.source.value == ModelListSource.UNAVAILABLE.value
    assert result.models == ()


@pytest.mark.anyio
async def test_list_provider_models_reports_unavailable_for_unknown_or_auto() -> None:
    registry = _registry_with_lister("claude-code", lambda _request: None)

    for provider in ("", "auto", "unknown-provider"):
        result = await list_provider_models(
            provider,
            resolve_capability=registry.resolve_provider_capability,
        )
        assert result.source.value == ModelListSource.UNAVAILABLE.value
        assert result.models == ()


def test_provider_model_option_preserves_efforts_round_trip() -> None:
    option = ProviderModelOption(
        model_name="claude-opus-4-8",
        display_name="Claude Opus 4.8",
        supported_efforts=(ReasoningEffort.HIGH, ReasoningEffort.MAX),
    )

    restored = ProviderModelOption.model_validate(option.model_dump())

    assert restored == option


def test_codex_models_follow_the_backend_priority() -> None:
    def model(slug: str, priority: object) -> dict[str, object]:
        return {
            "slug": slug,
            "display_name": slug,
            "visibility": "list",
            "supported_in_api": True,
            "priority": priority,
        }

    payload = {
        "models": [
            model("gpt-6-astra", 2),
            model("gpt-unranked", None),
            model("gpt-6.1-sol", 1),
            model("gpt-6.1-terra", 3),
        ]
    }

    names = [option.model_name for option in parse_codex_models_payload(payload)]

    assert names == ["gpt-6.1-sol", "gpt-6-astra", "gpt-6.1-terra", "gpt-unranked"]
