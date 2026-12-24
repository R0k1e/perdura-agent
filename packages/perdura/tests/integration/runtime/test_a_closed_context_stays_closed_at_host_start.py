"""A Host start leaves an archived workspace closed and can still restore it.

The first Host archives a workspace with one child Agent and fails to evict
its Python environment. The next start finishes that eviction from committed
metadata: neither Context gets a resident owner, and a restore and a message
reach the workspace as if its owner had been open all along. The Workspaces
Personal is told of follow each restore, rename and archive. A helper Perdura
closed itself is woken the same way by the next task its parent gives it.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from pathlib import Path

import anyio
import pytest
from helpers.context_view import view_context
from helpers.conversation_runs import (
    answered,
    permitted_workspace_context,
    post_directed_message,
)
from helpers.delegated_work import DelegatedWorkInference
from helpers.host_context_observation import (
    PARK_PROGRAM,
    wait_for_context_state,
    wait_for_parked,
)
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, headers, open_lane_host
from helpers.queued_inference import (
    configure_local_provider,
    execute_python_turn,
    scripted_inference,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.context import ContextLifecycle
from perdura.app.context_actor_access import ContextRuntimeUnavailableError
from perdura.infra.coderun.code_residency import ContextCodeRuntimeFactory
from perdura.infra.persistence.context.layout import context_environment_root
from perdura.infra.runtime.context_observer_supervisor import ContextObserverSupervisor
from perdura.infra.runtime.execution.task_environment import TaskEnvironmentManager
from perdura.kernel.execution.context_state_elements import WorkspaceReading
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
        root,
        monkeypatch,
        (_SPAWN_AND_PARK, _PARK, _PARK, "Still here.", "Noted.", "Welcome back."),
    ):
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
                before = await wait_for_parked(server, context_id=str(archived_id))
                (child_id,) = (
                    server.services.runtime.state.contexts.descendant_context_ids(
                        archived_id
                    )
                )
                await wait_for_parked(server, context_id=str(child_id))
                archived = await host.sdk.workspaces.archive(
                    SdkContextId(str(archived_id)),
                    PublicWorkspaceArchiveRequest(
                        expected_revision=before.record.revision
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
        # Each Step of Personal is told of its open Workspaces through this.
        factories: list[ContextCodeRuntimeFactory] = []
        routes = ContextCodeRuntimeFactory.workspace_routes

        async def recorded(
            self: ContextCodeRuntimeFactory, personal_id: ContextId
        ) -> tuple[WorkspaceReading, ...]:
            factories.append(self)
            return await routes(self, personal_id)

        monkeypatch.setattr(ContextCodeRuntimeFactory, "workspace_routes", recorded)
        async with open_lane_host(root) as host:
            server = host_server_state(host.app)
            runtime = server.services.runtime
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await visited.wait()
            # Its inference lists whose memory it may read: every Context's grants.
            asked = await post_directed_message(host, str(open_id), "Still there?")
            await wait_for_context_state(
                server,
                context_id=str(open_id),
                predicate=lambda state: answered(state, asked),
                what="the open workspace to answer",
            )
            assert not environment.exists()
            for closed_id in (archived_id, child_id):
                with pytest.raises(ContextRuntimeUnavailableError):
                    await view_context(runtime, closed_id)
            assert (
                await view_context(runtime, open_id)
            ).record.lifecycle is ContextLifecycle.OPEN

            entry = runtime.state.contexts.entry(archived_id)
            assert entry is not None
            personal_id = entry.intent.parent_context_id
            assert personal_id is not None
            told = await post_directed_message(host, str(personal_id), "Hello")
            await wait_for_context_state(
                server,
                context_id=str(personal_id),
                predicate=lambda state: answered(state, told),
                what="Personal to answer",
            )

            async def listed() -> dict[ContextId, str | None]:
                readings = await factories[0].workspace_routes(personal_id)
                return {item.context_id: item.name for item in readings}

            assert await listed() == {open_id: None}
            with pytest.raises(ContextRuntimeUnavailableError):
                await view_context(runtime, archived_id)

            detail = await host.http.get(f"/ui-api/v1/contexts/{archived_id}")
            assert detail.status_code == 200, detail.text
            revision = (await view_context(runtime, archived_id)).record.revision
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
            assert await listed() == {open_id: None, archived_id: None}
            revision = (await view_context(runtime, archived_id)).record.revision
            renamed = await host.http.patch(
                f"/ui-api/v1/contexts/{archived_id}",
                json={"expected_revision": revision, "title": "Renamed"},
                headers=headers("rename", "rename"),
            )
            assert renamed.status_code == 200, renamed.text
            assert await listed() == {open_id: None, archived_id: "Renamed"}
            revision = (await view_context(runtime, archived_id)).record.revision
            again = await host.sdk.workspaces.archive(
                SdkContextId(str(archived_id)),
                PublicWorkspaceArchiveRequest(expected_revision=revision),
                wait_for_archived=True,
                idempotency_key=IdempotencyKey("archive-again"),
            )
            assert isinstance(again, Success), again
            assert await listed() == {open_id: None}


async def test_a_task_given_after_a_restart_wakes_the_helper_perdura_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "instance"
    complete = "await item.complete(result='done')"
    with DelegatedWorkInference(
        *("Noted.",) * 12, tasks={"first-task": complete, "second-task": complete}
    ) as inference:
        await configure_local_provider(root, inference.port, monkeypatch)
        inference.answer_when(
            "Hand over the first",
            execute_python_turn(
                "Hand it over.",
                "helper = await agents.create('Do small tasks')\n"
                "await helper.delegate('first-' + 'task')",
            ),
        )
        inference.answer_when(
            "Hand over the second",
            execute_python_turn(
                "Hand it over.", "await helper.delegate('second-' + 'task')"
            ),
        )
        async with open_lane_host(root) as host:
            server = host_server_state(host.app)
            workspace_id = await permitted_workspace_context(host)
            await post_directed_message(host, workspace_id, "Hand over the first")
            workspace = await wait_for_context_state(
                server,
                context_id=workspace_id,
                predicate=lambda state: bool(state.delegations),
                what="the workspace to delegate the first task",
            )
            helper_id = workspace.delegations[0].receiver_context_id
            await wait_for_context_state(
                server,
                context_id=str(helper_id),
                predicate=lambda state: (
                    state.record.lifecycle is ContextLifecycle.CLOSED
                ),
                what="Perdura to close the idle helper",
            )
        async with open_lane_host(root) as host:
            server = host_server_state(host.app)
            # Answering brings the workspace's settled delegation up to date.
            asked = await post_directed_message(host, workspace_id, "Still there?")
            await wait_for_context_state(
                server,
                context_id=workspace_id,
                predicate=lambda state: answered(state, asked),
                what="the workspace to answer after the restart",
            )
            with pytest.raises(ContextRuntimeUnavailableError):
                await view_context(server.services.runtime, helper_id)
            await post_directed_message(host, workspace_id, "Hand over the second")
            await wait_for_context_state(
                server,
                context_id=workspace_id,
                predicate=lambda state: (
                    len(state.delegations) == 2
                    and all(item.outcome is not None for item in state.delegations)
                ),
                what="the workspace to receive the end of the second task",
            )
