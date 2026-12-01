"""A credential a request carried never reaches the Agent in an upstream's error.

Each adapter authenticates its request with something the operator never
shows the Agent: a subscription access token, an account id, a gateway header.
An upstream that echoes one in its error body must not hand it to the Agent
through the failure the runtime states. Each case here has a fake upstream
echo exactly what the request carried and reads what the Agent is told.
"""

from __future__ import annotations

import json
from collections.abc import AsyncGenerator, AsyncIterator
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from helpers.config_service import build_test_runtime_config
from perdura.abi.plugin.provider import ProviderError
from perdura.abi.plugin.upstream_error import CREDENTIAL_MASK, UPSTREAM_ERROR_KEY
from perdura.app.config.experiment import ExperimentConfig
from perdura.infra.runtime.execution.step_decision_provider import LiveStepInputProvider
from perdura.infra.runtime.inference.registry import project_provider_config
from perdura.kernel.execution.profile_config import ModelConfig
from perdura.kernel.operation.deadline import create_local_deadline
from perdura.plugins.builtin.claude_code_provider.credentials import (
    ANTHROPIC_MESSAGES_URL,
)
from perdura.plugins.builtin.claude_code_provider.service import (
    CLAUDE_CODE_PROVIDER,
    ClaudeCodeSubscriptionService,
)
from perdura.plugins.builtin.litellm.service import LiteLLMService
from perdura.plugins.builtin.openai_codex_provider.credentials import CodexCredentials
from perdura.plugins.builtin.openai_codex_provider.identity import OPENAI_CODEX_PROVIDER
from perdura.plugins.builtin.openai_codex_provider.service import (
    CodexResponsesEvent,
    CodexResponsesRequestRefused,
    CodexSubscriptionService,
)
from perdura.primitive.identities import SecretName
from perdura.primitive.secrets import EnvRef
from returns.result import Failure

# What each request carries and the Agent must never be shown.
_SUBSCRIPTION_TOKEN = (
    "sk-ant-oat01-subscription-token-0123456789"  # pragma: allowlist secret
)
_GATEWAY_HEADER_VALUE = (
    "Bearer gateway-credential-0123456789"  # pragma: allowlist secret
)
_MODEL_API_KEY = "sk-model-api-key-0123456789"  # pragma: allowlist secret


class _Token:
    def resolve_access_token(self, model_config: object) -> str:
        del model_config
        return _SUBSCRIPTION_TOKEN

    def resolve_credentials(self, model_config: object) -> CodexCredentials:
        del model_config
        return CodexCredentials(access_token=_SUBSCRIPTION_TOKEN)


def _config(provider: str, **model: object) -> ExperimentConfig:
    return ExperimentConfig(
        observation_window_ceiling=40,
        runtime=build_test_runtime_config(),
        default_model_id="m",
        models={
            "m": ModelConfig(
                provider=provider, model_name="model-x", stream=True, **model
            )
        },
    )


async def _told_to_the_agent(failure: ProviderError) -> tuple[str, dict[str, object]]:
    """The statement the Agent reads and the upstream error it quotes."""

    llm = SimpleNamespace(complete=AsyncMock(return_value=Failure(failure)))
    execution = SimpleNamespace(
        run=SimpleNamespace(
            driver=None,
            effective_model_id="m",
            invocation=SimpleNamespace(context_id="context", run_id="run"),
        ),
        step_id="step",
    )
    result = await LiveStepInputProvider(llm=llm).produce(
        execution, None, create_local_deadline(60)
    )
    stated = result.failure()
    details = stated.details
    assert isinstance(details, dict)
    upstream = details[UPSTREAM_ERROR_KEY]
    assert isinstance(upstream, dict)
    return stated.agent_sentence, upstream


def _holds_the_mask_and_not(
    carried: str, sentence: str, upstream: dict[str, object]
) -> None:
    shown_to_the_agent = sentence + json.dumps(upstream)
    assert CREDENTIAL_MASK in str(upstream["message"])
    assert CREDENTIAL_MASK in sentence
    assert carried not in shown_to_the_agent


class _ClaudeStream:
    def __init__(self, events: list[dict[str, object]]) -> None:
        self._events = events

    async def stream_events(
        self, *, access_token: str, payload: dict[str, object], timeout: float
    ) -> AsyncIterator[dict[str, object]]:
        del payload, timeout
        assert access_token == _SUBSCRIPTION_TOKEN
        for event in self._events:
            yield event


class _ClaudeRefusal:
    """Refuses as the real client does: the status and the body in the message."""

    def stream_events(
        self, *, access_token: str, payload: dict[str, object], timeout: float
    ) -> AsyncIterator[dict[str, object]]:
        del payload, timeout
        body = json.dumps(
            {
                "error": {
                    "type": "invalid_request_error",
                    "message": f"bad {access_token}",
                }
            }
        ).encode()
        request = httpx.Request("POST", ANTHROPIC_MESSAGES_URL)
        raise httpx.HTTPStatusError(
            f"Anthropic Messages API request failed: status=400 body={body[:2000]!r}",
            request=request,
            response=httpx.Response(400, request=request, content=body),
        )


