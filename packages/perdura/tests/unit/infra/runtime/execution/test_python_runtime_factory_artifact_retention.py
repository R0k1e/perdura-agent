"""Activation of a real runtime factory retains only its live artifacts."""

from __future__ import annotations

from pathlib import Path

import pytest
from helpers.context_execution import bind_responsible, read_responsible
from helpers.instance_cache import instance_cache_for_tests
from perdura.abi.execution.filesystem_identity import FilesystemNamespace
from perdura.abi.execution.sandbox import (
    SandboxFileGrant,
    SandboxFileRange,
    SandboxProfile,
)
from perdura.abi.execution.workdir import (
    PERDURA_ROOT_RELATIVE,
    PRIVATE_ATTACHMENTS_ROOT_RELATIVE,
    runtime_media_presentations_root,
)
from perdura.abi.plugin.permission import FilesystemObjectExtent, PermissionLevel
from perdura.abi.tool.availability import AgentRole
from perdura.infra.persistence.context.layout import (
    CONTEXT_RUNTIME_CACHE_AREA,
    context_media_inputs_root,
    context_runtime_artifacts_root,
    context_runtime_root,
    context_workspace_root,
)
from perdura.infra.runtime.execution.python_runtime_factory import PythonRuntimeFactory
from perdura.infra.runtime.execution.task_environment import TaskEnvironmentProvision
from perdura.infra.runtime.sandbox.filesystem_bind_plan import PlannedFilesystemBinding
from perdura.infra.runtime.sandbox.filesystem_launch_lease import (
    NativeFilesystemLaunchLease,
)
from perdura.kernel.context.admission import admit_run
from perdura.kernel.context.file_permissions import CurrentFilePolicy
from perdura.kernel.context.filesystem import ContextFilesystemProjection
from perdura.kernel.context.filesystem_sources import (
    FilesystemSourceRegistry,
    source_binding,
)
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.context.resolution import ContextLineage, resolve_context
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.directives import RunActivation
from perdura.kernel.execution.models import AttemptOrdinal
from perdura.kernel.run.models import RunInvocation
from perdura.primitive.identities import (
    ContextId,
    InstanceId,
    OccurredAt,
    OperationId,
    RunId,
)

_CONTEXT_ID = ContextId("context-retained")
_RUN_ID = RunId("run-retained")


def _activation(
    *,
    referenced_media_digests: frozenset[str] = frozenset(),
) -> RunActivation:
    state = bind_responsible(
        ContextState(
            record=ContextRecord(
                context_id=_CONTEXT_ID,
                parent_context_id=None,
                layer=AgentRole.PERSONAL,
                title="Context",
                goal="",
            ),
        )
    )
    lineage = ContextLineage(nodes=(state.record,))
    state = admit_run(
        state,
        RunInvocation(
            context_id=_CONTEXT_ID,
            run_id=_RUN_ID,
            operation_id=OperationId("runtime-artifact-test"),
        ),
        lineage,
        configuration=resolve_context(lineage),
        responsible=read_responsible(state),
        system_recovery_ceiling=3,
    )
    return RunActivation(
        file_policy=CurrentFilePolicy(
            instance_id=InstanceId("python-runtime-factory-artifact-retention"),
            context_id=state.record.context_id,
            goal_epoch=state.record.permission_goal_epoch,
            lineage=ContextLineage(nodes=(state.record,)),
        ),
        goal_signature=state.record.goal_signature,
        run=state.run(_RUN_ID),
        attempt=AttemptOrdinal(1),
        settings=state.run(_RUN_ID).configuration.settings,
        referenced_media_digests=referenced_media_digests,
    )


def _touch(directory: Path, filename: str) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    (directory / filename).write_text("x", encoding="utf-8")


