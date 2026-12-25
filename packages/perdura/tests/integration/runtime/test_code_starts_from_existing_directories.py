"""Every directory a launch profile binds exists when the process starts.

Bubblewrap runs only on Linux and refuses to start at the first missing
source. Here the bubblewrap command of real launches is rendered on every
platform, so a profile that names a directory nothing creates fails everywhere.
An App command in a Context that has run no code has its own test beside the
other App commands.
"""

from pathlib import Path

import pytest
from helpers.bubblewrap_sources import record_launch_sources, required_bind_sources
from helpers.queued_inference import execute_python_turn, return_expression
from helpers.tool_sandbox_lane_support import (
    execute_agent_program,
    owned_context_permissions,
    scripted_agent_host,
)

pytestmark = pytest.mark.contract_family("runtime.sandbox")

_RUN_A_COMMAND = execute_python_turn(
    "Run one command from code.",
    """session = await shell.new_session()
result = await session.spawn(["bash", "-c", "printf started"])
await session.close()
print(result["stdout"])""",
)
_FINISH = execute_python_turn("Finish.", return_expression('{"finished": True}'))


@pytest.mark.anyio
async def test_code_and_its_command_start_from_existing_directories(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    recorded = record_launch_sources(monkeypatch)
    async with scripted_agent_host(
        store_root=tmp_path / "instance",
        monkeypatch=monkeypatch,
        responses=(_RUN_A_COMMAND, _FINISH),
    ) as (client, _inference):
        await execute_agent_program(
            client, "run one command", permissions=owned_context_permissions()
        )

    assert {launch.shell_command for launch in recorded.launches} == {False, True}
    recorded.require_every_source()


def test_only_sources_bubblewrap_refuses_without_are_required() -> None:
    command = (
        "bwrap",
        *("--bind", "/a", "/a"),
        *("--ro-bind", "/b", "/c"),
        *("--ro-bind-try", "/d", "/d"),
        *("--bind-fd", "7", "/e"),
        *("--tmpfs", "/tmp"),
        "--",
        *("tool", "--bind", "/f", "/f"),
    )
    assert required_bind_sources(command) == (Path("/a"), Path("/b"))
