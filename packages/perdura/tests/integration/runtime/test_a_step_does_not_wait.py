"""A Step does not wait.

Every Step here is Agent code run by a real Run in a real sandbox through the
public Run API, and every observation is read back through the Dashboard Step
projection or the Run's output.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from uuid import uuid4

import pytest
import yaml
from helpers.context_completion import wait_for_context_completion
from helpers.http_app import (
    create_test_http_app,
    open_test_http_client,
    read_test_context_step_detail,
    read_test_context_steps,
    read_test_contextdir_file,
)
from helpers.queued_inference import execute_python_turn, scripted_inference
from perdura.abi.plugin.permission import (
    PermissionRulesDraft,
)
from perdura.contracts.dashboard.steps import DashboardRunStepDetailView
from perdura.infra.config.host_environment import HostUvUnavailableError
from perdura.infra.config.paths import instance_config_path
from perdura.infra.persistence.context.layout import context_workspace_root
from perdura.kernel.execution.sandbox_errors import (
    SANDBOX_DEATH_STEP_ERROR_LOCATION,
)
from perdura.primitive.identities import ContextId
from perdura.sdk import (
    Client,
    ContextCompletionReport,
    ContextCreateRequest,
    ContextCreateSpec,
    ContextExecutionStatus,
    IdempotencyKey,
)
from perdura.sdk import (
    ContextId as SDKContextId,
)
from returns.result import Success

_OWNED_CONTEXT_PERMISSIONS = PermissionRulesDraft()


async def _run(client: Client, task: str) -> ContextCompletionReport:
    result = await client.contexts.create(
        ContextCreateRequest(
            goal=task,
            spec=ContextCreateSpec(
                model_id="fake-model",
                mcp_servers=(),
            ),
        ),
        idempotency_key=IdempotencyKey(f"run:{task}"),
    )
    assert isinstance(result, Success), result
    completed = await wait_for_context_completion(
        client, SDKContextId(result.unwrap().context_id)
    )
    assert isinstance(completed, Success), completed
    return completed.unwrap()


async def _step_detail_at_index(
    store_root: Path,
    context_id: ContextId,
    step_index: int,
) -> DashboardRunStepDetailView:
    steps = await read_test_context_steps(store_root, context_id)
    step = next(step for step in steps if int(step.step_seq) == step_index)
    return await read_test_context_step_detail(store_root, context_id, step.step_id)


# A project environment the Agent built in me.workspace from a Shell session,
# checked by path and run from a Shell session after the sandbox kills itself.
# Explicit death makes residency replacement independent of the time spent
# reading the build result before the kill.

_BUILD_A_PROJECT = execute_python_turn(
    "Creating a project environment in the workdir.",
    """import os
session = await shell.new_session()
built = await session.spawn(["python3", "-m", "venv", ".venv"], timeout=None)
await suspend()""",
)

_READ_THE_BUILD = execute_python_turn(
    "Reading the build and ending this residency.",
    """import signal
build = await built.get()
print(build["exit_code"], build["stderr"][-400:])
os.kill(os.getpid(), signal.SIGKILL)""",
)

_USE_THE_PROJECT = execute_python_turn(
    "Using the project from a fresh residency.",
    """from pathlib import Path
venv_present = (Path(me.workspace) / ".venv").is_dir()
session = await shell.new_session()
prefix_job = await session.spawn(
    [".venv/bin/python", "-c", "import sys; print(sys.prefix)"], timeout=None
)
await suspend()""",
)

_READ_THE_PROJECT = execute_python_turn(
    "Reading the project environment.",
    """import json
from pathlib import Path

prefix = await prefix_job.get()
project_report = {
    "venv_present": venv_present,
    "exit_code": prefix["exit_code"],
    "prefix": prefix["stdout"].strip(),
    "workdir": str(me.workspace),
}
(Path(me.agentdir) / "project.json").write_text(
    json.dumps(project_report), encoding="utf-8"
)
return True""",
)


@pytest.mark.anyio
@pytest.mark.environment_install
async def test_a_workdir_project_environment_survives_a_new_residency(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store_root = tmp_path / "instance"
    async with scripted_inference(
        store_root,
        monkeypatch,
        (
            _BUILD_A_PROJECT,
            _READ_THE_BUILD,
            _USE_THE_PROJECT,
            _READ_THE_PROJECT,
        ),
    ):
        async with open_test_http_client(store_root) as client:
            run = await _run(client, "keep a project environment in the workdir")

            assert run.execution_status is ContextExecutionStatus.IDLE, (
                run.execution_error
            )

            context_id = ContextId(run.context_id)

            death = await _step_detail_at_index(store_root, context_id, 1)

            assert death.terminal_error is not None

            assert death.terminal_error.location == SANDBOX_DEATH_STEP_ERROR_LOCATION

            project = json.loads(
                await read_test_contextdir_file(store_root, context_id, "project.json")
            )

            assert project["venv_present"] is True, project

            assert project["exit_code"] == 0, project

            workdir = Path(str(project["workdir"]))

            assert (
                workdir.resolve()
                == context_workspace_root(store_root, context_id).resolve()
            )

            assert (
                Path(str(project["prefix"])).resolve() == (workdir / ".venv").resolve()
            )


# Under `inherit: none` a Shell session inherits no Host PATH at all, so uv
# resolves by name only because the Host guarantees its directory.
_UV_VERSION_IN_A_SHELL = execute_python_turn(
    "Asking the shell which uv it runs.",
    """session = await shell.new_session()
