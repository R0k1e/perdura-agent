"""A CodeRun is committed before its runtime exists, and survives its boot.

A Context's code process is created on first need, when a committed CodeRun
asks for it. A failure to provision the Python environment, or a sandbox that
exits while it boots, settles that CodeRun without quarantining its Context:
the model reads the outcome and the next CodeRun starts a new process.
"""

from __future__ import annotations

import socket
import time
from pathlib import Path

import httpx
import pytest
from helpers.context_completion import (
    RunOutcomeStatus,
    run_outcome,
    wait_for_context_completion,
)
from helpers.context_view import view_context
from helpers.host_state import host_server_state
from helpers.http_app import create_test_http_app, http_app_token
from helpers.queued_inference import execute_python_turn, scripted_inference
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.context import ContextLifecycle
from perdura.infra.process.process_liveness import process_identity_still_alive
from perdura.infra.runtime.execution.task_environment import TaskEnvironmentManager
from perdura.infra.runtime.sandbox import process as sandbox_process
from perdura.infra.runtime.sandbox.bootstrap_view import BootstrapViewObservation
from perdura.kernel.context.code_run_state import CodeRunOutcome
from perdura.primitive.identities import ContextId
from perdura.sdk import (
    Client,
    ContextCreateRequest,
    ContextCreateSpec,
    IdempotencyKey,
)
from perdura.sdk import ContextId as SdkContextId
from returns.result import Success

_RETURN = execute_python_turn(
    "Return from the Run.", '"reachable"  # perdura-test: report returned'
)
# The first try names no report: its process does not start, and the model is
# asked again with that outcome.
_FIRST_TRY = execute_python_turn("Return from the Run.", '"reachable"')

_ISOLATED_BOOTSTRAP_ENTRY = "isolated_bootstrap.py"
# After the spawn owner exports its kernel view. Exit 78 is the sealed-runtime
# import failure, which settles as an unavailable environment rather than a
# recoverable sandbox death.
_BOOT_FAILURE_EXIT_CODE = 17


def _post_export_failure_root(workdir: Path) -> Path:
    """Plant a bootstrap that runs only after the isolated entry exports its view."""

    root = workdir / ".predecision-boot-failure"
    package = root
    for part in ("perdura", "infra", "runtime", "sandbox"):
        package = package / part
        package.mkdir(parents=True, exist_ok=True)
        (package / "__init__.py").write_text("", encoding="utf-8")
    (package / "bootstrap.py").write_text(
        f"raise SystemExit({_BOOT_FAILURE_EXIT_CODE})\n",
        encoding="utf-8",
    )
    return root


def _command_with_post_export_failure(command: list[str], workdir: Path) -> list[str]:
    entry_indexes = [
        index
        for index, argument in enumerate(command)
        if Path(argument).name == _ISOLATED_BOOTSTRAP_ENTRY
    ]
    if len(entry_indexes) != 1:
        raise AssertionError(
            "the sandbox command does not name its isolated bootstrap entry once"
        )
    runtime_index = entry_indexes[0] + 1
    if runtime_index >= len(command) or not Path(command[runtime_index]).is_absolute():
        raise AssertionError(
            "the sandbox command does not carry its sealed runtime root"
        )
    failure_root = _post_export_failure_root(workdir)
    if not failure_root.is_relative_to(workdir) or not failure_root.is_absolute():
        raise AssertionError(
            "the post-export failure root is outside the sandbox workdir"
        )
    failing = list(command)
    failing[runtime_index] = str(failure_root)
    return failing


class _FirstSandboxBootFailure:
    """Fail the first real bootstrap after it proves it is the spawn owner.

    The isolated entry exports its kernel view before it imports the sealed
    runtime. A command that exits before that export has no spawn identity
    left for the Host to check. The first command keeps the real isolated
    entry and points the post-export import at a module that exits before
    the transport connects. Later spawns keep the real runtime.
    """

    def __init__(self) -> None:
        self.spawn_count = 0
        self.failed_spawns: list[int] = []

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        original = sandbox_process.build_subprocess_cmd

        async def patched(*, workdir: Path, **arguments) -> list[str]:
            self.spawn_count += 1
            command = await original(workdir=workdir, **arguments)
            if self.spawn_count != 1:
                return command
            self.failed_spawns.append(self.spawn_count)
            return _command_with_post_export_failure(command, workdir)

        monkeypatch.setattr(sandbox_process, "build_subprocess_cmd", patched)


