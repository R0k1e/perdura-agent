"""A wake arriving during Run maintenance is read by the next ordinary Step."""

from __future__ import annotations

import threading
from collections import deque
from pathlib import Path

import anyio
import httpx
import pytest
from helpers.host_context_observation import wait_for_run_phase
from helpers.host_state import host_server_state
from helpers.http_app import create_test_http_app, http_app_token
from helpers.instance_settings import set_instance_settings
from helpers.queued_inference import (
    QueuedInferenceServer,
    ScriptedTurn,
    configure_local_provider,
    execute_python_turn,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.execution.step_mode import StepMode
from perdura.kernel.run.special_requests import RUN_MAINTENANCE_REQUESTED
from perdura.primitive.identities import ContextId
from perdura.sdk import (
    ChannelId,
    Client,
    ContextCreateRequest,
    ContextCreateSpec,
    IdempotencyKey,
    MessageRequest,
)
from perdura.sdk import (
    ContextId as PublicContextId,
)
from returns.result import Success

pytestmark = pytest.mark.contract_family("runtime.execution")

_ONE_TURN_WINDOW = (
    "--observation-window",
    "1",
    "--observation-window-ceiling",
    "1",
)
_PRINT = execute_python_turn("Recording ordinary progress.", 'print("progress")')
_MAINTAIN = execute_python_turn("Maintaining the Run.", "maintained = True")
_RETURN = execute_python_turn("Returning after maintenance.", 'return "done"')


class _MaintenanceRequestGate(QueuedInferenceServer):
    """Hold the third admitted Step's provider request for one external wake."""

    def __init__(self) -> None:
        super().__init__((_PRINT, _PRINT, _MAINTAIN, _RETURN))
        self._responses = deque((_PRINT, _PRINT, _MAINTAIN, _RETURN))
        self.maintenance_request_started = threading.Event()
        self.release_maintenance = threading.Event()

    def _select_response(self) -> ScriptedTurn:
        if self.request_count == 3:
            self.maintenance_request_started.set()
            if not self.release_maintenance.wait(
                timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS
            ):
                raise AssertionError("maintenance inference gate was not released")
        return self._responses.popleft()


@pytest.mark.anyio
async def test_a_maintenance_step_admits_only_its_request_and_the_wake_survives_it(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store_root = tmp_path / "wake-during-maintenance"
    with _MaintenanceRequestGate() as inference:
        await configure_local_provider(store_root, inference.port, monkeypatch)
        await set_instance_settings(store_root, _ONE_TURN_WINDOW)
        app = create_test_http_app(store_root)
        async with app.router.lifespan_context(app):
            state = host_server_state(app)
            transport = httpx.ASGITransport(app=app)
            async with Client.connect(
                "http://perdura.test",
                transport=transport,
                token=http_app_token(app),
            ) as client:
                started_result = await client.contexts.create(
                    ContextCreateRequest(
                        instructions="Take two ordinary Steps, maintain, then return.",
                        spec=ContextCreateSpec(model_id="fake-model", mcp_servers=()),
                    ),
                    idempotency_key=IdempotencyKey("run:wake-during-maintenance"),
                )
                assert isinstance(started_result, Success), started_result
                started = started_result.unwrap()
                context_id = ContextId(started.context_id)

                try:
                    maintenance_request_arrived = await anyio.to_thread.run_sync(
                        inference.maintenance_request_started.wait, 60.0
                    )
                    assert maintenance_request_arrived, (
                        "third Run Step never reached inference"
                    )
                    active = state.services.runtime.resident_state(context_id)
                    admitted = active.steps
                    run_id = admitted[-1].run_id
                    assert len(admitted) == 3
                    maintenance = admitted[-1]
                    assert maintenance.mode is StepMode.MAINTENANCE
                    assert maintenance.terminal is None

                    sent_result = await client.channels.send_message(
                        PublicContextId(started.context_id),
                        ChannelId(started.channel_id),
                        MessageRequest(message="Please account for this message."),
                        idempotency_key=IdempotencyKey(
                            "message:wake-during-maintenance"
                        ),
                    )
                    assert isinstance(sent_result, Success), sent_result
                    external_message_id = sent_result.unwrap().message_id
                finally:
                    inference.release_maintenance.set()

                await wait_for_run_phase(
                    state,
                    context_id=started.context_id,
                    run_id=run_id,
                    phase=RunPhase.SUCCEEDED,
                )
                settled = state.services.runtime.resident_state(context_id)

    steps = settled.steps_of(run_id)
    assert len(steps) == 4
    maintenance, following = steps[-2:]
    assert maintenance.mode is StepMode.MAINTENANCE
    assert following.mode is StepMode.NORMAL

    assert len(maintenance.inbox_message_ids) == 1
    maintenance_request_id = maintenance.inbox_message_ids[0]
    assert settled.inbox.frame(maintenance_request_id).meta.name == (
        RUN_MAINTENANCE_REQUESTED
    )
    assert external_message_id not in maintenance.inbox_message_ids

    assert following.inbox_message_ids.count(external_message_id) == 1
    assert external_message_id in following.wake_message_ids
    assert all(
        external_message_id not in step.inbox_message_ids
        for step in steps
        if step.step_id != following.step_id
    )
    deliveries = settled.inbox.deliveries_of_message(external_message_id)
    assert len(deliveries) == 1
    assert deliveries[0].phase.value == "consumed"