version_job = await session.spawn(["uv", "--version"], timeout=None)
await suspend()""",
)

_READ_THE_UV_VERSION = execute_python_turn(
    "Reading the uv version.",
    """import json
from pathlib import Path

version = await version_job.get()
version_report = {
    "exit_code": version["exit_code"],
    "stdout": version["stdout"].strip(),
}
(Path(me.agentdir) / "uv_version.json").write_text(
    json.dumps(version_report), encoding="utf-8"
)
return True""",
)


@pytest.mark.anyio
async def test_uv_resolves_in_a_shell_that_inherits_no_host_path(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store_root = tmp_path / "instance"
    async with scripted_inference(
        store_root,
        monkeypatch,
        (_UV_VERSION_IN_A_SHELL, _READ_THE_UV_VERSION),
    ):
        store_root.mkdir(parents=True, exist_ok=True)
        instance_config_path(store_root).write_text(
            yaml.safe_dump(
                {"runtime": {"security": {"host_execution": {"inherit": "none"}}}},
                sort_keys=True,
            ),
            encoding="utf-8",
        )
        async with open_test_http_client(store_root) as client:
            run = await _run(client, "run uv from a shell")
            assert run.execution_status is ContextExecutionStatus.IDLE, (
                run.execution_error
            )

            version = json.loads(
                await read_test_contextdir_file(
                    store_root, ContextId(run.context_id), "uv_version.json"
                )
            )
            assert version["exit_code"] == 0, version
            assert str(version["stdout"]).startswith("uv "), version


@pytest.mark.anyio
async def test_a_host_without_uv_does_not_start(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store_root = tmp_path / "instance"
    without_uv = tmp_path / "bin-without-uv"
    without_uv.mkdir()
    monkeypatch.setenv("PATH", str(without_uv))
    app = create_test_http_app(store_root)

    with pytest.raises(HostUvUnavailableError, match=re.escape(str(without_uv))):
        async with app.router.lifespan_context(app):
            pass


# On macOS the Host home is no Task root; a shell's XDG cache is a directory of
# its temporary directory, so uv installs with that cache, while a write under
# HOME -- its top level or under Library -- is refused. A refused write is either a non-zero exit or, when the sandbox
# refuses it, a ShellBoundaryDenied failure carrying that exit code.
_INSTALL_WITH_THE_DEFAULT_CACHE = execute_python_turn(
    "Installing into a workdir project with uv.",
    """session = await shell.new_session()
synced = await session.spawn(
    ["bash", "-c", "uv init --bare --no-workspace --name probe && uv sync"],
    timeout=None,
)
home_write = await session.spawn(
    ["bash", "-c", 'mkdir "$HOME/{probe}"'],
    timeout=None,
)
library_write = await session.spawn(
    ["bash", "-c", 'mkdir "$HOME/Library/{probe}"'],
    timeout=None,
)
await suspend()""",
)

_READ_THE_INSTALL = execute_python_turn(
    "Reading the install and the home write.",
    """async def refused_exit_code(invocation):
    try:
        return (await invocation.get())["exit_code"]
    except OperationFailed as exc:
        return exc.exit_code


sync_result = await synced.get()
install_report = {
    "library_exit_code": await refused_exit_code(library_write),
    "sync_exit_code": sync_result["exit_code"],
    "sync_stderr": sync_result["stderr"][-600:],
    "home_exit_code": await refused_exit_code(home_write),
}
from pathlib import Path
import json
(Path(me.agentdir) / "install.json").write_text(
    json.dumps(install_report), encoding="utf-8"
)
return True""",
)


@pytest.mark.skipif(
    sys.platform != "darwin", reason="the Task XDG cache in TMPDIR is macOS-only"
)
@pytest.mark.anyio
@pytest.mark.environment_install
async def test_uv_installs_with_its_task_cache_while_home_stays_unwritable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    probe = f".perdura-home-write-probe-{uuid4().hex}"
    probe_paths = (Path.home() / probe, Path.home() / "Library" / probe)
    store_root = tmp_path / "instance"
    try:
        async with scripted_inference(
            store_root,
            monkeypatch,
            (
                _INSTALL_WITH_THE_DEFAULT_CACHE.replace("{probe}", probe),
                _READ_THE_INSTALL,
            ),
        ):
            async with open_test_http_client(store_root) as client:
                run = await _run(client, "install into a workdir project with uv")
                install = json.loads(
                    await read_test_contextdir_file(
                        store_root, ContextId(run.context_id), "install.json"
                    )
                )
            assert run.execution_status is ContextExecutionStatus.IDLE, (
                run.execution_error
            )
        written = [path for path in probe_paths if path.exists()]
    finally:
        for path in probe_paths:
            if path.is_dir():
                path.rmdir()

    assert install["sync_exit_code"] == 0, install
    assert install["home_exit_code"] != 0, install
    assert install["library_exit_code"] != 0, install
    assert written == []


pytestmark = pytest.mark.contract_family("runtime.execution")