@pytest.mark.parametrize(
    ("case_value_1", "case_value_2", "case_value_3"),
    [
        pytest.param(
            "sandbox-profile.txt",
            "check-op-1",
            "check-op-2",
            id="reconcile_retains_only_the_run_own_boot_when_no_check_is_live",
        ),
        pytest.param(
            "sandbox-boot.json",
            "check-op-2",
            "check-op-3",
            id="reconcile_does_not_retain_historical_check_run_boots",
        ),
    ],
)
@pytest.mark.anyio
async def test_reconcile_retains_only_the_run_own_boot_when_no_check_is_live(
    tmp_path: Path, case_value_1: str, case_value_2: str, case_value_3: str
) -> None:
    instance_root = tmp_path
    runtime_artifacts_root = context_runtime_artifacts_root(instance_root, _CONTEXT_ID)
    boot_root = runtime_artifacts_root / "boots"
    _touch(boot_root / str(_RUN_ID), "sandbox-boot.json")
    _touch(boot_root / "check-op-1", "sandbox-boot.json")
    _touch(boot_root / case_value_2, case_value_1)
    _touch(boot_root / case_value_3, "sandbox-boot.json")
    await _activate(instance_root, _activation())
    assert {path.name for path in boot_root.iterdir()} == {str(_RUN_ID)}


@pytest.mark.anyio
async def test_boot_entry_count_after_reconciliation_is_bounded_by_live_identities_not_n(
    tmp_path: Path,
) -> None:
    """Historical nested check-run boots reconcile down to the Run's own boot."""

    instance_root = tmp_path
    runtime_artifacts_root = context_runtime_artifacts_root(instance_root, _CONTEXT_ID)
    boot_root = runtime_artifacts_root / "boots"
    _touch(boot_root / str(_RUN_ID), "sandbox-boot.json")
    for index in range(20):
        _touch(boot_root / f"check-op-{index}", "sandbox-boot.json")

    activation = _activation()
    await _activate(instance_root, activation)
    entries_after_first = {path.name for path in boot_root.iterdir()}

    await _activate(instance_root, activation)
    entries_after_second = {path.name for path in boot_root.iterdir()}

    assert entries_after_first == {str(_RUN_ID)}
    assert entries_after_second == entries_after_first


@pytest.mark.anyio
async def test_reconcile_prunes_unreferenced_media_inputs_and_presentations(
    tmp_path: Path,
) -> None:
    instance_root = tmp_path
    runtime_artifacts_root = context_runtime_artifacts_root(instance_root, _CONTEXT_ID)
    inputs_root = context_media_inputs_root(instance_root, _CONTEXT_ID)
    presentations_root = runtime_media_presentations_root(runtime_artifacts_root)
    _touch(inputs_root / "aaaa000000000000", "input")
    _touch(inputs_root / "bbbb111111111111", "input")
    _touch(presentations_root / "aaaa000000000000" / "pdf-pages", "page-1.png")
    _touch(presentations_root / "bbbb111111111111" / "pdf-pages", "page-1.png")

    await _activate(
        instance_root,
        _activation(referenced_media_digests=frozenset({"aaaa000000000000"})),
    )

    assert {path.name for path in inputs_root.iterdir()} == {"aaaa000000000000"}
    assert {path.name for path in presentations_root.iterdir()} == {"aaaa000000000000"}


@pytest.mark.anyio
async def test_reconcile_leaves_process_home_upper_and_attachments_untouched(
    tmp_path: Path,
) -> None:
    """Negative contract: neither `process-home/upper` nor
    `workdir/.perdura/attachments/` is a `runtime/` subtree this reconciliation
    ever inspects -- they live outside `runtime_artifacts_root` entirely."""

    instance_root = tmp_path
    runtime_root = context_runtime_root(instance_root, _CONTEXT_ID)
    process_home_upper = runtime_root / "process-home" / "upper"
    attachments_root = (
        context_workspace_root(instance_root, _CONTEXT_ID)
        / PERDURA_ROOT_RELATIVE
        / PRIVATE_ATTACHMENTS_ROOT_RELATIVE
    )
    _touch(process_home_upper, "marker")
    _touch(attachments_root / "resource-1", "file.txt")

    await _activate(instance_root, _activation())

    assert (process_home_upper / "marker").exists()
    assert (attachments_root / "resource-1" / "file.txt").exists()


