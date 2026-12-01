"""What the shared diagnosis redaction removes, and what it leaves intact."""

from __future__ import annotations

import json
import string

from hypothesis import given
from hypothesis import strategies as st
from perdura.infra.diagnostics.redaction import redact_text_value

_PLACEHOLDER = "<redacted:credential>"


def test_credential_field_is_redacted_in_every_value_quoting_it_can_carry() -> None:
    rendered = {
        '"api_key": "plain-value"': f'"api_key": "{_PLACEHOLDER}"',  # pragma: allowlist secret
        # A repr-rendered local arrives double-quoted around single quotes.
        '"api_key": "\'repr-value\'"': f'"api_key": "{_PLACEHOLDER}"',
        "token='shell-value'": f"token='{_PLACEHOLDER}'",
        "token=bare-value": f"token={_PLACEHOLDER}",
        '"session_id": "escaped\\"value"': f'"session_id": "{_PLACEHOLDER}"',
        # A bare literal under a quoted key: the placeholder is a string and
        # takes the delimiter the document quotes its keys with, so what
        # surrounds it still parses.
        '"token": null': f'"token": "{_PLACEHOLDER}"',
        '"token": 12345678': f'"token": "{_PLACEHOLDER}"',
        '"token": true': f'"token": "{_PLACEHOLDER}"',
        "'token': None": f"'token': '{_PLACEHOLDER}'",
        # Neither key nor value quoted: no structure to keep, no delimiter to
        # reuse.
        "TOKEN: bare-value": f"TOKEN: {_PLACEHOLDER}",
    }
    for source, expected in rendered.items():
        assert redact_text_value(source, ()) == expected, source


def test_redacting_a_repr_rendered_value_leaves_parsable_json() -> None:
    document = json.dumps(
        {
            "locals_snapshot": {
                "api_key": "'a-credential-an-agent-held'",
                "spins": "12345",
                "survey_marker": "'not-a-credential'",
            }
        },
        indent=2,
        sort_keys=True,
    )

    redacted = redact_text_value(document, ())

    assert json.loads(redacted) == {
        "locals_snapshot": {
            "api_key": _PLACEHOLDER,
            "spins": "12345",
            "survey_marker": "'not-a-credential'",
        }
    }


def test_credential_matching_does_not_begin_inside_an_identifier() -> None:
    source = json.dumps(
        {"output": r"browser_session=\"step-1\""},
        ensure_ascii=False,
    )

    redacted = redact_text_value(source, ())

    assert redacted == source
    assert json.loads(redacted) == {"output": r"browser_session=\"step-1\""}


def test_redacting_a_bare_literal_value_leaves_parsable_json() -> None:
    document = json.dumps(
        {
            "process": {
                "api_key": None,
                "attempt": 3,
                "session_id": 12345678,
                "token": True,
            }
        },
        indent=2,
        sort_keys=True,
    )

    redacted = redact_text_value(document, ())

    assert json.loads(redacted) == {
        "process": {
            "api_key": _PLACEHOLDER,
            "attempt": 3,
            "session_id": _PLACEHOLDER,
            "token": _PLACEHOLDER,
        }
    }


def test_a_bare_list_of_credentials_is_redacted_whole() -> None:
    """No key explains these members, so there is no structure worth keeping."""

    document = json.dumps(
        {
            "credential": ["realsecretvalue", "secondsecretvalue"],
            "keep": ["visible"],
        },
        indent=2,
        sort_keys=True,
    )

    redacted = redact_text_value(document, ())

    _value_to_redact_1 = "realsecretvalue"
    assert _value_to_redact_1 not in redacted
    _value_to_redact_2 = "secondsecretvalue"
    assert _value_to_redact_2 not in redacted
    assert json.loads(redacted) == {
        "credential": _PLACEHOLDER,
        "keep": ["visible"],
    }


