"""A Plugin's dependencies install as one Operation of the Host, whole or not at all.

The installer is an executable `uv` on PATH that works offline: it fails while
a marker file exists, waits half-way through its copy while another does, and
otherwise writes the distribution where it is told. Any other use of `uv`
reaches the real one. The Host, its store, the CLI and the killed process are real.
"""

from __future__ import annotations

import asyncio
import errno
import os
import shutil
import sqlite3
import sys
from importlib.metadata import PackageNotFoundError, distributions, version
from multiprocessing.connection import Connection
from pathlib import Path

import aiosqlite
import anyio
import httpx
import pytest
from fastapi import FastAPI
from helpers.host_crash import hold_host_at_cut, kill_host_at_cut
from helpers.host_state import host_server_state
from helpers.http_app import create_test_http_app, http_app_token
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.subprocess_environment import subprocess_environment
from perdura.abi.execution.syscall import (
    HostOperationOrigin,
    OperationOutcome,
    OperationPhase,
)
from perdura.abi.plugin.manifest import PluginManifest
from perdura.bootstrap.application_host import ShutdownClock
from perdura.contracts.dashboard.plugins import (
    DashboardPluginDependencyView,
    PluginDependencyState,
)
from perdura.infra.persistence.instance.store_layout import (
    instance_cache_root,
    instance_plugin_python_root,
    instance_replaced_plugin_python_root,
)
from perdura.infra.persistence.message_log.record_payload import unpack_record_payload
from perdura.infra.plugin.dependency_installation import PLUGIN_DEPENDENCIES_INSTALL
from perdura.infra.runtime.builtin_plugin_packages import (
    shipped_builtin_plugin_packages,
)
from perdura.kernel.context.rows import CODE_RUN_CLAIM, CODE_RUN_SETTLEMENT, OPERATION
from perdura.kernel.operation.records import NativeOperationRecord
from perdura.primitive.identities import ContextId

pytestmark = pytest.mark.anyio

_RELEASED_V014 = (
    Path(__file__).parents[2]
    / "fixtures/persisted/released_step_work_1/three_steps/instance"
)

_UV = """#!{python}
import os, re, sys, time
from pathlib import Path
if "--target" not in sys.argv:
    os.execv({uv!r}, [{uv!r}, *sys.argv[1:]])
here = Path(__file__).parent
with (here / "runs").open("a") as runs:
    runs.write("x")
if (here / "offline").exists():
    sys.exit("error: the package index cannot be reached")
root = Path(sys.argv[sys.argv.index("--target") + 1])
name, version = re.match(r"([\\w-]+)[^\\d]*([\\d.]+)", sys.argv[-1]).groups()
(root / "half.py").write_text("")
if (here / "held").exists():
    (here / "waiting").touch()
    while (here / "held").exists():
        time.sleep(0.02)
(root / "half.py").rename(root / "whole.py")
(root / f"{{name.replace('-', '_')}}.py").write_text("")
info = root / f"{{name.replace('-', '_')}}-{{version}}.dist-info"
info.mkdir()
(info / "METADATA").write_text(
    f"Metadata-Version: 2.1\\nName: {{name}}\\nVersion: {{version}}\\n"
)
"""


def _manifest(name: str) -> PluginManifest:
    return next(
        package.manifest
        for package in shipped_builtin_plugin_packages()
        if package.manifest.name == name
    )


