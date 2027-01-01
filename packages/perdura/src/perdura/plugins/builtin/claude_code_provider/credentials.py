"""Claude Code credential resolution and Anthropic request fingerprint.

Single authority for reading Claude Code OAuth tokens from CLI login state /
auth files, plus the Claude Code identity fingerprint required for Anthropic to
treat OAuth requests as genuine Claude Code traffic. The helpers take no
ModelConfig dependency; the provider service layers its own model-config
auth-file override on top.

The fingerprint values are verified empirically: a bare OAuth request to the
Anthropic Messages API is soft-rate-limited to HTTP 429, and adding the
identity system block plus the claude-cli User-Agent / x-app headers clears it
to 200. The identity string must match exactly or the API returns HTTP 400.
"""

import getpass
import json
import os
import subprocess
import sys
import time
from collections.abc import Callable
from concurrent.futures import Future, wait
from dataclasses import dataclass
from pathlib import Path
from threading import Lock

from perdura.abi.plugin.provider import ProviderAuthSource
from perdura.abi.plugin.provider_search import (
    ANTHROPIC_MESSAGES_API_VERSION,
)

CLAUDE_CODE_OAUTH_TOKEN_ENV_VAR = "_".join(("CLAUDE", "CODE", "OAUTH", "TOKEN"))
_SECURITY_TIMEOUT_SECONDS = 5.0

# --- Anthropic API wire endpoints ---------------------------------------------

ANTHROPIC_MESSAGES_URL = "https://api.anthropic.com/v1/messages"
# The protocol's own version string, owned beside its result collector in
# perdura.abi.plugin.provider_search: both Anthropic routes send it, so it
# is not this provider's to define.
ANTHROPIC_API_VERSION = ANTHROPIC_MESSAGES_API_VERSION
ANTHROPIC_OAUTH_BETA = "oauth-2025-04-20"


# --- Claude Code identity / request fingerprint -------------------------------

# Must match exactly; a different or missing identity yields HTTP 400 "Error".
CLAUDE_CODE_IDENTITY = "You are Claude Code, Anthropic's official CLI for Claude."
# The released Claude Code version this provider presents, in the CLI's own
# User-Agent form. Anthropic refuses newer models to an older client (HTTP 400
# `claude_code_version_too_old`), so this tracks a current release.
CLAUDE_CODE_USER_AGENT = "claude-cli/2.1.317 (external, cli)"


def claude_code_fingerprint_headers() -> dict[str, str]:
    """Minimal verified header fingerprint that lets OAuth requests pass as Claude Code."""
    return {"User-Agent": CLAUDE_CODE_USER_AGENT, "x-app": "cli"}


def claude_code_system_blocks(system_text: str) -> list[dict[str, str]]:
    """Build Anthropic `system` blocks with the Claude Code identity block first.

    The Anthropic OAuth path validates that the first system text *block* is
    exactly the Claude Code identity. A plain identity-prefixed string is
    soft-rate-limited to HTTP 429 instead of accepted, so the identity must be
    its own leading block. Trailing blocks must not declare a different client
    identity.
    """
    blocks: list[dict[str, str]] = [{"type": "text", "text": CLAUDE_CODE_IDENTITY}]
    stripped = system_text.strip()
    if stripped:
        blocks.append({"type": "text", "text": stripped})
    return blocks


# --- Claude Code OAuth token --------------------------------------------------

CLAUDE_CREDENTIALS_PATH = Path("~/.claude/.credentials.json")

# macOS stores the Claude CLI login token in the login Keychain under this
# service name, keyed by the login user, instead of the credentials file used
# on Linux/Windows. Older CLI versions left entries under other accounts that
# are never refreshed, so the lookup names the account the CLI writes.
CLAUDE_KEYCHAIN_SERVICE = "Claude Code-credentials"
# The login Keychain file, relative to the process's home. The lookup names it
# rather than searching the user's keychain list, which macOS resolves from the
# account database and not from `HOME`: a process given another home, as every
# test process is, therefore has no Keychain to read.
LOGIN_KEYCHAIN_PATH = Path("Library/Keychains/login.keychain-db")
# What `security` ends with when the Keychain was read and lacks the item.
_KEYCHAIN_ITEM_NOT_FOUND = 44


