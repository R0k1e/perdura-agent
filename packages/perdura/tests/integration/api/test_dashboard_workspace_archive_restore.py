"""Dashboard archive stops a workspace; restore from the archived view reopens it."""

from __future__ import annotations

from pathlib import Path

import anyio
import pytest
from helpers.host_context_observation import wait_for_context_state, wait_for_run_phase
from helpers.host_state import host_server_state
from helpers.http_app import create_test_http_app, http_app_token
from helpers.queued_inference import execute_python_turn, scripted_inference
from helpers.served_http_app import serve_http_app, served_app_client
from helpers.subprocess_environment import node_executable, subprocess_environment
from perdura.abi.execution.run_phase import RunPhase
from perdura.kernel.run.models import SETTLED_RUN_PHASES
from perdura.primitive.identities import ContextId, RunId
from perdura.sdk import (
    Client,
    ContextCreateRequest,
    ContextCreateSpec,
    IdempotencyKey,
)
from perdura.sdk import (
    ContextId as SdkContextId,
)
from pydantic import BaseModel, ConfigDict
from returns.result import Success

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("public.api")]

_PARK_RUN = execute_python_turn(
    "Park so the directory can archive a live workspace.", "await suspend()"
)


class _ArchiveObservation(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    context_id: str
    archived_then_restored: bool
    api_requests: tuple[dict[str, str], ...]
    mutating_api_requests: tuple[dict[str, str], ...]


@local_launch_effect(
    LaunchEffect.PREPARED_RUNTIME,
    reason="Run the checked-in workspaceArchiveRestoreFlow.mjs browser observation with prepared Node, Playwright and Chromium against the scratch test server; the runner and authentication helper issue browser/API operations, not package installation.",
)
async def _observe_browser_archive(
    *, base_url: str, context_id: str, token: str
) -> _ArchiveObservation:
    completed = await anyio.run_process(
        [
            node_executable(),
            "apps/dashboard-web/tests/integration/workspaceArchiveRestoreFlow.mjs",
            base_url,
            context_id,
        ],
        env={
            **subprocess_environment(also_forwarding=("PERDURA_BROWSER_CAPTURE_DIR",)),
            "PERDURA_TEST_API_TOKEN": token,
        },
        check=False,
    )
    if completed.returncode != 0:
        raise AssertionError(
            "test_dashboard_workspace_archive_restore._observe_browser_archive: "
            f"reason=browser runner exited with {completed.returncode}; "
            f"context=stderr={completed.stderr.decode('utf-8')[-4000:]!r}"
        )
    return _ArchiveObservation.model_validate_json(completed.stdout)


async def test_workspace_archive_and_restore_from_the_directory(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store_root = tmp_path / "instance"
    async with scripted_inference(
        store_root, monkeypatch, ("The local model is ready.", _PARK_RUN)
    ) as inference:
        app = create_test_http_app(store_root)
        async with app.router.lifespan_context(app):
            state = host_server_state(app)
            async with serve_http_app(app) as base_url:
                async with (
                    Client.connect(base_url, token=http_app_token(app)) as sdk,
                    served_app_client(base_url, token=http_app_token(app)) as raw,
                ):
                    setup_config = await raw.post(
                        "/ui-api/v1/setup/config",
                        headers={"Idempotency-Key": "workspace-archive-setup"},
                        json={
                            "models": {
                                "default_model_id": "fake-model",
                                "models": [
                                    {
                                        "model_id": "fake-model",
                                        "model_name": "fake-model",
                                        "protocol": "openai",
                                        "api_base": f"http://127.0.0.1:{inference.port}/v1",
                                        "api_key": "local-test-key",  # pragma: allowlist secret
                                    }
                                ],
                            }
                        },
                    )
                    assert setup_config.status_code == 200, setup_config.text
                    setup_completion = await raw.post(
                        "/ui-api/v1/setup/complete",
                        headers={"Idempotency-Key": "workspace-archive-setup-complete"},
                    )
                    assert setup_completion.status_code == 200, setup_completion.text

                    started_result = await sdk.contexts.create(
                        ContextCreateRequest(
                            instructions="Archive this workspace from the directory and restore it.",
                            spec=ContextCreateSpec(
                                model_id="fake-model",
                                mcp_servers=[],
                            ),
                        ),
                        idempotency_key=IdempotencyKey("workspace-archive-restore-ui"),
                    )
                    assert isinstance(started_result, Success), started_result
                    started = started_result.unwrap()
                    context_id = ContextId(started.context_id)
                    admitted = await wait_for_context_state(
                        state,
                        context_id=str(context_id),
                        predicate=lambda snapshot: bool(snapshot.runs),
                        what="the workspace's initial execution evidence",
                    )
                    run_id = admitted.runs[0].invocation.run_id
                    await wait_for_run_phase(
                        state,
                        context_id=str(context_id),
                        run_id=str(run_id),
                        phase=RunPhase.WAITING,
                    )

                    observation = await _observe_browser_archive(
                        token=http_app_token(app),
                        base_url=base_url,
                        context_id=str(context_id),
                    )
                    assert observation.archived_then_restored is True
                    assert observation.context_id == str(context_id)
                    mutating_paths = tuple(
                        request["path"] for request in observation.mutating_api_requests
                    )
                    assert any(path.endswith(":archive") for path in mutating_paths)
                    assert any(path.endswith(":restore") for path in mutating_paths)

                    reading = await sdk.workspaces.lifecycle(
                        SdkContextId(str(context_id))
                    )
                    assert isinstance(reading, Success), reading
                    assert reading.unwrap().lifecycle == "open"
                    after_run = state.services.runtime.resident_state(context_id).run(
                        RunId(run_id)
                    )
                    assert after_run.phase in SETTLED_RUN_PHASES
