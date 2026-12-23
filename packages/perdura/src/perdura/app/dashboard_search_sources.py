"""Current Context state, kept receipt facts and File roots for operator search."""

from pathlib import Path
from typing import Protocol

from perdura.app.application_boundary import BoundaryCallContext, BoundaryError
from perdura.app.file_use_cases import ContextFileSearch, FileApplicationService
from perdura.app.receipt_work_history import ReceiptWorkHistory
from perdura.app.stored_message_views import stored_messages_source
from perdura.kernel.communication.stored_messages import StoredMessageReads
from perdura.kernel.context.history_not_loaded import ContextHistoryNotLoaded
from perdura.kernel.context.state import ContextState
from perdura.kernel.instance.context_provisioning import ContextDirectory
from perdura.primitive.identities import ContextId
from returns.result import Result


class OperatorSearchContextReads(Protocol):
    async def directory(self, call: BoundaryCallContext) -> ContextDirectory: ...
    async def current(
        self, call: BoundaryCallContext, context_id: ContextId
    ) -> ContextState: ...
    async def snapshot(
        self, call: BoundaryCallContext, context_id: ContextId
    ) -> ContextState: ...
    async def read_receipt_work(
        self, call: BoundaryCallContext, state: ContextState
    ) -> ReceiptWorkHistory | None: ...
    async def stored_title(
        self, call: BoundaryCallContext, context_id: ContextId
    ) -> str | None: ...


class DashboardSearchSources:
    def __init__(
        self, reads: OperatorSearchContextReads, *, files: FileApplicationService
    ) -> None:
        self._reads = reads
        self._files = files

    async def directory(self, call: BoundaryCallContext) -> ContextDirectory:
        return await self._reads.directory(call)

    async def current(
        self, call: BoundaryCallContext, context_id: ContextId
    ) -> ContextState:
        return await self._reads.current(call, context_id)

    async def snapshot(
        self, call: BoundaryCallContext, context_id: ContextId
    ) -> ContextState:
        return await self._reads.snapshot(call, context_id)

    async def read_receipt_work(
        self, call: BoundaryCallContext, state: ContextState
    ) -> ReceiptWorkHistory | None:
        return await self._reads.read_receipt_work(call, state)

    async def stored_title(
        self, call: BoundaryCallContext, context_id: ContextId
    ) -> str | None:
        return await self._reads.stored_title(call, context_id)

    async def stored_messages(
        self, call: BoundaryCallContext, state: ContextState
    ) -> StoredMessageReads:
        source = stored_messages_source(self._reads)
        if source is None:
            raise ContextHistoryNotLoaded(
                state.record.context_id, "communication.messages"
            )
        return await source.stored_messages(call, state)

    async def files(
        self,
        call: BoundaryCallContext,
        context_id: ContextId,
        query: str,
        *,
        exclude: frozenset[Path],
        limit: int,
        candidate_limit: int,
    ) -> Result[ContextFileSearch, BoundaryError]:
        return await self._files.search_context_files(
            context_id,
            query,
            exclude=exclude,
            limit=limit,
            candidate_limit=candidate_limit,
            call_context=call,
        )
