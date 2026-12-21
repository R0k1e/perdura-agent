"""Public declarations traverse native Context/Run projection and prompt rendering."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import AsyncExitStack, contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from unittest.mock import MagicMock
from uuid import uuid4
from zipfile import ZipFile

import pytest
from helpers.builtin_plugins import (
    builtin_plugin_package_snapshot,
)
from helpers.config_service import build_test_config_service, build_test_secret_backend
from helpers.context_execution import bind_responsible, read_responsible
from helpers.instance_cache import plugin_package_root_store_for_tests
from helpers.instance_state import build_empty_instance_state
from helpers.process_boundary import SHARED_LOOPBACK_BOUNDARY
from helpers.process_scratch import process_scratch_for_tests
from loguru import logger
from perdura.abi.execution.context import ExecutionSettings
from perdura.abi.execution.filesystem_identity import FilesystemNamespace
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.execution.sandbox_policy import SandboxMode
from perdura.abi.notice.agent_context import (
    AgentContext,
    AgentDataPlane,
    AgentDataPlaneContribution,
    AgentDataPlaneFilesystem,
    AgentDataPlaneNamespaceObservation,
    AgentDataPlaneSectionKind,
    AgentDataPlaneSectionKindValue,
    AgentDefinition,
    AgentPromptWindowPolicy,
    SectionPlacement,
)
from perdura.abi.notice.message import (
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_transform import MessageGuideContribution
from perdura.abi.notice.retained_turn_window import RetainedTurnWindowMode
from perdura.abi.plugin.data_plane import (
    HOST_DATA_PLANE_OWNER,
    DataPlaneContentPath,
    DataPlaneContentRoot,
    DataPlanePathsSource,
    DataPlaneResidentContentRequest,
)
from perdura.abi.plugin.data_plane_binding import (
    DataPlaneProviderBinding,
    DataPlaneSurfaceBinding,
)
from perdura.abi.plugin.memory_records import MemoryRecord
from perdura.abi.plugin.ownership import PluginBinding, PluginInstanceKey
from perdura.abi.plugin.security import ContextSecretResolverFactory
from perdura.abi.tool.availability import AgentRole
from perdura.app.context_admission import ContextAdmissionCoordinator
from perdura.app.context_runtime_queries import ContextRuntimeQueries
from perdura.app.plugin.activation import PluginRuntimeLifecycle
from perdura.app.plugin.use_cases import PluginUseCases
from perdura.app.plugin_asset_access import PluginAssetGrantAuthority
from perdura.app.plugin_host.context import PluginContext
from perdura.app.plugin_host.context_secrets import ConfiguredContextSecretResolvers
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.app.plugin_host.registry_contracts import PluginPackageRegistration
from perdura.app.resource_use_cases import ResourceApplicationService
from perdura.app.settings_use_cases import SettingsUseCases
from perdura.app.setup_dashboard_service import SetupDashboardPort
from perdura.infra.persistence.context.layout import (
    ContextDirectories,
    context_filesystem_roots,
    context_shared_root,
    context_workspace_root,
)
from perdura.infra.plugin import package_archive
from perdura.infra.plugin.context_package_materialization import ContextPluginRuntime
from perdura.infra.plugin.package_archive import (
    CanonicalPluginArchiveAdapter,
    CanonicalPluginPackage,
    build_canonical_source_package,
)
from perdura.infra.plugin.run_bound_capabilities import RunBoundCapabilities
from perdura.infra.runtime.context_memory_access import LocalContextMemoryAccess
from perdura.infra.runtime.execution.data_plane_resolution import (
    host_data_plane_declarations,
    resolve_data_plane_content,
)
from perdura.infra.runtime.execution.memory_runtimes import MemoryRuntimes
from perdura.infra.runtime.sandbox.boundary_notice import agent_boundary_notice
from perdura.infra.runtime.sandbox.network_egress import host_configured_egress
from perdura.infra.runtime.sandbox.process_boundary_resolver import (
    resolve_boundary_for_mode,
)
from perdura.kernel.actor.state import InstanceState
from perdura.kernel.agent.plugin_driver_registry import PluginDriverRegistry
from perdura.kernel.config import StepExecutionConfig
from perdura.kernel.context.admission import admit_run
from perdura.kernel.context.definitions import context_message_definitions
from perdura.kernel.context.filesystem import build_context_filesystem_projection
from perdura.kernel.context.models import (
    ContextDeclarations,
    ContextDefinitionPin,
    ContextRecord,
)
from perdura.kernel.context.presentation_catalog import (
    install_context_message_presentations,
)
from perdura.kernel.context.resolution import ContextLineage, resolve_context
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.agent_projection import (
    build_agent_data_plane,
    build_dashboard_work_items,
)
from perdura.kernel.execution.agent_prompt import (
    AgentPromptSnapshot,
    render_agent_prompt,
)
from perdura.kernel.execution.agent_prompt_dashboard_assembly import (
    DashboardAssemblyFacts,
    DashboardSkillAssembly,
)
from perdura.kernel.execution.models import AttemptOrdinal
from perdura.kernel.execution.opening_brief import opening_brief_message_ids
from perdura.kernel.execution.opening_facts import RunOpeningFacts
from perdura.kernel.execution.skill import ExecutionSkillPin
from perdura.kernel.execution.step_write_receipt import STEP_WRITE_RECEIPT
from perdura.kernel.instance.context_provisioning import ContextDirectory
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.definition_installation import (
    compose_effective_message_definition_registry,
)
from perdura.kernel.messaging.definition_registry import MessageDefinitionRegistry
from perdura.kernel.messaging.message_log import AppendReceipt
from perdura.kernel.messaging.presentation_registry import (
    MessageGuideContributionRegistry,
)
from perdura.kernel.run.commands import CancelRun, StartRun
from perdura.kernel.run.decision_support import RunDecisionServices
from perdura.kernel.run.inbox_lane import pending_lane_from
from perdura.kernel.run.lifecycle_decisions import decide_cancel_run, decide_start_run
from perdura.kernel.run.models import RunInvocation, RunRecord
from perdura.kernel.run.projections import StepProjection
from perdura.kernel.run.reducer import reduce_run_message
from perdura.kernel.vfs.dispatcher import VFSDispatcher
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
from perdura.primitive.text import RecoveryKind, read_omission

_CONTEXT_ID = ContextId("surface-context")
_RUN_ID = RunId("surface-run")
_AGENTS_FILENAME = "AGENTS.md"


def _shared_root(root: Path) -> Path:
    shared = context_shared_root(root, _CONTEXT_ID)
    shared.mkdir(parents=True, exist_ok=True)
    return shared


def _workdir_root(root: Path) -> Path:
    workdir = context_workspace_root(root, _CONTEXT_ID)
    workdir.mkdir(parents=True, exist_ok=True)
    return workdir


def _write(root: Path, relative_path: str, text: str) -> Path:
    target = root / relative_path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")
    return target


def _paths_declaration(
    *,
    section_kind: AgentDataPlaneSectionKindValue,
    title: str,
    paths: tuple[DataPlaneContentPath, ...],
) -> DataPlaneSurfaceBinding:
    return DataPlaneSurfaceBinding(
        section_kind=section_kind, title=title, source=DataPlanePathsSource(paths=paths)
    )


def _declare(
    registry: PluginRegistry, owner: str, declaration: DataPlaneSurfaceBinding
) -> None:
    registry.register_data_plane_surface(declaration, owner=owner)


def _core_guides(context_id: ContextId) -> MessageGuideContributionRegistry:
    del context_id
    registry = MessageDefinitionRegistry()
    for definition in context_message_definitions():
        registry.register(definition)
    guides = MessageGuideContributionRegistry()
    install_context_message_presentations(
        registry=registry, guide_registry=guides, additional_presentations=()
    )
    return guides


@dataclass
class _Snapshots:
    state: ContextState

    def resident_state(self, context_id: ContextId) -> ContextState:
        if context_id != self.state.record.context_id:
            raise LookupError("Unknown Context")
        return self.state

    async def current(self, context_id: ContextId) -> ContextState:
        return (await self.snapshot(context_id)).current_view()

    async def snapshot(self, context_id: ContextId) -> ContextState:
        return self.resident_state(context_id)


@dataclass
class _Catalog:
    state: InstanceState = field(default_factory=build_empty_instance_state)

    def command_time(self) -> OccurredAt:
        return OccurredAt(1)

    async def submit_instance(self, command: Command) -> AppendReceipt:
        raise AssertionError("Projection cannot mutate the Catalog")

    def instance_resource_service(self) -> ResourceApplicationService:
        raise AssertionError("These registered package bytes need no admitted resource")


@dataclass
class _Runtime:
    root: Path
    catalog: PluginRegistry
    snapshots: _Snapshots
    configurations: ContextRuntimeQueries
    materializer: ContextPluginRuntime
    memory: MemoryRuntimes
    capabilities: RunBoundCapabilities
    projected_steps: list[StepProjection] = field(default_factory=list)

    @property
    def run(self) -> RunRecord:
        return self.snapshots.state.run(_RUN_ID)

    @property
    def registry(self) -> PluginRegistry:
        return self.configurations.runtime_for(self.run.configuration).registry

    async def admit(
        self,
        *,
        run_id: RunId = _RUN_ID,
        bindings: tuple[PluginBinding, ...] = (),
        skills: bool = False,
        disabled_plugins: tuple[PluginName, ...] = (),
    ) -> RunRecord:
        current = self.snapshots.state
        record = current.record.model_copy(
            update={
                "revision": current.record.revision + 1,
                "declarations": ContextDeclarations(
                    plugin_bindings=bindings, disabled_plugins=disabled_plugins
                ),
            }
        )
        current = current.model_copy(
            update={
                "record": record,
                "definition_pins": tuple(
                    dict.fromkeys(
                        (
                            *current.definition_pins,
                            *(
                                ContextDefinitionPin.from_binding(item)
                                for item in bindings
                            ),
                        )
                    )
                ),
            }
        )
        lineage = ContextLineage(nodes=(record,))
        admitted = admit_run(
            current,
            RunInvocation(
                context_id=_CONTEXT_ID,
                run_id=run_id,
                operation_id=OperationId(f"invoke-{run_id}"),
            ),
            lineage,
            configuration=resolve_context(lineage),
            responsible=read_responsible(current),
            system_recovery_ceiling=3,
        )
        if skills:
            admitted = admitted.model_copy(
                update={
                    "runs": tuple(
                        item.model_copy(
                            update={
                                "execution_skills": (
                                    ExecutionSkillPin(
                                        plugin_name=PluginName("rebindable"),
                                        name="shared-skill",
                                        activation_message_id=MessageId(
                                            f"activate-{run_id}"
                                        ),
                                    ),
                                )
                            }
                        )
                        if item.invocation.run_id == run_id
                        else item
                        for item in admitted.runs
                    )
                }
            )
        self.snapshots.state = admitted
        run = admitted.run(run_id)
        await self.materializer.ensure(run.configuration)
        return run

    async def project(
        self, run: RunRecord | None = None
    ) -> tuple[AgentPromptSnapshot, AgentDataPlane, DashboardAssemblyFacts]:
        selected = self.run if run is None else run
        serial = len(self.projected_steps)
        index = sum(
            step.run_id == selected.invocation.run_id for step in self.projected_steps
        )
        step = StepProjection(
            context_id=_CONTEXT_ID,
            run_id=selected.invocation.run_id,
            step_id=StepId(f"surface-step-{serial}"),
            seq=StepSeq(index),
            attempt=AttemptOrdinal(1),
            started_message_id=MessageId(f"started-{serial}"),
            started_at=OccurredAt(index + 1),
            inbox_message_ids=(),
        )
        self.projected_steps.append(step)
        roots = context_filesystem_roots(self.root, _CONTEXT_ID)

        for directory in (roots.workspace, roots.shared):
            directory.mkdir(parents=True, exist_ok=True)
        filesystem = build_context_filesystem_projection(
            context_id=_CONTEXT_ID,
            run_id=selected.invocation.run_id,
            roots=roots,
            user_root=(roots).workspace,
            user_namespace=FilesystemNamespace.TASK,
            user_owner_context_id=_CONTEXT_ID,
        )
        await self.memory.binding(selected)
        registry = self.configurations.runtime_for(selected.configuration).registry
        content = await resolve_data_plane_content(
            (
                *host_data_plane_declarations(self.memory),
                *registry.list_data_plane_surface_declarations(),
            ),
            context_shared_root=filesystem.shared_root,
            run_workdir_root=filesystem.workdir,
            context_id=self.snapshots.state.record.context_id,
            run_id=selected.invocation.run_id,
            continued_by=lambda path: f"open({path!r}).read()",
        )
        skills = self.capabilities.active_skills(run=selected)
        plane = build_agent_data_plane(
            state=self.snapshots.state,
            run=selected,
            reference_inputs=(),
            skills=skills,
            contributions=(
                AgentDataPlaneContribution(
                    kind="execution_boundary",
                    title="Execution Boundary",
                    owner=HOST_DATA_PLANE_OWNER,
                    body=agent_boundary_notice(
                        resolve_boundary_for_mode(
                            SHARED_LOOPBACK_BOUNDARY,
                            selected.configuration.settings.sandbox
                            or SandboxMode.WORKSPACE_WRITE,
                        )
                    ),
                    source="host-runtime",
                    scope="run",
                    placement=SectionPlacement.DEFINITION,
                ),
                *content.contributions,
            ),
            filesystem=AgentDataPlaneFilesystem(
                workdir=str(filesystem.workdir),
                shared=str(filesystem.shared_root),
                user_root=str(filesystem.user_root),
            ),
            settings=selected.configuration.settings,
        )
        assembly = DashboardAssemblyFacts(
            work_items=build_dashboard_work_items(self.snapshots.state.work),
            skills=tuple(
                DashboardSkillAssembly(plugin_name=pin.plugin_name, skill=skill)
                for pin, skill in zip(
                    selected.execution_skills, plane.skills, strict=True
                )
            ),
            instruction_files=content.instruction_files,
            code_history=self.snapshots.state.conversation.code_history,
        )
        snapshot = render_agent_prompt(
            run_started_at=OccurredAt(100),
            run=selected,
            context=AgentContext(
                definition=AgentDefinition(base_instructions=("Act.",)),
                data_plane=plane,
                visible_messages=(),
            ),
            step_index=step.seq,
            prior_turns=(),
            window_policy=AgentPromptWindowPolicy(
                observation_window=10,
                code_context_keep_steps=10,
                retained_turn_window_mode=RetainedTurnWindowMode.BOUNDED,
                replay_retained_calls=False,
            ),
            namespace=AgentDataPlaneNamespaceObservation(
                functions=(), handles=(), variables=(), variable_memory_total_bytes=0
            ),
            dashboard_assembly=assembly,
        )
        return snapshot, plane, assembly


def _unused_port(interface: type) -> MagicMock:
    port = MagicMock(spec=interface)
    for name in dir(interface):
        if not name.startswith("_") and callable(getattr(interface, name)):
            getattr(port, name).side_effect = AssertionError(
                f"Projection unexpectedly called {interface.__name__}.{name}"
            )
    return port


@pytest.fixture
async def runtime(tmp_path: Path) -> AsyncIterator[_Runtime]:
    root = tmp_path / "instance"
    catalog = PluginRegistry()
    snapshots = _Snapshots(
        bind_responsible(
            ContextState(
                record=ContextRecord(
                    context_id=_CONTEXT_ID,
                    parent_context_id=None,
                    layer=AgentRole.PERSONAL,
                    title="Surfaces",
                    instructions="Read",
                )
            )
        )
    )
    secret = build_test_secret_backend(tmp_path)
    config = build_test_config_service(tmp_path, secret_backend=secret)
    use_cases = PluginUseCases(
        catalog,
        config,
        SettingsUseCases(secret, config),
        _unused_port(SetupDashboardPort),
        _unused_port(PluginRuntimeLifecycle),
        CanonicalPluginArchiveAdapter(
            process_scratch_for_tests(),
            validate_declarations=plugin_package_root_store_for_tests().declarations.validate_declarations,
        ),
        _unused_port(PluginAssetGrantAuthority),
        lambda manifest, available: (),
    )

    def package(binding: PluginBinding) -> PluginPackageRegistration:
        selected = catalog.plugin_package(binding.name, binding.version)
        if selected is None or selected.content_digest != binding.content_digest:
            raise LookupError("Exact pinned package is absent")
        return selected

    def context_factory(
        instance_key: PluginInstanceKey,
        *,
        registry: PluginRegistry,
        driver_registry: PluginDriverRegistry,
        context_secret_resolver_factory: ContextSecretResolverFactory,
    ) -> PluginContext:
        return PluginContext(
            plugin_name="runtime",
            instance_key=instance_key,
            registry=registry,
            driver_registry=driver_registry,
            context_secret_resolver_factory=context_secret_resolver_factory,
            egress=host_configured_egress,
        )

    async with AsyncExitStack() as resources:
        materializer = await resources.enter_async_context(
            ContextPluginRuntime(
                package_roots=plugin_package_root_store_for_tests(),
                dispatcher_factory=VFSDispatcher,
                cleanup_timeout_seconds=5,
                secret_resolvers=lambda configuration: ConfiguredContextSecretResolvers(
                    configuration, secret
                ),
                resolve_package=package,
                registry=catalog,
                context_factory=context_factory,
            )
        )
        coordinator = ContextAdmissionCoordinator()
        queries = ContextRuntimeQueries(
            snapshots,
            coordinator=coordinator,
            defaults=ExecutionSettings(),
            materializer=materializer,
        )
        directories = ContextDirectories(instance_root=root, directory=ContextDirectory)
        memory = await resources.enter_async_context(
            MemoryRuntimes(
                materializer=materializer,
                access=LocalContextMemoryAccess(
                    snapshots,
                    build_empty_instance_state,
                    queries,
                    coordinator,
                    directories,
                ),
                secret_backend=secret,
                directories=directories,
                cleanup_timeout_seconds=5,
            )
        )
        capabilities = RunBoundCapabilities(
            use_cases=use_cases,
            runtime=_Catalog(),
            configurations=queries,
            secret_backend=secret,
            plugin_data_root=lambda run, name: root / "plugin-data" / str(name),
        )
        harness = _Runtime(
            root,
            catalog,
            snapshots,
            queries,
            materializer,
            memory,
            capabilities,
        )
        await harness.admit()
        yield harness


async def _render(
    host: _Runtime, root: Path
) -> tuple[AgentPromptSnapshot, AgentDataPlane]:
    if root != host.root:
        raise ValueError("Projection must use the admitted filesystem root")
    snapshot, plane, _ = await host.project()
    return snapshot, plane


@contextmanager
def _captured_refusals() -> Iterator[list[str]]:
    recorded: list[str] = []
    sink_id = logger.add(recorded.append, level="WARNING")
    try:
        yield recorded
    finally:
        logger.remove(sink_id)


def _bodies(
    snapshot: AgentPromptSnapshot, kind: AgentDataPlaneSectionKindValue
) -> tuple[str, ...]:
    return tuple(
        section.body for section in snapshot.data_plane_sections if section.kind == kind
    )


@pytest.mark.anyio
async def test_a_declared_surface_reaches_the_agent_prompt(runtime: _Runtime) -> None:
    """The capability this surface exists to add, asserted end to end.

    A third-party Plugin declares once, at registration, and its content is in
    front of the Agent on the next Step — with no host field, enum member or
    rendering branch added on its behalf.
    """

    job_root = runtime.root
    _write(_shared_root(job_root), "docs/deploy/checklist.md", "Promote only on green.")
    host = runtime
    _declare(
        host.registry,
        "deploy-rules",
        _paths_declaration(
            section_kind="deployment_rules",
            title="Deployment Rules",
            paths=(
                DataPlaneContentPath(
                    root=DataPlaneContentRoot.CONTEXT_SHARED,
                    relative_path="docs/deploy/checklist.md",
                ),
            ),
        ),
    )

    snapshot, _ = await _render(host, job_root)

    assert _bodies(snapshot, "deployment_rules") == ("Promote only on green.",)
    assert "Promote only on green." in snapshot.data_plane_content


@pytest.mark.anyio
async def test_a_plugin_declared_kind_outside_the_builtin_enum_renders(
    runtime: _Runtime,
) -> None:
    """The kind vocabulary is open: a name the runtime does not own still renders."""

    job_root = runtime.root
    _write(_shared_root(job_root), "rules.md", "Never promote on a Friday.")
    host = runtime
    _declare(
        host.registry,
        "deploy-rules",
        _paths_declaration(
            section_kind="deployment_rules",
            title="Deployment Rules",
            paths=(
                DataPlaneContentPath(
                    root=DataPlaneContentRoot.CONTEXT_SHARED, relative_path="rules.md"
                ),
            ),
        ),
    )

    snapshot, _ = await _render(host, job_root)

    section = next(
        item for item in snapshot.data_plane_sections if item.kind == "deployment_rules"
    )
    assert not isinstance(section.kind, AgentDataPlaneSectionKind)
    assert section.title == "Deployment Rules"


@pytest.mark.anyio
async def test_agents_md_renders_under_instructions_context_shared_before_run(
    runtime: _Runtime,
) -> None:
    """AGENTS.md keeps its kind and its two-level order through the surface."""

    job_root = runtime.root
    _write(_shared_root(job_root), _AGENTS_FILENAME, "context rules")
    _write(_workdir_root(job_root), _AGENTS_FILENAME, "run rules")
    host = runtime

    snapshot, _ = await _render(host, job_root)

    bodies = _bodies(snapshot, AgentDataPlaneSectionKind.INSTRUCTIONS)
    assert bodies != ()
    joined = "\n".join(bodies)
    assert joined.index("context rules") < joined.index("run rules")
    instructions = next(
        section
        for section in snapshot.data_plane_sections
        if section.kind is AgentDataPlaneSectionKind.INSTRUCTIONS
    )
    assert instructions.title == "Instructions"


@pytest.mark.anyio
async def test_agents_md_is_read_live_and_never_cached_between_steps(
    runtime: _Runtime,
) -> None:
    """Edit the file between Steps and the next Step reads the edit."""

    job_root = runtime.root
    target = _write(_workdir_root(job_root), _AGENTS_FILENAME, "v1")
    host = runtime

    first, _ = await _render(host, job_root)
    target.write_text("v2", encoding="utf-8")
    second, _ = await _render(host, job_root)

    assert [(step.run_id, int(step.seq)) for step in host.projected_steps] == [
        (_RUN_ID, 0),
        (_RUN_ID, 1),
    ]
    assert len({step.step_id for step in host.projected_steps}) == 2
    assert "v1" in "\n".join(_bodies(first, AgentDataPlaneSectionKind.INSTRUCTIONS))
    assert "v2" in "\n".join(_bodies(second, AgentDataPlaneSectionKind.INSTRUCTIONS))
    assert _bodies(second, AgentDataPlaneSectionKind.INSTRUCTIONS) != _bodies(
        first, AgentDataPlaneSectionKind.INSTRUCTIONS
    )


@pytest.mark.anyio
async def test_an_absent_declared_file_contributes_nothing(runtime: _Runtime) -> None:
    """A declaration that resolves to nothing renders no section.

    This is the existing rule for an undeclared surface, and it is what a
    disappearing file gets on the Step after it disappears — nothing is cached
    from the Step that saw it.
    """

    job_root = runtime.root
    target = _write(_workdir_root(job_root), _AGENTS_FILENAME, "present")
    host = runtime

    present, _ = await _render(host, job_root)
    target.unlink()
    absent, _ = await _render(host, job_root)

    assert _bodies(present, AgentDataPlaneSectionKind.INSTRUCTIONS) != ()
    assert _bodies(absent, AgentDataPlaneSectionKind.INSTRUCTIONS) == ()


@pytest.mark.anyio
async def test_an_oversized_declared_file_is_capped_and_says_so(
    runtime: _Runtime,
) -> None:
    """The 16 KiB cap survives the move off the AGENTS.md-only reader.

    The marker names what was truncated rather than naming AGENTS.md, because
    the cap now applies to every declared path.
    """

    job_root = runtime.root
    target = _write(_workdir_root(job_root), _AGENTS_FILENAME, "x" * (16 * 1024 + 100))
    host = runtime

    snapshot, _ = await _render(host, job_root)

    body = "\n".join(_bodies(snapshot, AgentDataPlaneSectionKind.INSTRUCTIONS))
    assert body.startswith("# run:AGENTS.md\n")
    rendered_file = body.split("\n", 1)[1]
    assert rendered_file.startswith("x" * (16 * 1024))
    omission = next(
        parsed
        for line in rendered_file.splitlines()
        if (parsed := read_omission(line)) is not None
    )
    assert omission.count == 100
    assert omission.recovery is RecoveryKind.PLACE
    assert omission.target == f"open({str(target)!r}).read()"


@pytest.mark.anyio
async def test_two_declarations_sharing_one_kind_both_render(runtime: _Runtime) -> None:
    """Neither deduplicated nor refused; declaration order is reading order."""

    job_root = runtime.root
    shared = _shared_root(job_root)
    _write(shared, "first.md", "Promote only on green.")
    _write(shared, "second.md", "Never promote on a Friday.")
    host = runtime
    _declare(
        host.registry,
        "deploy-rules",
        _paths_declaration(
            section_kind="deployment_rules",
            title="Deployment Rules",
            paths=(
                DataPlaneContentPath(
                    root=DataPlaneContentRoot.CONTEXT_SHARED, relative_path="first.md"
                ),
            ),
        ),
    )
    _declare(
        host.registry,
        "release-guard",
        _paths_declaration(
            section_kind="deployment_rules",
            title="Deployment Rules",
            paths=(
                DataPlaneContentPath(
                    root=DataPlaneContentRoot.CONTEXT_SHARED, relative_path="second.md"
                ),
            ),
        ),
    )

    snapshot, _ = await _render(host, job_root)

    assert _bodies(snapshot, "deployment_rules") == (
        "Promote only on green.",
        "Never promote on a Friday.",
    )
    titles = tuple(
        section.title
        for section in snapshot.data_plane_sections
        if section.kind == "deployment_rules"
    )
    assert titles == ("Deployment Rules", "Deployment Rules")


@pytest.mark.anyio
async def test_a_declared_path_escaping_its_root_is_refused_naming_path_and_owner(
    runtime: _Runtime,
) -> None:
    """Containment is decided on the resolved location, not on the declared string.

    `DataPlaneContentPath` already refuses an absolute path and any `..`
    segment, but a relative path with neither still leaves the Context when a
    symlink on the way out does. The escaping location contributes nothing and
    the refusal names both the path and the owner that declared it, which is
    the only place an operator can see it.
    """

    job_root = runtime.root
    outside = runtime.root.parent / "outside"
    outside.mkdir()
    (outside / "SECRET.md").write_text("credentials", encoding="utf-8")
    (_shared_root(job_root) / "escape").symlink_to(outside, target_is_directory=True)
    host = runtime
    _declare(
        host.registry,
        "deploy-rules",
        _paths_declaration(
            section_kind="deployment_rules",
            title="Deployment Rules",
            paths=(
                DataPlaneContentPath(
                    root=DataPlaneContentRoot.CONTEXT_SHARED,
                    relative_path="escape/SECRET.md",
                ),
            ),
        ),
    )

    with _captured_refusals() as refusals:
        snapshot, plane = await _render(host, job_root)

    assert _bodies(snapshot, "deployment_rules") == ()
    leaked_secret = (outside / "SECRET.md").read_text(encoding="utf-8")
    assert leaked_secret not in snapshot.data_plane_content
    refused = "\n".join(refusals)
    assert "escape/SECRET.md" in refused
    assert "deploy-rules" in refused


@pytest.mark.anyio
async def test_a_declared_directory_expands_recursively_in_sorted_order(
    runtime: _Runtime,
) -> None:
    """A declaration names a body of content, not one level of it.

    Sorted so the rendered block is a function of the tree alone rather than of
    the filesystem's iteration order, and recursive because a `docs/deploy/`
    declaration means the directory.
    """

    job_root = runtime.root
    shared = _shared_root(job_root)
    _write(shared, "docs/deploy/b.md", "second")
    _write(shared, "docs/deploy/a.md", "first")
    _write(shared, "docs/deploy/nested/c.md", "third")
    host = runtime
    _declare(
        host.registry,
        "deploy-rules",
        _paths_declaration(
            section_kind="deployment_rules",
            title="Deployment Rules",
            paths=(
                DataPlaneContentPath(
                    root=DataPlaneContentRoot.CONTEXT_SHARED,
                    relative_path="docs/deploy",
                ),
            ),
        ),
    )

    snapshot, _ = await _render(host, job_root)

    body = _bodies(snapshot, "deployment_rules")[0]
    assert body.index("first") < body.index("second") < body.index("third")


@pytest.mark.anyio
async def test_a_provider_that_raises_fails_the_step_assembly(
    runtime: _Runtime,
) -> None:
    """A provider failure is the Step's failure, as the Memory provider's is today."""

    job_root = runtime.root
    _shared_root(job_root)
    host = runtime

    async def _refusing(request: DataPlaneResidentContentRequest) -> str | None:
        raise ValueError(
            f"resident content unavailable for context={request.context_id!r}"
        )

    _declare(
        host.registry,
        "deploy-rules",
        DataPlaneSurfaceBinding(
            section_kind="deployment_rules",
            title="Deployment Rules",
            source=DataPlaneProviderBinding(provider=_refusing),
        ),
    )

    with pytest.raises(ValueError, match="resident content unavailable"):
        await _render(host, job_root)


@pytest.mark.anyio
async def test_a_provider_returning_none_renders_no_section(runtime: _Runtime) -> None:
    job_root = runtime.root
    _shared_root(job_root)
    host = runtime

    async def _empty(request: DataPlaneResidentContentRequest) -> str | None:
        del request
        return None

    _declare(
        host.registry,
        "deploy-rules",
        DataPlaneSurfaceBinding(
            section_kind="deployment_rules",
            title="Deployment Rules",
            source=DataPlaneProviderBinding(provider=_empty),
        ),
    )

    snapshot, _ = await _render(host, job_root)

    assert _bodies(snapshot, "deployment_rules") == ()


@pytest.mark.anyio
async def test_a_provider_is_asked_for_the_context_and_run_it_answers_for(
    runtime: _Runtime,
) -> None:
    """The declaration outlives every Context, so the Context arrives as a call argument."""

    job_root = runtime.root
    _shared_root(job_root)
    host = runtime
    seen: list[DataPlaneResidentContentRequest] = []

    async def _echo(request: DataPlaneResidentContentRequest) -> str | None:
        seen.append(request)
        return f"serving {request.context_id}/{request.run_id}"

    _declare(
        host.registry,
        "deploy-rules",
        DataPlaneSurfaceBinding(
            section_kind="deployment_rules",
            title="Deployment Rules",
            source=DataPlaneProviderBinding(provider=_echo),
        ),
    )

    snapshot, _ = await _render(host, job_root)

    assert [(item.context_id, item.run_id) for item in seen] == [(_CONTEXT_ID, _RUN_ID)]
    assert _bodies(snapshot, "deployment_rules") == (
        (f"serving {_CONTEXT_ID}/{_RUN_ID}",)
    )


@pytest.mark.anyio
async def test_instruction_files_carry_every_paths_declaration(
    runtime: _Runtime,
) -> None:
    shared = _shared_root(runtime.root)
    agents = _write(shared, _AGENTS_FILENAME, "context rules")
    checklist = _write(shared, "docs/deploy/checklist.md", "Promote only on green.")
    _declare(
        runtime.registry,
        "deploy-rules",
        _paths_declaration(
            section_kind="deployment_rules",
            title="Deployment Rules",
            paths=(
                DataPlaneContentPath(
                    root=DataPlaneContentRoot.CONTEXT_SHARED,
                    relative_path="docs/deploy/checklist.md",
                ),
            ),
        ),
    )

    async def provider(request: DataPlaneResidentContentRequest) -> str | None:
        return f"Provider for {request.context_id}"

    _declare(
        runtime.registry,
        "provider-rules",
        DataPlaneSurfaceBinding(
            section_kind="provider_rules",
            title="Provider Rules",
            source=DataPlaneProviderBinding(provider=provider),
        ),
    )
    snapshot, _, assembly = await runtime.project()
    assert [(Path(item.path), item.text) for item in assembly.instruction_files] == [
        (agents, "context rules"),
        (checklist, "Promote only on green."),
    ]
    assert _bodies(snapshot, "deployment_rules") == ("Promote only on green.",)
    assert _bodies(snapshot, "provider_rules") == (f"Provider for {_CONTEXT_ID}",)


@pytest.mark.anyio
async def test_the_memory_index_still_renders_under_its_own_kind(
    runtime: _Runtime,
) -> None:
    package = _builtin_package("llm-wiki")
    _record(runtime.catalog, package)
    run = await runtime.admit(
        run_id=RunId("memory-run"), bindings=(_bound_to(package),)
    )
    snapshot, plane, assembly = await runtime.project(run)
    declared = tuple(
        item
        for item in host_data_plane_declarations(runtime.memory)
        if item.declaration.section_kind is AgentDataPlaneSectionKind.MEMORY_INDEX
    )
    assert len(declared) == 1
    assert declared[0].owner == HOST_DATA_PLANE_OWNER
    assert _bodies(snapshot, AgentDataPlaneSectionKind.MEMORY_INDEX) == ()
    assert (
        tuple(
            item
            for item in plane.contributions
            if item.kind is AgentDataPlaneSectionKind.MEMORY_INDEX
        )
        == ()
    )
    assert assembly.instruction_files == ()

    # A projection alone does not start its queued Run. Enter the actual
    # lifecycle before asking the Run-owned memory capability to mutate.
    definitions = MessageDefinitionRegistry()
    for definition in context_message_definitions():
        definitions.register(definition)
    definitions.close()
    effective, _ = compose_effective_message_definition_registry(definitions)
    services = RunDecisionServices(
        StepExecutionConfig(runtime_operation_timeout_seconds=60),
        pending_lane_from(effective),
        effective,
    )
    source = RuntimeMessageSource(
        kind=MessageSourceKind.RUNTIME,
        component_id=RuntimeComponentId("surface-memory-write"),
        content_authority=MessageAuthority.RUNTIME,
    )
    current = runtime.snapshots.state
    for queued in current.runs:
        if (
            queued.phase is RunPhase.QUEUED
            and queued.invocation.run_id != run.invocation.run_id
        ):
            for message in decide_cancel_run(
                CancelRun(
                    context_id=_CONTEXT_ID,
                    run_id=queued.invocation.run_id,
                    message_id=MessageId(f"cancel-{queued.invocation.run_id}"),
                    occurred_at=OccurredAt(1),
                    source=source,
                ),
                current,
                services,
            ):
                reduced = reduce_run_message(current, message)
                assert isinstance(reduced, ContextState)
                current = reduced
    start_id = MessageId("start-memory-run")
    started = decide_start_run(
        StartRun(
            context_id=_CONTEXT_ID,
            run_id=run.invocation.run_id,
            message_id=start_id,
            occurred_at=OccurredAt(2),
            source=source,
            opening_facts=RunOpeningFacts(),
            opening_brief_message_ids=opening_brief_message_ids(
                CommandId(str(start_id))
            ),
        ),
        current,
        services,
    )
    runtime.snapshots.state = started.reduced
    run = started.reduced.run(run.invocation.run_id)

    # Write through this Run's authorized provider, then render its real index.
    memory = runtime.memory.bound(context_id=_CONTEXT_ID, run_id=run.invocation.run_id)
    assert memory is not None
    await memory.runtimes[_CONTEXT_ID].upsert(
        MemoryRecord(
            path="release.md",
            type="insight",
            title="Release procedure",
            description="Verify promotion.",
            content="Verify promotion before releasing.",
        )
    )
    after, _, after_assembly = await runtime.project(run)
    bodies = _bodies(after, AgentDataPlaneSectionKind.MEMORY_INDEX)
    assert len(bodies) == 1
    assert "Release procedure" in bodies[0]
    assert "Release procedure" in after.data_plane_content
    assert after_assembly.instruction_files == ()


def _builtin_package(name: str) -> CanonicalPluginPackage:
    builtin = next(
        item for item in builtin_plugin_package_snapshot() if item.manifest.name == name
    )
    if builtin.content is None or builtin.content_digest is None:
        raise ValueError("Builtin snapshot must hold its canonical bytes")
    return CanonicalPluginPackage(
        manifest=builtin.manifest,
        content=builtin.content,
        content_digest=builtin.content_digest,
    )


def _skill_plugin_package(
    root: Path, *, version: str, shared_body: str, extra_skill: str
) -> CanonicalPluginPackage:
    source = root / f"plugin-{version}"
    _write(
        source,
        "plugin.json",
        json.dumps(
            {
                "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
                "name": "rebindable",
                "version": version,
                "description": "A rebindable Plugin.",
                "extensions": {"dev.perdura": {"abi": 1}},
            }
        ),
    )
    _write(
        source,
        "skills/shared-skill/SKILL.md",
        f"---\nname: shared-skill\ndescription: Shared.\n---\n{shared_body}\n",
    )
    _write(
        source,
        f"skills/{extra_skill}/SKILL.md",
        f"---\nname: {extra_skill}\ndescription: Only here.\n---\n# {extra_skill}\n",
    )
    return build_canonical_source_package(source)


def _record(registry: PluginRegistry, package: CanonicalPluginPackage) -> None:
    registry.record_plugin_package(
        PluginPackageRegistration(
            manifest=package.manifest,
            root=Path("<packaged>") / str(package.manifest.version),
            content=package.content,
            content_digest=package.content_digest,
            provided_surfaces=frozenset(),
        )
    )


def _bound_to(package: CanonicalPluginPackage) -> PluginBinding:
    return PluginBinding(
        name=package.manifest.name,
        version=package.manifest.version,
        content_digest=package.content_digest,
        binding_message_id=MessageId(f"bind-{package.manifest.version}"),
    )


def _counting_zip_file(
    opened: list[int], real: Callable[..., ZipFile]
) -> Callable[..., ZipFile]:
    def open_archive(*arguments: object, **keywords: object) -> ZipFile:
        if keywords.get("mode") == "r":
            opened[0] += 1
        return real(*arguments, **keywords)

    return open_archive


@pytest.mark.anyio
async def test_a_run_reads_each_visible_package_once_across_many_steps(
    runtime: _Runtime, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    package = _skill_plugin_package(
        tmp_path,
        version="1.0.0",
        shared_body=f"# Shared body one\n# Cold package {uuid4()}",
        extra_skill="only-in-one",
    )
    _record(runtime.catalog, package)
    opened = [0]
    monkeypatch.setattr(package_archive, "ZipFile", _counting_zip_file(opened, ZipFile))
    run = await runtime.admit(
        run_id=RunId("cached-run"), bindings=(_bound_to(package),), skills=True
    )
    first, first_plane, _ = await runtime.project(run)
    opening = await runtime.capabilities(run=run)
    opened_after_cold = opened[0]
    assert opened_after_cold > 0
    assert opening.mcp_servers == ()
    for _ in range(5):
        last, last_plane, _ = await runtime.project(run)
        listing = await runtime.capabilities(run=run)
        assert listing == opening
    assert opened[0] == opened_after_cold
    assert last_plane.skills == first_plane.skills
    assert "# Shared body one" in first.data_plane_content
    assert "# Shared body one" in last.data_plane_content
    assert frozenset(item.name for item in opening.skills) == {"only-in-one"}


@pytest.mark.anyio
async def test_a_new_binding_is_seen_by_a_new_run_while_old_run_stays_frozen(
    runtime: _Runtime, tmp_path: Path
) -> None:
    first_package = _skill_plugin_package(
        tmp_path,
        version="1.0.0",
        shared_body="# Shared body one",
        extra_skill="only-in-one",
    )
    second_package = _skill_plugin_package(
        tmp_path,
        version="2.0.0",
        shared_body="# Shared body two",
        extra_skill="only-in-two",
    )
    assert first_package.content_digest != second_package.content_digest
    _record(runtime.catalog, first_package)
    _record(runtime.catalog, second_package)
    first_run = await runtime.admit(
        run_id=RunId("version-one"), bindings=(_bound_to(first_package),), skills=True
    )
    before, before_plane, _ = await runtime.project(first_run)
    before_listing = await runtime.capabilities(run=first_run)
    assert before_listing.mcp_servers == ()
    second_run = await runtime.admit(
        run_id=RunId("version-two"), bindings=(_bound_to(second_package),), skills=True
    )
    after, after_plane, _ = await runtime.project(second_run)
    after_listing = await runtime.capabilities(run=second_run)
    assert after_listing.mcp_servers == ()
    frozen, frozen_plane, _ = await runtime.project(first_run)
    frozen_listing = await runtime.capabilities(run=first_run)
    assert frozen_listing.mcp_servers == ()
    back_run = await runtime.admit(
        run_id=RunId("version-one-again"),
        bindings=(_bound_to(first_package),),
        skills=True,
    )
    back, back_plane, _ = await runtime.project(back_run)
    back_listing = await runtime.capabilities(run=back_run)
    assert back_listing.mcp_servers == ()
    assert frozenset(item.name for item in before_listing.skills) == {"only-in-one"}
    assert frozenset(item.name for item in after_listing.skills) == {"only-in-two"}
    assert back_listing == before_listing == frozen_listing
    assert frozen_plane.skills == before_plane.skills == back_plane.skills
    assert after_plane.skills[0].name == before_plane.skills[0].name == "shared-skill"
    assert "# Shared body one" in before.data_plane_content
    assert "# Shared body two" in after.data_plane_content
    assert "# Shared body one" in frozen.data_plane_content
    assert "# Shared body one" in back.data_plane_content


@pytest.mark.anyio
async def test_an_explicitly_disabled_mcp_binding_keeps_skill_capabilities(
    runtime: _Runtime, tmp_path: Path
) -> None:
    package = _skill_plugin_package(
        tmp_path,
        version="1.0.0",
        shared_body="# Shared body one",
        extra_skill="only-in-one",
    )
    _record(runtime.catalog, package)
    run = await runtime.admit(
        run_id=RunId("explicitly-disabled-mcp"),
        bindings=(_bound_to(package),),
        skills=True,
        disabled_plugins=(PluginName("tool-mcp"),),
    )
    selection = next(
        item for item in run.configuration.plugins if item.name == "tool-mcp"
    )
    assert selection.binding is None
    assert selection.origin.context_id == _CONTEXT_ID
    snapshot, _, _ = await runtime.project(run)
    listing = await runtime.capabilities(run=run)
    assert listing.mcp_servers == ()
    assert [skill.name for skill in listing.skills] == ["only-in-one"]
    assert "# Shared body one" in snapshot.data_plane_content


pytestmark = pytest.mark.contract_family("runtime.execution")


@pytest.mark.anyio
async def test_projection_combines_core_guides_with_selected_plugin_owner_filtering(
    runtime: _Runtime,
) -> None:
    owner = "not-bound-to-this-run"
    runtime.registry.register_message_guide_contribution(
        MessageGuideContribution(
            target=STEP_WRITE_RECEIPT,
            contributor_id="foreign-guide",
            contributor=lambda message, context: (str(message.meta.id),),
            injection_rule="Runs for a write receipt in the selected runtime.",
        ),
        owner=owner,
    )
    await runtime.project()
    registry = runtime.registry
    excluded = registry.excluded_message_guide_owners(
        configuration=runtime.run.configuration
    )
    core = _core_guides(runtime.run.invocation.context_id).resolve(STEP_WRITE_RECEIPT)
    combined = registry.message_guide_registry.resolve(STEP_WRITE_RECEIPT)
    admitted = registry.message_guide_registry.resolve(
        STEP_WRITE_RECEIPT, excluded_owners=excluded
    )
    assert core
    assert {entry.owner for entry in combined} == {owner}
    assert owner in excluded
    assert admitted == ()
