"""The rows of each Context and its File roots, for operator search."""

from collections.abc import Callable
from pathlib import Path
from typing import Protocol

from perdura.app.application_boundary import BoundaryCallContext, BoundaryError
from perdura.app.file_use_cases import ContextFileSearch, FileUseCases
from perdura.kernel.context.reads import ContextRows
from perdura.kernel.instance.context_provisioning import ContextDirectory
from perdura.primitive.identities import ContextId
from returns.result import Result


class OperatorSearchContextReads(Protocol):
    async def directory(self, call: BoundaryCallContext) -> ContextDirectory: ...
    async def read[AnswerT](
        self,
        call: BoundaryCallContext,
        context_id: ContextId,
        question: Callable[[ContextRows], AnswerT],
    ) -> AnswerT: ...
    async def stored_title(
        self, call: BoundaryCallContext, context_id: ContextId
    ) -> str | None: ...


class DashboardSearchSources:
    def __init__(
        self, reads: OperatorSearchContextReads, *, files: FileUseCases
    ) -> None:
        self._reads = reads
        self._files = files

    async def directory(self, call: BoundaryCallContext) -> ContextDirectory:
        return await self._reads.directory(call)

    async def read[AnswerT](
        self,
        call: BoundaryCallContext,
        context_id: ContextId,
        question: Callable[[ContextRows], AnswerT],
    ) -> AnswerT:
        return await self._reads.read(call, context_id, question)

    async def stored_title(
        self, call: BoundaryCallContext, context_id: ContextId
    ) -> str | None:
        return await self._reads.stored_title(call, context_id)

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
