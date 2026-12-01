"""A Command fingerprint is the same RFC 8785 hash it always was.

Scenarios: LRH-EVERY-JSON-VALUE-FINGERPRINTS-AS-BEFORE,
LRH-A-STORED-FINGERPRINT-STILL-MATCHES.

The oracle is the canonicaliser every stored fingerprint was written with: the
JSON-mode dump of the projection, normalized to its JSON number domain, serialised by
`rfc8785.dumps`, hashed with SHA-256. Whatever serialises the dump now must
produce the same bytes for every JSON value a Command input can hold, and
fail where it failed.
"""

from __future__ import annotations

import hashlib
import json
import math
from typing import Annotated

import pytest
import rfc8785
from hypothesis import HealthCheck, example, given, settings
from hypothesis import strategies as st
from perdura.abi.notice.message import ExternalProtocolData, Message
from perdura.abi.notice.message_name import parse_message_name
from perdura.kernel.messaging.command import (
    ActorScope,
    Command,
    CommandDefinition,
    CommandDefinitionRegistry,
    CommandFingerprint,
    default_fingerprint_projector,
)
from perdura.primitive.identities import CommandId, CommandName
from pydantic import BaseModel, ConfigDict, JsonValue

_NAME = CommandName("demo.record")


class _Payload(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    value: Annotated[JsonValue, ExternalProtocolData(protocol="test.fingerprint.value")]


def _authorize(data: BaseModel, state: BaseModel) -> bool:
    del data, state
    return True


def _decide(data: BaseModel, state: BaseModel) -> tuple[Message, ...]:
    del data, state
    return ()


def _registry() -> CommandDefinitionRegistry:
    registry = CommandDefinitionRegistry()
    registry.register(
        CommandDefinition(
            name=_NAME,
            actor_scope=ActorScope.INSTANCE,
            input_model=_Payload,
            fingerprint_projector=default_fingerprint_projector(_Payload),
            authorizer=_authorize,
            decision=_decide,
            emitted_message_names=(parse_message_name("demo.recorded"),),
        )
    )
    registry.close()
    return registry


_REGISTRY = _registry()


def _command(value: JsonValue) -> Command:
    return Command(
        command_id=CommandId("command-1"),
        name=_NAME,
        data=_Payload(value=value),
    )


def _json_number_domain(value: JsonValue) -> JsonValue:
    """Use JSON's parser hooks as an independent numeric-domain oracle."""
    encoded = json.dumps(value, ensure_ascii=False)
    return json.loads(
        encoded,
        parse_int=lambda token: int(token) if abs(int(token)) <= 2**53 - 1 else token,
        parse_constant=lambda token: {
            "Infinity": "inf",
            "-Infinity": "-inf",
            "NaN": "nan",
        }[token],
    )


def _stored_fingerprint(command: Command) -> CommandFingerprint:
    """The fingerprint the registry wrote before this change."""

    canonical = rfc8785.dumps(
        {
            "name": command.name,
            "data": _json_number_domain(command.data.model_dump(mode="json")),
        }
    )
    return CommandFingerprint(hashlib.sha256(canonical).hexdigest())


# Written by the registry before this change: each case walks one branch the
# serialiser must reproduce exactly.
_RECORDED_FINGERPRINTS: tuple[tuple[str, JsonValue, str], ...] = (
    (
        "ascii text and safe integers",
        {"stdout": "total 42\nok", "exit_code": 0, "rows": [1, -2, None, True]},
        "2baae758296f08dc4abf0304562142e9ac52169b7013882c343a7c162b2b6a3f",  # pragma: allowlist secret
    ),
    (
        "escapes and non-ASCII text",
        {"text": 'h\u00e9llo \u2028 \x1f \x7f "q" \\ \n\t\b\f\r \U0001f600'},
        "1368f877f5fd1c5365f51b7d3044cec8c3a86539a373ce3e55e5ca2682473a2b",  # pragma: allowlist secret
    ),
    (
        "floats in every ECMAScript shape",
        [0.1, 1.0, -0.0, 1e21, 1e20, 1e-7, 1e-6, 123456789.125, 5e-324, -1.5e300],
        "eec059a12ccfca8c0ab9cff708c94ea4bc89018f3785ca06a8dfd7a4116a79f3",  # pragma: allowlist secret
    ),
    (
        "integers outside the safe range",
        [9007199254740991, -9007199254740991, 9007199254740992, 2**64, -(2**70)],
        "11f41af4761d7747438ae75a125adedbbeac99aa9cb21d47cdd374964dcf72f8",  # pragma: allowlist secret
    ),
    (
        "non-finite floats",
        {"values": [math.inf, -math.inf, math.nan]},
        "0fe8f4e8673f3eb4fc650038febdbc1ff5453951bd035b7b6d4b6184b96bd05e",  # pragma: allowlist secret
    ),
    (
        "keys ordered by UTF-16 code units",
        {"\ue000": 1, "\U0001f600": 2, "a": 3, "\uffff": 4, "\U00010000": 5},
        "b14a3afb914e201913902fcb07eaeafd18611be4bf8e77300359898e7a24998c",  # pragma: allowlist secret
    ),
)


@pytest.mark.parametrize(
    ("value", "recorded"),
    [(value, recorded) for _case, value, recorded in _RECORDED_FINGERPRINTS],
    ids=[case for case, _value, _recorded in _RECORDED_FINGERPRINTS],
)
def test_a_fingerprint_equals_the_one_recorded_before(
    value: JsonValue,
    recorded: str,
) -> None:
    command = _command(value)

    assert _REGISTRY.fingerprint(command) == recorded


_INTERESTING_CHARACTERS = st.sampled_from(
    [
        "a",
        "\u00e9",
        '"',
        "\\",
        "\x00",
        "\x1f",
        "\x7f",
        "\u2028",
        "\ud7ff",
        "\ud800",
        "\udfff",
        "\ue000",
        "\uffff",
        "\U00010000",
        "\U0001f600",
        "\U0010ffff",
        "0",
        "1",
        ".",
        "e",
        "-",
        ",",
        "\x01",
    ]
)
_TEXT = st.text(st.one_of(st.characters(), _INTERESTING_CHARACTERS), max_size=8)
_NUMBERS = st.one_of(
    st.integers(),
    st.integers(min_value=-(2**53) - 2, max_value=-(2**53) + 2),
    st.integers(min_value=2**53 - 2, max_value=2**53 + 2),
    st.floats(),
    st.sampled_from(
        [
            0.0,
            -0.0,
            1.0,
            -2.0,
            100.0,
            1e16,
            1e21,
            1e-5,
            1e-7,
            5e-324,
            1.7976931348623157e308,
        ]
    ),
)
_JSON_VALUES = st.recursive(
    st.one_of(st.none(), st.booleans(), _NUMBERS, _TEXT),
    lambda children: st.one_of(
        st.lists(children, max_size=4),
        st.dictionaries(_TEXT, children, max_size=4),
    ),
    max_leaves=24,
)


@settings(
    max_examples=500,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow],
)
@given(value=_JSON_VALUES)
@example(value="\ud800\udfff")
def test_every_json_value_fingerprints_as_it_did_before(value: JsonValue) -> None:
    command = _command(value)
    try:
        expected: CommandFingerprint | type[Exception] = _stored_fingerprint(command)
    except (ValueError, TypeError, RecursionError) as error:
        expected = type(error)

    if isinstance(expected, str):
        assert _REGISTRY.fingerprint(command) == expected
    else:
        with pytest.raises(expected):
            _REGISTRY.fingerprint(command)


# Values the native serialiser writes itself: no non-finite float, no lone
# surrogate, and no text that can make UTF-16 and code point key order differ.
_SERIALISED_NATIVELY = st.recursive(
    st.one_of(
        st.none(),
        st.booleans(),
        _NUMBERS.filter(lambda number: math.isfinite(number)),
        st.text(st.characters(max_codepoint=0xD7FF), max_size=8),
    ),
    lambda children: st.one_of(
        st.lists(children, max_size=5),
        st.dictionaries(
            st.text(st.characters(max_codepoint=0xD7FF), max_size=4),
            children,
            max_size=5,
        ),
    ),
    max_leaves=32,
)


@settings(
    max_examples=500,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow],
)
@given(value=_SERIALISED_NATIVELY)
def test_a_natively_serialised_value_fingerprints_as_it_did_before(
    value: JsonValue,
) -> None:
    command = _command(value)

    assert _REGISTRY.fingerprint(command) == _stored_fingerprint(command)
