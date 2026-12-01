"""`perdura run` workspaces are reclaimed by Perdura once the run returned.

The run is a real `perdura` process against a temporary Host. Its Agent ends
with return; the run states the returned report and exits, and Perdura then
archives the workspace the run created, the empty `--worker` container
included. Nobody closes anything by hand.
"""

from __future__ import annotations

import sys
from pathlib import Path

import anyio
import pytest
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_app import create_test_http_app, http_app_token
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    execute_python_turn,
    scripted_inference,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.served_http_app import serve_http_app
from helpers.subprocess_environment import host_subprocess_environment
from perdura.abi.context import ContextLifecycle
from perdura.primitive.identities import ContextId
from perdura.sdk import ContextCompletionReport, ContextGoalStatus

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("cli.public")]


@local_launch_effect(
    LaunchEffect.PREPARED_RUNTIME,
    reason="Run the prepared perdura CLI against the scratch test Host with a synthetic credential; it issues Public API operations and installs nothing.",
)
async def _run(store_root: Path, base_url: str, token_file: Path, *layer: str) -> bytes:
    completed = await anyio.run_process(
        [
            sys.executable,
            "-m",
            "perdura",
            "run",
            "Answer once",
            *layer,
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
    assert completed.returncode == 0, completed.stderr.decode("utf-8")[-4000:]
    return completed.stdout


@pytest.mark.parametrize("layer", ((), ("--worker",)), ids=("workspace", "worker"))
async def test_a_returned_run_exits_and_its_workspace_is_reclaimed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, layer: tuple[str, ...]
) -> None:
    store_root = tmp_path / "instance"
    async with scripted_inference(
        store_root,
        monkeypatch,
        (execute_python_turn("Answering.", 'return {"answer": 42}'),),
    ):
        app = create_test_http_app(store_root)
        async with app.router.lifespan_context(app):
            token_file = tmp_path / "api-token"
            token_file.write_text(http_app_token(app))
            token_file.chmod(0o600)
            async with serve_http_app(app) as base_url:
                with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    stdout = await _run(store_root, base_url, token_file, *layer)
                report = ContextCompletionReport.model_validate_json(stdout)
                assert report.status is ContextGoalStatus.RETURNED, report
                assert report.output == {"answer": 42}, report
                state = host_server_state(app)
                run_state = state.services.runtime.resident_state(
                    ContextId(str(report.context_id))
                )
                directory = state.services.runtime.state.contexts
                workspace_id = (
                    run_state.record.parent_context_id
                    if layer
                    else run_state.record.context_id
                )
                assert workspace_id is not None
                assert (
                    directory.entry(workspace_id).intent.parent_context_id
                    == directory.personal_context_id
                )
                for context_id in {workspace_id, run_state.record.context_id}:
                    closed = await wait_for_context_state(
                        state,
                        context_id=str(context_id),
                        predicate=lambda current: current.record.lifecycle
                        is ContextLifecycle.CLOSED,
                        what="Perdura reclaimed the run's workspace",
                    )
                    outcome = closed.record.goal_outcome
                    # The container has no goal; the run's own goal stays returned.
                    assert outcome is None or outcome.kind.value == "returned"
