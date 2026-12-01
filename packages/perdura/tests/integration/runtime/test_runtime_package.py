"""me.packages mutates only the invoking Task environment."""

from __future__ import annotations

import asyncio
import multiprocessing
import traceback
from multiprocessing.connection import Connection
from pathlib import Path

import anyio
import httpx
import pytest
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_app import create_test_http_app, http_app_token
from helpers.queued_inference import (
    execute_python_turn,
    scripted_inference,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.tool_sandbox_lane_support import (
    execute_agent_program,
    owned_context_permissions,
    scripted_agent_host,
)
from perdura.abi.execution.context import StepKernelCtx
from perdura.abi.execution.syscall import OperationOutcome, OperationPhase
from perdura.abi.plugin.package_runtime import (
    PackageAction,
    PreparedPackageExecution,
)
from perdura.abi.tool.handle_ready import RuntimePackageIdentity
from perdura.abi.tool.results import ShellResult
from perdura.infra.runtime.sandbox.shell_runtime_ports import ManagedPackageCommands
from perdura.kernel.context.state import ContextState
from perdura.kernel.run.models import SETTLED_RUN_PHASES, RunRecord
from perdura.primitive.identities import ContextId, OperationId, RunId
from perdura.sdk import Client, ContextCreateRequest, ContextCreateSpec, IdempotencyKey
from pydantic import BaseModel, ConfigDict, TypeAdapter
from returns.result import Success

_INSTALL = execute_python_turn(
    "Install a local distribution, import it in this Step and report it.",
    r"""import zipfile
wheel = "runtime_probe-1.0-py3-none-any.whl"
with zipfile.ZipFile(wheel, "w") as archive:
    archive.writestr("runtime_probe.py", "VALUE = 42\n")
    archive.writestr("runtime_probe-1.0.dist-info/METADATA", "Metadata-Version: 2.1\nName: runtime-probe\nVersion: 1.0\n")
    archive.writestr("runtime_probe-1.0.dist-info/WHEEL", "Wheel-Version: 1.0\nGenerator: probe\nRoot-Is-Purelib: true\nTag: py3-none-any\n")
    archive.writestr("runtime_probe-1.0.dist-info/RECORD", "")
installed = await me.packages.install(wheel)
receipt = await installed.get()
import runtime_probe
listed = await me.packages.list()
packages = await listed.get()
import json
before = next(row for row in json.loads(packages["stdout"]) if row["name"] == "runtime-probe")
removed = await me.packages.remove("runtime-probe")
removal = await removed.get()
after_handle = await me.packages.list()
after = await after_handle.get()
answer = {"value": runtime_probe.VALUE, "before": before, "present_after": any(row["name"] == "runtime-probe" for row in json.loads(after["stdout"]))}
""",
)
_RETURN_INSTALLED = execute_python_turn("Return the package report.", "return answer")


@pytest.mark.anyio
@pytest.mark.environment_install
@pytest.mark.parametrize(
    "permissions_off",
    (
        pytest.param(False, id="preview"),
        pytest.param(True, id="off", marks=pytest.mark.host_default_permissions),
    ),
)
async def test_package_install_is_importable_in_the_submitting_step(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, permissions_off: bool
) -> None:
    async with scripted_agent_host(
        store_root=tmp_path / "instance",
        monkeypatch=monkeypatch,
        responses=(_INSTALL, _RETURN_INSTALLED),
    ) as (client, inference):
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            run = await execute_agent_program(
                client,
                "install a local Python distribution",
                permissions=None if permissions_off else owned_context_permissions(),
            )
        assert inference.request_count == 2
    assert run.output == {
        "value": 42,
        "before": {"name": "runtime-probe", "version": "1.0"},
        "present_after": False,
    }


class _PackageCrashEvidence(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    context_id: ContextId
    run_id: RunId
    operation_id: OperationId
    identity: RuntimePackageIdentity


class _PackageCrashFailure(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    run: RunRecord


_PACKAGE_CRASH_RESULT = TypeAdapter(_PackageCrashEvidence | _PackageCrashFailure)


def _package_host_before_acknowledgement(
    store_root: str, connection: Connection, count_path: str
) -> None:
    """Hold the real command result at the host port, then let SIGKILL lose it.

    This follows the spawned real-Host crash boundary used by the native IM
    continuation recovery test. The port wrapper calls the original command;
    it does not substitute an install result or edit canonical operation facts.
    """

    async def run() -> None:
        monkeypatch = pytest.MonkeyPatch()
        original = ManagedPackageCommands.__call__
        app = create_test_http_app(Path(store_root))

        async def hold_result(
            self: ManagedPackageCommands,
            prepared: PreparedPackageExecution,
            ctx: StepKernelCtx,
            *,
            operation_id: str,
        ) -> ShellResult:
            action = prepared.command.action
            assert action is PackageAction.INSTALL
            counter = Path(count_path)
            previous = int(counter.read_text()) if counter.exists() else 0
            counter.write_text(str(previous + 1))
            result = await original(self, prepared, ctx, operation_id=operation_id)
            assert result.exit_code == 0, result
            snapshot = host_server_state(app).services.runtime.resident_state(
                ctx.context_id
            )
            operation = snapshot.operations.require(OperationId(operation_id))
            assert operation.phase is OperationPhase.EXECUTING
            identity = RuntimePackageIdentity.model_validate(
                operation.request.arguments["identity"]
            )
            evidence = _PackageCrashEvidence(
                context_id=ctx.context_id,
                run_id=ctx.run_id,
                operation_id=OperationId(operation_id),
                identity=identity,
            )
            connection.send_bytes(evidence.model_dump_json().encode("utf-8"))
            await asyncio.Event().wait()
            return result

        monkeypatch.setattr(ManagedPackageCommands, "__call__", hold_result)
        try:
            async with app.router.lifespan_context(app):
                async with Client.connect(
                    "http://perdura.test",
                    transport=httpx.ASGITransport(app=app),
                    token=http_app_token(app),
                ) as client:
                    result = await client.contexts.create(
                        ContextCreateRequest(
                            goal="install a local wheel across a Host crash",
                            spec=ContextCreateSpec(
                                model_id="fake-model",
                                mcp_servers=[],
                            ),
                        ),
                        idempotency_key=IdempotencyKey("package-crash-start"),
                    )
                    assert isinstance(result, Success), result
                    admitted = result.unwrap()
                    started = await wait_for_context_state(
                        host_server_state(app),
                        context_id=admitted.context_id,
                        predicate=lambda snapshot: bool(snapshot.runs),
                        what="the Context's initial execution to be admitted",
                    )
                    run_id = started.runs[0].invocation.run_id
                    terminal = await wait_for_context_state(
                        host_server_state(app),
                        context_id=admitted.context_id,
                        predicate=lambda snapshot: snapshot.run(run_id).phase
                        in SETTLED_RUN_PHASES,
                        what="package evidence or the child Run's terminal state",
                        run_id=run_id,
                    )
                    connection.send_bytes(
                        _PackageCrashFailure(run=terminal.run(run_id))
                        .model_dump_json()
                        .encode("utf-8")
                    )
                    await asyncio.Event().wait()
        finally:
            monkeypatch.undo()

    try:
        asyncio.run(run())
    except BaseException:
        Path(f"{count_path}.error").write_text(traceback.format_exc(), encoding="utf-8")
        raise
    finally:
        connection.close()


@pytest.mark.anyio
@pytest.mark.environment_install
async def test_restarted_package_operation_keeps_its_identity_without_replaying(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store_root = tmp_path / "package-crash-instance"
    counter = tmp_path / "actual-package-command-count"
    # Reuse the real local-wheel construction, stopping at the first Handle read.
    install = execute_python_turn(
        "Install the local wheel before the Host loses its acknowledgement.",
        _INSTALL.code.split("receipt =", 1)[0] + "await installed.get()",
    )
    async with scripted_inference(store_root, monkeypatch, (install,)):
        context = multiprocessing.get_context("spawn")
        receiving, sending = context.Pipe(duplex=False)
        process = context.Process(
            target=_package_host_before_acknowledgement,
            args=(str(store_root), sending, str(counter)),
        )
        process.start()
        sending.close()
        try:
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                try:
                    payload = await anyio.to_thread.run_sync(
                        receiving.recv_bytes, abandon_on_cancel=True
                    )
                except EOFError as error:
                    error_path = Path(f"{counter}.error")
                    detail = (
                        error_path.read_text()
                        if error_path.exists()
                        else str(process.exitcode)
                    )
                    raise AssertionError(
                        f"package crash Host exited before readiness: {detail}"
                    ) from error
            admitted = _PACKAGE_CRASH_RESULT.validate_json(payload)
            if isinstance(admitted, _PackageCrashFailure):
                pytest.fail(admitted.run.model_dump_json())
            context_id = admitted.context_id
            run_id = admitted.run_id
            operation_id = admitted.operation_id
            assert counter.read_text() == "1"
            assert process.is_alive()
            process.kill()
            await anyio.to_thread.run_sync(process.join, 10)
            assert not process.is_alive()
            assert process.exitcode is not None and process.exitcode != 0
        finally:
            if process.is_alive():
                process.kill()
            await anyio.to_thread.run_sync(process.join, 10)
            receiving.close()

        original = ManagedPackageCommands.__call__

        async def count_replayed_command(
            self: ManagedPackageCommands,
            prepared: PreparedPackageExecution,
            ctx: StepKernelCtx,
            *,
            operation_id: str,
        ) -> ShellResult:
            counter.write_text(str(int(counter.read_text()) + 1))
            return await original(self, prepared, ctx, operation_id=operation_id)

        monkeypatch.setattr(ManagedPackageCommands, "__call__", count_replayed_command)
        reopened = create_test_http_app(store_root)
        async with reopened.router.lifespan_context(reopened):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=reopened),
                base_url="http://perdura.test",
                headers={"Authorization": f"Bearer {http_app_token(reopened)}"},
            ) as dashboard:
                response = await dashboard.get(f"/ui-api/v1/contexts/{context_id}")
                assert response.status_code == 200, response.text

            def recovered_settled(snapshot: ContextState) -> bool:
                return (
                    snapshot.operations.require(operation_id).phase
                    is OperationPhase.SETTLED
                )

            recovered = await wait_for_context_state(
                host_server_state(reopened),
                context_id=context_id,
                predicate=recovered_settled,
                what="the original package operation to settle after Host loss",
                run_id=RunId(run_id),
            )
            operation = recovered.operations.require(OperationId(operation_id))
            assert operation.context_id == recovered.record.context_id
            assert operation.run_id == RunId(run_id)
            assert operation.outcome is OperationOutcome.OUTCOME_UNKNOWN
            assert (
                RuntimePackageIdentity.model_validate(
                    operation.request.arguments["identity"]
                )
                == admitted.identity
            )
            assert counter.read_text() == "1"
        assert counter.read_text() == "1"


pytestmark = pytest.mark.contract_family("runtime.host")


@pytest.mark.anyio
async def test_package_crash_wait_observes_child_run_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "failed-package-instance"
    counter = tmp_path / "command-count"
    failure = execute_python_turn(
        "Fail before starting the package operation.",
        "raise RunFailed('controlled package failure')",
    )
    async with scripted_inference(root, monkeypatch, (failure,)):
        context = multiprocessing.get_context("spawn")
        receiving, sending = context.Pipe(duplex=False)
        process = context.Process(
            target=_package_host_before_acknowledgement,
            args=(str(root), sending, str(counter)),
        )
        process.start()
        sending.close()
        try:
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                payload = await anyio.to_thread.run_sync(
                    receiving.recv_bytes, abandon_on_cancel=True
                )
            result = _PACKAGE_CRASH_RESULT.validate_json(payload)
            assert isinstance(result, _PackageCrashFailure)
            assert result.run.phase in SETTLED_RUN_PHASES
            assert result.run.error is not None
            assert counter.exists() is False
        finally:
            if process.is_alive():
                process.kill()
            await anyio.to_thread.run_sync(process.join, 10)
            receiving.close()


@pytest.mark.anyio
@pytest.mark.host_default_permissions
async def test_permissions_off_lists_packages_without_an_extra_grant(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    turns = (
        execute_python_turn(
            "List packages in this environment.",
            """import json
listed = await me.packages.list()
packages = await listed.get()
report = {"rows": json.loads(packages["stdout"])}
""",
        ),
        execute_python_turn("Return the observed package list.", "return report"),
    )
    async with scripted_agent_host(
        store_root=tmp_path / "instance", monkeypatch=monkeypatch, responses=turns
    ) as (client, _):
        result = await execute_agent_program(client, "list this environment's packages")
    assert isinstance(result.output, dict)
    assert isinstance(result.output["rows"], list)
