"""Forbidden secret sink boundary tests (unified ${perdura.secret:name} syntax)."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest
from helpers.shell_runtime import default_shell_runtime_services
from perdura.abi.plugin.security import (
    SecretInjectionError,
)
from perdura.infra.runtime.sandbox.shell_runtime_ports import (
    detect_boundary_violation,
    open_persistent_shell_session,
)
from perdura.plugins.builtin.shell.driver import ShellCommandBlocked, ShellDriver


def _driver() -> ShellDriver:
    return ShellDriver(
        execution_environment=default_shell_runtime_services().execution_environment,
        open_shell_session=open_persistent_shell_session,
        boundary_violation_detector=detect_boundary_violation,
    )


@pytest.mark.asyncio
async def test_shell_command_rejects_secret_placeholder_before_execution() -> None:
    driver = _driver()

    with pytest.raises(SecretInjectionError, match=r"shell[.]command"):
        await driver.prepare_spawn(
            {
                "command": ["echo", "${perdura.secret:github_token}"],
                "timeout": 1,
            },  # pragma: allowlist secret
            MagicMock(),
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("verb", ["install", "uninstall"])
async def test_shell_uv_package_mutation_names_the_runtime_tool(verb: str) -> None:
    driver = _driver()
    with pytest.raises(ShellCommandBlocked, match=r"me[.]packages"):
        await driver.prepare_spawn(
            {"command": ["uv", "pip", verb, "probe"]}, MagicMock()
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "command",
    [
        ["uv", "pip", "list"],
        ["uv", "pip", "show", "probe"],
        ["python"],
        ["bash", "script.sh"],
    ],
)
async def test_shell_package_inspection_and_other_programs_keep_their_path(
    command: list[str],
) -> None:
    context = MagicMock(instance_id="instance", context_id="context")
    # The command itself is accepted: what stops the call is that no Host here
    # holds a working directory to start a shell in.
    context.workdir = None
    with pytest.raises(ValueError, match="working directory"):
        await _driver().prepare_spawn({"command": command}, context)
