"""Memory failures preserve other owners, Context writes and retryable release."""

from pathlib import Path

import pytest
from helpers.authorized_memory_store import AuthorizedMemoryStore
from helpers.builtin_plugins import builtin_implementations
from helpers.long_context_reads import call_context
from helpers.memory_authority import (
    MEMORY_OTHER,
    MEMORY_OWNER,
    MemorySnapshots,
    memory_contexts,
    memory_registry,
    memory_runtimes,
)
from helpers.native_external_runs import native_external_runs
from perdura.abi.context_resources import (
    ContextResourceGrant,
    ResourceAudience,
    SharedContextResource,
)
from perdura.abi.execution.context import ExecutionSettings
from perdura.abi.execution.workdir import FileAccess
from perdura.abi.notice.message import (
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.plugin.data_plane import DataPlaneResidentContentRequest
from perdura.abi.plugin.memory_provider import MemoryRuntime
from perdura.abi.plugin.memory_records import MemoryRecord
from perdura.app.context_actor_access import ContextRuntimeUnavailableError
from perdura.infra.persistence.context.layout import ContextDirectories
from perdura.infra.runtime.execution.data_plane_resolution import (
    InferenceMemoryIndexProvider,
)
from perdura.infra.runtime.execution.memory_runtimes import MemoryRuntimes
from perdura.kernel.context.settings_commands import (
    CHANGE_CONTEXT_SETTINGS,
    ChangeContextSettings,
)
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.idempotency import derive_message_id
from perdura.kernel.operation.deadline import create_local_deadline
from perdura.primitive.identities import CommandId, ContextId, RunId, RuntimeComponentId


def _record() -> MemoryRecord:
    return MemoryRecord(
        path="finding.md",
        type="insight",
        title="Finding",
        content="Retained independently",
    )


def _operator_runtime(
    manager: MemoryRuntimes, snapshots: MemorySnapshots, owner: ContextId
) -> MemoryRuntime | None:
    principal = call_context().principal_id
    if principal is None:
        raise ValueError("The component operator must be authenticated")
    return manager.operator_runtime_for(
        snapshots.caller(owner).configuration, principal
    )


async def _seed(directories: ContextDirectories, owner: ContextId) -> MemoryRecord:
    store = AuthorizedMemoryStore(
        directories.memory(owner),
        implementations=builtin_implementations("llm-wiki"),
        context_id=owner,
    )
    record = _record()
    try:
        await store.upsert(record)
    finally:
        await store.shutdown()
    return record


@pytest.mark.anyio
@pytest.mark.parametrize("share_healthy", (False, True))
async def test_failed_owner_degrades_run_memory_and_preserves_other_owner(
    tmp_path: Path, share_healthy: bool
) -> None:
    registry = memory_registry()
    async with memory_contexts(registry) as snapshots:
        if share_healthy:
            await snapshots.contexts[MEMORY_OTHER].shares(
                ContextResourceGrant(
                    resource=SharedContextResource.MEMORY,
                    audience=ResourceAudience.CONTEXT,
                    grantee_context_id=MEMORY_OWNER,
                    export_id=None,
                    access=FileAccess.READ_ONLY,
                )
            )
        manager, _queries = memory_runtimes(tmp_path, registry, snapshots)
        directories = ContextDirectories(
            instance_root=tmp_path, directory=lambda: snapshots.instance.contexts
        )
        broken_root = directories.memory(MEMORY_OWNER)
        broken_root.write_text(
            "A file cannot be opened as a memory directory", encoding="utf-8"
        )
        record = await _seed(directories, MEMORY_OTHER)
        async with manager:
            bound = await manager.native_binding(snapshots.caller(MEMORY_OWNER))
            if bound is None:
                raise ValueError("Metadata binding must retain the selected provider")
            broken = bound.runtimes[MEMORY_OWNER]
            with pytest.raises(NotADirectoryError):
                await broken.get(record.path)
            if share_healthy:
                assert (
                    await bound.runtimes[MEMORY_OTHER].get(record.path)
                ).content == record.content
            else:
                assert MEMORY_OTHER not in bound.runtimes
            # A real Host writer is still available after the resource operation
            # failed; the memory refusal does not poison Context administration.
            async with native_external_runs(tmp_path / "host") as opened:
                context_id = opened.instance.state.contexts.personal_context_id
                if context_id is None:
                    raise ValueError("The temporary Host has no Personal Context")
                state = await opened.contexts.now(context_id)
                command_id = CommandId("writer-survives-memory-failure")
                await opened.contexts.submit(
                    context_id,
                    Command(
                        command_id=command_id,
                        name=CHANGE_CONTEXT_SETTINGS,
                        data=ChangeContextSettings(
                            context_id=context_id,
                            expected_revision=state.record.revision,
                            settings=ExecutionSettings(
                                default_model_id="writer-still-available"
                            ),
                            message_id=derive_message_id(command_id, 0),
                            occurred_at=opened.instance.command_time(),
                            source=RuntimeMessageSource(
                                kind=MessageSourceKind.RUNTIME,
                                content_authority=MessageAuthority.RUNTIME,
                                component_id=RuntimeComponentId(
                                    "test.memory-provider-degradation"
                                ),
                            ),
                        ),
                    ),
                    deadline=create_local_deadline(5),
                )
                assert (
                    (
                        await opened.contexts.now(context_id)
                    ).record.declarations.settings.default_model_id
                    == "writer-still-available"
                )
            healthy_bound = await manager.native_binding(snapshots.caller(MEMORY_OTHER))
            if healthy_bound is None:
                raise ValueError("The healthy owner lost its selected provider")
            store = healthy_bound.runtimes[MEMORY_OTHER]
            await store.upsert(record)
            assert (await store.get(record.path)).content == record.content
            rebound = await manager.native_binding(snapshots.caller(MEMORY_OWNER))
            if rebound is None:
                raise ValueError("A failed read must not erase the resource binding")
            with pytest.raises(NotADirectoryError):
                await rebound.runtimes[MEMORY_OWNER].get(record.path)
        assert (
            broken_root.read_text(encoding="utf-8")
            == "A file cannot be opened as a memory directory"
        )


class CountingWiki(AuthorizedMemoryStore):
    def __init__(
        self,
        events: list[ContextId],
        failures: set[ContextId],
        *,
        root: Path | None = None,
        owner: ContextId | None = None,
    ):
        super().__init__(
            root, context_id=owner, implementations=builtin_implementations("llm-wiki")
        )
        self.events = events
        self.failures = failures
        self.owner = owner

    def with_plugin_configuration(self, values):
        return self

    def bind_runtime(self, *, root: Path, context_id: ContextId):
        return CountingWiki(self.events, self.failures, root=root, owner=context_id)

    async def shutdown(self) -> None:
        if self.owner is None:
            raise AssertionError("A prototype owns no provider residency")
        self.events.append(self.owner)
        if self.owner in self.failures:
            raise OSError("Provider shutdown failed")
        await super().shutdown()


@pytest.mark.anyio
async def test_context_release_closes_only_its_actual_provider_and_host_exit_does_not_repeat(
    tmp_path: Path,
) -> None:
    registry = memory_registry()
    events: list[ContextId] = []
    registry.memory_providers["llm-wiki"] = CountingWiki(events, set())
    async with memory_contexts(registry) as snapshots:
        manager, _queries = memory_runtimes(tmp_path, registry, snapshots)
        directories = ContextDirectories(
            instance_root=tmp_path, directory=lambda: snapshots.instance.contexts
        )
        record = await _seed(directories, MEMORY_OTHER)
        async with manager:
            for owner in (MEMORY_OWNER, MEMORY_OTHER):
                await manager.ensure(snapshots.caller(owner).configuration)
            second = _operator_runtime(manager, snapshots, MEMORY_OTHER)
            if second is None:
                raise ValueError("The selected owner has no operator view")
            assert (await second.get(record.path)).content == record.content
            released = _operator_runtime(manager, snapshots, MEMORY_OWNER)
            if released is None:
                raise ValueError("The selected owner has no operator view")
            await manager.release_context(MEMORY_OWNER)
            with pytest.raises(PermissionError):
                await released.get(record.path)
            assert events == [MEMORY_OWNER]
            assert _operator_runtime(manager, snapshots, MEMORY_OWNER) is None
            assert (await second.get(record.path)).content == record.content
            current = _operator_runtime(manager, snapshots, MEMORY_OTHER)
            if current is None:
                raise ValueError("Releasing another owner removed this view")
            assert (await current.get(record.path)).content == record.content
        assert events == [MEMORY_OWNER, MEMORY_OTHER]
        assert directories.memory(MEMORY_OTHER).is_dir()


@pytest.mark.anyio
async def test_failed_context_provider_release_remains_retryable(
    tmp_path: Path,
) -> None:
    registry = memory_registry()
    events: list[ContextId] = []
    failures = {MEMORY_OWNER}
    registry.memory_providers["llm-wiki"] = CountingWiki(events, failures)
    async with memory_contexts(registry) as snapshots:
        manager, _queries = memory_runtimes(tmp_path, registry, snapshots)
        directories = ContextDirectories(
            instance_root=tmp_path, directory=lambda: snapshots.instance.contexts
        )
        record = await _seed(directories, MEMORY_OWNER)
        async with manager:
            configuration = snapshots.caller(MEMORY_OWNER).configuration
            await manager.ensure(configuration)
            with pytest.raises(ExceptionGroup) as failed:
                await manager.release_context(MEMORY_OWNER)
            assert any(isinstance(error, OSError) for error in failed.value.exceptions)
            retained = _operator_runtime(manager, snapshots, MEMORY_OWNER)
            if retained is None:
                raise ValueError("A failed release prematurely removed its provider")
            assert (await retained.get(record.path)).content == record.content
            failures.clear()
            await manager.release_context(MEMORY_OWNER)
            assert _operator_runtime(manager, snapshots, MEMORY_OWNER) is None
        assert events == [MEMORY_OWNER, MEMORY_OWNER]


@pytest.mark.anyio
async def test_an_agent_is_told_that_shared_memory_may_be_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    registry = memory_registry()
    request = DataPlaneResidentContentRequest(
        context_id=MEMORY_OWNER, run_id=RunId("inference")
    )

    async def index(manager: MemoryRuntimes, snapshots: MemorySnapshots) -> str:
        bound = await manager.native_binding(snapshots.caller(MEMORY_OWNER))
        return str(await InferenceMemoryIndexProvider(bound)(request))

    async with memory_contexts(registry) as snapshots:
        await snapshots.contexts[MEMORY_OTHER].shares(
            ContextResourceGrant(
                resource=SharedContextResource.MEMORY,
                audience=ResourceAudience.CONTEXT,
                grantee_context_id=MEMORY_OWNER,
                export_id=None,
                access=FileAccess.READ_ONLY,
            )
        )
        manager, _queries = memory_runtimes(tmp_path, registry, snapshots)
        await _seed(
            ContextDirectories(
                instance_root=tmp_path, directory=lambda: snapshots.instance.contexts
            ),
            MEMORY_OTHER,
        )
        async with manager:
            assert "Finding" in await index(manager, snapshots)

            now = snapshots.now

            async def unreadable(context_id: ContextId) -> object:
                if context_id == MEMORY_OTHER:
                    raise ContextRuntimeUnavailableError(context_id)
                return await now(context_id)

            monkeypatch.setattr(snapshots, "now", unreadable)
            told = await index(manager, snapshots)
            assert "Finding" not in told
            assert "may be missing" in told