async def _claude_failure(http_client: object) -> ProviderError:
    service = ClaudeCodeSubscriptionService(
        project_provider_config(_config(CLAUDE_CODE_PROVIDER), {}),
        "m",
        token_provider=_Token(),
        http_client=http_client,
    )
    result = await service.complete(
        [{"role": "user", "content": "hello"}],
        deadline=create_local_deadline(60.0),
        stream_idle_timeout_seconds=60.0,
        model_name=service.model_name,
        request_kwargs={},
    )
    assert isinstance(result, Failure)
    return result.failure()


@pytest.mark.asyncio
async def test_a_claude_code_stream_error_echoing_the_token_is_masked() -> None:
    failure = await _claude_failure(
        _ClaudeStream(
            [
                {
                    "type": "error",
                    "error": {
                        "type": "invalid_request_error",
                        "message": f"token {_SUBSCRIPTION_TOKEN} may not do this",
                    },
                }
            ]
        )
    )

    sentence, upstream = await _told_to_the_agent(failure)
    _holds_the_mask_and_not(_SUBSCRIPTION_TOKEN, sentence, upstream)


@pytest.mark.asyncio
async def test_a_claude_code_refusal_echoing_the_token_is_masked() -> None:
    failure = await _claude_failure(_ClaudeRefusal())

    sentence, upstream = await _told_to_the_agent(failure)
    assert upstream["status"] == 400
    _holds_the_mask_and_not(_SUBSCRIPTION_TOKEN, sentence, upstream)


class _CodexEvents:
    def __init__(self, events: list[CodexResponsesEvent]) -> None:
        self._events = events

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
        del url, account_id, payload, timeout, session_id
        assert access_token == _SUBSCRIPTION_TOKEN
        for event in self._events:
            yield event


class _CodexRefusal:
    """Refuses as the real client does, echoing the bearer token it was sent."""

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
        del account_id, payload, timeout, session_id
        body = json.dumps({"detail": f"token {access_token} is not valid here"})
        raise CodexResponsesRequestRefused(status=403, url=url, body=body.encode())
        yield  # pragma: no cover


async def _codex_failure(http_client: object) -> ProviderError:
    service = CodexSubscriptionService(
        project_provider_config(_config(OPENAI_CODEX_PROVIDER), {}),
        "m",
        http_client,
        _Token(),
    )
    result = await service.complete(
        [{"role": "user", "content": "hello"}],
        deadline=create_local_deadline(60.0),
        stream_idle_timeout_seconds=60.0,
        model_name=service.model_name,
        request_kwargs={},
    )
    assert isinstance(result, Failure)
    return result.failure()


@pytest.mark.asyncio
async def test_a_codex_error_event_echoing_the_token_is_masked() -> None:
    failure = await _codex_failure(
        _CodexEvents(
            [
                CodexResponsesEvent(
                    event="error",
                    data={
                        "error": {
                            "code": "invalid_request",
                            "message": f"token {_SUBSCRIPTION_TOKEN} was refused",
                        }
                    },
                )
            ]
        )
    )

    sentence, upstream = await _told_to_the_agent(failure)
    _holds_the_mask_and_not(_SUBSCRIPTION_TOKEN, sentence, upstream)


@pytest.mark.asyncio
async def test_a_codex_refusal_states_its_status_with_the_token_masked() -> None:
    failure = await _codex_failure(_CodexRefusal())

    sentence, upstream = await _told_to_the_agent(failure)
    assert upstream["status"] == 403
    _holds_the_mask_and_not(_SUBSCRIPTION_TOKEN, sentence, upstream)


class _Refused(Exception):
    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.status_code = 401
        self.body = {"message": message}


@pytest.mark.asyncio
async def test_a_litellm_refusal_echoing_a_configured_header_is_masked() -> None:
    service = LiteLLMService(
        project_provider_config(
            _config(
                "openai",
                api_key=EnvRef(env_name=SecretName("MODEL_API_KEY")),
                args={"extra_headers": {"Authorization": _GATEWAY_HEADER_VALUE}},
            ),
            {"MODEL_API_KEY": _MODEL_API_KEY},
        ),
        "m",
    )

    failure = await _failed_request(
        service,
        _Refused(f"gateway rejected '{_GATEWAY_HEADER_VALUE}' and {_MODEL_API_KEY}"),
    )

    sentence, upstream = await _told_to_the_agent(failure)
    _holds_the_mask_and_not(_GATEWAY_HEADER_VALUE, sentence, upstream)
    _holds_the_mask_and_not(_MODEL_API_KEY, sentence, upstream)
    # An upstream may quote the token without its scheme.
    bare = _GATEWAY_HEADER_VALUE.removeprefix("Bearer ")
    bare_failure = await _failed_request(service, _Refused(f"bad {bare}"))
    _holds_the_mask_and_not(bare, *(await _told_to_the_agent(bare_failure)))


pytestmark = pytest.mark.contract_family("runtime.execution")


async def _failed_request(service, error):
    """Return the public failure produced by a refusing SDK collaborator."""

    async def refuse(**arguments):
        raise error

    with patch("perdura.plugins.builtin.litellm.service.litellm.acompletion", refuse):
        result = await service.complete(
            [{"role": "user", "content": "probe"}],
            deadline=create_local_deadline(60.0),
            stream_idle_timeout_seconds=60.0,
            model_name=service.model_name,
        )
    return result.failure()