@pytest.mark.anyio
async def test_a_code_run_is_committed_before_its_runtime_is_provisioned(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store_root = tmp_path / "code-run-before-provisioning"
    runtime_holder = []
    claimed_at_provisioning: list[bool] = []

    async def failing_environment(
        self: TaskEnvironmentManager,
        *,
        context_id: ContextId,
        shared_dir: Path,
    ) -> None:
        del self, shared_dir
        snapshot = await view_context(runtime_holder[0], context_id)
        claimed_at_provisioning.append(bool(snapshot.running_code))
        raise RuntimeError("controlled Python-environment provisioning failure")

    monkeypatch.setattr(TaskEnvironmentManager, "ensure", failing_environment)
    async with scripted_inference(
        store_root, monkeypatch, (_RETURN, "The environment is not ready.")
    ):
        app = create_test_http_app(store_root)
        async with app.router.lifespan_context(app):
            host = host_server_state(app)
            runtime_holder.append(host.services.runtime)
            async with Client.connect(
                "http://perdura.test",
                transport=httpx.ASGITransport(app=app),
                token=http_app_token(app),
            ) as client:
                started_result = await client.contexts.create(
                    ContextCreateRequest(
                        instructions="verify a CodeRun precedes Python provisioning",
                        spec=ContextCreateSpec(model_id="fake-model", mcp_servers=()),
                    ),
                    idempotency_key=IdempotencyKey("run:code-run-before-provisioning"),
                )
                assert isinstance(started_result, Success), started_result
                started = started_result.unwrap()
                completed = await wait_for_context_completion(
                    client, SdkContextId(started.context_id)
                )
                assert isinstance(completed, Success), completed
                snapshot = await view_context(
                    host.services.runtime, ContextId(started.context_id)
                )

    settled = [(item.outcome, item.detail) for item in snapshot.code_run_ends]
    assert claimed_at_provisioning[:1] == [True], (claimed_at_provisioning, settled)
    assert settled and settled[0][0] is not CodeRunOutcome.SUCCEEDED, settled
    assert snapshot.record.lifecycle is ContextLifecycle.OPEN, settled


@pytest.mark.anyio
async def test_predecision_sandbox_boot_failure_continues_the_native_run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _assert_predecision_boot_failure_continues(tmp_path, monkeypatch)


@pytest.mark.anyio
async def test_a_boot_exit_before_view_publication_continues_the_native_run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The Host reaches view publication only after the acknowledged child exited."""
    acknowledge = sandbox_process.acknowledge_bootstrap_view
    held: list[bool] = []

    def acknowledge_then_outlive_the_child(
        channel: socket.socket, observation: BootstrapViewObservation
    ) -> None:
        acknowledge(channel, observation)
        if held:
            return
        held.append(True)
        deadline = time.monotonic() + RUNTIME_OBSERVATION_BUDGET_SECONDS
        while process_identity_still_alive(observation.spawn):
            if time.monotonic() > deadline:
                raise AssertionError("the acknowledged failing child never exited")
            time.sleep(0.01)

    monkeypatch.setattr(
        sandbox_process,
        "acknowledge_bootstrap_view",
        acknowledge_then_outlive_the_child,
    )
    await _assert_predecision_boot_failure_continues(tmp_path, monkeypatch)
    assert held == [True]


async def _assert_predecision_boot_failure_continues(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store_root = tmp_path / "predecision-sandbox-boot-failure"
    injector = _FirstSandboxBootFailure()
    injector.install(monkeypatch)
    async with scripted_inference(store_root, monkeypatch, (_FIRST_TRY, _RETURN)):
        app = create_test_http_app(store_root)
        async with app.router.lifespan_context(app):
            host = host_server_state(app)
            async with Client.connect(
                "http://perdura.test",
                transport=httpx.ASGITransport(app=app),
                token=http_app_token(app),
            ) as client:
                started_result = await client.contexts.create(
                    ContextCreateRequest(
                        instructions="recover from a sandbox that failed as it booted",
                        spec=ContextCreateSpec(model_id="fake-model", mcp_servers=()),
                    ),
                    idempotency_key=IdempotencyKey(
                        "run:predecision-sandbox-boot-failure"
                    ),
                )
                assert isinstance(started_result, Success), started_result
                started = started_result.unwrap()
                context_id = ContextId(started.context_id)
                completed = await wait_for_context_completion(
                    client, SdkContextId(started.context_id)
                )
                assert isinstance(completed, Success), completed
                snapshot = await view_context(host.services.runtime, context_id)

    assert injector.failed_spawns == [1]
    settled = [(item.outcome, item.detail) for item in snapshot.code_run_ends]
    # The CodeRun whose process exited as it booted is interrupted; the next
    # one runs on a new process.
    assert [outcome for outcome, _detail in settled] == [
        CodeRunOutcome.INTERRUPTED,
        CodeRunOutcome.SUCCEEDED,
    ], settled
    outcome = run_outcome(snapshot)
    assert outcome.status is RunOutcomeStatus.RETURNED, (outcome.error, settled)
    assert outcome.output == "reachable"


pytestmark = pytest.mark.contract_family("runtime.execution")
