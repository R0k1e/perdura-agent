"""A native view's constructor source is held for each live CodeRun.

The resident process seals it before ACK. Each CodeRun holds it from its start
to its end; a directory it retains holds it after both have ended.
"""

import os
from pathlib import Path

import pytest
from helpers.native_filesystem_views import acquired_native_filesystem_view
from helpers.verified_routes import route_for
from perdura.abi.execution.filesystem_identity import FilesystemNamespace
from perdura.abi.plugin.permission import (
    FilesystemObjectExtent,
    FilesystemPermissionObject,
    PermissionLevel,
    PermissionRequirement,
)
from perdura.infra.runtime.sandbox.held_filesystem_view import (
    CodeRunSources,
    NativeFilesystemViewUnavailable,
)
from perdura.kernel.context.code_run_state import CodeRunId
from perdura.kernel.context.filesystem_sources import source_binding
from perdura.primitive.identities import ContextId, InstanceId, RunId

pytestmark = pytest.mark.contract_family("runtime.sandbox")

_INSTANCE = InstanceId("code-run-source-instance")
_CONTEXT = ContextId("code-run-source-context")
# The fixture names its process by this; no Run owns the source.
_PROCESS = RunId("code-run-source-process")
_FIRST = CodeRunId("first-code-run")
_SECOND = CodeRunId("second-code-run")


def _owned_root() -> PermissionRequirement:
    return PermissionRequirement(
        object=FilesystemPermissionObject(
            instance_id=_INSTANCE,
            namespace=FilesystemNamespace.TASK,
            owner_context_id=_CONTEXT,
            path="/workspace",
            extent=FilesystemObjectExtent.DIRECTORY,
        ),
        level=PermissionLevel.READ_WRITE,
    )


def _sources(sources: CodeRunSources | None) -> CodeRunSources:
    assert sources is not None, "The view was sealed for its CodeRuns"
    return sources


@pytest.mark.asyncio
async def test_each_code_run_holds_the_source_from_its_start_to_its_end(
    tmp_path: Path,
) -> None:
    root = tmp_path.resolve()
    async with acquired_native_filesystem_view(
        bindings=(
            source_binding(
                _INSTANCE,
                root,
                FilesystemNamespace.TASK,
                _CONTEXT,
                logical_root="/workspace",
                resolve=Path.resolve,
            ),
        ),
        ownership=(_owned_root(),),
        instance_id=_INSTANCE,
        context_id=_CONTEXT,
        run_id=_PROCESS,
        code_runs=True,
    ) as view:
        sources = _sources(view.code_run_sources)
        # Only a live CodeRun lends the source to what it retains.
        with pytest.raises(NativeFilesystemViewUnavailable):
            sources.retain()
        with sources.held_for(_FIRST):
            with pytest.raises(PermissionError):
                sources.open(_FIRST)
            with sources.held_for(_SECOND):
                assert sources.live == {_FIRST, _SECOND}
                kept = sources.retain()
            assert sources.live == {_FIRST}
        assert sources.live == frozenset()
        with pytest.raises(NativeFilesystemViewUnavailable):
            sources.retain()
        assert kept.references == 2
    # The process ended: what the CodeRun retained still holds the source.
    assert kept.references == 1
    kept.require_current()
    assert not await sources.settle()
    with pytest.raises(NativeFilesystemViewUnavailable):
        sources.open(_FIRST)
    kept.release()
    assert await sources.settle()
    assert kept.references == 0
    with pytest.raises(NativeFilesystemViewUnavailable):
        kept.require_current()


@pytest.mark.asyncio
async def test_a_directory_a_code_run_retained_outlives_the_code_run_and_its_process(
    tmp_path: Path,
) -> None:
    root = tmp_path.resolve()
    async with acquired_native_filesystem_view(
        bindings=(
            source_binding(
                _INSTANCE,
                root,
                FilesystemNamespace.TASK,
                _CONTEXT,
                logical_root="/workspace",
                resolve=Path.resolve,
            ),
        ),
        ownership=(_owned_root(),),
        instance_id=_INSTANCE,
        context_id=_CONTEXT,
        run_id=_PROCESS,
        code_runs=True,
    ) as view:
        sources = _sources(view.code_run_sources)
        with sources.held_for(_FIRST):
            # The Host file service prepares a watched directory this way.
            target = view.host_resources.prepare_target(
                str(root), FilesystemObjectExtent.DIRECTORY
            )
            try:
                retained = target.retain_directory(target.observe_route())
            finally:
                target.close()
    try:
        creation = retained.prepare_creation("result.txt")
        try:
            route = route_for(creation)
            with creation.create_descriptor(route, os.O_WRONLY) as descriptor:
                os.write(descriptor, b"after the CodeRun")
                created = creation.finish_creation(route, descriptor)
            try:
                assert created.identity.path == "/workspace/result.txt"
                assert (
                    created.read_bytes(route_for(created), limit=100)
                    == b"after the CodeRun"
                )
            finally:
                created.close()
        finally:
            creation.close()
    finally:
        retained.close()
    assert await sources.settle()
