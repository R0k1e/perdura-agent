from __future__ import annotations

from perdura.primitive.text_redaction import secret_argument_replacements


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
