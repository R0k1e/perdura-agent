"""Operator input is refused through the real CLI before execution opens."""

from __future__ import annotations

import sys
from pathlib import Path

import anyio
import pytest
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.subprocess_environment import subprocess_environment

pytestmark = pytest.mark.contract_family("cli.public")


async def _run_cli(instance: Path, *arguments: str) -> tuple[int, str, str]:
    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        completed = await anyio.run_process(
            [sys.executable, "-m", "perdura", "run", *arguments],
            env=subprocess_environment(
                PERDURA_INSTANCE_DIR=str(instance), NO_COLOR="1"
            ),
            check=False,
        )
    return (
        completed.returncode,
        completed.stdout.decode("utf-8"),
        completed.stderr.decode("utf-8"),
    )


def _assert_usage_error(result: tuple[int, str, str], diagnostic: str) -> None:
    code, stdout, stderr = result
    assert code == 2, stderr
    assert stdout == ""
    assert stderr.startswith("Usage:"), stderr
    assert "Invalid value:" in stderr
    assert diagnostic in stderr
    assert len(stderr.splitlines()) <= 12, stderr


@pytest.mark.parametrize(
    ("arguments", "diagnostic"),
    [
        pytest.param(("--args", "{"), "JSON", id="malformed-inline-json"),
        pytest.param(("--spec", "[]"), "--spec", id="spec-object"),
        pytest.param(
            ("--initial-messages", "{}"), "--initial-messages", id="message-array"
        ),
        pytest.param(("--sandbox", "unknown"), "sandbox", id="sandbox-enum"),
        pytest.param(("--approval", "unknown"), "approval", id="approval-enum"),
        pytest.param(("--im-profile", "{}"), "platform", id="im-profile-dto"),
        pytest.param(
            (
                "--spec",
                '{"mcp_servers": [], "approval": "unknown"}',
                "--connect",
                "http://127.0.0.1:1",
            ),
            "approval",
            id="remote-dto-before-connect",
        ),
    ],
)
def test_invalid_run_input_is_a_usage_error(
    tmp_path: Path, arguments: tuple[str, ...], diagnostic: str
) -> None:
    mcp_arguments = () if "--connect" in arguments else ("--mcp-servers", "[]")
    result = anyio.run(
        _run_cli,
        tmp_path / "instance",
        "calculate",
        "--model",
        "primary",
        *mcp_arguments,
        *arguments,
    )
    _assert_usage_error(result, diagnostic)


@pytest.mark.parametrize("file_kind", ["missing", "directory", "invalid-utf8"])
def test_json_file_errors_are_usage_errors(tmp_path: Path, file_kind: str) -> None:
    source = tmp_path / "input.json"
    if file_kind == "directory":
        source.mkdir()
    elif file_kind == "invalid-utf8":
        source.write_bytes(b"\xff")
    result = anyio.run(
        _run_cli,
        tmp_path / "instance",
        "calculate",
        "--model",
        "primary",
        "--mcp-servers",
        "[]",
        "--args",
        f"@{source}",
    )
    _assert_usage_error(result, "--args")


def test_missing_mcp_set_explains_both_explicit_inputs(tmp_path: Path) -> None:
    result = anyio.run(
        _run_cli, tmp_path / "instance", "calculate", "--model", "primary"
    )
    _assert_usage_error(result, "mcp_servers")
    assert "--mcp-servers" in result[2]
    assert "[]" in result[2]
    assert "--spec" in result[2]


def test_run_help_exposes_the_required_exact_mcp_set(tmp_path: Path) -> None:
    code, stdout, stderr = anyio.run(_run_cli, tmp_path / "instance", "--help")
    assert code == 0, stderr
    help_text = " ".join(stdout.replace("│", " ").split())
    assert "Required exact MCP server set" in help_text
    assert "mcp_servers in --spec" in help_text
    assert "[]" in help_text
