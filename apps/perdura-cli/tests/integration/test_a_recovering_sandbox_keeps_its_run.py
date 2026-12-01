"""The CLI waits through replacement executions in one Context.

A sandbox death stops the affected execution. The Context completion waiter
continues through admitted recovery and reports the final goal or execution error.
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import anyio
import pytest
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    configure_local_provider,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.subprocess_environment import host_subprocess_environment

from packages.perdura.tests.helpers.sandbox_killing_inference import (
    KILL_ON_EVERY_REQUEST_AFTER_THE_FIRST,
    KILL_ON_THE_SECOND_REQUEST,
    PROVIDER_HOLD_AFTER_THE_KILL_SECONDS,
    RECORD_PROGRESS,
    TRIVIAL_STEP,
    SandboxKillingInferenceServer,
    step_execution_overlay,
    write_runtime_overlay,
)
from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

# This test runs a real Step, which seeds a Task environment by rebuilding the
# `perdura` wheel -- and that build refuses without the Dashboard bundle the
# wheel force-includes. The dependency is declared rather than assumed present.
pytestmark = [
    pytest.mark.usefixtures("dashboard_release_input"),
    pytest.mark.contract_family("cli.public"),
]

_RUN_TIMEOUT_SECONDS = RUNTIME_OBSERVATION_BUDGET_SECONDS

# A scenario that constructs one sandbox death must not have a second way to
# fail, so the operation budget is one no ordinary Step can miss.
_UNMISSABLE_OPERATION_BUDGET_SECONDS = 600.0


@local_launch_effect(
    LaunchEffect.PREPARED_RUNTIME,
    reason="The resolved uv executable runs the fixed --no-sync perdura run command against the exact runtime prepared by the selector; it does not synchronize packages.",
)
async def _run_one_shot(
    store_root: Path,
    inference: SandboxKillingInferenceServer,
    monkeypatch: pytest.MonkeyPatch,
    *,
    max_system_recovery_restarts: int,
    max_steps_without_progress: int = 3,
) -> tuple[int, dict[str, object], str]:
    """Run `perdura run` exactly as a consumer does.

    Returns the exit status, the one Context completion report parsed off stdout, and stderr.
    """

    await configure_local_provider(store_root, inference.port, monkeypatch)
    write_runtime_overlay(
        store_root,
        step_execution_overlay(
            operation_timeout_seconds=_UNMISSABLE_OPERATION_BUDGET_SECONDS,
            max_system_recovery_restarts=max_system_recovery_restarts,
            max_steps_without_progress=max_steps_without_progress,
        ),
    )
    uv_executable = shutil.which("uv")
    if uv_executable is None:
        raise RuntimeError("test setup requires the uv executable on PATH")
    env = host_subprocess_environment(
        PERDURA_INSTANCE_DIR=str(store_root),
        OPENAI_API_KEY="local-test-key",  # pragma: allowlist secret
    )
    with anyio.fail_after(_RUN_TIMEOUT_SECONDS):
        completed = await anyio.run_process(
            [
                uv_executable,
                "run",
                "--no-sync",
                "perdura",
                "run",
                "lose the sandbox mid-Step and finish anyway",
                "--model",
                SCRIPTED_MODEL_ID,
                "--mcp-servers",
                "[]",
            ],
            env=env,
            check=False,
        )
    stdout = completed.stdout.decode("utf-8")
    stderr = completed.stderr.decode("utf-8")
    assert "Future exception was never retrieved" not in stderr, stderr
    try:
        result = json.loads(stdout)
    except json.JSONDecodeError as error:
        raise AssertionError(
            "perdura run did not print its JSON result; "
            f"returncode={completed.returncode} stderr={stderr[-4000:]}"
        ) from error
    return completed.returncode, result, stderr


@pytest.mark.anyio
async def test_a_run_whose_sandbox_dies_finishes_on_the_replacement_attempt(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store_root = tmp_path / "instance"
    # Three turns for the two Steps the first attempt runs: the replacement
    # attempt runs a third Step, and that Step takes a turn.
    with SandboxKillingInferenceServer(
        (RECORD_PROGRESS, TRIVIAL_STEP, TRIVIAL_STEP),
        kills=KILL_ON_THE_SECOND_REQUEST,
        hold_seconds=PROVIDER_HOLD_AFTER_THE_KILL_SECONDS,
    ) as inference:
        returncode, result, stderr = await _run_one_shot(
            store_root, inference, monkeypatch, max_system_recovery_restarts=3
        )

    assert inference.kills == 1, (
        "the sandbox was never killed, so this run proves nothing: "
        f"kill_failure={inference.kill_failure!r}"
    )
    assert (returncode, result["status"]) == (0, "returned"), (
        f"returncode={returncode} result={result!r} stderr={stderr[-4000:]}"
    )


@pytest.mark.anyio
async def test_a_run_whose_recovery_is_exhausted_reports_the_sandbox_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store_root = tmp_path / "instance"
    with SandboxKillingInferenceServer(
        (RECORD_PROGRESS, TRIVIAL_STEP, TRIVIAL_STEP),
        kills=KILL_ON_EVERY_REQUEST_AFTER_THE_FIRST,
        hold_seconds=PROVIDER_HOLD_AFTER_THE_KILL_SECONDS,
    ) as inference:
        _returncode, result, stderr = await _run_one_shot(
            store_root,
            inference,
            monkeypatch,
            max_system_recovery_restarts=0,
            # The first death is a new observation; the second repeats it.
            max_steps_without_progress=1,
        )

    assert inference.kills == 2, (
        "the sandbox was not killed twice, so the no-progress limit was "
        "never approached: "
        f"kill_failure={inference.kill_failure!r}"
    )
    assert result["execution_error"]["code"] == "limit_killed", (
        f"result={result!r} stderr={stderr[-4000:]}"
    )
