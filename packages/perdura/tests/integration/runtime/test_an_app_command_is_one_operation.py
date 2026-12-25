"""One press of an App button is one Operation, whichever way it ends."""

import asyncio
import shutil
from concurrent.futures import ThreadPoolExecutor
from multiprocessing.connection import Connection
from pathlib import Path
from time import sleep

import anyio
import pytest
from fastapi.testclient import TestClient
from helpers.host_crash import hold_host_at_cut, kill_host_at_cut
from helpers.host_state import host_server_state
from helpers.http_app import (
    create_test_http_app,
    http_app_token,
    open_test_http_sync_client,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.served_http_app import serve_http_app, served_app_client
from perdura.abi.execution.plugin_operations import PluginAppTemplate
from perdura.abi.execution.syscall import AppPortOperationOrigin, OperationOutcome
from perdura.app.plugin_scaffold import PluginScaffoldRequest, render_plugin_scaffold
from perdura.infra.persistence.context.layout import context_app_data_dir
from perdura.infra.plugin.package_archive import build_canonical_plugin_package
from perdura.kernel.context.rows import OPERATION
from perdura.kernel.operation.records import NativeOperationRecord
from perdura.primitive.identities import ContextId, PluginName, PluginVersion

pytestmark = [
    pytest.mark.anyio,
    pytest.mark.contract_family("public.api"),
    pytest.mark.skipif(
        shutil.which("sandbox-exec") is None,
        reason="This acceptance case exercises the native macOS shell boundary",
    ),
]

_NAME = "ledger"
_VERSION = "1.0.0"
# It notes each start, then runs until the test removes the `hold` file.
_COMMAND = """import json
import sys
import time
from pathlib import Path

data = Path(json.load(sys.stdin)["data_dir"])
with (data / "starts").open("a") as starts:
    starts.write("started\\n")
while (data / "hold").exists():
    time.sleep(0.05)
print(json.dumps("counted"))
"""


def _workspace_with_the_app(client: TestClient, source: Path) -> str:
    """Install the App from files on disk and give one workspace its button."""

    scaffold = render_plugin_scaffold(
        PluginScaffoldRequest(
            name=PluginName(_NAME),
            version=PluginVersion(_VERSION),
            template=PluginAppTemplate.TOOL,
        )
    )
    for file in scaffold.files:
        target = source / file.relative_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(file.content, encoding="utf-8")
    (source / "commands/state.py").write_text(_COMMAND, encoding="utf-8")
    created = client.post(
        "/ui-api/v1/contexts",
        json={"name": "Counting"},
        headers={"Idempotency-Key": "create-the-workspace"},
    )
    assert created.is_success, created.text
    context = created.json()["context_id"]
    package = build_canonical_plugin_package(source).content
    uploaded = client.post(
        "/ui-api/v1/plugins/package",
        files={"file": ("app.zip", package, "application/zip")},
        headers={"Idempotency-Key": "upload-the-app"},
    )
    assert uploaded.is_success, uploaded.text
    plugins = f"/ui-api/v1/contexts/{context}/plugins"
    bound = client.patch(
        f"{plugins}/{_NAME}/binding",
        json={
            "expected_revision": client.get(plugins).json()["revision"],
            "decision": "bind",
            "version": _VERSION,
        },
        headers={"Idempotency-Key": "bind-the-app"},
    )
    assert bound.is_success, bound.text
    return context


def _button(applications: dict) -> str:
    (application,) = applications["items"]
    bridge = application["bridge"]
    (port,) = bridge["ports"]
    return f"/bridge/v1/plugin-ports/{bridge['token']}/{port}"


def _data(root: Path, context: str) -> Path:
    data = context_app_data_dir(root, ContextId(context), PluginName(_NAME))
    data.mkdir(parents=True, exist_ok=True)
    return data


def _press_and_hold(root: Path, connection: Connection, cut: str) -> None:
    del cut
    with open_test_http_sync_client(create_test_http_app(root)) as client:
        context = _workspace_with_the_app(client, root.parent / "app")
        url = _button(client.get(f"/ui-api/v1/contexts/{context}/applications").json())
        data = _data(root, context)
        (data / "hold").touch()
        ThreadPoolExecutor(1).submit(client.post, url, json={})
        while not (data / "starts").exists():
            sleep(0.02)
        hold_host_at_cut(connection, context.encode())


async def _presses(app, context: str, count: int) -> list[NativeOperationRecord]:
    """The rows of this App's presses, once so many of them have ended."""

    runtime = host_server_state(app).services.runtime
    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        while True:
            # The rows hold the ended calls too, which no open Context holds.
            rows_of_calls = await runtime.read(
                ContextId(context), lambda rows: rows.all(OPERATION)
            )
            presses = [
                operation
                for operation in rows_of_calls
                if isinstance(operation.origin, AppPortOperationOrigin)
            ]
            if sum(press.outcome is not None for press in presses) == count:
                return presses
            await anyio.sleep(0.02)


async def test_a_press_left_by_a_killed_host_is_unknown_and_not_repeated(
    tmp_path: Path,
) -> None:
    root = tmp_path / "instance"
    context = (await kill_host_at_cut(_press_and_hold, root, "running")).decode()
    data = _data(root, context)
    app = create_test_http_app(root)
    try:
        async with serve_http_app(app) as base_url, app.router.lifespan_context(app):
            async with served_app_client(base_url, token=http_app_token(app)) as client:
                (left,) = await _presses(app, context, 1)
                assert left.outcome is OperationOutcome.OUTCOME_UNKNOWN
                assert (data / "starts").read_text() == "started\n"

                # The button works again, and archiving stops a running press.
                (data / "hold").unlink()
                applications = await client.get(
                    f"/ui-api/v1/contexts/{context}/applications"
                )
                url = _button(applications.json())
                again = await client.post(url, json={})
                assert again.json() == "counted", again.text

                (data / "hold").touch()
                pressed = asyncio.create_task(client.post(url, json={}))
                with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    while (data / "starts").read_text().count("started") < 3:
                        await anyio.sleep(0.02)
                held = await host_server_state(app).services.runtime.current(
                    ContextId(context)
                )
                archived = await client.post(
                    f"/ui-api/v1/workspaces/{context}:archive",
                    json={"expected_revision": held.record.revision},
                    headers={"Idempotency-Key": "archive-the-workspace"},
                )
                assert archived.is_success, archived.text
                stopped = await pressed
                assert stopped.is_client_error, stopped.text
                problem = stopped.json()["detail"]["detail"]["app_port_problem"]
                assert problem["code"] == "command_outcome_unknown", problem
                rows = await _presses(app, context, 3)
                assert [row.outcome for row in rows] == [
                    OperationOutcome.OUTCOME_UNKNOWN,
                    OperationOutcome.SUCCEEDED,
                    OperationOutcome.OUTCOME_UNKNOWN,
                ]
    finally:
        (data / "hold").unlink(missing_ok=True)
