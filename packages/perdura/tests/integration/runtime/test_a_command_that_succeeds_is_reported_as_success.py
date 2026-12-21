"""A command's exit status decides its outcome; what was refused rides along.

One Agent Step runs through the Public HTTP run API with scripted inference, a
real sandbox and a real bash. The instance network is off and the run never
asks, so a network request the Linux Task gateway meets is refused at once, as
a denied card refuses an installer's version check. Each command meets one
refusal,
network or file, and either exits 0 anyway or exits with the failure the
refusal caused.
"""

from __future__ import annotations

import platform
from dataclasses import replace
from pathlib import Path

import httpx
import pytest
from helpers.http_app import create_test_http_app, http_app_token
from helpers.queued_inference import (
    QueuedInferenceServer,
    configure_local_provider,
    execute_python_turn,
    written_report_return,
)
from helpers.tool_sandbox_lane_support import (
    execute_agent_program,
    json_field,
    observed_once,
    owned_context_permissions,
    read_written_json_object,
)
from perdura.abi.execution.sandbox_policy import ApprovalPolicy
from perdura.abi.json import JsonObject
from perdura.kernel.context.code_run_state import CodeRunOutcome
from perdura.primitive.identities import ContextId
from perdura.sdk import Client

pytestmark = pytest.mark.contract_family("runtime.shell")

# A macOS Shell session's own connections are not mediated by the Host:
# network-off refuses them inside Seatbelt before any request is named. The
# Linux Task gateway names each request and records its refusal.
_GATEWAY_MEDIATES_SHELL_NETWORK = platform.system() == "Linux"
_LINUX_GATEWAY_ONLY = pytest.mark.skipif(
    not _GATEWAY_MEDIATES_SHELL_NETWORK,
    reason="Only the Linux Task gateway records a Shell's refused request",
)

_REFUSED_URL = "http://refused.perdura.test/version"
_PROTECTED = "/protected/instance/file"


def _refusals_program():
    return execute_python_turn(
        "Run commands that meet a refusal and read how each ended.",
        f"""async def read(argv):
    invocation = session.spawn(argv)
    try:
        result = await invocation
        return {{
            "read": "returned",
            "exit_code": result["exit_code"],
            "stdout": result["stdout"],
            "refusals": result.get("refusals"),
        }}
    except OperationFailed as exc:
        details = exc.error.details
        return {{
            "read": type(exc).__name__,
            "exit_code": details["exit_code"],
            "stdout": details["stdout"],
            "permission_refusals": [
                refusal["kind"] for refusal in details["permission_refusals"]
            ],
            "denied_path": details["denied_path"],
        }}


session = await shell.new_session()
observation_report = {{
    "network_then_exit_0": await read(
        ["bash", "-c", "curl --silent --fail --output /dev/null --max-time 30 {_REFUSED_URL}; echo installed"]
    ),
    "network_then_exit_failed": await read(
        ["bash", "-c", "curl --silent --fail --output /dev/null --max-time 30 {_REFUSED_URL} && echo installed"]
    ),
    "file_then_exit_0": await read(
        ["bash", "-c", "cat {_PROTECTED}; echo scanned"]
    ),
    "file_then_exit_failed": await read(
        ["bash", "-c", "cat {_PROTECTED} && echo scanned"]
    ),
    "ordinary": await read(["bash", "-c", "echo plain"]),
}}
await session.close()
"""
        + written_report_return("observation_report"),
    )


