"""A missing readable file is a command failure, without a permission request."""

from pathlib import Path

import pytest
from helpers.queued_inference import execute_python_turn, return_expression
from helpers.tool_sandbox_lane_support import (
    execute_agent_program,
    owned_context_permissions,
    scripted_agent_host,
)

pytestmark = pytest.mark.contract_family("runtime.shell")


@pytest.mark.anyio
async def test_a_missing_readable_file_returns_a_nonzero_shell_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    turns = (
        execute_python_turn(
            "Read a missing file in a readable system directory.",
            """session = await shell.new_session()
invocation = session.spawn(["cat", "/usr/bin/perdura-missing-prompt-audit-file"])
try:
    answer = await invocation
except OperationFailed as failure:
    report = {"refused": True, "code": failure.error.code}
else:
    report = {"refused": False, "exit_code": answer["exit_code"]}
""",
        ),
        execute_python_turn(
            "Return the observed command outcome.", return_expression("report")
        ),
    )
    async with scripted_agent_host(
        store_root=tmp_path / "instance",
        monkeypatch=monkeypatch,
        responses=turns,
    ) as (client, _):
        result = await execute_agent_program(
            client,
            "Read a missing system file",
            permissions=owned_context_permissions(),
        )
    assert result.output == {"refused": False, "exit_code": 1}
