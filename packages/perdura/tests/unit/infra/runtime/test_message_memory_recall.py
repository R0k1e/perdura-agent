"""Real Context memory projections share a held disk-backed provider index."""

from __future__ import annotations

import os
from collections.abc import Iterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from shutil import copytree
from unittest.mock import MagicMock

import pytest
from helpers.builtin_plugins import builtin_plugin_package_snapshot
from helpers.config_service import build_test_secret_backend
from helpers.context_definitions import context_commands, context_message_registry
from helpers.context_execution import bind_responsible, read_responsible
from helpers.declared_waker_fixtures import project_context_batch
from helpers.instance_state import build_empty_instance_state
from helpers.process_boundary import SHARED_LOOPBACK_BOUNDARY
from perdura.abi.execution.context import ExecutionSettings
from perdura.abi.execution.filesystem_identity import FilesystemNamespace
from perdura.abi.execution.step_mode import StepMode
from perdura.abi.notice.message import (
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_name import parse_message_name
from perdura.abi.notice.message_transform import (
    AgentVisibleMessage,
    AgentVisibleMessageMeta,
)
from perdura.abi.plugin.memory_records import MemoryConceptType, MemoryRecord
from perdura.abi.plugin.ownership import PluginBinding
from perdura.abi.tool.availability import AgentRole
from perdura.app.context_admission import ContextAdmissionCoordinator
from perdura.app.context_runtime_queries import (
    ContextRuntimeMaterializer,
    ContextRuntimeQueries,
    ContextRuntimeView,
)
from perdura.app.plugin_host.context import PluginContext
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.app.plugin_host.status import PluginLoadStatus
from perdura.infra.persistence.context.layout import (
    ContextDirectories,
    context_filesystem_roots,
    context_memory_root,
)
from perdura.infra.plugin.manager import PluginManager
from perdura.infra.plugin.run_bound_capabilities import RunBoundCapabilities
from perdura.infra.runtime.context_memory_access import LocalContextMemoryAccess
from perdura.infra.runtime.execution.agent_projection_binding import (
    AgentProjectionResolverFactory,
)
from perdura.infra.runtime.execution.memory_filesystem import HostMemoryResource
from perdura.infra.runtime.execution.memory_runtimes import MemoryRuntimes
from perdura.infra.runtime.registration import RuntimeDriverRegistry
from perdura.kernel.config import StepExecutionConfig
from perdura.kernel.context.admission import admit_run
from perdura.kernel.context.filesystem import build_context_filesystem_projection
from perdura.kernel.context.models import (
    ContextDeclarations,
    ContextDefinitionPin,
    ContextRecord,
)
from perdura.kernel.context.resolution import (
    ContextLineage,
    ResolvedContext,
    resolve_context,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.opening_brief import opening_brief_message_ids
from perdura.kernel.execution.opening_facts import RunOpeningFacts
from perdura.kernel.instance.context_provisioning import ContextDirectory
from perdura.kernel.messaging.presentation_registry import (
    MessageGuideContributionRegistry,
)
from perdura.kernel.run.commands import StartRun, StartStep
from perdura.kernel.run.inbox_lane import (
    next_step_wake_message_ids,
    pending_inbox_ids_for_mode,
    pending_lane_from,
)
from perdura.kernel.run.models import RunInvocation
from perdura.kernel.vfs.dispatcher import VFSDispatcher
from perdura.plugins.builtin.llm_wiki.format import serialize_document
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
    PluginName,
    RunId,
    RuntimeComponentId,
    StepId,
    StepSeq,
)

_DEPLOY_CONCEPT_PATH = "ops/deploy-checklist.md"
_CHINESE_CONCEPT_PATH = "ops/fabu-liucheng.md"
_DEPLOY_TAGS = ("deploy",)
_MAILBOX_MESSAGE_COUNT = 3


def _seed_concept(
    instance_root: Path,
    *,
    path: str,
    title: str,
    description: str,
    tags: tuple[str, ...],
    body: str,
    stale_after: datetime | None = None,
) -> None:
    """Stage ordinary OKF bytes before the actual Context identity is admitted."""
    file_path = instance_root / "seed" / path
    file_path.parent.mkdir(parents=True, exist_ok=True)
    file_path.write_text(
        serialize_document(
            MemoryRecord(
                path=path,
                type=MemoryConceptType.INSIGHT.value,
                title=title,
                description=description,
                resource="run:seed",
                tags=tags,
                content=body,
                stale_after=stale_after,
            )
        ),
        encoding="utf-8",
    )


class _Snapshots:
    def __init__(self, state: ContextState) -> None:
        self.state = state

    async def current(self, context_id: ContextId) -> ContextState:
        return (await self.snapshot(context_id)).current_view()

    async def snapshot(self, context_id: ContextId) -> ContextState:
        assert context_id == self.state.record.context_id
        return self.state

    def resident_state(self, context_id: ContextId) -> ContextState:
        assert context_id == self.state.record.context_id
        return self.state


def _registry() -> PluginRegistry:
    registry = PluginRegistry()
    statuses = PluginManager(
        PluginContext(
            plugin_name="builtin",
            registry=registry,
            driver_registry=RuntimeDriverRegistry(VFSDispatcher(), browser_driver=None),
        ),
        package_loader=builtin_plugin_package_snapshot,
    ).load_plugins(target_names=frozenset({"llm-wiki"}))
    assert statuses and all(item.status is PluginLoadStatus.LOADED for item in statuses)
    return registry


def _active_state(registry: PluginRegistry, started_at: float) -> ContextState:
    owner = ContextId("memory-owner")
    run_id = RunId("recall-run")
    bindings = tuple(
        PluginBinding(
            name=PluginName(item.manifest.name),
            version=item.manifest.version,
            content_digest=item.content_digest,
            binding_message_id=MessageId("memory-binding"),
        )
        for item in registry.list_plugin_packages()
    )
    state = bind_responsible(
        ContextState(
            record=ContextRecord(
                context_id=owner,
                parent_context_id=None,
                layer=AgentRole.PERSONAL,
                title="Recall",
                goal="",
                opened_message_id=MessageId("memory-open"),
                declarations=ContextDeclarations(plugin_bindings=bindings),
            ),
            definition_pins=tuple(
                ContextDefinitionPin.from_binding(item) for item in bindings
            ),
        )
    )
    lineage = ContextLineage(nodes=(state.record,))
    state = admit_run(
        state,
        RunInvocation(
            context_id=owner, run_id=run_id, operation_id=OperationId("recall-invoke")
        ),
        lineage,
        configuration=resolve_context(lineage),
        responsible=read_responsible(state),
        system_recovery_ceiling=3,
    )
    source = RuntimeMessageSource(
        kind=MessageSourceKind.RUNTIME,
        content_authority=MessageAuthority.RUNTIME,
        component_id=RuntimeComponentId("test:recall"),
    )
    commands = {
        str(item.name): item
        for item in context_commands(
            StepExecutionConfig(runtime_operation_timeout_seconds=30)
        )
    }
    start = StartRun(
        context_id=owner,
        run_id=run_id,
        message_id=MessageId("recall-start"),
        occurred_at=OccurredAt(started_at - 1),
        source=source,
        opening_facts=RunOpeningFacts(),
        opening_brief_message_ids=opening_brief_message_ids(CommandId("recall-start")),
    )
    state = project_context_batch(state, commands["run.start"].decision(start, state))
    lane = pending_lane_from(context_message_registry())
    run = state.run(run_id)
    step = StartStep(
        context_id=owner,
        run_id=run_id,
        step_id=StepId("recall-step"),
        seq=StepSeq(0),
        attempt=state.run(run_id).attempt,
        inbox_message_ids=pending_inbox_ids_for_mode(state, run, StepMode.NORMAL, lane),
        wake_message_ids=next_step_wake_message_ids(
            state, run, lane, context_message_registry()
        ),
        message_id=MessageId("recall-step-start"),
        occurred_at=OccurredAt(started_at),
        source=source,
    )
    return project_context_batch(
        state, commands["run.start_step"].decision(step, state)
    )


@asynccontextmanager
async def _reading(instance_root: Path, *, started_at: float = 5):
    registry = _registry()
    state = _active_state(registry, started_at)
    owner = state.record.context_id
    run = state.run(RunId("recall-run"))
    step = state.step(StepId("recall-step"))
    memory_root = context_memory_root(instance_root, owner)
    copytree(instance_root / "seed", memory_root, dirs_exist_ok=True)
    snapshots = _Snapshots(state)
    # This component starts after package selection. The provider and exact
    # bytes are real; package materialization itself is not under test here.
    materializer = MagicMock(spec=ContextRuntimeMaterializer)
    view = MagicMock(spec=ContextRuntimeView)
    view.registry = registry
    materializer.runtime_for.return_value = view

    async def ensure(configuration: ResolvedContext) -> None:
        for selection in configuration.plugins:
            binding = selection.binding
            if binding is not None:
                package = registry.plugin_package(binding.name, binding.version)
                assert package is not None
                assert package.content_digest == binding.content_digest

    materializer.ensure.side_effect = ensure
    coordinator = ContextAdmissionCoordinator()
    queries = ContextRuntimeQueries(
        snapshots,
        coordinator=coordinator,
        defaults=ExecutionSettings(),
        materializer=materializer,
    )
    secrets = build_test_secret_backend(instance_root)
    directories = ContextDirectories(
        instance_root=instance_root, directory=ContextDirectory
    )
    directories.workspace(owner).mkdir(parents=True, exist_ok=True)
    memory = MemoryRuntimes(
        materializer=materializer,
        access=LocalContextMemoryAccess(
            contexts=snapshots,
            instance_state=build_empty_instance_state,
            configurations=queries,
            coordinator=coordinator,
            directories=directories,
        ),
        secret_backend=secrets,
        directories=directories,
        cleanup_timeout_seconds=5,
    )
    capabilities = MagicMock(spec=RunBoundCapabilities)
    capabilities.active_skills.return_value = ()
    factory = AgentProjectionResolverFactory(
        process_boundary=SHARED_LOOPBACK_BOUNDARY,
        core_guides=lambda context_id: MessageGuideContributionRegistry(),
        configurations=queries,
        capabilities=capabilities,
        memory=memory,
        guide_owner_exclusion_factory=lambda selected,
        guides: selected.excluded_message_guide_owners,
        step_compute_seconds=60,
    )
    async with memory:
        binding = await memory.binding(run)
        assert binding is not None
        provider = binding.runtimes[owner]
        assert provider.root == memory_root
        filesystem = build_context_filesystem_projection(
            user_namespace=FilesystemNamespace.TASK,
            user_owner_context_id=owner,
            context_id=owner,
            run_id=run.invocation.run_id,
            roots=context_filesystem_roots(instance_root, owner),
            user_root=(context_filesystem_roots(instance_root, owner)).workspace,
        )
        yield factory(run=run), state, step, filesystem


def _message(message_id: str, text: str) -> AgentVisibleMessage:
    return AgentVisibleMessage(
        meta=AgentVisibleMessageMeta(
            message_id=MessageId(message_id),
            name=parse_message_name("communication.message_posted"),
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("test:recall"),
            ),
            authority=MessageAuthority.RUNTIME,
            at="1970-01-01T00:00:01+00:00",
        ),
        data={"text": text},
    )


