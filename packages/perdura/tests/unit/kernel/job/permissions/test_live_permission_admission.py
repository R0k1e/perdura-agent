"""Live resolution shares the current admission hold and acquires absent holds."""

from dataclasses import dataclass
from pathlib import Path

import anyio
import pytest
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.execution.filesystem_identity import FilesystemNamespace
from perdura.abi.execution.sandbox_policy import RequestFlags
from perdura.abi.plugin.permission import (
    ContextPermissionObject,
    PermissionLevel,
    PermissionRequirement,
)
from perdura.abi.tool.availability import AgentRole
from perdura.app.context_admission import ContextAdmissionCoordinator
from perdura.app.context_live_permissions import ContextLivePermissions
from perdura.infra.runtime.context_live_permissions import CodeRunLivePermissions
from perdura.infra.runtime.context_workspace import CurrentRunFilesystem
from perdura.kernel.context.filesystem import ContextFilesystemProjection
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.context.now import ContextNow
from perdura.kernel.context.resolution import ContextLineage
from perdura.primitive.identities import ContextId, InstanceId, LogPosition


@dataclass
class _Lineage:
    record: ContextRecord
    coordinator: ContextAdmissionCoordinator

    async def lineage(self, context_id: ContextId) -> ContextLineage:
        self.coordinator.require_held()
        assert context_id == self.record.context_id
        return ContextLineage(nodes=(self.record,))


@dataclass
class _Contexts:
    state: ContextNow

    async def now(self, context_id: ContextId) -> ContextNow:
        assert context_id == self.state.record.context_id
        return self.state


@dataclass
class _Configurations:
    coordinator: ContextAdmissionCoordinator

    async def configuration_for_held(self, state: ContextNow) -> ContextNow:
        self.coordinator.require_held()
        return state


@dataclass
class _Projection(CurrentRunFilesystem):
    coordinator: ContextAdmissionCoordinator
    projection: ContextFilesystemProjection
    refreshes: int = 0

    def context_projection_held(
        self, configuration: object
    ) -> ContextFilesystemProjection:
        self.coordinator.require_held()
        assert isinstance(configuration, ContextNow)
        assert configuration.record.context_id == self.projection.context_id
        self.refreshes += 1
        return self.projection


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.mark.anyio
@pytest.mark.parametrize("already_held", (False, True))
async def test_live_permission_resolution_uses_one_admission_hold(
    tmp_path: Path, already_held: bool
) -> None:
    state = ContextNow(
        position=LogPosition(1),
        record=ContextRecord(
            context_id=ContextId("caller"),
            parent_context_id=None,
            layer=AgentRole.PERSONAL,
            instructions="",
        ),
    )
    coordinator = ContextAdmissionCoordinator()
    projection = _Projection(
        coordinator,
        ContextFilesystemProjection(
            workspace_namespace=FilesystemNamespace.HOST,
            user_namespace=FilesystemNamespace.HOST,
            context_id=state.record.context_id,
            run_id=None,
            workdir=tmp_path,
            shared_root=tmp_path / "shared",
            user_root=tmp_path / "user",
        ),
    )
    live = CodeRunLivePermissions(
        state.record.context_id,
        RequestFlags(),
        _Contexts(state),
        _Configurations(coordinator),
        ContextLivePermissions(
            state.record.context_id, _Lineage(state.record, coordinator)
        ),
        projection,
        coordinator,
    )
    requirement = PermissionRequirement(
        object=ContextPermissionObject(
            instance_id=InstanceId("instance"), context_id=state.record.context_id
        ),
        level=PermissionLevel.READ,
    )
    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        if already_held:
            async with coordinator.hold():
                decision = await live.resolve((requirement,), ownership=(requirement,))
                coordinator.require_held()
        else:
            decision = await live.resolve((requirement,), ownership=(requirement,))
    assert decision.permits_effect
    assert projection.refreshes == 1
    assert not coordinator.held_by_current_task()
