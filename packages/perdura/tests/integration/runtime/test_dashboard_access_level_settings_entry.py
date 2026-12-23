"""The instance sandbox is what an admitted Run reads.

Sandbox is instance-only. A context statement is not a control. full-access
does not install a grant; this test only reads the setting. One Host patches
each sandbox in turn and admits one Run after each patch.
"""

from __future__ import annotations

from pathlib import Path
from tempfile import TemporaryDirectory

import httpx
import pytest
from fastapi import FastAPI
from helpers.context_completion import (
    RunOutcomeStatus,
    run_outcome,
    wait_for_context_completion,
)
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_app import create_test_http_app, http_app_token
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    execute_python_turn,
    scripted_inference,
    written_report_return,
)
from helpers.tool_sandbox_lane_support import (
    observed_once,
    read_written_json_object,
)
from perdura.abi.execution.process_boundary import SandboxMode
from perdura.abi.json import JsonObject
from perdura.abi.plugin.interaction_protocol import ApprovalRequest
from perdura.kernel.communication.models import InteractionRequestContent
from perdura.sdk import (
    Client,
    ContextCreateRequest,
    ContextCreateSpec,
    ContextId,
    IdempotencyKey,
)
from returns.result import Success

pytestmark = [
    pytest.mark.contract_family("runtime.execution"),
    pytest.mark.xdist_group("dashboard-access-level-settings-entry"),
]

_OBSERVATION_KEY = "dashboard-sandbox-settings-entry"
_SANDBOXES = (SandboxMode.READ_ONLY, SandboxMode.FULL_ACCESS)

# The report is written to a file, so the Step that reads the settings may also
# return: a constant return after a file write is taken.
_READ_SANDBOX_CODE = execute_python_turn(
    "Reading the effective sandbox and reporting it.",
    """settings = await workspace.settings.read()
reading = settings["sandbox"]
report = {"sandbox": reading}
"""
    + written_report_return(),
)


async def _patch_then_run(
    store_root: Path,
    app: FastAPI,
    dashboard: httpx.AsyncClient,
    client: Client,
    sandbox: SandboxMode,
) -> JsonObject:
    # Sandbox is instance-only. A context statement is not a control.
    patch_response = await dashboard.patch(
        "/ui-api/v1/settings/instance",
        json={"execution": {"sandbox": sandbox.value}},
        headers={
            "X-Request-ID": f"sandbox-{sandbox.value}",
            "Idempotency-Key": f"sandbox-{sandbox.value}",
        },
    )
    assert patch_response.status_code == 200, patch_response.text
    sandbox_field = next(
        field
        for field in patch_response.json()["fields"]
        if field["key"] == "execution.sandbox"
    )

    started_result = await client.contexts.create(
        ContextCreateRequest(
            instructions="read the sandbox and report it",
            spec=ContextCreateSpec(
                model_id=SCRIPTED_MODEL_ID,
                mcp_servers=(),
            ),
        ),
        idempotency_key=IdempotencyKey(f"run:sandbox:{sandbox.value}"),
    )
    assert isinstance(started_result, Success), started_result
    started = started_result.unwrap()
    observed = await wait_for_context_state(
        host_server_state(app),
        context_id=started.context_id,
        predicate=lambda state: run_outcome(state).status
        is not RunOutcomeStatus.PENDING
        or any(
            isinstance(message.content, InteractionRequestContent)
            and isinstance(message.content.request, ApprovalRequest)
            for message in state.communication.all_messages()
        )
        or any(
            step.terminal is not None and step.terminal.error is not None
            for step in state.steps
        ),
        what="the settings-only execution returns without any sandbox leaving",
    )
    cards = [
        message.content.request
        for message in observed.communication.all_messages()
        if isinstance(message.content, InteractionRequestContent)
        and isinstance(message.content.request, ApprovalRequest)
    ]
    assert not cards, (
        cards,
        [
            (operation.request.name, operation.request.arguments)
            for operation in observed.operations.operations
            if operation.outcome is None
        ],
    )
    assert not [
        step.terminal.error
        for step in observed.steps
        if step.terminal is not None and step.terminal.error is not None
    ]
    result = await wait_for_context_completion(client, ContextId(started.context_id))
    assert isinstance(result, Success), result
    run = result.unwrap()
    assert run.status is RunOutcomeStatus.RETURNED, run.error
    return {
        "effective_value": sandbox_field["effective_value"],
        "report": await read_written_json_object(
            store_root,
            ContextId(run.context_id),
            context=f"sandbox {sandbox.value}",
        ),
    }


async def _each_sandbox_at(root: Path, monkeypatch: pytest.MonkeyPatch) -> JsonObject:
    root.mkdir(parents=True, exist_ok=True)
    store_root = root / "instance"
    observation: JsonObject = {}
    async with scripted_inference(
        store_root, monkeypatch, (_READ_SANDBOX_CODE,) * len(_SANDBOXES)
    ):
        app = create_test_http_app(store_root)
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with (
                httpx.AsyncClient(
                    base_url="http://perdura.test",
                    transport=transport,
                    headers={"Authorization": f"Bearer {http_app_token(app)}"},
                ) as dashboard,
                Client.connect(
                    "http://perdura.test",
                    transport=transport,
                    token=http_app_token(app),
                ) as client,
            ):
                for sandbox in _SANDBOXES:
                    observation[sandbox.value] = await _patch_then_run(
                        store_root, app, dashboard, client, sandbox
                    )
    return observation


async def _each_sandbox(monkeypatch: pytest.MonkeyPatch) -> JsonObject:
    # The /tmp exception must not hide a missing read-only agentdir capability.
    with TemporaryDirectory(
        prefix="perdura-settings-boundary-", dir="/var/tmp"
    ) as physical:
        return await _each_sandbox_at(Path(physical), monkeypatch)


@pytest.mark.anyio
@pytest.mark.parametrize("sandbox", _SANDBOXES, ids=("read-only", "full-access"))
async def test_context_settings_patch_reaches_the_sandbox_governing_settings(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
    sandbox: SandboxMode,
) -> None:
    observation = await observed_once(
        module_temp_root,
        _OBSERVATION_KEY,
        lambda _attempt_root: _each_sandbox(monkeypatch),
    )
    read = observation[sandbox.value]
    assert isinstance(read, dict)

    assert read["effective_value"] == sandbox.value
    # workspace.settings.read() reports the instance sandbox. full-access
    # does not install a grant; this test only reads the setting.
    assert read["report"] == {"sandbox": sandbox.value}
