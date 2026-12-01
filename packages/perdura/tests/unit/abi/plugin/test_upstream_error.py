"""The one statement of an upstream's error: fields and a credential mask."""

from __future__ import annotations

import pytest
from hypothesis import given
from hypothesis import strategies as st
from perdura.abi.plugin.upstream_error import (
    CREDENTIAL_MASK,
    error_body,
    upstream_error_text,
)

_KEY = "sk-configured-credential-0123456789"  # pragma: allowlist secret


def test_a_parsed_body_states_its_own_fields() -> None:
    body = {
        "message": "Unsupported parameter: 'reasoning'",
        "type": "invalid_request_error",
        "param": "reasoning",
        "code": "unsupported_parameter",
    }

    stated = upstream_error_text(
        body=body,
        text="ignored",
        error_type="BadRequestError",
        credentials=(),
        status=400,
    )

    assert stated.message == body["message"]
    assert (stated.code, stated.type, stated.param) == (
        body["code"],
        body["type"],
        body["param"],
    )
    assert stated.as_details() == {**body, "status": 400}


@pytest.mark.parametrize(
    ("body", "text", "expected"),
    [
        (None, "the response text", "the response text"),
        ({"message": ""}, "the response text", "the response text"),
        ({"code": 7}, "", "ReadTimeout"),
        (None, "   ", "ReadTimeout"),
    ],
)
def test_the_message_falls_back_to_the_text_and_then_the_type(
    body: dict[str, object] | None, text: str, expected: str
) -> None:
    stated = upstream_error_text(
        body=body, text=text, error_type="ReadTimeout", credentials=()
    )

    assert stated.message == expected


def test_a_long_message_is_the_masked_whole_text() -> None:
    whole = "x" * 50_000

    stated = upstream_error_text(
        body={"message": whole}, text="", error_type="E", credentials=()
    )

    assert stated.message == whole


@given(prefix=st.text(max_size=40), suffix=st.text(max_size=40))
def test_every_configured_credential_is_masked(prefix: str, suffix: str) -> None:
    echoed = f"{prefix}{_KEY}{suffix}"

    stated = upstream_error_text(
        body={"message": echoed, "param": _KEY},
        text="",
        error_type="E",
        credentials=(None, "", _KEY),
    )

    assert stated.message == f"{prefix}{CREDENTIAL_MASK}{suffix}".strip()
    assert stated.param == CREDENTIAL_MASK


@pytest.mark.parametrize(
    ("parsed", "expected"),
    [
        ({"error": {"message": "m", "code": "c"}}, {"message": "m", "code": "c"}),
        ({"error": "plain"}, {"message": "plain"}),
        ({"detail": "plain"}, {"message": "plain"}),
        ({"message": "top"}, {"message": "top"}),
        (["not", "an", "object"], None),
        ("text", None),
    ],
)
def test_the_error_object_of_a_decoded_body(
    parsed: object, expected: dict[str, object] | None
) -> None:
    assert error_body(parsed) == expected


pytestmark = pytest.mark.contract_family("plugin.abi")