async def _recall(
    instance_root: Path,
    messages: tuple[AgentVisibleMessage, ...],
    *,
    started_at: float = 5,
) -> tuple[AgentVisibleMessage, ...]:
    selected_root = instance_root / f"step-at-{started_at}"
    copytree(instance_root / "seed", selected_root / "seed", dirs_exist_ok=True)
    async with _reading(selected_root, started_at=started_at) as (
        resolver,
        state,
        step,
        filesystem,
    ):
        return await resolver.recall_message_memory(
            state=state, step=step, messages=messages
        )


class _CorpusWalkCounter:
    def __init__(self) -> None:
        self.walks = 0

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        original_filesystem = HostMemoryResource.filesystem
        original_listdir = os.listdir
        roots: set[tuple[int, int]] = set()

        def observed_filesystem(resource, authority):
            status = resource.root.stat()
            roots.add((status.st_dev, status.st_ino))
            return original_filesystem(resource, authority)

        def count(path="."):
            status = os.fstat(path) if isinstance(path, int) else os.stat(path)
            if (status.st_dev, status.st_ino) in roots:
                self.walks += 1
            return original_listdir(path)

        monkeypatch.setattr(HostMemoryResource, "filesystem", observed_filesystem)
        monkeypatch.setattr(os, "listdir", count)