async def _refusals_observation(
    module_temp_root: Path, monkeypatch: pytest.MonkeyPatch
) -> JsonObject:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    store_root = module_temp_root / "refusals" / "instance"
    store_root.mkdir(parents=True, exist_ok=True)
    protected = str(store_root / "_instance" / "db" / "domain.db")
    template = _refusals_program()
    program = replace(
        template,
        code=template.code.replace(_PROTECTED, protected),
    )
    with QueuedInferenceServer((program,)) as inference:
        await configure_local_provider(store_root, inference.port, monkeypatch)
        app = create_test_http_app(store_root)
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with (
                Client.connect(
                    "http://perdura.test",
                    transport=transport,
                    token=http_app_token(app),
                ) as client,
                httpx.AsyncClient(
                    base_url="http://perdura.test",
                    transport=transport,
                    headers={"Authorization": f"Bearer {http_app_token(app)}"},
                ) as dashboard,
            ):
                network_off = await dashboard.patch(
                    "/ui-api/v1/settings/instance",
                    json={"execution": {"network": False}},
                    headers={"Idempotency-Key": "refusals-network-off"},
                )
                assert network_off.status_code == 200, network_off.text
                run = await execute_agent_program(
                    client,
                    "run commands that meet a refusal",
                    approval=ApprovalPolicy.NEVER,
                    permissions=owned_context_permissions(),
                    inference=inference,
                )
                settlements = [
                    run.state.code_runs.settlement(record.code_run_id)
                    for record in run.state.code_runs.records
                ]
                assert settlements and all(
                    item is not None and item.outcome is CodeRunOutcome.SUCCEEDED
                    for item in settlements
                ), [item.detail if item else None for item in settlements]
                return await read_written_json_object(
                    store_root,
                    ContextId(run.context_id),
                    context="shell refusals report",
                )


async def _observed(
    module_temp_root: Path, monkeypatch: pytest.MonkeyPatch, command: str
) -> JsonObject:
    report = await observed_once(
        module_temp_root,
        "shell-refusals",
        lambda attempt_root: _refusals_observation(attempt_root, monkeypatch),
    )
    return json_field(report, command, context="shell refusals report")


@pytest.mark.xdist_group("shell-refusals")
@pytest.mark.anyio
@_LINUX_GATEWAY_ONLY
async def test_a_command_that_exits_0_after_a_refused_request_succeeds(
    module_temp_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An installer whose version check was refused still installed."""

    observed = await _observed(module_temp_root, monkeypatch, "network_then_exit_0")

    assert observed["read"] == "returned"
    assert observed["exit_code"] == 0
    assert observed["stdout"] == "installed"
    refusals = observed["refusals"]
    assert isinstance(refusals, list) and len(refusals) == 1
    assert isinstance(refusals[0], str) and refusals[0]


@pytest.mark.xdist_group("shell-refusals")
@pytest.mark.anyio
@_LINUX_GATEWAY_ONLY
async def test_a_command_that_fails_after_a_refused_request_carries_the_refusal(
    module_temp_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    observed = await _observed(
        module_temp_root, monkeypatch, "network_then_exit_failed"
    )

    assert observed["read"] == "ShellBoundaryDenied"
    assert observed["exit_code"] != 0
    assert observed["stdout"] == ""
    assert observed["permission_refusals"] == ["denied"]


@pytest.mark.xdist_group("shell-refusals")
@pytest.mark.anyio
async def test_a_command_that_exits_0_after_a_refused_read_succeeds(
    module_temp_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A scan that could not read one path still finished."""

    observed = await _observed(module_temp_root, monkeypatch, "file_then_exit_0")

    assert observed["read"] == "returned"
    assert observed["exit_code"] == 0
    assert observed["stdout"] == "scanned"
    refusals = observed["refusals"]
    assert isinstance(refusals, list) and len(refusals) == 1
    assert isinstance(refusals[0], str) and refusals[0]


@pytest.mark.xdist_group("shell-refusals")
@pytest.mark.anyio
async def test_a_command_that_fails_after_a_refused_read_carries_the_refusal(
    module_temp_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    observed = await _observed(module_temp_root, monkeypatch, "file_then_exit_failed")

    assert observed["read"] == "ShellBoundaryDenied"
    assert observed["exit_code"] != 0
    assert observed["stdout"] == ""
    assert str(observed["denied_path"]).endswith("domain.db")


@pytest.mark.xdist_group("shell-refusals")
@pytest.mark.anyio
async def test_a_command_that_met_no_refusal_carries_none(
    module_temp_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    observed = await _observed(module_temp_root, monkeypatch, "ordinary")

    assert observed == {
        "read": "returned",
        "exit_code": 0,
        "stdout": "plain",
        "refusals": None,
    }