def test_a_credential_section_keeps_its_shape_and_loses_its_secrets() -> None:
    """A section named after a credential is still evidence; only its values go."""

    document = json.dumps(
        {
            "keep": ["visible"],
            "session": {
                "other": "alsosensitive",
                "timeout": 30,
                "token": "thirdsecretvalue",
            },
        },
        indent=2,
        sort_keys=True,
    )

    redacted = redact_text_value(document, ())

    _value_to_redact_3 = "thirdsecretvalue"
    assert _value_to_redact_3 not in redacted
    _value_to_redact_4 = "alsosensitive"
    assert _value_to_redact_4 not in redacted
    assert json.loads(redacted) == {
        "keep": ["visible"],
        "session": {
            "other": _PLACEHOLDER,
            "timeout": 30,
            "token": _PLACEHOLDER,
        },
    }


def test_a_section_named_after_a_credential_holding_none_is_left_alone() -> None:
    """Nothing inside carries secret entropy, so the bundle keeps the whole section."""

    document = json.dumps(
        {
            "session": {"attempts": 3, "mode": "live", "timeout": 30},
        },
        indent=2,
        sort_keys=True,
    )

    assert redact_text_value(document, ()) == document


def test_a_secret_no_inner_key_explains_costs_the_whole_section() -> None:
    """Structure is kept only when it can be kept without leaving a secret behind."""

    document = json.dumps(
        {"session": {"timeout": 30, "credential": ["realsecretvalue"]}},
        sort_keys=True,
    )

    redacted = redact_text_value(document, ())

    _value_to_redact_5 = "realsecretvalue"
    assert _value_to_redact_5 not in redacted
    assert json.loads(redacted) == {"session": _PLACEHOLDER}


def test_a_credential_container_ends_at_its_own_closing_bracket() -> None:
    """Brackets and quotes inside a member punctuate that string, not the document."""

    document = json.dumps(
        {
            "after": ["visible"],
            "before": ["visible"],
            "credential": {"nested": ["bracket]inside", 'quote"inside']},
        },
        sort_keys=True,
    )

    redacted = redact_text_value(document, ())

    _value_to_redact_6 = "bracket]inside"
    assert _value_to_redact_6 not in redacted
    _value_to_redact_7 = 'quote"inside'
    assert _value_to_redact_7 not in redacted
    assert json.loads(redacted) == {
        "after": ["visible"],
        "before": ["visible"],
        "credential": _PLACEHOLDER,
    }


def test_an_unterminated_credential_container_takes_the_remainder_with_it() -> None:
    """Truncated text cannot be delimited, so nothing after the bracket survives."""

    truncated = '{"credential": ["realsecretvalue", "secondsecretvalue"'

    assert redact_text_value(truncated, ()) == f'{{"credential": "{_PLACEHOLDER}"'

    spliced = '{"credential": ["realsecretvalue"\nlog continues with secondsecretvalue'
    redacted_spliced = redact_text_value(spliced, ())

    _value_to_redact_8 = "realsecretvalue"
    assert _value_to_redact_8 not in redacted_spliced
    _value_to_redact_9 = "secondsecretvalue"
    assert _value_to_redact_9 not in redacted_spliced


@given(
    secret=st.text(
        alphabet=string.ascii_letters + string.digits,
        min_size=12,
        max_size=40,
    )
)
def test_no_member_of_a_credential_container_survives(secret: str) -> None:
    document = json.dumps({"credential": {"nested": [secret]}, "keep": "visible"})

    redacted = redact_text_value(document, ())

    assert secret not in redacted
    assert json.loads(redacted) == {"credential": _PLACEHOLDER, "keep": "visible"}


def test_a_key_that_only_resembles_a_credential_keeps_its_value() -> None:
    document = '{"marker": "keep-me", "attempt": 1, "reason": "SIGABRT"}'

    assert redact_text_value(document, ()) == document


def test_bare_credential_in_embedded_text_keeps_json_escape_pairs() -> None:
    document = json.dumps(
        {"content": 'refresh(session_id: str) -> {"session_id": str, "status": str}'}
    )
    redacted = redact_text_value(document, ())
    content = json.loads(redacted)["content"]
    assert "session_id: str" not in content
    assert _PLACEHOLDER in content
