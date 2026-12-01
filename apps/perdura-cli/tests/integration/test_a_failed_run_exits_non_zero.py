"""`perdura run` exits non-zero when its goal failed, and still states the report.

The run is a real `perdura` process against a temporary Host. An Agent that
claims failure and a provider that refuses every request each end the goal
failed, the second with the system cause `infra_failure`; the run states the
failed report on standard output and exits with the failure status.
"""

from __future__ import annotations

import sys
from pathlib import Path

import anyio
import pytest
from helpers.http_app import create_test_http_app, http_app_token
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    ScriptedTurn,
    execute_python_turn,
    scripted_inference,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.served_http_app import serve_http_app
from helpers.subprocess_environment import host_subprocess_environment
from perdura.sdk import ContextCompletionReport, ContextGoalErrorCode, ContextGoalStatus

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("cli.public")]

_PROVIDER_REJECTS_THE_REQUEST = 401


@local_launch_effect(
    LaunchEffect.PREPARED_RUNTIME,
    reason="Run the prepared perdura CLI against the scratch test Host with a synthetic credential; it issues Public API operations and installs nothing.",
)
async def _run(store_root: Path, base_url: str, token_file: Path) -> tuple[int, bytes]:
    completed = await anyio.run_process(
        [
            sys.executable,
            "-m",
            "perdura",
            "run",
            "Answer once",
            "--model",
            SCRIPTED_MODEL_ID,
            "--mcp-servers",
            "[]",
            "--connect",
            base_url,
            "--api-token-file",
            str(token_file),
        ],
        env=host_subprocess_environment(PERDURA_INSTANCE_DIR=str(store_root)),
        check=False,
    )
    return completed.returncode, completed.stdout


@pytest.mark.parametrize(
    ("turn", "code"),
    (
        (
            execute_python_turn("Giving up.", 'raise RunFailed("nothing to answer")'),
            ContextGoalErrorCode.RUN_FAILURE,
        ),
        (_PROVIDER_REJECTS_THE_REQUEST, ContextGoalErrorCode.INFRA_FAILURE),
    ),
    ids=("agent-claimed", "provider-fault"),
)
async def test_a_failed_goal_ends_the_run_with_a_failure_status(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    turn: ScriptedTurn,
    code: ContextGoalErrorCode,
) -> None:
    store_root = tmp_path / "instance"
    async with scripted_inference(store_root, monkeypatch, (turn,)):
        app = create_test_http_app(store_root)
        async with app.router.lifespan_context(app):
            token_file = tmp_path / "api-token"
            token_file.write_text(http_app_token(app))
            token_file.chmod(0o600)
            async with serve_http_app(app) as base_url:
                with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    status, stdout = await _run(store_root, base_url, token_file)
    report = ContextCompletionReport.model_validate_json(stdout)
    assert report.status is ContextGoalStatus.FAILED, report
    assert report.error is not None
    assert report.error.code is code
    assert status not in {0, 2}, report
