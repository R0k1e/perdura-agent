"""Behavior tests for the macOS Keychain generic-password reader."""

from __future__ import annotations

import subprocess
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from perdura.abi.plugin.provider import (
    ProviderAuthReadiness,
    ProviderAuthSource,
    ProviderLoginStatus,
)
from perdura.plugins.builtin.claude_code_provider.auth_state import (
    claude_code_auth_state,
)
from perdura.plugins.builtin.claude_code_provider.credentials import (
    LOGIN_KEYCHAIN_PATH,
    default_claude_code_login_source,
    read_claude_cli_login_state,
    read_macos_keychain_password,
)
from perdura.plugins.builtin.claude_code_provider.factories import build_provider

_MODULE = "perdura.plugins.builtin.claude_code_provider.credentials"


@pytest.fixture
def login_keychain(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A home whose login Keychain file exists; its content is never read."""

    keychain = tmp_path / LOGIN_KEYCHAIN_PATH
    keychain.parent.mkdir(parents=True)
    keychain.write_bytes(b"")
    monkeypatch.setenv("HOME", str(tmp_path))
    return keychain


def _completed(returncode: int, stdout: str) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(
        args=["security"], returncode=returncode, stdout=stdout, stderr=""
    )


def test_returns_none_off_darwin_without_spawning() -> None:
    with (
        patch(f"{_MODULE}.sys.platform", "linux"),
        patch(f"{_MODULE}.subprocess.run"),
    ):
        result = read_macos_keychain_password("Claude Code-credentials")

    assert result is None


@pytest.mark.usefixtures("login_keychain")
def test_returns_stripped_value_on_darwin_hit() -> None:
    with (
        patch(f"{_MODULE}.sys.platform", "darwin"),
        patch(f"{_MODULE}.subprocess.run", return_value=_completed(0, "  secret\n")),
    ):
        result = read_macos_keychain_password("Claude Code-credentials")

    assert result == "secret"


def test_passes_service_account_and_the_login_keychain(login_keychain: Path) -> None:
    run = MagicMock(return_value=_completed(0, "v"))
    with (
        patch(f"{_MODULE}.sys.platform", "darwin"),
        patch(f"{_MODULE}.subprocess.run", run),
    ):
        read_macos_keychain_password("Codex Auth", account="cli|abc")

    command = run.call_args.args[0]
    assert command[:4] == ["security", "find-generic-password", "-s", "Codex Auth"]
    assert "-a" in command and command[command.index("-a") + 1] == "cli|abc"
    assert command[-2:] == ["-w", str(login_keychain)]


def test_a_home_without_a_login_keychain_spawns_no_lookup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    run = MagicMock(return_value=_completed(0, "v"))
    with (
        patch(f"{_MODULE}.sys.platform", "darwin"),
        patch(f"{_MODULE}.subprocess.run", run),
    ):
        assert read_macos_keychain_password("Claude Code-credentials") is None

    run.assert_not_called()


@pytest.mark.usefixtures("login_keychain")
def test_claude_login_reads_the_entry_the_cli_maintains_for_this_user() -> None:
    entries = {
        "unknown": '{"claudeAiOauth": {"accessToken": "stale"}}',
        "operator": '{"claudeAiOauth": {"accessToken": "current"}}',
    }

    def security(command: list[str], **_: object) -> subprocess.CompletedProcess[str]:
        account = command[command.index("-a") + 1] if "-a" in command else "unknown"
        return _completed(0, entries[account])

    with (
        patch(f"{_MODULE}.sys.platform", "darwin"),
        patch(f"{_MODULE}.getpass.getuser", return_value="operator"),
        patch(f"{_MODULE}._read_claude_credentials_file_token", return_value=None),
        patch(f"{_MODULE}.subprocess.run", side_effect=security),
    ):
        assert read_claude_cli_login_state() == "current"


@pytest.mark.parametrize(
    ("case_value_1", "case_value_2", "case_value_3"),
    [
        pytest.param("Missing Service", 44, "", id="returns_none_on_nonzero_exit"),
        pytest.param("Codex Auth", 0, "   \n", id="returns_none_on_empty_value"),
    ],
)
@pytest.mark.usefixtures("login_keychain")
def test_returns_none_on_nonzero_exit(
    case_value_1: str, case_value_2: int, case_value_3: str
) -> None:
    with (
        patch(f"{_MODULE}.sys.platform", "darwin"),
        patch(
            f"{_MODULE}.subprocess.run",
            return_value=_completed(case_value_2, case_value_3),
        ),
    ):
        assert read_macos_keychain_password(case_value_1) is None


@pytest.mark.usefixtures("login_keychain")
@pytest.mark.parametrize(
    ("answer", "cause"),
    [
        (subprocess.TimeoutExpired(cmd="security", timeout=5.0), "timed out"),
        (OSError("no security binary"), "no security binary"),
        (
            [
                subprocess.CompletedProcess(
                    [], 36, "", "User interaction is not allowed."
                )
            ]
            * 9,
            "User interaction is not allowed.",
        ),
    ],
    ids=["timeout", "no_program", "locked"],
)
def test_a_keychain_that_cannot_be_read_is_not_told_as_no_sign_in(
    monkeypatch: pytest.MonkeyPatch,
    answer: Exception | list[subprocess.CompletedProcess[str]],
    cause: str,
) -> None:
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN", raising=False)
    with (
        patch(f"{_MODULE}.sys.platform", "darwin"),
        patch(f"{_MODULE}._read_claude_credentials_file_token", return_value=None),
        patch(f"{_MODULE}.subprocess.run", side_effect=answer),
    ):
        state = claude_code_auth_state(None)
        probe = build_provider(MagicMock()).capabilities[0].auth_status_provider
        assert probe is not None
        status = probe().login_status

    assert state.readiness is ProviderAuthReadiness.UNKNOWN
    assert "Keychain" in str(state.message)
    assert cause in str(state.message)
    assert "claude login" not in str(state.message)
    assert status is ProviderLoginStatus.UNKNOWN


@pytest.mark.parametrize("in_keychain", [True, False])
def test_an_unreadable_sign_in_file_leaves_the_keychain_and_is_named(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, in_keychain: bool
) -> None:
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN", raising=False)
    unreadable = tmp_path / ".credentials.json"
    unreadable.symlink_to(unreadable)
    monkeypatch.setattr(f"{_MODULE}.CLAUDE_CREDENTIALS_PATH", unreadable)
    login = '{"claudeAiOauth": {"accessToken": "current"}}' if in_keychain else None
    with patch(f"{_MODULE}.read_macos_keychain_password", return_value=login):
        state = claude_code_auth_state(None)

    if in_keychain:
        assert state.readiness is ProviderAuthReadiness.READY
    else:
        assert state.readiness is ProviderAuthReadiness.UNKNOWN
        assert str(unreadable) in str(state.message)


# ── Default login source ────────────────────────────────────────────────────


def _credentials_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content: str | None
) -> None:
    path = tmp_path / ".credentials.json"
    if content is not None:
        path.write_text(content, encoding="utf-8")
    monkeypatch.setattr(f"{_MODULE}.CLAUDE_CREDENTIALS_PATH", path)


def test_a_credentials_file_with_a_token_is_the_default_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _credentials_file(tmp_path, monkeypatch, '{"claudeAiOauth": {"accessToken": "t"}}')

    with patch(f"{_MODULE}.sys.platform", "darwin"):
        assert default_claude_code_login_source() is ProviderAuthSource.FILE


@pytest.mark.parametrize(
    ("platform", "expected"),
    (("darwin", ProviderAuthSource.KEYCHAIN), ("linux", ProviderAuthSource.FILE)),
)
def test_without_a_token_in_the_file_the_source_is_where_the_cli_writes_it(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    platform: str,
    expected: ProviderAuthSource,
) -> None:
    _credentials_file(tmp_path, monkeypatch, None)

    with patch(f"{_MODULE}.sys.platform", platform):
        assert default_claude_code_login_source() is expected
