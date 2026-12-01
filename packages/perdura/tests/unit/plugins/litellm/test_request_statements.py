"""What the LiteLLM adapter states of a request: dropped parameters and refusals."""

from __future__ import annotations

import pytest
from perdura.abi.plugin.upstream_error import CREDENTIAL_MASK, UPSTREAM_ERROR_KEY
from perdura.plugins.builtin.litellm.credentials import litellm_request_credentials
from perdura.plugins.builtin.litellm.response_shape import provider_error_from_exception
from perdura.plugins.builtin.litellm.service import (
    DroppedParameterReports,
    unsupported_request_parameters,
)

_MODEL = "gpt-4o-mini"
_PROVIDER = "openai"


def test_a_parameter_the_model_does_not_accept_is_named() -> None:
    dropped = unsupported_request_parameters(
        _MODEL, _PROVIDER, ("temperature", "thinking", "not_a_litellm_parameter")
    )

    assert dropped == ("thinking",)


def test_a_model_litellm_cannot_describe_names_nothing() -> None:
    assert unsupported_request_parameters("some-model", "", ("thinking",)) == ()


def test_one_dropped_set_is_reported_once_per_model() -> None:
    reports = DroppedParameterReports()

    first = reports.report(_MODEL, ("thinking",))
    again = reports.report(_MODEL, ("thinking",))
    other_model = reports.report("gpt-4o", ("thinking",))
    nothing = reports.report(_MODEL, ())

    assert (first, again, other_model, nothing) == (True, False, True, False)


class _Refused(Exception):
    """A client exception carrying an upstream's status and parsed error body."""

    def __init__(self, message: str, body: dict[str, object]) -> None:
        super().__init__(message)
        self.status_code = 400
        self.body = body


def test_a_refused_request_states_the_upstream_error_with_the_key_masked() -> None:
    key = "sk-configured-0123456789"  # pragma: allowlist secret
    error = provider_error_from_exception(
        _Refused(
            f"BadRequestError: key {key} rejected",
            {"message": f"key {key} may not use 'reasoning'", "code": "bad_param"},
        ),
        model="gpt-4o-mini",
        provider="openai",
        location="LiteLLMService.complete",
        credentials=(key,),
    )

    assert error.context[UPSTREAM_ERROR_KEY] == {
        "message": f"key {CREDENTIAL_MASK} may not use 'reasoning'",
        "code": "bad_param",
        "status": 400,
    }


def test_a_failure_the_upstream_never_answered_states_no_upstream_error() -> None:
    error = provider_error_from_exception(
        TimeoutError("timed out"),
        model="gpt-4o-mini",
        provider="openai",
        location="LiteLLMService.complete",
        credentials=(),
    )

    assert error.context.get(UPSTREAM_ERROR_KEY) is None


@pytest.mark.parametrize(
    ("arguments", "carried"),
    [
        ({}, ("model-key",)),
        ({"temperature": 0.2, "max_tokens": 64, "stop": "END"}, ("model-key",)),
        (
            {"aws_secret_access_key": "aws-secret"},  # pragma: allowlist secret
            ("model-key", "aws-secret"),
        ),
        ({"azure_ad_token": "ad-token"}, ("model-key", "ad-token")),
        (
            {"extra_headers": {"x-api-key": "gateway-key", "X-Trace": "trace-1"}},
            ("model-key", "gateway-key"),
        ),
        (
            {"extra_headers": {"Authorization": "Bearer gateway-token"}},
            ("model-key", "Bearer gateway-token", "gateway-token"),
        ),
    ],
)
def test_a_request_states_what_it_authenticates_with(
    arguments: dict[str, object], carried: tuple[str, ...]
) -> None:
    assert litellm_request_credentials("model-key", arguments) == carried


def test_a_request_with_no_key_and_no_credential_argument_carries_none() -> None:
    assert litellm_request_credentials(None, {"temperature": 0.0}) == ()
