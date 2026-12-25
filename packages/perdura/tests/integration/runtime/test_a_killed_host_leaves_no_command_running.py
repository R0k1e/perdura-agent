"""No command of an Agent outlives a killed Host.

A real Host in its own process runs a scripted Agent whose Shell job, MCP
server or package installation has started a process of its own. The Host states
every process below it and is killed. The test then asks the process table
whether one of them is still there.

Each case runs for an Agent with and without an operating system sandbox. The
process table also says which one it was, so a sandbox that did not start
cannot pass for one.
"""

from __future__ import annotations

import asyncio
import ctypes
import os
import signal
import sys
from multiprocessing.connection import Connection
from pathlib import Path

import anyio
import psutil
import pytest
from helpers.host_crash import hold_host_at_cut, kill_host_at_cut
from helpers.http_sdk_lane_app import LaneHost, open_lane_host
from helpers.process_command_lines import command_line
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    ExecutePythonTurn,
    execute_python_turn,
    scripted_inference,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.tool_sandbox_lane_support import patch_context_permission_rules
from perdura.abi.execution.process_boundary import SandboxMode
from perdura.abi.plugin.mcp_endpoint import prepare_mcp_stdio_endpoint
from perdura.abi.plugin.ownership import IMProfileOwner
from perdura.abi.plugin.permission import (
    McpServerPermissionObject,
    ObjectPermissionRuleDraft,
    PermissionRuleLifetime,
    PermissionRulesDraft,
)
from perdura.abi.plugin.runtime_settings import MCPServerConfig as NativeMCPServerConfig
from perdura.infra.runtime.sandbox.process_boundary_resolver import (
    prepared_constructor_problem,
)
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID
from perdura.sdk import (
    ContextCreateRequest,
    ContextCreateSpec,
    IdempotencyKey,
    OwnerScopeKind,
    PermissionLevel,
)
from perdura.sdk._generated.models import MCPServerConfig, McpTransport
from pydantic import BaseModel, ConfigDict
from returns.result import Success

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.execution")]

_SHELL = "shell"
_MCP = "mcp"
_INSTALL = "install"

# The process that a command starts for itself. Its argument names the test's
# own process among all others and is far longer than the test.
_DESCENDANT = ("sleep", "86371")
_DESCENDANT_COMMAND = " ".join(_DESCENDANT)

_SERVER_NAME = "outliving"
_SERVER = Path(__file__).resolve().parents[2] / "fixtures" / "stalling_mcp_server.py"

_RUN_A_SHELL_JOB = execute_python_turn(
    "Run a command that does not end by itself.",
    f"""session = await shell.new_session()
job = session.spawn(["sh", "-c", "{_DESCENDANT_COMMAND} & wait"])
await job""",
)

_CALL_A_SERVER = execute_python_turn(
    "Call a server that does not answer.",
    f"""server = await mcp.connect({_SERVER_NAME!r})
await server.call("stall")""",
)


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Builds the program text of an Agent; only the hosted installation jobs run it.",
)
def _install_a_package() -> ExecutePythonTurn:
    return execute_python_turn(
        "Install a package whose build does not end by itself.",
        f"""from pathlib import Path
source = Path(me.agentdir) / "held-package"
source.mkdir()
(source / "pyproject.toml").write_text('''[build-system]
requires = []
build-backend = "held_backend"
backend-path = ["."]
[project]
name = "held-package"
version = "1.0"
''')
(source / "held_backend.py").write_text('''import subprocess
subprocess.run({list(_DESCENDANT)!r})
''')
await me.packages.install(str(source))""",
    )


