"""A wrong tool argument says what to pass, on a real Host.

ARGUMENT-REFUSAL-RENDERED, SHELL-STRING-COMMAND-ANSWERED, FAILURE-EXIT-GUARDED
and SHORT-SECRET-NOT-REPLACED: an Agent's wrong-argument calls -- refused by a
Host provider's argument model or by the sandbox's binding to the callable --
each come back naming the tool as man() documents it and the refused public
parameter, and never an internal model, class, module or pydantic text. What
the next model request carries for an uncaught refusal is read back as well.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path

import pytest
from helpers.queued_inference import execute_python_turn, written_report_turn
from helpers.tool_sandbox_lane_support import (
    execute_agent_program,
    json_field,
    observed_once,
    owned_context_permissions,
    read_written_json_object,
    scripted_agent_host,
)
from perdura.abi.execution.agent_failure import TOOL_ARGUMENT_INVALID
from perdura.abi.json import JsonObject

pytestmark = pytest.mark.contract_family("runtime.sandbox")

_INTERNAL_NAMES = (
    "Prepared",
    "Request",
    "__call__",
    "pydantic",
    "validation error",
    ".py",
    "<secret:",
)

_UNCAUGHT_STRING_COMMAND = execute_python_turn(
    "Run curl.",
    'sh = await shell.new_session()\nawait sh.spawn("curl -s http://127.0.0.1:9/")\n',
)

_WRONG_ARGUMENTS = execute_python_turn(
    "Call each tool with a wrong argument.",
    """sh = await shell.new_session()

async def refused(call):
    try:
        await call()
    except BaseException as exc:
        error = getattr(exc, "error", None)
        return {
            "type": type(exc).__name__,
            "text": str(exc),
            "code": None if error is None else str(error.code),
            "details": None if error is None else error.details,
        }
    return {"type": "accepted"}

report = {
    "string_command": await refused(lambda: sh.spawn("curl -s http://127.0.0.1:9/")),
    "wrong_timeout": await refused(lambda: sh.spawn(["true"], timeout="ten")),
    "wrong_secret_name": await refused(lambda: workspace.secrets.store(123, "v")),
    "missing_url": await refused(lambda: web.request("http://127.0.0.1:9/")),
    "unexpected_keyword": await refused(lambda: sh.spawn(["true"], cwd="/tmp")),
}
await sh.close()
""",
)


async def _observation(
    attempt_root: Path, monkeypatch: pytest.MonkeyPatch
) -> JsonObject:
    store_root = attempt_root / "instance"
    store_root.mkdir(parents=True, exist_ok=True)
    async with scripted_agent_host(
        store_root=store_root,
        monkeypatch=monkeypatch,
        responses=(_UNCAUGHT_STRING_COMMAND, _WRONG_ARGUMENTS, written_report_turn()),
    ) as (client, inference):
        result = await execute_agent_program(
            client,
            "call tools with wrong arguments",
            permissions=owned_context_permissions(),
        )
        report = await read_written_json_object(
            store_root, result.context_id, context="wrong tool arguments"
        )
        # The request after the uncaught refusal carries what the Agent read.
        after_refusal = json.dumps(inference.received_payloads[1])
    return {"refusals": report, "after_refusal": after_refusal}


async def _observed(
    module_temp_root: Path, monkeypatch: pytest.MonkeyPatch
) -> JsonObject:
    return await observed_once(
        module_temp_root,
        "wrong-tool-arguments",
        lambda attempt_root: _observation(attempt_root, monkeypatch),
    )


def _refusal(observed: JsonObject, name: str) -> Mapping[str, object]:
    refusals = json_field(observed, "refusals", context="wrong tool arguments")
    return json_field(refusals, name, context=f"refusal {name}")


def _issue_parameters(details: Mapping[str, object]) -> list[object]:
    issues = details["issues"]
    assert isinstance(issues, list)
    return [issue["parameter"] for issue in issues if isinstance(issue, dict)]


def _assert_public(text: str) -> None:
    for internal in _INTERNAL_NAMES:
        assert internal not in text, internal


@pytest.mark.anyio
async def test_a_string_command_is_refused_as_an_argv_list_with_its_hint(
    module_temp_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    refusal = _refusal(await _observed(module_temp_root, monkeypatch), "string_command")

    assert refusal["type"] == "OperationFailed"
    assert refusal["code"] == TOOL_ARGUMENT_INVALID
    details = refusal["details"]
    assert isinstance(details, dict)
    assert details["tool_name"] == "ShellSessionHandle.spawn"
    assert _issue_parameters(details) == ["command"]
    assert set(details["hints"]) == {"command"}
    text = str(refusal["text"])
    assert "ShellSessionHandle.spawn" in text
    assert "bash" in text
    _assert_public(text)


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("name", "tool", "parameter"),
    (
        ("wrong_timeout", "ShellSessionHandle.spawn", "timeout"),
        ("wrong_secret_name", "workspace.secrets.store", "name"),
    ),
)
async def test_a_provider_refused_argument_names_the_tool_and_parameter(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    tool: str,
    parameter: str,
) -> None:
    refusal = _refusal(await _observed(module_temp_root, monkeypatch), name)

    assert refusal["type"] == "OperationFailed"
    assert refusal["code"] == TOOL_ARGUMENT_INVALID
    details = refusal["details"]
    assert isinstance(details, dict)
    assert details["tool_name"] == tool
    assert _issue_parameters(details) == [parameter]
    text = str(refusal["text"])
    assert tool in text
    assert parameter in text
    assert f"man({tool!r})" in text
    _assert_public(text)


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("name", "tool", "parameter"),
    (
        ("missing_url", "web.request", "url"),
        ("unexpected_keyword", "ShellSessionHandle.spawn", "cwd"),
    ),
)
async def test_a_call_that_does_not_bind_names_the_tool_and_parameter(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    tool: str,
    parameter: str,
) -> None:
    refusal = _refusal(await _observed(module_temp_root, monkeypatch), name)

    assert refusal["type"] == "TypeError"
    text = str(refusal["text"])
    assert tool in text
    assert parameter in text
    assert f"man({tool!r})" in text
    _assert_public(text)


@pytest.mark.anyio
async def test_the_next_request_after_an_uncaught_refusal_names_no_internal_model(
    module_temp_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    observed = await _observed(module_temp_root, monkeypatch)
    after_refusal = str(observed["after_refusal"])

    assert "ShellSessionHandle.spawn" in after_refusal
    assert "PreparedShellSpawn" not in after_refusal
    assert "errors.pydantic.dev" not in after_refusal