def _offline(root: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Put the installer on PATH and let only what it installed be there."""

    tools = root.parent / "tools"
    if not tools.exists():
        tools.mkdir()
        uv = tools / "uv"
        uv.write_text(_UV.format(python=sys.executable, uv=shutil.which("uv")))
        uv.chmod(0o755)
        (tools / "runs").touch()
    monkeypatch.setenv("PATH", f"{tools}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("PYTHONPATH", os.environ.get("PYTHONPATH", ""))
    monkeypatch.setattr(sys, "path", list(sys.path))

    def installed(package: str) -> str:
        if package not in {"lark-oapi", "playwright"}:
            return version(package)
        site = str(instance_plugin_python_root(root))
        for found in distributions(name=package, path=[site]):
            return found.version
        raise PackageNotFoundError(package)

    monkeypatch.setattr(
        "perdura.infra.plugin.validation_rules.distribution_version", installed
    )
    return tools


def _client(app: FastAPI) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        base_url="http://perdura.test",
        transport=httpx.ASGITransport(app=app),
        headers={"Authorization": f"Bearer {http_app_token(app)}"},
    )


async def _asked(
    client: httpx.AsyncClient, plugin: str = "feishu", action: str = ""
) -> DashboardPluginDependencyView:
    path = f"/ui-api/v1/plugins/{plugin}/{_manifest(plugin).version}/dependencies"
    response = (
        await client.post(
            f"{path}/{action}", headers={"Idempotency-Key": os.urandom(8).hex()}
        )
        if action
        else await client.get(path)
    )
    assert response.status_code == 200, response.text
    return DashboardPluginDependencyView.model_validate_json(response.content)


async def _ended(client: httpx.AsyncClient) -> DashboardPluginDependencyView:
    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        while True:
            view = await _asked(client)
            if view.state is not PluginDependencyState.INSTALLING:
                return view
            await anyio.sleep(0.02)


async def _waits(tools: Path) -> None:
    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        while not (tools / "waiting").exists():
            await anyio.sleep(0.02)


async def _personal_install_rows(
    app: FastAPI, client: httpx.AsyncClient
) -> tuple[tuple[NativeOperationRecord, ...], int, int]:
    contexts = host_server_state(app).services.runtime.contexts
    personal = await client.get("/ui-api/v1/personal-context")
    context_id = ContextId(personal.json()["context_id"])
    return await contexts.read(
        context_id,
        lambda rows: (
            tuple(
                operation
                for operation in rows.all(OPERATION)
                if operation.request.name == PLUGIN_DEPENDENCIES_INSTALL
            ),
            len(rows.all(CODE_RUN_CLAIM)),
            len(rows.all(CODE_RUN_SETTLEMENT)),
        ),
    )


async def test_a_failed_installation_names_its_cause_and_a_retry_installs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "instance"
    tools = _offline(root, monkeypatch)
    (tools / "offline").touch()
    stop = ShutdownClock()
    app = create_test_http_app(root, shutdown_clock=stop)
    async with app.router.lifespan_context(app), _client(app) as client:
        assert (await _asked(client)).state is PluginDependencyState.MISSING
        await _asked(client, action="install")
        failed = await _ended(client)
        assert failed.state is PluginDependencyState.FAILED
        assert "the package index cannot be reached" in (failed.failure or "")
        assert not instance_plugin_python_root(root).exists()
        assert stop.restart is None

        (tools / "offline").unlink()
        await _asked(client, action="install")
        assert (await _ended(client)).state is PluginDependencyState.RESTARTING
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            while stop.restart is None:
                await anyio.sleep(0.02)
        operations, running_code, settled_code = await _personal_install_rows(
            app, client
        )
        # The Host's own work is no input of the Personal Agent.
        assert running_code == 0
        assert settled_code == 0
        assert all(isinstance(op.origin, HostOperationOrigin) for op in operations)
        assert [op.outcome for op in operations] == [
            OperationOutcome.FAILED,
            OperationOutcome.SUCCEEDED,
        ]
        assert not instance_replaced_plugin_python_root(root).exists()

    reopened = create_test_http_app(root)
    async with (
        reopened.router.lifespan_context(reopened),
        _client(reopened) as client,
    ):
        assert (await _asked(client)).state is PluginDependencyState.READY


async def test_concurrent_requests_join_exclude_others_and_cancel_in_the_middle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "instance"
    tools = _offline(root, monkeypatch)
    site = instance_plugin_python_root(root)
    site.mkdir(parents=True)
    (site / "earlier.py").write_text("kept = True\n")
    (tools / "held").touch()
    app = create_test_http_app(root)
    async with app.router.lifespan_context(app), _client(app) as client:
        first, second = await asyncio.gather(
            _asked(client, action="install"),
            _asked(client, action="install"),
        )
        assert first.state is PluginDependencyState.INSTALLING
        assert second.state is PluginDependencyState.INSTALLING
        await _waits(tools)
        other = _manifest("tool-browser")
        refused = await client.post(
            f"/ui-api/v1/plugins/{other.name}/{other.version}/dependencies/install",
            headers={"Idempotency-Key": "other"},
        )
        assert refused.status_code >= 400
        assert "feishu" in refused.text
        cancelled = await _asked(client, action="cancel")
        assert cancelled.state is PluginDependencyState.MISSING
        assert (tools / "runs").read_text() == "x"
        assert [item.name for item in site.iterdir()] == ["earlier.py"]
        operations, _, _ = await _personal_install_rows(app, client)
        assert [op.outcome for op in operations] == [OperationOutcome.CANCELLED]

        (tools / "held").unlink()
        await _asked(client, action="install")
        assert (await _ended(client)).state is PluginDependencyState.RESTARTING
        assert (site / "earlier.py").is_file()
        assert (site / "whole.py").is_file()


async def test_the_command_line_and_running_host_exclude_each_other(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "instance"
    tools = _offline(root, monkeypatch)
    site = instance_plugin_python_root(root)
    site.mkdir(parents=True)
    (site / "earlier.py").write_text("kept = True\n")
    (tools / "held").touch()
    cli_argv = [
        sys.executable,
        "-m",
        "perdura",
        "--instance",
        str(root),
        "plugin-deps",
        "install",
        "feishu",
    ]
    cli_env = subprocess_environment(PATH=os.environ["PATH"])
    app = create_test_http_app(root)
    async with app.router.lifespan_context(app), _client(app) as client:
        # Host installs while CLI tries to install on the same Instance.
        await _asked(client, action="install")
        await _waits(tools)
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            refused_cli = await anyio.run_process(cli_argv, env=cli_env, check=False)
        assert refused_cli.returncode != 0
        assert (
            "another installation of Plugin dependencies is running"
            in refused_cli.stderr.decode("utf-8", errors="replace")
        )
        await _asked(client, action="cancel")
        (tools / "waiting").unlink(missing_ok=True)

        # CLI installs while the running Host tries to install from the Dashboard.
        async with await anyio.open_process(cli_argv, env=cli_env) as cli_process:
            await _waits(tools)
            await _asked(client, action="install")
            failed = await _ended(client)
            assert failed.state is PluginDependencyState.FAILED
            assert "another installation of Plugin dependencies is running" in (
                failed.failure or ""
            )
            (tools / "held").unlink()
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                exit_code = await cli_process.wait()
            assert exit_code == 0
        assert (site / "earlier.py").is_file()
        assert (site / "whole.py").is_file()
        assert not (site / "half.py").exists()
        assert not instance_replaced_plugin_python_root(root).exists()


async def test_disk_full_while_copying_fails_the_operation_and_keeps_packages(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "instance"
    _offline(root, monkeypatch)
    site = instance_plugin_python_root(root)
    site.mkdir(parents=True)
    (site / "earlier.py").write_text("kept = True\n")
    real_copytree = shutil.copytree
    fail_copy = True

    def copytree_or_full(src: Path, dst: Path, *, symlinks: bool = False) -> Path:
        if fail_copy and Path(src) == site:
            Path(dst).mkdir(parents=True, exist_ok=True)
            (Path(dst) / "partial.py").write_text("half")
            raise shutil.Error(
                [
                    (
                        str(Path(src) / "earlier.py"),
                        str(Path(dst) / "earlier.py"),
                        os.strerror(errno.ENOSPC),
                    )
                ]
            )
        return real_copytree(src, dst, symlinks=symlinks)

    monkeypatch.setattr("shutil.copytree", copytree_or_full)
    app = create_test_http_app(root)
    async with app.router.lifespan_context(app), _client(app) as client:
        await _asked(client, action="install")
        failed = await _ended(client)
        assert failed.state is PluginDependencyState.FAILED
        assert "No space left on device" in (failed.failure or "")
        assert [item.name for item in site.iterdir()] == ["earlier.py"]
        assert not instance_replaced_plugin_python_root(root).exists()
        staging = instance_cache_root(root) / "plugin-python"
        assert not list(staging.glob("staging-*"))

        fail_copy = False
        await _asked(client, action="install")
        assert (await _ended(client)).state is PluginDependencyState.RESTARTING
        assert (site / "earlier.py").is_file()
        assert (site / "whole.py").is_file()


def _killed_installation(root: Path, connection: Connection, cut: str) -> None:
    """Hold the Host around a commit of the installation, or around its publishing."""

    side, stage = cut.split(" ")
    commit = aiosqlite.Connection.commit
    rename = Path.rename
    wanted = OperationPhase.EXECUTING if stage == "start" else OperationPhase.SETTLED

    async def commit_at_cut(database: aiosqlite.Connection) -> None:
        try:
            rows = await database.execute_fetchall(
                "SELECT body FROM object WHERE kind = 'operation'"
            )
        except sqlite3.OperationalError:
            rows = []
        records = (
            NativeOperationRecord.model_validate_json(unpack_record_payload(row[0]))
            for row in rows
        )
        reached = stage in {"start", "end"} and any(
            item.request.name == PLUGIN_DEPENDENCIES_INSTALL and item.phase is wanted
            for item in records
        )
        if reached and side == "before":
            hold_host_at_cut(connection, b"")
        await commit(database)
        if reached:
            hold_host_at_cut(connection, b"")

    def rename_at_cut(path: Path, target: Path) -> Path:
        renamed = rename(path, target)
        if (
            stage == "publishing"
            and side == "during"
            and target == instance_replaced_plugin_python_root(root)
        ):
            hold_host_at_cut(connection, b"")
        if (
            stage == "publishing"
            and side == "after"
            and target == instance_plugin_python_root(root)
        ):
            hold_host_at_cut(connection, b"")
        return renamed

    async def run() -> None:
        with pytest.MonkeyPatch.context() as monkeypatch:
            tools = _offline(root, monkeypatch)
            monkeypatch.setattr(aiosqlite.Connection, "commit", commit_at_cut)
            monkeypatch.setattr(Path, "rename", rename_at_cut)
            app = create_test_http_app(root)
            async with (
                app.router.lifespan_context(app),
                _client(app) as client,
            ):
                if stage == "copy":
                    (tools / "held").touch()
                await _asked(client, action="install")
                if stage == "copy":
                    await _waits(tools)
                    hold_host_at_cut(connection, b"")
                await _ended(client)
                await anyio.sleep(RUNTIME_OBSERVATION_BUDGET_SECONDS)
        raise AssertionError(f"The installation missed its cut: {cut}")

    asyncio.run(run())


@pytest.mark.parametrize(
    ("cut", "runs", "state", "outcome"),
    [
        ("before start", "", PluginDependencyState.MISSING, None),
        (
            "after start",
            "",
            PluginDependencyState.FAILED,
            OperationOutcome.OUTCOME_UNKNOWN,
        ),
        (
            "during copy",
            "x",
            PluginDependencyState.FAILED,
            OperationOutcome.OUTCOME_UNKNOWN,
        ),
        (
            "during publishing",
            "x",
            PluginDependencyState.FAILED,
            OperationOutcome.OUTCOME_UNKNOWN,
        ),
        (
            "after publishing",
            "x",
            PluginDependencyState.READY,
            OperationOutcome.OUTCOME_UNKNOWN,
        ),
        (
            "before end",
            "x",
            PluginDependencyState.READY,
            OperationOutcome.OUTCOME_UNKNOWN,
        ),
        ("after end", "x", PluginDependencyState.READY, OperationOutcome.SUCCEEDED),
    ],
)
async def test_a_killed_host_leaves_whole_packages_and_cleans_replaced_and_staging(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    cut: str,
    runs: str,
    state: PluginDependencyState,
    outcome: OperationOutcome | None,
) -> None:
    root = tmp_path / "instance"
    tools = _offline(root, monkeypatch)
    site = instance_plugin_python_root(root)
    site.mkdir(parents=True)
    (site / "earlier.py").write_text("kept = True\n")
    await kill_host_at_cut(_killed_installation, root, cut)
    (tools / "held").unlink(missing_ok=True)

    app = create_test_http_app(root)
    async with app.router.lifespan_context(app), _client(app) as client:
        view = await _ended(client)
        assert view.state is state
        if state is PluginDependencyState.FAILED:
            assert "Host stopped" in (view.failure or "")
        operations, _, _ = await _personal_install_rows(app, client)
        assert [op.outcome for op in operations] == (
            [] if outcome is None else [outcome]
        )
        assert (tools / "runs").read_text() == runs
        # Startup restored or removed plugin-python-replaced and reclaimed staging.
        assert not instance_replaced_plugin_python_root(root).exists()
        staging = instance_cache_root(root) / "plugin-python"
        assert not list(staging.glob("staging-*"))
        assert (site / "earlier.py").read_text() == "kept = True\n"
        assert not (site / "half.py").exists()
        if state is not PluginDependencyState.READY:
            assert not (site / "whole.py").exists()
            await _asked(client, action="install")
            assert (await _ended(client)).state is PluginDependencyState.RESTARTING
        assert (site / "whole.py").is_file()
        assert (site / "earlier.py").is_file()
        assert not instance_replaced_plugin_python_root(root).exists()


async def test_a_v0_1_4_store_opens_and_installs_plugin_dependencies(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "instance"
    shutil.copytree(_RELEASED_V014, root)
    _offline(root, monkeypatch)
    stop = ShutdownClock()
    app = create_test_http_app(root, shutdown_clock=stop)
    async with app.router.lifespan_context(app), _client(app) as client:
        assert (await _asked(client)).state is PluginDependencyState.MISSING
        await _asked(client, action="install")
        assert (await _ended(client)).state is PluginDependencyState.RESTARTING
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            while stop.restart is None:
                await anyio.sleep(0.02)
        operations, _, _ = await _personal_install_rows(app, client)
        assert [op.outcome for op in operations] == [OperationOutcome.SUCCEEDED]
        assert all(isinstance(op.origin, HostOperationOrigin) for op in operations)

    reopened = create_test_http_app(root)
    async with (
        reopened.router.lifespan_context(reopened),
        _client(reopened) as client,
    ):
        assert (await _asked(client)).state is PluginDependencyState.READY
        assert (instance_plugin_python_root(root) / "whole.py").is_file()