class _Process(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    pid: int
    started: float
    command: tuple[str, ...]
    sandboxed: bool

    @property
    def is_the_descendant(self) -> bool:
        return self.command == _DESCENDANT

    @property
    def is_the_broker(self) -> bool:
        return any("perdura.infra.process.broker" in part for part in self.command)


class _Evidence(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    processes: tuple[_Process, ...]


def _sandboxed(pid: int) -> bool:
    """Whether the operating system confines this process, asked from outside."""

    if sys.platform == "darwin":
        check = ctypes.CDLL("/usr/lib/libSystem.B.dylib").sandbox_check
        check.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int]
        return bool(check(pid, None, 0) == 1)
    # bubblewrap gives its command a PID namespace, so the process has one more
    # number than the Host sees.
    status = Path(f"/proc/{pid}/status").read_text(encoding="utf-8")
    (numbers,) = (
        line.split()[1:] for line in status.splitlines() if line.startswith("NSpid:")
    )
    return len(numbers) > 1


def _processes_below_this_host() -> tuple[_Process, ...]:
    found = []
    for process in psutil.Process().children(recursive=True):
        command = command_line(process)
        if command is None:
            continue
        try:
            found.append(
                _Process(
                    pid=process.pid,
                    started=process.create_time(),
                    command=tuple(command),
                    sandboxed=_sandboxed(process.pid),
                )
            )
        except (psutil.Error, FileNotFoundError, ProcessLookupError):
            # The process ended between the listing and the question.
            continue
    return tuple(found)


async def _hold_once_the_command_runs(connection: Connection, kind: str) -> None:
    processes: tuple[_Process, ...] = ()
    with anyio.move_on_after(RUNTIME_OBSERVATION_BUDGET_SECONDS / 2):
        while True:
            processes = _processes_below_this_host()
            serving = kind != _MCP or any(
                part.command[1:] == (str(_SERVER),) for part in processes
            )
            if serving and any(part.is_the_descendant for part in processes):
                hold_host_at_cut(
                    connection,
                    _Evidence(processes=processes).model_dump_json().encode(),
                )
            await anyio.sleep(0.1)
    raise AssertionError(f"the command did not start; processes={processes}")


def _server_declaration() -> MCPServerConfig:
    return MCPServerConfig(
        name=_SERVER_NAME,
        transport=McpTransport.STDIO,
        command="/bin/sh",
        args=[
            "-c",
            f'{_DESCENDANT_COMMAND} & exec "$0" "$1"',
            sys.executable,
            str(_SERVER),
        ],
    )


async def _allow_the_server(
    host: LaneHost, context_id: str, declaration: MCPServerConfig
) -> None:
    await patch_context_permission_rules(
        host.http,
        context_id,
        PermissionRulesDraft(
            rules=[
                ObjectPermissionRuleDraft(
                    object=McpServerPermissionObject(
                        instance_id=str(LOCAL_INSTANCE_ID),
                        owner=IMProfileOwner(
                            scope=OwnerScopeKind.CONTEXT, owner_id=context_id
                        ),
                        name=_SERVER_NAME,
                        endpoint_identity=prepare_mcp_stdio_endpoint(
                            NativeMCPServerConfig.model_validate(
                                declaration.model_dump(mode="json")
                            )
                        ),
                    ),
                    level=PermissionLevel.READ_WRITE,
                    lifetime=PermissionRuleLifetime.TASK,
                )
            ]
        ),
        idempotency_key="allow-the-server",
    )


def _program(kind: str) -> ExecutePythonTurn:
    if kind == _SHELL:
        return _RUN_A_SHELL_JOB
    if kind == _MCP:
        return _CALL_A_SERVER
    return _install_a_package()


def _host_with_a_command(root: Path, connection: Connection, cut: str) -> None:
    """Run one Agent whose command does not end; ``cut`` is "kind mode"."""

    kind, mode = cut.split()
    servers = [_server_declaration()] if kind == _MCP else []

    async def run() -> None:
        with pytest.MonkeyPatch.context() as patch:
            async with (
                scripted_inference(root, patch, (_program(kind),)) as inference,
                open_lane_host(root) as host,
            ):
                inference.hold_first_response()
                try:
                    created = await host.sdk.contexts.create(
                        ContextCreateRequest(
                            instructions="Run the command",
                            spec=ContextCreateSpec(
                                model_id=SCRIPTED_MODEL_ID,
                                mcp_servers=servers,
                                sandbox=SandboxMode(mode),
                            ),
                        ),
                        idempotency_key=IdempotencyKey("killed-host-command"),
                    )
                    assert isinstance(created, Success), created
                    for server in servers:
                        await _allow_the_server(
                            host, str(created.unwrap().context_id), server
                        )
                finally:
                    inference.release_first_response()
                await _hold_once_the_command_runs(connection, kind)

    asyncio.run(run())


def _alive(process: _Process) -> bool:
    try:
        found = psutil.Process(process.pid)
        return (
            found.create_time() == process.started
            and found.status() != psutil.STATUS_ZOMBIE
        )
    except psutil.NoSuchProcess:
        return False


async def _outliving(evidence: _Evidence) -> list[_Process]:
    with anyio.move_on_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        while any(_alive(process) for process in evidence.processes):
            await anyio.sleep(0.1)
    outliving = [process for process in evidence.processes if _alive(process)]
    for process in outliving:
        os.kill(process.pid, signal.SIGKILL)
    return outliving


def _require_a_prepared_sandbox(mode: SandboxMode) -> None:
    if (
        sys.platform == "linux"
        and not mode.releases_isolation
        and prepared_constructor_problem() is not None
    ):
        pytest.skip("This Host is not prepared for the Linux sandbox")


def _assert_the_sandbox_was_as_asked(
    evidence: _Evidence, kind: str, mode: SandboxMode
) -> None:
    (command,) = (part for part in evidence.processes if part.is_the_descendant)
    confined = not mode.releases_isolation
    if kind == _MCP:
        # The Host runs an MCP server for the Agent, outside its sandbox.
        assert not command.sandboxed, command
        assert any(part.sandboxed for part in evidence.processes) is confined
    else:
        assert command.sandboxed is confined, command


@pytest.mark.parametrize("mode", (SandboxMode.WORKSPACE_WRITE, SandboxMode.FULL_ACCESS))
@pytest.mark.parametrize(
    "kind",
    (
        _SHELL,
        _MCP,
        pytest.param(_INSTALL, marks=pytest.mark.environment_install),
    ),
)
async def test_no_command_outlives_a_killed_host(
    tmp_path: Path, kind: str, mode: SandboxMode
) -> None:
    _require_a_prepared_sandbox(mode)
    evidence = _Evidence.model_validate_json(
        await kill_host_at_cut(
            _host_with_a_command, tmp_path / "instance", f"{kind} {mode.value}"
        )
    )
    outliving = await _outliving(evidence)
    _assert_the_sandbox_was_as_asked(evidence, kind, mode)
    assert outliving == []


def _kill_the_broker(evidence: bytes) -> None:
    (broker,) = (
        process
        for process in _Evidence.model_validate_json(evidence).processes
        if process.is_the_broker
    )
    os.kill(broker.pid, signal.SIGKILL)


@pytest.mark.skipif(
    sys.platform != "linux",
    reason="only bubblewrap ends a command whose Host and broker are both gone",
)
@pytest.mark.parametrize(
    "kind",
    (_SHELL, pytest.param(_INSTALL, marks=pytest.mark.environment_install)),
)
async def test_no_sandboxed_command_outlives_its_host_and_broker(
    tmp_path: Path, kind: str
) -> None:
    mode = SandboxMode.WORKSPACE_WRITE
    _require_a_prepared_sandbox(mode)
    evidence = _Evidence.model_validate_json(
        await kill_host_at_cut(
            _host_with_a_command,
            tmp_path / "instance",
            f"{kind} {mode.value}",
            kill_first=_kill_the_broker,
        )
    )
    outliving = await _outliving(evidence)
    _assert_the_sandbox_was_as_asked(evidence, kind, mode)
    assert outliving == []