def read_macos_keychain_password(
    service: str, account: str | None = None
) -> str | None:
    """Read one generic-password value from the macOS login Keychain.

    ``None`` is no such item; a Keychain that cannot be read is an ``OSError``.
    """
    if sys.platform != "darwin":
        return None
    keychain = Path.home() / LOGIN_KEYCHAIN_PATH
    if not keychain.is_file():
        return None
    command = ["security", "find-generic-password", "-s", service]
    if account is not None:
        command.extend(("-a", account))
    command.extend(("-w", str(keychain)))
    try:
        completed = subprocess.run(
            command,
            capture_output=True,
            text=True,
            timeout=_SECURITY_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise OSError(f"The macOS Keychain cannot be read: {error}") from error
    if completed.returncode == _KEYCHAIN_ITEM_NOT_FOUND:
        return None
    if completed.returncode != 0:
        raise OSError(
            f"The macOS Keychain cannot be read: {completed.stderr.strip()} "
            f"(security exit code {completed.returncode})"
        )
    value = completed.stdout.strip()
    return value or None


def read_claude_cli_keychain_text() -> str | None:
    """Read the Claude CLI login entry the CLI itself maintains."""
    return read_macos_keychain_password(
        CLAUDE_KEYCHAIN_SERVICE, account=getpass.getuser()
    )


def read_claude_json_oauth_token(payload: dict[str, object]) -> str | None:
    for key in ("oauth_token", "token", "claude_code_oauth_token"):
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    oauth_section = payload.get("claudeAiOauth")
    if not isinstance(oauth_section, dict):
        return None
    access_token = oauth_section.get("accessToken")
    if isinstance(access_token, str) and access_token.strip():
        return access_token.strip()
    return None


def read_claude_oauth_token_from_file(auth_file: Path) -> str:
    try:
        raw_text = auth_file.read_text(encoding="utf-8")
    except FileNotFoundError as exc:
        raise RuntimeError(
            "Claude Code auth file was not found: "
            f"path={auth_file}. Either create it with `claude setup-token` or "
            "remove args.auth_file to use the local Claude CLI login state."
        ) from exc
    stripped = raw_text.strip()
    if not stripped:
        raise RuntimeError(
            f"Claude Code auth file is empty: path={auth_file}. "
            "Use `claude setup-token` again."
        )
    if not stripped.startswith("{"):
        return stripped
    try:
        payload = json.loads(stripped)
    except json.JSONDecodeError as exc:
        raise RuntimeError(
            "Claude Code auth file is invalid JSON: "
            f"path={auth_file} line={exc.lineno} column={exc.colno}"
        ) from exc
    if not isinstance(payload, dict):
        raise RuntimeError(
            "Claude Code auth file must contain a JSON object or raw token text: "
            f"path={auth_file}"
        )
    token = read_claude_json_oauth_token(payload)
    if token is None:
        raise RuntimeError(
            "Claude Code auth file has no OAuth token: "
            f"path={auth_file}. Expected claudeAiOauth.accessToken, oauth_token, "
            "token, or claude_code_oauth_token."
        )
    return token


def _read_claude_json_text_oauth_token(raw_text: str) -> str | None:
    try:
        payload = json.loads(raw_text)
    except json.JSONDecodeError:
        return None
    if not isinstance(payload, dict):
        return None
    return read_claude_json_oauth_token(payload)


def _read_claude_credentials_file_token() -> str | None:
    """Read a token from the default Claude CLI credentials file, if present and parseable."""
    try:
        raw_text = CLAUDE_CREDENTIALS_PATH.expanduser().read_text(encoding="utf-8")
    except (FileNotFoundError, NotADirectoryError):
        return None
    return _read_claude_json_text_oauth_token(raw_text)


def default_claude_code_login_source() -> ProviderAuthSource:
    """Where the default Claude CLI login is read on this machine.

    The credentials file when it carries a token; otherwise on macOS the
    Keychain, where the CLI writes it. Elsewhere the credentials file.
    """
    if sys.platform != "darwin":
        return ProviderAuthSource.FILE
    try:
        in_file = _read_claude_credentials_file_token() is not None
    except OSError:
        in_file = False
    return ProviderAuthSource.FILE if in_file else ProviderAuthSource.KEYCHAIN


def read_claude_cli_login_state(
    *,
    keychain_token_reader: Callable[[], str | None] | None = None,
) -> str | None:
    """Auto-discover the OAuth access token from the Claude CLI login state.

    Tries the default credentials file (``~/.claude/.credentials.json``,
    covering Linux/Windows and SSH/CI) first; falls back to the macOS login
    Keychain whenever the file is absent, unreadable, or present without a
    recognizable token — matching macOS, where the CLI stores the token in
    the Keychain and this file never carries a usable token. Without a token
    there, an unreadable file is an ``OSError``, not a missing login.
    """
    unread: OSError | None = None
    try:
        token = _read_claude_credentials_file_token()
    except OSError as error:
        token, unread = None, error
    if token is None:
        token = (keychain_token_reader or _read_keychain_token)()
    if token is None and unread is not None:
        raise unread
    return token


def _read_keychain_token() -> str | None:
    keychain_text = read_claude_cli_keychain_text()
    if keychain_text is None:
        return None
    return _read_claude_json_text_oauth_token(keychain_text)


def resolve_claude_code_token(
    auth_file: Path | None = None,
    *,
    keychain_token_reader: Callable[[], str | None] | None = None,
) -> str | None:
    """Resolve a Claude Code OAuth token: env, then explicit auth file, then CLI login.

    ``auth_file`` is the operator-configured override; when set it is
    authoritative and a read failure raises (see ``read_claude_oauth_token_from_file``)
    rather than silently falling back to the CLI login state.
    """
    env_token = os.environ.get(CLAUDE_CODE_OAUTH_TOKEN_ENV_VAR, "").strip()
    if env_token:
        return env_token
    if auth_file is not None:
        return read_claude_oauth_token_from_file(auth_file)
    return read_claude_cli_login_state(keychain_token_reader=keychain_token_reader)


@dataclass(frozen=True)
class _KeychainSnapshot:
    token: str
    refresh_at: float


class ClaudeCodeCredentialResolver:
    """Plugin-owned, bounded Keychain snapshots shared by subscription requests.

    Resolution runs in a worker. Concurrent callers join one in-flight read,
    including its missing value or failure; a later independent call may retry.
    Environment and file inputs retain their per-request resolution semantics.
    """

    def __init__(self) -> None:
        self._lock = Lock()
        self._snapshot: _KeychainSnapshot | None = None
        self._flight: Future[str | None] | None = None
        self._flight_generation = 0
        self._generation = 0

    def resolve_access_token(self, auth_file: Path | None = None) -> str | None:
        return resolve_claude_code_token(
            auth_file, keychain_token_reader=self._current_keychain_token
        )

    def invalidate(self, rejected_token: str) -> None:
        with self._lock:
            self._generation += 1
            if self._snapshot is not None and self._snapshot.token == rejected_token:
                self._snapshot = None

    def _current_keychain_token(self) -> str | None:
        with self._lock:
            stale_flight = (
                self._flight if self._flight_generation != self._generation else None
            )
        if stale_flight is not None:
            # A pre-refusal read may already have captured the rejected token.
            # Let its owner finish before joining or starting a current read.
            wait((stale_flight,))
        return self._keychain_token()

    def _keychain_token(self) -> str | None:
        with self._lock:
            snapshot = self._snapshot
            if snapshot is not None and time.monotonic() < snapshot.refresh_at:
                return snapshot.token
            flight = self._flight
            owns_flight = flight is None
            if flight is None:
                flight = Future()
                self._flight = flight
                self._flight_generation = self._generation
            generation = self._generation
        if not owns_flight:
            return flight.result()
        try:
            raw = read_claude_cli_keychain_text()
            token = _read_claude_json_text_oauth_token(raw) if raw is not None else None
            lifetime = _keychain_snapshot_lifetime(raw)
            with self._lock:
                if generation == self._generation:
                    self._snapshot = (
                        _KeychainSnapshot(token, time.monotonic() + lifetime)
                        if token is not None
                        else None
                    )
                flight.set_result(token)
                self._flight = None
            return token
        except BaseException as exc:
            with self._lock:
                flight.set_exception(exc)
                self._flight = None
            raise


def _keychain_snapshot_lifetime(raw: str | None) -> float:
    lifetime = 60.0
    if raw is None:
        return lifetime
    try:
        payload = json.loads(raw)
    except ValueError:
        return lifetime
    if not isinstance(payload, dict):
        return lifetime
    oauth = payload.get("claudeAiOauth")
    if not isinstance(oauth, dict):
        return lifetime
    expires_at = oauth.get("expiresAt")
    if isinstance(expires_at, (int, float)) and not isinstance(expires_at, bool):
        lifetime = min(lifetime, max(0.0, expires_at / 1000.0 - time.time()))
    return lifetime


def claude_code_request_credentials(access_token: str) -> tuple[str, ...]:
    """What a Claude Code request carries that an Agent must never be shown.

    The one statement of it for this adapter: a Messages request, for
    inference or for search, authenticates with its bearer token and nothing
    else; its other headers are constants. Every error built for such a
    request masks exactly this.
    """

    return (access_token,)


__all__ = [
    "ANTHROPIC_API_VERSION",
    "ANTHROPIC_MESSAGES_URL",
    "ANTHROPIC_OAUTH_BETA",
    "CLAUDE_CODE_IDENTITY",
    "CLAUDE_CODE_OAUTH_TOKEN_ENV_VAR",
    "CLAUDE_CODE_USER_AGENT",
    "CLAUDE_CREDENTIALS_PATH",
    "CLAUDE_KEYCHAIN_SERVICE",
    "ClaudeCodeCredentialResolver",
    "claude_code_fingerprint_headers",
    "claude_code_request_credentials",
    "claude_code_system_blocks",
    "default_claude_code_login_source",
    "read_claude_cli_keychain_text",
    "read_claude_cli_login_state",
    "read_claude_json_oauth_token",
    "read_claude_oauth_token_from_file",
    "read_macos_keychain_password",
    "resolve_claude_code_token",
]
