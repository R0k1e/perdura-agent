"""The home a test process, and every process it launches, runs with.

A test process that inherits the developer's home lets every Host it composes
or launches read the developer's own logins: the Claude Code resolver reads
`~/.claude/.credentials.json` and the login Keychain under that home, and the
Codex resolver reads `$CODEX_HOME/auth.json` or `~/.codex/auth.json`. A test
Host then shows the developer's real subscriptions as signed in, and a request
it sends would spend them. The rule is the same as the held Dashboard port: a
test process is unable to reach the operator's state, rather than trusted not
to.

`isolate_test_process_home` gives the process a fresh home of its own and
names every user-level location derived from it, so a child launched with the
test subprocess environment inherits the same isolation. The login
credentials a developer can export are removed, and the Python keyring answers
from its failing backend, in this process and in every Host it launches.

What a test legitimately needs from the real home is a tool's installed data,
never a credential and never a place to write: uv-managed Pythons,
Playwright's browsers and the mise installs. Each is resolved once from the
real home, before it is replaced, and provided by name
(`DEVELOPER_TOOL_LOCATION_NAMES`). An xdist worker inherits those names from
its controller and gets a home of its own.

A cache is not one of them: a cache named in the real home is one a Task it
reaches could neither use nor be kept out of, and a Task is given a cache of
its own. The one harness use of the developer's uv cache,
linking a run's shared Task environment build to it, reads its location from
the account's home directory through `developer_uv_cache`, never from the
environment.

The operator's Tailscale is out of reach as well: it would open this computer
to the internet (`installed_tailscale`).

The root conftest is the one caller, at import, so a session fixture and the
first test already see the isolated home.
"""

from __future__ import annotations

import atexit
import os
import pwd
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable, MutableMapping
from pathlib import Path

from installed_tailscale import put_refusal_before_installed_tailscale
from perdura.plugins.builtin.claude_code_provider.credentials import (
    CLAUDE_CODE_OAUTH_TOKEN_ENV_VAR,
)
from perdura.plugins.builtin.openai_codex_provider.credentials import (
    CODEX_HOME_ENV,
    OPENAI_CODEX_AUTH_ENV_VAR,
)

HOME_ENV = "HOME"
KEYRING_BACKEND_ENV = "PYTHON_KEYRING_BACKEND"
FAILING_KEYRING_BACKEND = "keyring.backends.fail.Keyring"

_CACHE_HOME = ".cache"

# User-level locations a process derives from its home, named outright so that
# a value the developer exported cannot point back at the real one.
_HOME_RELATIVE_LOCATIONS: dict[str, str] = {
    "XDG_CONFIG_HOME": ".config",
    "XDG_DATA_HOME": ".local/share",
    "XDG_STATE_HOME": ".local/state",
    "XDG_CACHE_HOME": _CACHE_HOME,
    "CLAUDE_CONFIG_DIR": ".claude",
    CODEX_HOME_ENV: ".codex",
}
_LOGIN_CREDENTIAL_NAMES = (CLAUDE_CODE_OAUTH_TOKEN_ENV_VAR, OPENAI_CODEX_AUTH_ENV_VAR)

UV_CACHE_DIR_ENV = "UV_CACHE_DIR"
UV_PYTHON_INSTALL_DIR_ENV = "UV_PYTHON_INSTALL_DIR"
PLAYWRIGHT_BROWSERS_PATH_ENV = "PLAYWRIGHT_BROWSERS_PATH"
MISE_DATA_DIR_ENV = "MISE_DATA_DIR"
NODE_EXECUTABLE_ENV = "TEST_NODE_EXECUTABLE"


def _uv_python_installs(environment: MutableMapping[str, str]) -> str:
    return subprocess.run(
        ("uv", "python", "dir"),
        check=True,
        capture_output=True,
        text=True,
        env=dict(environment),
    ).stdout.strip()


def _node_executable(environment: MutableMapping[str, str]) -> str:
    return subprocess.run(
        ("mise", "which", "node"),
        check=True,
        capture_output=True,
        text=True,
        env=dict(environment),
    ).stdout.strip()


