"""An operator editing a Context's permissions while one of its Steps runs.

The edit changes the Context declarations after the Step started: while the
Host prepares it, or while it awaits the model. Either way the Run finishes
with the current configuration instead of refusing the snapshot it took before
the edit.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from pathlib import Path

import anyio
import httpx
import pytest
from helpers.context_completion import (
    RunOutcomeStatus,
    wait_for_store_completion,
)
from helpers.http_app import create_test_http_app, http_app_token
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    QueuedInferenceServer,
    execute_python_turn,
    scripted_inference,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.tool_sandbox_lane_support import (
    network_endpoint_rule,
    patch_context_permission_rules,
)
from perdura.abi.plugin.permission import (
    PermissionRulesDraft,
)
from perdura.infra.runtime import context_execution
from perdura.kernel.actor.state import LOCAL_INSTANCE_ID
from perdura.sdk import (
    Client,
    ContextCreated,
    ContextCreateRequest,
    ContextCreateSpec,
    IdempotencyKey,
)
from perdura.sdk import ContextId as SdkContextId
from perdura.sdk._generated.models import NetworkNamespace
from returns.result import Success

pytestmark = pytest.mark.contract_family("runtime.context")

_READ_CAPABILITIES_AND_RETURN = execute_python_turn(
    "Reading the current capabilities after the operator edit.",
    """capabilities = await me.capabilities()
names = sorted(capabilities)
return names""",
)

_EDITED_RULES = PermissionRulesDraft(
    rules=[
        network_endpoint_rule(
            instance_id=str(LOCAL_INSTANCE_ID),
            namespace=NetworkNamespace.TASK,
            host="settings-edit.perdura.test",
            port=443,
        )
    ]
)

# Runs once the Context exists and its first Step has started; it edits the
# Context through the operator API at the moment the scenario chose.
EditDuringStep = Callable[
    [ContextCreated, Callable[[], Awaitable[None]]], Awaitable[None]
]


async def _run_with_an_edit_during_the_first_step(
    store_root: Path,
    inference: QueuedInferenceServer,
    edit_during_step: EditDuringStep,
) -> None:
    app = create_test_http_app(store_root)
    transport = httpx.ASGITransport(app=app)
    async with app.router.lifespan_context(app):
        async with (
            Client.connect(
                "http://perdura.test",
                transport=transport,
                token=http_app_token(app),
            ) as client,
            httpx.AsyncClient(
                transport=transport,
                base_url="http://perdura.test",
                headers={"Authorization": f"Bearer {http_app_token(app)}"},
            ) as dashboard,
        ):
            created = await client.contexts.create(
                ContextCreateRequest(
                    instructions="read capabilities after a settings edit",
                    spec=ContextCreateSpec(
                        model_id=SCRIPTED_MODEL_ID,
                        mcp_servers=[],
                    ),
                ),
                idempotency_key=IdempotencyKey("run:settings-edit"),
            )
            assert isinstance(created, Success), created
            started = created.unwrap()

            async def edit() -> None:
                await patch_context_permission_rules(
                    dashboard,
                    str(started.context_id),
                    _EDITED_RULES,
                    idempotency_key="settings-edit-mid-step",
                )

            await edit_during_step(started, edit)
            completion = await wait_for_store_completion(
                store_root, SdkContextId(started.context_id)
            )
            assert isinstance(completion, Success), completion
            report = completion.unwrap()
            assert report.status is RunOutcomeStatus.RETURNED, report
            assert report.output, report


@pytest.mark.anyio
async def test_permissions_edited_while_a_step_awaits_the_model_keep_the_run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store_root = tmp_path / "instance"
    async with scripted_inference(
        store_root, monkeypatch, (_READ_CAPABILITIES_AND_RETURN,)
    ) as inference:
        inference.hold_first_response()

        async def edit_while_the_model_is_asked(
            started: ContextCreated, edit: Callable[[], Awaitable[None]]
        ) -> None:
            del started
            try:
                requested = await anyio.to_thread.run_sync(
                    inference.first_response_requested.wait,
                    RUNTIME_OBSERVATION_BUDGET_SECONDS,
                )
                assert requested, "the Step never asked the model"
                await edit()
            finally:
                inference.release_first_response()

        await _run_with_an_edit_during_the_first_step(
            store_root, inference, edit_while_the_model_is_asked
        )


@pytest.mark.anyio
async def test_permissions_edited_while_a_step_is_prepared_keep_the_run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store_root = tmp_path / "instance"
    preparing = anyio.Event()
    edited = anyio.Event()
    real_prepare_step = context_execution.prepare_step

    async def prepare_step_around_an_edit(*args: object, **kwargs: object) -> object:
        # Hold only the first preparation open, after it read its snapshot,
        # so the operator edit lands between that snapshot and the Run's
        # frozen File policy.
        prepared = await real_prepare_step(*args, **kwargs)  # type: ignore[arg-type]
        if not preparing.is_set():
            preparing.set()
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await edited.wait()
        return prepared

    monkeypatch.setattr(context_execution, "prepare_step", prepare_step_around_an_edit)
    async with scripted_inference(
        store_root, monkeypatch, (_READ_CAPABILITIES_AND_RETURN,)
    ) as inference:

        async def edit_while_the_step_is_prepared(
            started: ContextCreated, edit: Callable[[], Awaitable[None]]
        ) -> None:
            del started
            try:
                with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    await preparing.wait()
                await edit()
            finally:
                edited.set()

        await _run_with_an_edit_during_the_first_step(
            store_root, inference, edit_while_the_step_is_prepared
        )