@pytest.mark.parametrize("with_orphan", (False, True))
@pytest.mark.anyio
async def test_media_retention_preserves_a_live_launch_source_and_still_refuses_replacement(
    tmp_path: Path,
    with_orphan: bool,
) -> None:
    inputs = context_media_inputs_root(tmp_path, _CONTEXT_ID)
    inputs.mkdir(parents=True)
    if with_orphan:
        _touch(inputs / "obsolete-media", "input")
    before = inputs.stat()
    binding = source_binding(
        InstanceId("media-retention"),
        inputs,
        FilesystemNamespace.TASK,
        _CONTEXT_ID,
        logical_root="/media-inputs",
        resolve=Path.resolve,
    )
    profile = SandboxProfile(
        profile_id="held-media-source",
        file_grants=(
            SandboxFileGrant(
                path=str(inputs),
                extent=FilesystemObjectExtent.DIRECTORY,
                level=PermissionLevel.READ,
            ),
        ),
    )
    lease = NativeFilesystemLaunchLease.acquire(
        sources=FilesystemSourceRegistry(
            instance_id=binding.identity.instance_id, bindings=(binding,)
        ),
        bindings=(
            PlannedFilesystemBinding(
                destination=SandboxFileRange(
                    path=str(inputs), extent=FilesystemObjectExtent.DIRECTORY
                ),
                identity=binding.identity,
                level=PermissionLevel.READ,
            ),
        ),
        profile=profile,
        process_home_lease=None,
        constructor_private_tmp=False,
    )
    try:
        # The real activation retention removes obsolete bytes, while launch's
        # idempotent directory provisioning must keep the acquired source alive.
        await _activate(tmp_path, _activation())
        assert inputs.is_dir()
        assert tuple(inputs.iterdir()) == ()
        inputs.mkdir(parents=True, exist_ok=True)
        after = inputs.stat()
        assert (after.st_dev, after.st_ino) == (before.st_dev, before.st_ino)
        lease.require_current()

        # A genuinely different directory remains a refusal: keeping the root
        # during ordinary pruning grants no permission to replace its route.
        inputs.rename(inputs.with_name("replaced-media-source"))
        inputs.mkdir()
        with pytest.raises(PermissionError, match="Filesystem target route changed"):
            lease.require_current()
    finally:
        lease.close()


async def _activate(instance_root: Path, activation: RunActivation) -> None:
    class Runtime:
        async def close(self):
            return None

    async def provision(**kwargs):
        return TaskEnvironmentProvision.REUSED

    async def artifacts(**kwargs):
        return None

    factory = PythonRuntimeFactory(
        instance_root=instance_root,
        live_step_execution_factory=lambda **kwargs: Runtime(),
        environment_provisioner=provision,
        artifact_provisioner=artifacts,
        context_runtime_cache=instance_cache_for_tests().area(
            CONTEXT_RUNTIME_CACHE_AREA
        ),
        generation_observer=lambda *args, **kwargs: None,
        mailbox_capacity=1,
        clock=lambda: OccurredAt(1),
    )
    filesystem = ContextFilesystemProjection(
        context_id=_CONTEXT_ID,
        run_id=_RUN_ID,
        workdir=context_workspace_root(instance_root, _CONTEXT_ID),
        shared_root=instance_root / "shared",
        user_root=instance_root / "user",
        workspace_namespace=FilesystemNamespace.TASK,
        workspace_owner_context_id=_CONTEXT_ID,
        user_namespace=FilesystemNamespace.HOST,
    )
    async with factory(activation=activation, filesystem=filesystem):
        pass