@pytest.fixture
def corpus_walks(monkeypatch: pytest.MonkeyPatch) -> Iterator[_CorpusWalkCounter]:
    counter = _CorpusWalkCounter()
    counter.install(monkeypatch)
    yield counter


@pytest.mark.anyio
async def test_one_step_assembly_corpus_walk_count(
    tmp_path: Path, corpus_walks: _CorpusWalkCounter
) -> None:
    for index in range(2):
        _seed_concept(
            tmp_path,
            path=f"ops/concept-{index}.md",
            title=f"Concept {index}",
            description="Seeded corpus entry.",
            tags=("deploy",),
            body="Run the deploy checklist before promoting.",
        )
    async with _reading(tmp_path) as (resolver, state, step, filesystem):
        admission_walks = corpus_walks.walks
        assert admission_walks == 0
        await resolver.data_plane(
            state=state,
            step=step,
            filesystem=filesystem,
            settings=state.run(step.run_id).configuration.settings,
        )
        loaded_walks = corpus_walks.walks
        assert loaded_walks == 1
        recalled = await resolver.recall_message_memory(
            state=state,
            step=step,
            messages=tuple(
                _message(f"inbox-{index}", "deploy checklist")
                for index in range(_MAILBOX_MESSAGE_COUNT)
            ),
        )
        assert len(recalled) == _MAILBOX_MESSAGE_COUNT
        assert corpus_walks.walks - loaded_walks == 0


