"""Public workspace list, read, archive, restore and delete."""

from __future__ import annotations

from perdura.sdk._generated.client_types import ClientCallOptions, IdempotencyKey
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
from perdura.sdk._generated.transport import GeneratedPublicTransport
from perdura.sdk._options import keyed_options, stamped_options
from perdura.sdk.errors import RemoteFailure
from returns.result import Result


class WorkspaceAPI:
    def __init__(
        self, backend: GeneratedPublicTransport, call_options: ClientCallOptions | None
    ) -> None:
        self._backend = backend
        self._options = call_options

    async def list(self) -> Result[PublicWorkspaceListView, RemoteFailure]:
        return await self._backend.list_workspaces(
            call_options=stamped_options(self._options)
        )

    async def lifecycle(
        self, workspace_id: ContextId, *, wait_for_archived: bool = False
    ) -> Result[PublicWorkspaceLifecycleView, RemoteFailure]:
        return await self._backend.get_workspace_lifecycle(
            workspace_id,
            wait_for_archived=wait_for_archived,
            call_options=stamped_options(self._options),
        )

    async def archive(
        self,
        workspace_id: ContextId,
        request: PublicWorkspaceArchiveRequest,
        *,
        wait_for_archived: bool = False,
        idempotency_key: IdempotencyKey,
    ) -> Result[PublicWorkspaceLifecycleView, RemoteFailure]:
        return await self._backend.archive_workspace(
            workspace_id,
            request,
            wait_for_archived=wait_for_archived,
            call_options=keyed_options(self._options, idempotency_key),
        )

    async def restore(
        self,
        workspace_id: ContextId,
        request: PublicWorkspaceRestoreRequest,
        *,
        idempotency_key: IdempotencyKey,
    ) -> Result[PublicWorkspaceLifecycleView, RemoteFailure]:
        return await self._backend.restore_workspace(
            workspace_id,
            request,
            call_options=keyed_options(self._options, idempotency_key),
        )

    async def delete(
        self,
        workspace_id: ContextId,
        request: PublicWorkspaceDeleteRequest,
        *,
        idempotency_key: IdempotencyKey,
    ) -> Result[PublicWorkspaceDeletionView, RemoteFailure]:
        return await self._backend.delete_workspace(
            workspace_id,
            request,
            call_options=keyed_options(self._options, idempotency_key),
        )

    async def delete_damaged(
        self,
        workspace_id: ContextId,
        request: PublicDamagedWorkspaceDeleteRequest,
        *,
        idempotency_key: IdempotencyKey,
    ) -> Result[PublicDamagedWorkspaceDeletionView, RemoteFailure]:
        return await self._backend.delete_damaged_workspace(
            workspace_id,
            request,
            call_options=keyed_options(self._options, idempotency_key),
        )
