"""`perdura run` creates a workspace and its Agent settles execution.

The run is a real `perdura` process against a temporary Host. It states the
workspace it created and exits. The legacy returned workspace is reclaimed;
the native continuing workspace remains open after the Inference finishes.
"""

from __future__ import annotations

import sys
from pathlib import Path

import anyio
import pytest
from helpers.context_completion import RunOutcomeStatus, run_outcome
from helpers.execution_path import native_execution
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_app import create_test_http_app, http_app_token
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    execute_python_turn,
    return_expression,
    scripted_inference,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.served_http_app import serve_http_app
from helpers.subprocess_environment import host_subprocess_environment
from perdura.abi.context import ContextLifecycle
from perdura.primitive.identities import ContextId
from perdura.sdk import ContextCreated

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("cli.public")]


@local_launch_effect(
    LaunchEffect.PREPARED_RUNTIME,
    reason="Run the prepared perdura CLI against the scratch test Host with a synthetic credential; it issues Public API operations and installs nothing.",
)
async def _run(store_root: Path, base_url: str, token_file: Path) -> bytes:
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
    assert completed.returncode == 0, completed.stderr.decode("utf-8")[-4000:]
    return completed.stdout


async def test_a_returned_run_exits_and_its_workspace_is_reclaimed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store_root = tmp_path / "instance"
    async with scripted_inference(
        store_root,
        monkeypatch,
        (execute_python_turn("Answering.", return_expression('{"answer": 42}')),),
    ):
        app = create_test_http_app(store_root)
        async with app.router.lifespan_context(app):
            token_file = tmp_path / "api-token"
            token_file.write_text(http_app_token(app))
            token_file.chmod(0o600)
            async with serve_http_app(app) as base_url:
                with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    stdout = await _run(store_root, base_url, token_file)
                created = ContextCreated.model_validate_json(stdout)
                state = host_server_state(app)
                directory = state.services.runtime.state.contexts
                workspace_id = ContextId(str(created.context_id))
                assert (
                    directory.entry(workspace_id).intent.parent_context_id
                    == directory.personal_context_id
                )
                if native_execution():
                    settled = await wait_for_context_state(
                        state,
                        context_id=str(workspace_id),
                        predicate=lambda current: run_outcome(current).status
                        is RunOutcomeStatus.RETURNED,
                        what="the workspace inference to finish",
                    )
                    assert settled.record.lifecycle is ContextLifecycle.OPEN
                else:
                    settled = await wait_for_context_state(
                        state,
                        context_id=str(workspace_id),
                        predicate=lambda current: current.record.lifecycle
                        is ContextLifecycle.CLOSED,
                        what="Perdura reclaimed the run's workspace",
                    )
                outcome = run_outcome(settled)
                assert outcome.status is RunOutcomeStatus.RETURNED, outcome.error
                assert outcome.output == {"answer": 42}
