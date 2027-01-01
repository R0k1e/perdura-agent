"""Behavior tests for the shared provider credential + Claude Code fingerprint module."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest
from perdura.abi.plugin.provider import (
    ProviderAuthReadiness,
)
from perdura.plugins.builtin.claude_code_provider.auth_state import (
    claude_code_auth_state,
)
from perdura.plugins.builtin.claude_code_provider.credentials import (
    CLAUDE_CODE_IDENTITY,
    claude_code_fingerprint_headers,
    claude_code_system_blocks,
    read_claude_cli_login_state,
    read_claude_json_oauth_token,
    read_claude_oauth_token_from_file,
    resolve_claude_code_token,
)
from perdura.plugins.builtin.openai_codex_provider.auth_state import codex_auth_state
from perdura.plugins.builtin.openai_codex_provider.credentials import (
    read_codex_access_token_from_payload,
    read_codex_account_id_from_payload,
    read_codex_cli_login_state,
    resolve_codex_credentials,
)

_CREDS_MODULE = "perdura.plugins.builtin.claude_code_provider.credentials"
_CREDS_PATH_TARGET = f"{_CREDS_MODULE}.CLAUDE_CREDENTIALS_PATH"
_KEYCHAIN_TARGET = f"{_CREDS_MODULE}.read_macos_keychain_password"


# --- Claude Code identity / request fingerprint ---


def test_identity_is_the_exact_claude_code_string() -> None:
    assert CLAUDE_CODE_IDENTITY == (
        "You are Claude Code, Anthropic's official CLI for Claude."
    )


def test_system_blocks_lead_with_identity_then_real_system() -> None:
    assert claude_code_system_blocks("be concise") == [
        {"type": "text", "text": CLAUDE_CODE_IDENTITY},
        {"type": "text", "text": "be concise"},
    ]


def test_system_blocks_are_identity_only_when_empty() -> None:
    assert claude_code_system_blocks("   ") == [
        {"type": "text", "text": CLAUDE_CODE_IDENTITY}
    ]


def test_fingerprint_headers_carry_cli_user_agent_and_app() -> None:
    headers = claude_code_fingerprint_headers()
    assert headers["User-Agent"].startswith("claude-cli/")
    assert headers["x-app"] == "cli"


# --- Claude OAuth token reading ---


@pytest.mark.parametrize(
    ("case_value_1", "case_value_2", "case_value_3"),
    [
        pytest.param(
            "token.txt",
            " oauth-token \n",
            "oauth-token",
            id="read_claude_oauth_token_supports_raw_text",
        ),
        pytest.param(
            "token.json",
            '{"oauth_token": "oauth-json"}',
            "oauth-json",
            id="read_claude_oauth_token_supports_json_payload",
        ),
        pytest.param(
            ".credentials.json",
            '{"claudeAiOauth": {"accessToken": "cli-token", "refreshToken": "r"}}',
            "cli-token",
            id="explicit_auth_file_accepts_claude_cli_login_state",
        ),
    ],
)
def test_read_claude_oauth_token_supports_raw_text(
    tmp_path: Path, case_value_1: str, case_value_2: str, case_value_3: str
) -> None:
    auth_file = tmp_path / case_value_1
    auth_file.write_text(case_value_2, encoding="utf-8")
    assert read_claude_oauth_token_from_file(auth_file) == case_value_3


def test_read_claude_json_oauth_token_returns_none_when_missing() -> None:
    assert read_claude_json_oauth_token({}) is None


def test_login_state_reads_access_token_from_file(tmp_path: Path) -> None:
    creds_file = tmp_path / ".credentials.json"
    creds_file.write_text(
        '{"claudeAiOauth": {"accessToken": "cli-token", "refreshToken": "r"}}',
        encoding="utf-8",
    )
    with patch(_CREDS_PATH_TARGET, creds_file):
        assert read_claude_cli_login_state() == "cli-token"


def test_login_state_falls_back_to_keychain_when_no_file(tmp_path: Path) -> None:
    keychain_json = '{"claudeAiOauth": {"accessToken": "keychain-token"}}'
    with (
        patch(_CREDS_PATH_TARGET, tmp_path / "no-such-file.json"),
        patch(_KEYCHAIN_TARGET, return_value=keychain_json),
    ):
        assert read_claude_cli_login_state() == "keychain-token"


def test_login_state_prefers_file_over_keychain(tmp_path: Path) -> None:
    creds_file = tmp_path / ".credentials.json"
    creds_file.write_text(
        '{"claudeAiOauth": {"accessToken": "file-token"}}', encoding="utf-8"
    )
    with (
        patch(_CREDS_PATH_TARGET, creds_file),
        patch(_KEYCHAIN_TARGET, return_value="unused"),
    ):
        assert read_claude_cli_login_state() == "file-token"


def test_login_state_returns_none_when_file_and_keychain_absent(
    tmp_path: Path,
) -> None:
    with (
        patch(_CREDS_PATH_TARGET, tmp_path / "no-such-file.json"),
        patch(_KEYCHAIN_TARGET, return_value=None),
    ):
        assert read_claude_cli_login_state() is None


def test_login_state_returns_none_when_section_missing(tmp_path: Path) -> None:
    creds_file = tmp_path / ".credentials.json"
    creds_file.write_text('{"other": {}}', encoding="utf-8")
    with (
        patch(_CREDS_PATH_TARGET, creds_file),
        patch(_KEYCHAIN_TARGET, return_value=None),
    ):
        assert read_claude_cli_login_state() is None


# --- File present but unparsable still falls back to Keychain (regression:
# stale/placeholder credentials file shadows a valid Mac Keychain entry) ---


def test_login_state_falls_back_to_keychain_when_file_has_no_token(
    tmp_path: Path,
) -> None:
    creds_file = tmp_path / ".credentials.json"
    creds_file.write_text('{"other": {}}', encoding="utf-8")
    keychain_json = '{"claudeAiOauth": {"accessToken": "keychain-token"}}'
    with (
        patch(_CREDS_PATH_TARGET, creds_file),
        patch(_KEYCHAIN_TARGET, return_value=keychain_json),
    ):
        assert read_claude_cli_login_state() == "keychain-token"


# --- Probe chain == resolve chain (regression: Mac Keychain miss) ---


def test_auth_state_ready_from_keychain_when_no_auth_file(tmp_path: Path) -> None:
    keychain_json = '{"claudeAiOauth": {"accessToken": "keychain-token"}}'
    with (
        patch(_CREDS_PATH_TARGET, tmp_path / "no-such-file.json"),
        patch(_KEYCHAIN_TARGET, return_value=keychain_json),
        patch.dict("os.environ", {}, clear=False) as _env,
    ):
        _env.pop("CLAUDE_CODE_OAUTH_TOKEN", None)
        resolved = resolve_claude_code_token(None)
        probe = claude_code_auth_state(None)

    assert resolved == "keychain-token"
    assert probe.readiness is ProviderAuthReadiness.READY


def test_auth_state_missing_when_no_credential_anywhere(tmp_path: Path) -> None:
    with (
        patch(_CREDS_PATH_TARGET, tmp_path / "no-such-file.json"),
        patch(_KEYCHAIN_TARGET, return_value=None),
        patch.dict("os.environ", {}, clear=False) as _env,
    ):
        _env.pop("CLAUDE_CODE_OAUTH_TOKEN", None)
        probe = claude_code_auth_state(None)

    assert probe.readiness is ProviderAuthReadiness.MISSING
    assert probe.message is not None


# --- Codex access token / account id reading ---


def test_read_codex_access_token_reads_nested_tokens_object() -> None:
    assert (
        read_codex_access_token_from_payload({"tokens": {"access_token": " access "}})
        == "access"
    )


def test_read_codex_access_token_returns_none_for_invalid_payload() -> None:
    assert read_codex_access_token_from_payload({}) is None
    assert read_codex_access_token_from_payload({"tokens": "not-a-dict"}) is None
    assert (
        read_codex_access_token_from_payload({"tokens": {"access_token": ""}}) is None
    )


def test_read_codex_account_id_reads_nested_tokens_object() -> None:
    assert (
        read_codex_account_id_from_payload({"tokens": {"account_id": " acc-1 "}})
        == "acc-1"
    )


def test_read_codex_account_id_returns_none_when_absent() -> None:
    assert read_codex_account_id_from_payload({"tokens": {}}) is None
    assert read_codex_account_id_from_payload({}) is None


# --- Codex login-state discovery + probe (file mode, no Keychain) ---

_CODEX_AUTH_TARGET = (
    "perdura.plugins.builtin.openai_codex_provider.credentials.default_codex_auth_file"
)


def test_codex_login_state_reads_access_and_account_from_file(tmp_path: Path) -> None:
    auth_file = tmp_path / "auth.json"
    auth_file.write_text(
        '{"tokens": {"access_token": "cx-token", "account_id": "acct-9"}}',
        encoding="utf-8",
    )
    with patch(_CODEX_AUTH_TARGET, return_value=auth_file):
        assert read_codex_cli_login_state() == ("cx-token", "acct-9")


def test_codex_login_state_returns_none_pair_when_file_absent(tmp_path: Path) -> None:
    with patch(_CODEX_AUTH_TARGET, return_value=tmp_path / "no-such.json"):
        assert read_codex_cli_login_state() == (None, None)


def test_an_unreadable_codex_sign_in_is_not_told_as_absent(tmp_path: Path) -> None:
    auth_file = tmp_path / "auth.json"
    auth_file.symlink_to(auth_file)
    with (
        patch(_CODEX_AUTH_TARGET, return_value=auth_file),
        patch.dict("os.environ", {}, clear=False) as _env,
    ):
        _env.pop("CODEX_ACCESS_TOKEN", None)
        probe = codex_auth_state(None)

    assert probe.readiness is ProviderAuthReadiness.UNKNOWN
    assert str(auth_file) in str(probe.message)


def test_resolve_codex_credentials_reads_explicit_login_file(tmp_path: Path) -> None:
    auth_file = tmp_path / "auth.json"
    auth_file.write_text(
        '{"tokens": {"access_token": "cx-token", "account_id": "acct-9"}}',
        encoding="utf-8",
    )

    assert resolve_codex_credentials(auth_file).account_id == "acct-9"


def test_resolve_codex_credentials_refuses_unavailable_selected_login(
    tmp_path: Path,
) -> None:
    with pytest.raises(RuntimeError, match="auth file was not found"):
        resolve_codex_credentials(tmp_path / "no-such-auth.json")


def test_codex_auth_state_ready_when_file_has_token(tmp_path: Path) -> None:
    auth_file = tmp_path / "auth.json"
    auth_file.write_text('{"tokens": {"access_token": "cx"}}', encoding="utf-8")
    with (
        patch(_CODEX_AUTH_TARGET, return_value=auth_file),
        patch.dict("os.environ", {}, clear=False) as _env,
    ):
        _env.pop("CODEX_ACCESS_TOKEN", None)
        resolved = resolve_codex_credentials(None).access_token
        probe = codex_auth_state(None)

    assert resolved == "cx"
    assert probe.readiness is ProviderAuthReadiness.READY


def test_codex_auth_state_missing_when_no_credential(tmp_path: Path) -> None:
    with (
        patch(_CODEX_AUTH_TARGET, return_value=tmp_path / "no-such.json"),
        patch.dict("os.environ", {}, clear=False) as _env,
    ):
        _env.pop("CODEX_ACCESS_TOKEN", None)
        probe = codex_auth_state(None)

    assert probe.readiness is ProviderAuthReadiness.MISSING
    assert probe.message is not None