@pytest.mark.anyio
async def test_a_posted_message_recalls_the_seeded_concept(tmp_path: Path) -> None:
    job_root = tmp_path / "job-1"
    _seed_concept(
        job_root,
        path=_DEPLOY_CONCEPT_PATH,
        title="Deploy checklist",
        description="Steps to run before promoting a release.",
        tags=_DEPLOY_TAGS,
        body="Run the deploy checklist before promoting.",
    )

    recalled = await _recall(job_root, (_message("inbox-1", "deploy checklist"),))

    assert len(recalled) == 1
    hits = recalled[0].memory
    assert tuple(hit.path for hit in hits) == (_DEPLOY_CONCEPT_PATH,)
    assert hits[0].title == "Deploy checklist"
    assert hits[0].tags == _DEPLOY_TAGS


@pytest.mark.anyio
async def test_recall_attaches_only_to_the_message_whose_query_matched(
    tmp_path: Path,
) -> None:
    job_root = tmp_path / "job-2"
    _seed_concept(
        job_root,
        path=_DEPLOY_CONCEPT_PATH,
        title="Deploy checklist",
        description="Steps to run before promoting a release.",
        tags=_DEPLOY_TAGS,
        body="Run the deploy checklist before promoting.",
    )

    recalled = await _recall(
        job_root,
        (_message("inbox-1", "deploy checklist"), _message("inbox-2", "unrelated")),
    )

    matched, unmatched = recalled
    assert tuple(hit.path for hit in matched.memory) == (_DEPLOY_CONCEPT_PATH,)
    assert unmatched.memory == ()


@pytest.mark.anyio
async def test_a_chinese_query_recalls_a_chinese_concept(tmp_path: Path) -> None:
    job_root = tmp_path / "job-3"
    _seed_concept(
        job_root,
        path=_CHINESE_CONCEPT_PATH,
        title="部署检查清单",
        description="上线之前必须逐项确认的部署步骤。",
        tags=("部署",),
        body="上线前请逐项确认部署检查清单。",
    )

    recalled = await _recall(job_root, (_message("inbox-1", "部署检查清单"),))

    assert tuple(hit.path for hit in recalled[0].memory) == (_CHINESE_CONCEPT_PATH,)


def _epoch(year: int, month: int, day: int) -> float:
    return datetime(year, month, day, 12, tzinfo=UTC).timestamp()


@pytest.mark.anyio
async def test_a_recalled_concept_is_judged_stale_at_the_start_of_its_step(
    tmp_path: Path,
) -> None:
    job_root = tmp_path / "job-4"
    _seed_concept(
        job_root,
        path=_DEPLOY_CONCEPT_PATH,
        title="Deploy checklist",
        description="Steps to run before promoting a release.",
        tags=_DEPLOY_TAGS,
        body="Run the deploy checklist before promoting.",
        stale_after=datetime(2026, 9, 21, 18, tzinfo=UTC),
    )
    message = _message("inbox-1", "deploy checklist")

    on_the_day = await _recall(job_root, (message,), started_at=_epoch(2026, 9, 21))
    two_days_later = await _recall(job_root, (message,), started_at=_epoch(2026, 9, 23))

    assert [hit.markers for hit in on_the_day[0].memory] == [()]
    assert [hit.markers for hit in two_days_later[0].memory] == [
        ("stale since 2026-09-21T18:00:00Z",)
    ]
