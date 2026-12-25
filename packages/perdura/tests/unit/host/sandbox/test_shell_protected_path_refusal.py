"""A command stopped at a credential file names that file and shell.external.

The messages are those the real tools print when the file cannot be opened.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from helpers.process_boundary import SHARED_LOOPBACK_BOUNDARY
from perdura.abi.plugin.shell_denial import ShellRefusalKind, ShellRefusalRoute
from perdura.infra.runtime.sandbox.boundary_violation import detect_boundary_violation

_FILES = (
    ".git-credentials",
    ".docker/config.json",
    ".codex/auth.json",
    ".claude/.credentials.json",
)


def _refusal(
    home: Path, *, exit_code: int, stderr: str = "", stdout: str = ""
) -> dict[str, object] | None:
    files = tuple(str(home / name) for name in _FILES)
    return detect_boundary_violation(
        exit_code=exit_code,
        stderr=stderr,
        stdout=stdout,
        writable_roots=("/task/workdir",),
        cwd="/task/workdir",
        process_boundary=SHARED_LOOPBACK_BOUNDARY,
        protected=lambda path: path in files,
        credential_files=files,
    )


def _make(home: Path) -> None:
    for name in _FILES:
        (home / name).parent.mkdir(exist_ok=True)
        (home / name).write_text("invented")


@pytest.mark.parametrize(
    ("name", "exit_code", "stderr", "stdout"),
    [
        (
            ".git-credentials",
            128,
            "fatal: unable to open {file}: Operation not permitted\n"
            "fatal: could not read Username for 'https://example.invalid': "
            "terminal prompts disabled\n",
            "",
        ),
        (
            ".git-credentials",
            128,
            "fatal: could not read Password for 'https://u@example.invalid': "
            "No such device or address\n",
            "",
        ),
        (
            ".docker/config.json",
            1,
            "WARNING: Error loading config file: open {file}: permission denied\n"
            "Error response from daemon: pull access denied\n",
            "",
        ),
        # The command went on without the file; its result still says so.
        (
            ".docker/config.json",
            0,
            "WARNING: Error loading config file: open {file}: "
            "operation not permitted\n",
            "",
        ),
        (
            ".codex/auth.json",
            1,
            "Error checking login status: Operation not permitted (os error 1)\n",
            "",
        ),
        (
            ".codex/auth.json",
            1,
            "Error: Not logged in. Run `codex login` or set CODEX_API_KEY.\n",
            "",
        ),
        (
            ".claude/.credentials.json",
            1,
            "",
            "Not logged in \u00b7 Please run /login\n",
        ),
    ],
)
def test_a_stopped_tool_names_its_file_and_the_external_route(
    tmp_path: Path, name: str, exit_code: int, stderr: str, stdout: str
) -> None:
    _make(tmp_path)
    file = str(tmp_path / name)

    refusal = _refusal(
        tmp_path, exit_code=exit_code, stderr=stderr.format(file=file), stdout=stdout
    )

    assert refusal is not None
    assert refusal["denied_path"] == file
    assert refusal["refusal_kind"] == ShellRefusalKind.PROTECTED_PATH.value
    assert refusal["route"] == ShellRefusalRoute.SHELL_EXTERNAL.value


def test_a_missing_login_without_a_file_is_the_tools_own_failure(
    tmp_path: Path,
) -> None:
    assert (
        _refusal(
            tmp_path,
            exit_code=128,
            stderr="fatal: could not read Username for 'https://example.invalid': "
            "terminal prompts disabled\n",
        )
        is None
    )
