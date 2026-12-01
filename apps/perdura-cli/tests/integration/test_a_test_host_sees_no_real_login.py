"""A Host a test launches never sees the developer's subscription logins.

A test process used to inherit the developer's home, so a Host it launched
read `~/.claude/.credentials.json`, the login Keychain and `~/.codex/auth.json`
and showed the developer's real Claude Code and Codex subscriptions as signed
in. The test process authority now gives every test process a home of its own.

The developer's home is stood in for by a temporary directory carrying planted
logins where the resolvers read them. A child process started with that home
applies the authority exactly as the root conftest does, then launches
`perdura start` through the test subprocess environment; the Host it launches
reports neither subscription signed in.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import anyio
import httpx
import keyring
import pytest
from helpers.queued_inference import reserve_local_port
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.subprocess_environment import host_subprocess_environment
from isolated_user_home import FAILING_KEYRING_BACKEND, KEYRING_BACKEND_ENV
from keyring.backends import fail
from perdura.infra.persistence.security.api_token import InstanceApiToken
from perdura.plugins.builtin.claude_code_provider.credentials import (
    resolve_claude_code_token,
)
from perdura.plugins.builtin.openai_codex_provider.credentials import (
    resolve_codex_credentials,
)

pytestmark = [
    pytest.mark.usefixtures("dashboard_release_input"),
    pytest.mark.contract_family("cli.public"),
]

_REPOSITORY_ROOT = Path(__file__).resolve().parents[4]
_VALIDATION_SCRIPTS = (
    _REPOSITORY_ROOT / "tools" / "perdura_development" / "scripts" / "validation"
)
_TEST_HELPERS_ROOT = _REPOSITORY_ROOT / "packages" / "perdura" / "tests"
_HOST_READY_LINE = "[api] resident ApplicationServices ready"
_PLANTED_TOKEN = "planted-developer-login"  # pragma: allowlist secret
_SUBSCRIPTIONS = ("claude-code", "openai-codex")

# The child is a test process in miniature: the authority first, then a Host
# launched the way every test launches one.
_TEST_PROCESS = """
import os, sys
sys.path[:0] = [sys.argv[1], sys.argv[2]]
import isolated_user_home
home = isolated_user_home.isolate_test_process_home(os.environ)
# execve skips the authority's exit cleanup, so the test removes this home.
print(home, flush=True)
from helpers.subprocess_environment import host_subprocess_environment
instance, port = sys.argv[3], sys.argv[4]
os.execve(
    sys.executable,
    [sys.executable, "-m", "perdura", "--instance", instance,
     "start", "--no-open", "--port", port],
    host_subprocess_environment(PERDURA_INSTANCE_DIR=instance),
)
"""


def _plant_developer_logins(home: Path) -> None:
    claude = home / ".claude" / ".credentials.json"
    claude.parent.mkdir(parents=True)
    claude.write_text(
        json.dumps({"claudeAiOauth": {"accessToken": _PLANTED_TOKEN}}),
        encoding="utf-8",
    )
    codex = home / ".codex" / "auth.json"
    codex.parent.mkdir(parents=True)
    codex.write_text(
        json.dumps({"tokens": {"access_token": _PLANTED_TOKEN}}), encoding="utf-8"
    )


async def _discovered_login(client: httpx.AsyncClient, provider: str) -> object:
    """What the Settings > Models sign-in probe reads for one subscription."""

    response = await client.get(
        "/ui-api/v1/runtime/provider-models", params={"provider": provider}
    )
    assert response.status_code == 200, response.text
    view = response.json()
    return (view["source"], view["models"], view["error_code"])


def test_this_test_process_runs_in_a_home_of_its_own() -> None:
    assert Path.home().name.startswith("perdura-test-home-")
    assert isinstance(keyring.get_keyring(), fail.Keyring)
    assert KEYRING_BACKEND_ENV in host_subprocess_environment()
    assert host_subprocess_environment()[KEYRING_BACKEND_ENV] == (
        FAILING_KEYRING_BACKEND
    )


async def test_a_test_host_reports_no_login_planted_in_the_developer_home(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    developer_home = tmp_path / "developer-home"
    _plant_developer_logins(developer_home)
    # The planted logins are where the resolvers read a developer's home.
    with monkeypatch.context() as patched:
        patched.setenv("HOME", str(developer_home))
        patched.delenv("CODEX_HOME", raising=False)
        assert resolve_claude_code_token() == _PLANTED_TOKEN
        assert resolve_codex_credentials().access_token == _PLANTED_TOKEN

    instance_dir = tmp_path / "instance"
    port = reserve_local_port()
    temporary = Path(tempfile.mkdtemp(prefix="hst", dir=tempfile.gettempdir()))
    process = await anyio.open_process(
        [
            sys.executable,
            "-c",
            _TEST_PROCESS,
            str(_VALIDATION_SCRIPTS),
            str(_TEST_HELPERS_ROOT),
            str(instance_dir),
            str(port),
        ],
        env=host_subprocess_environment(
            HOME=str(developer_home), TMPDIR=str(temporary)
        ),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    received = bytearray()
    try:
        assert process.stdout is not None
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            while _HOST_READY_LINE.encode() not in received:
                try:
                    received.extend(await process.stdout.receive())
                except anyio.EndOfStream as error:
                    raise AssertionError(
                        "perdura start ended before it was ready; "
                        f"output_tail={bytes(received[-4000:])!r}"
                    ) from error
        token = InstanceApiToken(instance_dir).read()
        async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{port}",
            headers={"Authorization": f"Bearer {token}"},
            timeout=httpx.Timeout(RUNTIME_OBSERVATION_BUDGET_SECONDS),
        ) as client:
            # No credential found answers before any request; a found one
            # would be sent upstream and fail as transport or authentication.
            for provider in _SUBSCRIPTIONS:
                assert await _discovered_login(client, provider) == (
                    "unavailable",
                    [],
                    "invalid_configuration",
                )
    finally:
        if process.returncode is None:
            process.terminate()
            with anyio.move_on_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await process.wait()
            if process.returncode is None:
                process.kill()
                await process.wait()
        await process.aclose()
        child_home = Path(bytes(received).decode(errors="replace").split("\n", 1)[0])
        if child_home.name.startswith("perdura-test-home-"):
            shutil.rmtree(child_home, ignore_errors=True)
