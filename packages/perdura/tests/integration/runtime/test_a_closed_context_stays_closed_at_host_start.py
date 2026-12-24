"""A Host start leaves an archived workspace closed and can still restore it.

The first Host archives a workspace with one child Agent and fails to evict
its Python environment. The next start finishes that eviction from committed
metadata: neither Context gets a resident owner, and a restore and a message
reach the workspace as if its owner had been open all along.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from pathlib import Path

import anyio
import pytest
from helpers.conversation_runs import answered, post_directed_message
from helpers.host_context_observation import (
    PARK_PROGRAM,
    wait_for_context_state,
    wait_for_parked,
)
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, headers, open_lane_host
from helpers.queued_inference import execute_python_turn, scripted_inference
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.context import ContextLifecycle
from perdura.app.context_actor_access import ContextRuntimeUnavailableError
from perdura.infra.persistence.context.layout import context_environment_root
from perdura.infra.runtime.context_observer_supervisor import ContextObserverSupervisor
from perdura.infra.runtime.execution.task_environment import TaskEnvironmentManager
from perdura.primitive.identities import ContextId
from perdura.sdk import (
    ContextCreateRequest,
    ContextCreateSpec,
    IdempotencyKey,
    PublicWorkspaceArchiveRequest,
)
from perdura.sdk import ContextId as SdkContextId
from returns.result import Success

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.context")]

_SPAWN_AND_PARK = execute_python_turn(
    "Provisioning one child and parking.",
    'await agents.create("Park until its Context closes.")\n' + PARK_PROGRAM,
)
_PARK = execute_python_turn("Parking.", PARK_PROGRAM)


async def _workspace(host: LaneHost, instructions: str) -> ContextId:
    created = await host.sdk.contexts.create(
        ContextCreateRequest(
            instructions=instructions,
            spec=ContextCreateSpec(model_id="fake-model", mcp_servers=()),
        ),
        idempotency_key=IdempotencyKey(f"create:{instructions}"),
    )
    assert isinstance(created, Success), created
    return ContextId(created.unwrap().context_id)


async def test_a_host_start_leaves_an_archived_workspace_closed_and_restores_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "instance"
    async with scripted_inference(
        root, monkeypatch, (_SPAWN_AND_PARK, _PARK, _PARK, "Welcome back.")
    ) as inference:
        with monkeypatch.context() as interrupted:

            async def no_eviction(
                self: TaskEnvironmentManager,
                still_closed: Callable[[], Awaitable[bool]],
            ) -> bool:
                raise OSError("The Host stopped before the eviction finished")

            interrupted.setattr(TaskEnvironmentManager, "evict", no_eviction)
            async with open_lane_host(root) as host:
                server = host_server_state(host.app)
                archived_id = await _workspace(host, "Provision a child and park")
                parked = await wait_for_parked(server, context_id=str(archived_id))
                (child_id,) = (
                    server.services.runtime.state.contexts.descendant_context_ids(
                        archived_id
                    )
                )
                await wait_for_parked(server, context_id=str(child_id))
                archived = await host.sdk.workspaces.archive(
                    SdkContextId(str(archived_id)),
                    PublicWorkspaceArchiveRequest(
                        expected_revision=parked.record.revision
                    ),
                    wait_for_archived=True,
                    idempotency_key=IdempotencyKey("archive"),
                )
                assert isinstance(archived, Success), archived
                # Later in the directory, so a start that opened it has
                # visited every Context before it.
                open_id = await _workspace(host, "Park")
                await wait_for_parked(server, context_id=str(open_id))
        environment = context_environment_root(root, archived_id) / ".venv"
        assert environment.is_dir()

        visited = anyio.Event()
        start = ContextObserverSupervisor.start

        async def observed(
            self: ContextObserverSupervisor, context_id: ContextId
        ) -> None:
            await start(self, context_id)
            if context_id == open_id:
                visited.set()

        monkeypatch.setattr(ContextObserverSupervisor, "start", observed)
        async with open_lane_host(root) as host:
            server = host_server_state(host.app)
            runtime = server.services.runtime
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await visited.wait()
            assert not environment.exists()
            for closed_id in (archived_id, child_id):
                with pytest.raises(ContextRuntimeUnavailableError):
                    runtime.resident_state(closed_id)
            assert (
                runtime.resident_state(open_id).record.lifecycle
                is ContextLifecycle.OPEN
            )

            detail = await host.http.get(f"/ui-api/v1/contexts/{archived_id}")
            assert detail.status_code == 200, detail.text
            revision = (await runtime.current(archived_id)).record.revision
            restored = await host.http.post(
                f"/api/v1/workspaces/{archived_id}:restore",
                json={"expected_revision": revision},
                headers=headers("restore", "restore"),
            )
            assert restored.status_code == 200, restored.text
            message_id = await post_directed_message(host, str(archived_id), "Hello")
            await wait_for_context_state(
                server,
                context_id=str(archived_id),
                predicate=lambda state: answered(state, message_id),
                what="the restored workspace to answer",
            )
            assert inference.unserved_turns == 0
