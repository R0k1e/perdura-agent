from __future__ import annotations

import time

import pytest
from perdura.primitive.text_redaction import (
    sanitize_diagnostic_text,
    secret_argument_replacements,
)


def test_a_plain_shell_env_value_is_not_force_redacted() -> None:
    replacements = secret_argument_replacements(
        {"command": ["printf", "$MODE"], "env": {"MODE": "production"}}
    )
    assert replacements == ()


def test_a_declared_shell_env_value_is_redacted() -> None:
    replacements = secret_argument_replacements(
        {
            "command": ["printf", "$API_KEY"],
            "env": {"ORDINARY_NAME": "sk-plaintext"},  # pragma: allowlist secret
        },
        ("env",),
    )
    assert replacements == (
        ("sk-plaintext", "<secret:agent-input>"),  # pragma: allowlist secret
    )


def test_every_value_under_secret_args_is_still_redacted() -> None:
    replacements = secret_argument_replacements(
        {"secret_args": {"anything": "opaque-plaintext"}}
    )
    assert replacements == (("opaque-plaintext", "<secret:agent-input>"),)


def test_an_opaque_secret_reference_under_a_plain_env_key_is_untouched() -> None:
    """The reference's own `name` is not a plaintext secret to redact.

    An OpaqueSecretRef shape ({"kind": ..., "name": ...}) never contributes
    its `name` field as a redaction target, with or without a container --
    this repository's shell layer resolves the reference and masks the
    resolved value separately; text_redaction operates on the raw
    tool-call arguments, before resolution.
    """

    replacements = secret_argument_replacements(
        {
            "env": {
                "TOKEN": {"kind": "opaque_secret_ref", "name": "my-token"},
            }
        }
    )
    assert replacements == ()


def test_ordinary_key_names_register_no_plaintext() -> None:
    assert secret_argument_replacements({"ticket_id": "7", "api_key": "plain"}) == ()


def test_a_declared_nested_path_redacts_only_what_it_covers() -> None:
    replacements = secret_argument_replacements(
        {"fields": {"token": "123:plain", "app_id": "cli_public"}},
        ("fields.token",),
    )
    assert replacements == (("123:plain", "<secret:agent-input>"),)


def test_a_wildcard_in_a_declared_path_covers_each_key_and_index() -> None:
    replacements = secret_argument_replacements(
        {
            "headers": {"Authorization": "Bearer plain-a"},
            "rows": [{"key": "plain-b"}, {"other": "ordinary"}],
        },
        ("headers.*", "rows.*.key"),
    )
    assert dict(replacements) == {
        "Bearer plain-a": "<secret:agent-input>",
        "plain-b": "<secret:agent-input>",
    }


@pytest.mark.parametrize(
    "sentence",
    [
        "Bearer token is missing",
        "the bearer of this message",
        "max_tokens: 5",
        "next page token: none",
        "password is wrong",
        "the secret of this room",
        "Bearer authentication-error",
        "https://example.test/items?error_code=404",
    ],
)
def test_sanitize_diagnostic_text_keeps_ordinary_sentences_identical(
    sentence: str,
) -> None:
    assert sanitize_diagnostic_text(sentence) == sentence


def test_sanitize_diagnostic_text_keeps_code_query_behavior_and_redacts_credentials() -> (
    None
):
    assert (
        sanitize_diagnostic_text("https://example.test/cb?code=404")
        == "https://example.test/cb?code=[REDACTED]"
    )
    assert (
        sanitize_diagnostic_text("Bearer 1234567890abcdef failed")
        == "Bearer [REDACTED] failed"
    )
    assert (
        sanitize_diagnostic_text("Bearer AbCdEfGhIjKlMnOp failed")
        == "Bearer [REDACTED] failed"
    )
    assert (
        sanitize_diagnostic_text("Authorization: Bearer short")
        == "Authorization: [REDACTED]"
    )
    assert (
        sanitize_diagnostic_text("app_secret=PDR_FSHU_7c4e1a9b:a/b+c=11")
        == "app_secret=[REDACTED]"
    )
    assert (
        sanitize_diagnostic_text(
            "https://api.telegram.org/bot99001122:PDR_TGRM_6b3d9f/getMe"
        )
        == "https://api.telegram.org/bot[REDACTED]/getMe"
    )
    assert (
        sanitize_diagnostic_text(
            "https://user:pass123@example.test/path"  # pragma: allowlist secret
        )
        == "https://user:[REDACTED]@example.test/path"
    )


@pytest.mark.parametrize(
    "unit",
    ["ab-", "a", "token", "bot", "http://a:", "bearer ", "?a="],
)
def test_sanitize_diagnostic_text_scales_linearly_on_hostile_inputs(unit: str) -> None:
    small_size = 250_000
    large_size = 1_000_000
    small_text = (unit * ((small_size // len(unit)) + 1))[:small_size]
    large_text = (unit * ((large_size // len(unit)) + 1))[:large_size]

    def _measure(text: str) -> float:
        best = float("inf")
        for _ in range(3):
            started = time.process_time()
            sanitize_diagnostic_text(text)
            best = min(best, time.process_time() - started)
        return best

    small_seconds = _measure(small_text)
    large_seconds = _measure(large_text)
    ratio = large_seconds / max(small_seconds, 1e-9)
    # 4x input scales ~4x in CPU time for linear patterns vs ~16x for quadratic ones.
    assert ratio < 10.0, (
        f"Non-linear scaling for {unit!r}: "
        f"N={small_seconds * 1000:.2f}ms, 4N={large_seconds * 1000:.2f}ms, "
        f"ratio={ratio:.2f}x"
    )


def test_a_credential_inside_a_quoted_command_output_is_masked() -> None:
    logged = "returncode=1 stdout='auth_token=dummy-token\\n' stderr=''"  # pragma: allowlist secret

    assert sanitize_diagnostic_text(logged) == (
        "returncode=1 stdout='auth_token=[REDACTED]' stderr=''"
    )
