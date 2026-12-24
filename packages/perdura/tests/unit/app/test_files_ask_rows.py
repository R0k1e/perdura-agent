"""A stored file is served from the row that names it and the bytes it names."""

from collections.abc import Callable
from typing import cast

import pytest
from helpers.held_contexts import HeldContext
from helpers.plugin_removal import dashboard_call, held_context
from helpers.work_rows import resource
from perdura.app.application_boundary import (
    BoundaryCallContext,
    authorize_operator_call,
)
from perdura.app.file_use_cases import BackendFileAccess, FileRuntime, FileUseCases
from perdura.contracts.public.filesystem.root import FilesystemRoot
from perdura.kernel.context.reads import ContextRows
from perdura.kernel.resource.models import ResourceRecord
from perdura.primitive.identities import (
    ContextId,
    InferenceAddress,
    OccurredAt,
    ResourceId,
)
from returns.result import Failure, Success

pytestmark = pytest.mark.anyio
ROOT = ContextId("root")


class _Bytes:
    def __init__(self) -> None:
        self.served: list[ResourceId] = []

    def content(self, record: ResourceRecord) -> bytes:
        self.served.append(record.resource_id)
        return b"the report"


class _Files:
    def __init__(self, context: HeldContext) -> None:
        self._context = context
        self.bytes = _Bytes()

    async def read[AnswerT](
        self,
        call: BoundaryCallContext,
        context_id: ContextId,
        question: Callable[[ContextRows], AnswerT],
    ) -> AnswerT:
        authorize_operator_call(call)
        assert context_id == ROOT
        return self._context.ask(question)

    def context_resource_service(self, context_id: ContextId) -> _Bytes:
        assert context_id == ROOT
        return self.bytes


def _use_cases(files: _Files) -> FileUseCases:
    return FileUseCases(
        runtime=cast("FileRuntime", files),
        backend_files=cast("BackendFileAccess", None),
        clock=lambda: OccurredAt(1.0),
    )


async def test_only_a_file_the_context_holds_is_served() -> None:
    context = held_context(ROOT)
    record = resource("r1", body="the report")
    context.write(lambda tx: tx.put(record))
    files = _Files(context)
    call = dashboard_call("read").call

    served = await _use_cases(files).read_resource(
        ROOT, ResourceId("r1"), call_context=call
    )
    absent = await _use_cases(files).read_resource(
        ROOT, ResourceId("r2"), call_context=call
    )

    assert isinstance(served, Success)
    assert served.unwrap().content == b"the report"
    assert served.unwrap().media_type == str(record.media_type)
    assert isinstance(absent, Failure)
    assert files.bytes.served == [ResourceId("r1")]


async def test_the_folders_of_an_unknown_inference_are_refused() -> None:
    shown = await _use_cases(_Files(held_context(ROOT))).list_files(
        ROOT,
        FilesystemRoot.WORKSPACE,
        "",
        inference_id=InferenceAddress("gone"),
        call_context=dashboard_call("read").call,
    )

    assert isinstance(shown, Failure)
    assert "gone" in shown.failure().problem.message
