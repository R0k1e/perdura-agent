"""Public workspace list, read, archive, restore and delete."""

from __future__ import annotations

from typing import Protocol

from perdura.sdk._generated.client_types import IdempotencyKey
from perdura.sdk._generated.models import (
    ContextId,
    PublicDamagedWorkspaceDeleteRequest,
    PublicDamagedWorkspaceDeletionView,
    PublicWorkspaceArchiveRequest,
    PublicWorkspaceDeleteRequest,
    PublicWorkspaceDeletionView,
    PublicWorkspaceLifecycleView,
    PublicWorkspaceListView,
    PublicWorkspaceRestoreRequest,
)
from perdura.sdk.errors import RemoteFailure
from returns.result import Result


class WorkspaceAPI(Protocol):
    async def delete_damaged(
        self,
        workspace_id: ContextId,
        request: PublicDamagedWorkspaceDeleteRequest,
        *,
        idempotency_key: IdempotencyKey,
    ) -> Result[PublicDamagedWorkspaceDeletionView, RemoteFailure]: ...

    async def list(self) -> Result[PublicWorkspaceListView, RemoteFailure]: ...

    async def lifecycle(
        self, workspace_id: ContextId, *, wait_for_archived: bool = False
    ) -> Result[PublicWorkspaceLifecycleView, RemoteFailure]: ...

    async def archive(
        self,
        workspace_id: ContextId,
        request: PublicWorkspaceArchiveRequest,
        *,
        wait_for_archived: bool = False,
        idempotency_key: IdempotencyKey,
    ) -> Result[PublicWorkspaceLifecycleView, RemoteFailure]: ...

    async def restore(
        self,
        workspace_id: ContextId,
        request: PublicWorkspaceRestoreRequest,
        *,
        idempotency_key: IdempotencyKey,
    ) -> Result[PublicWorkspaceLifecycleView, RemoteFailure]: ...

    async def delete(
        self,
        workspace_id: ContextId,
        request: PublicWorkspaceDeleteRequest,
        *,
        idempotency_key: IdempotencyKey,
    ) -> Result[PublicWorkspaceDeletionView, RemoteFailure]: ...