def _cache_home(environment: MutableMapping[str, str]) -> Path:
    declared = environment.get("XDG_CACHE_HOME", "").strip()
    return Path(declared) if declared else Path(environment[HOME_ENV]) / ".cache"


def _playwright_browsers(environment: MutableMapping[str, str]) -> str:
    # Playwright's own default per platform.
    if sys.platform == "darwin":
        return str(Path(environment[HOME_ENV]) / "Library/Caches/ms-playwright")
    return str(_cache_home(environment) / "ms-playwright")


def _mise_data(environment: MutableMapping[str, str]) -> str:
    declared = environment.get("XDG_DATA_HOME", "").strip()
    data_home = (
        Path(declared) if declared else Path(environment[HOME_ENV]) / ".local/share"
    )
    return str(data_home / "mise")


_DEVELOPER_TOOL_LOCATIONS: dict[str, Callable[[MutableMapping[str, str]], str]] = {
    UV_PYTHON_INSTALL_DIR_ENV: _uv_python_installs,
    NODE_EXECUTABLE_ENV: _node_executable,
    PLAYWRIGHT_BROWSERS_PATH_ENV: _playwright_browsers,
    MISE_DATA_DIR_ENV: _mise_data,
}
DEVELOPER_TOOL_LOCATION_NAMES: frozenset[str] = frozenset(_DEVELOPER_TOOL_LOCATIONS)


def _home_parent() -> str | None:
    """Where a test home is created: never under a temporary directory on macOS.

    A macOS Task may write `/tmp` and its own temporary directory, which is
    where a gate run's temporary root lies, so a home there would be writable
    to a Task while a real home is not. The user's Darwin cache directory is
    private to the account and outside both. Elsewhere a Task's home is a
    copy-on-write view, and the temporary directory serves.
    """

    if sys.platform != "darwin":
        return None
    return subprocess.run(
        ("getconf", "DARWIN_USER_CACHE_DIR"),
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _remove_home(home: Path) -> None:
    """Delete a test home, including a sealed read-only runtime an Instance in it built.

    The product is not imported here: this runs before the home is isolated, and
    the sealed-tree removal in the product does the same two steps.
    """

    for directory, _, _ in os.walk(home):
        try:
            os.chmod(directory, os.lstat(directory).st_mode | 0o700)
        except OSError:
            continue
    shutil.rmtree(home, ignore_errors=True)


def isolate_test_process_home(environment: MutableMapping[str, str]) -> Path:
    """Give this process a home of its own and return it.

    `environment` is the process environment (`os.environ` for the caller);
    every location is resolved from it before its home is replaced.
    """

    for name, resolve in _DEVELOPER_TOOL_LOCATIONS.items():
        if not environment.get(name, "").strip():
            environment[name] = resolve(environment)
    home = Path(
        tempfile.mkdtemp(prefix="perdura-test-home-", dir=_home_parent())
    ).resolve()
    atexit.register(_remove_home, home)
    environment[HOME_ENV] = str(home)
    for name, relative in _HOME_RELATIVE_LOCATIONS.items():
        environment[name] = str(home / relative)
    for name in (*_LOGIN_CREDENTIAL_NAMES, UV_CACHE_DIR_ENV):
        environment.pop(name, None)
    environment[KEYRING_BACKEND_ENV] = FAILING_KEYRING_BACKEND
    put_refusal_before_installed_tailscale(environment, home / "refused-commands")
    return home


def developer_uv_cache() -> Path:
    """The developer's uv cache, from the account's home directory.

    Read from the user database rather than `HOME`, so a test process finds it
    without any environment name carrying it to a Host or a Task.
    """

    environment = {
        name: value
        for name, value in os.environ.items()
        if name not in {"XDG_CACHE_HOME", UV_CACHE_DIR_ENV}
    }
    environment[HOME_ENV] = pwd.getpwuid(os.getuid()).pw_dir
    return Path(
        subprocess.run(
            ("uv", "cache", "dir"),
            check=True,
            capture_output=True,
            text=True,
            env=environment,
        ).stdout.strip()
    )


__all__ = [
    "DEVELOPER_TOOL_LOCATION_NAMES",
    "FAILING_KEYRING_BACKEND",
    "KEYRING_BACKEND_ENV",
    "developer_uv_cache",
    "isolate_test_process_home",
]
