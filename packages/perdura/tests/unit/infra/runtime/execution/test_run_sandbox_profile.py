"""Sandbox profiles preserve admitted workspace access and exact ownership."""

from pathlib import Path

import pytest
from helpers.context_execution import bind_responsible, read_responsible
from helpers.host_environment import real_host_execution_snapshot
from perdura.abi.execution.context import ExecutionSettings
from perdura.abi.execution.filesystem_identity import FilesystemNamespace
from perdura.abi.execution.process_boundary import SandboxMode
from perdura.abi.execution.process_environment import (
    HostExecutionPolicy,
    HostFilesystemMode,
)
from perdura.abi.execution.sandbox import (
    sandbox_profile_allows,
    sandbox_profile_excludes_path,
)
from perdura.abi.plugin.capability import AccessScope
from perdura.abi.plugin.module_reference import PluginModulePackage
from perdura.abi.plugin.permission import FilesystemObjectExtent, PermissionLevel
from perdura.abi.tool.availability import AgentRole
from perdura.infra.persistence.context.layout import (
    runtime_environment_root,
    step_output_root,
)
from perdura.infra.persistence.instance.store_layout import instance_api_token_path
from perdura.infra.runtime.execution.run_sandbox_profile import (
    ContextRunSandboxProfileResolver,
)
from perdura.infra.runtime.sandbox import access_profile
from perdura.infra.runtime.sandbox.held_filesystem_view import (
    HostFilesystemResources,
    UnpublishedHostStorageError,
)
from perdura.kernel.context.admission import admit_run
from perdura.kernel.context.file_permissions import CurrentFilePolicy
from perdura.kernel.context.filesystem import (
    ContextFilesystemRoots,
    build_context_filesystem_projection,
)
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.context.resolution import ContextLineage, resolve_context
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.directives import RunActivation
from perdura.kernel.execution.execution_identity import derive_run_runtime_identity
from perdura.kernel.execution.models import AttemptOrdinal
from perdura.kernel.execution.termination import core_dump_path
from perdura.kernel.legacy.runs import run_by_id
from perdura.kernel.run.models import RunInvocation
from perdura.primitive.identities import (
    ContextId,
    InstanceId,
    OperationId,
    PluginContentDigest,
    PluginName,
    RunId,
)


@pytest.mark.parametrize(
    ("sandbox", "isolation_released"),
    (
        (SandboxMode.WORKSPACE_WRITE, False),
        (SandboxMode.FULL_ACCESS, False),
        (SandboxMode.WORKSPACE_WRITE, True),
    ),
)
def test_native_profile_uses_exact_projection_without_instance_memory_floor(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    sandbox: SandboxMode,
    isolation_released: bool,
) -> None:
    scratch = tmp_path / "sandbox-scratch"
    scratch.mkdir()
    monkeypatch.setattr(access_profile, "SANDBOX_TEMPORARY_DIRECTORY", str(scratch))
    context_id, run_id = ContextId("context"), RunId("run")
    state = bind_responsible(
        ContextState(
            record=ContextRecord(
                context_id=context_id,
                parent_context_id=None,
                layer=AgentRole.PERSONAL,
                title="Context",
                instructions="",
            )
        )
    )
    state = admit_run(
        state,
        RunInvocation(
            context_id=context_id, run_id=run_id, operation_id=OperationId("admit")
        ),
        ContextLineage(nodes=(state.record,), sandbox=sandbox),
        configuration=resolve_context(
            ContextLineage(nodes=(state.record,), sandbox=sandbox)
        ),
        responsible=read_responsible(state),
        system_recovery_ceiling=3,
    )
    activation = RunActivation(
        file_policy=CurrentFilePolicy(
            instance_id=InstanceId("run-sandbox-profile"),
            context_id=state.record.context_id,
            goal_epoch=state.record.permission_goal_epoch,
            lineage=ContextLineage(nodes=(state.record,), sandbox=sandbox),
        ),
        run=run_by_id(state, run_id),
        attempt=AttemptOrdinal(1),
        settings=ExecutionSettings(sandbox=sandbox),
    )
    roots = ContextFilesystemRoots(
        workspace_namespace=FilesystemNamespace.TASK,
        workspace_owner_context_id=context_id,
        workspace=tmp_path / "workspace",
        shared=tmp_path / "shared",
    )
    projection = build_context_filesystem_projection(
        user_namespace=roots.workspace_namespace,
        user_owner_context_id=roots.workspace_owner_context_id,
        context_id=context_id,
        run_id=run_id,
        roots=roots,
        user_root=(roots).workspace,
    )
    package_root = tmp_path / "plugin-packages" / ("a" * 64)
    package_lock = package_root.with_name(f"{package_root.name}.lock")
    package = PluginModulePackage(
        name=PluginName("fixture"),
        content_digest=PluginContentDigest("a" * 64),
        root=package_root,
        lease_lock=package_lock,
    )
    home = tmp_path / "home"
    user_key = home / ".ssh" / "fixture.txt"
    user_key.parent.mkdir(parents=True)
    user_key.write_text("synthetic private key")
    resolver = ContextRunSandboxProfileResolver(
        instance_root=tmp_path / "instance",
        task_environment_cache_root=tmp_path / "task-environments",
        host_environment=real_host_execution_snapshot(HOME=str(home)),
        host_execution=HostExecutionPolicy(
            host_filesystem=HostFilesystemMode.RUNTIME_MINIMAL
        ),
        protected_storage_roots=lambda: (),
        protected_storage_directories=lambda: (),
        sealed_runtime_roots=lambda root: (),
        plugin_packages=lambda activation: (package,),
    )
    compiled = resolver(
        activation=activation,
        projection=projection,
        runtime_root=tmp_path / "runtime",
        environment_root=tmp_path / "runtime",
        media_inputs_root=tmp_path / "runtime" / "artifacts" / "media-inputs",
        constructor_private_tmp=False,
        isolation_released=isolation_released,
    )
    profile = compiled.profile
    publication = resolver.compile_for_owner(
        policy=activation.file_policy,
        configuration=activation.run.configuration,
        projection=projection,
        runtime_root=tmp_path / "runtime",
        environment_root=tmp_path / "runtime",
        media_inputs_root=tmp_path / "runtime" / "artifacts" / "media-inputs",
        constructor_private_tmp=False,
        runtime_ipc_root=None,
        isolation_released=False,
        publication_only=True,
        constructs_process_home=True,
    ).profile
    # Publication prepares a source, never bypasses its read authorization.
    # The source profile is distinct even in full-access: hard Host storage
    # and future sibling stores do not become publishable through this service.
    assert str(tmp_path / "instance") in publication.file_scoped_roots
    assert not sandbox_profile_excludes_path(publication, path=str(user_key), op="read")
    token = instance_api_token_path(tmp_path / "instance")
    token.parent.mkdir(parents=True, exist_ok=True)
    token.write_text("synthetic operator token")
    resources = HostFilesystemResources(
        None,
        instance_id=activation.file_policy.instance_id,
        storage_profile=publication,
    )
    try:
        target = resources.prepare_host_target(str(user_key))
        target.close()
        target = resources.prepare_host_target(str(token))
        target.close()
        future = (
            tmp_path / "instance" / "contexts" / "created-after-compile" / "domain.db"
        )
        future.parent.mkdir(parents=True)
        future.write_text("future internal store")
        with pytest.raises(UnpublishedHostStorageError):
            resources.prepare_host_target(str(future))
        hard = tmp_path / "instance" / "_instance" / "db" / "domain.db"
        hard.parent.mkdir(parents=True, exist_ok=True)
        hard.write_text("internal store")
        token.unlink()
        token.symlink_to(hard)
        with pytest.raises(UnpublishedHostStorageError):
            resources.prepare_host_target(str(token))
    finally:
        resources.close()
    for next_run_id, next_attempt in ((run_id, 2), (RunId("next-run"), 1)):
        next_invocation = activation.run.invocation.model_copy(
            update={"run_id": next_run_id}
        )
        next_activation = activation.model_copy(
            update={
                "run": activation.run.model_copy(
                    update={"invocation": next_invocation}
                ),
                "attempt": AttemptOrdinal(next_attempt),
            }
        )
        next_profile = resolver(
            activation=next_activation,
            projection=projection.model_copy(update={"run_id": next_run_id}),
            runtime_root=tmp_path / "runtime",
            environment_root=tmp_path / "runtime",
            media_inputs_root=tmp_path / "runtime" / "artifacts" / "media-inputs",
            constructor_private_tmp=False,
            isolation_released=isolation_released,
        ).profile
        assert next_profile == profile
    if sandbox is SandboxMode.FULL_ACCESS or isolation_released:
        assert profile.file_read_roots == profile.file_write_roots == ("/",)
        assert not profile.file_refusals
        [root] = compiled.bindings
        assert root.destination.extent is FilesystemObjectExtent.DIRECTORY
        assert root.destination.contains(str(projection.workdir))
        assert root.identity == compiled.sources.object_at(Path("/")).identity
        assert root.level is PermissionLevel.READ_WRITE
        return
    assert (
        str(projection.reference_inputs_root.resolve())
        in profile.file_protected_write_roots
    )
    assert str(projection.workdir) in profile.file_write_roots
    assert str(projection.shared_root) in profile.file_write_roots
    assert str(projection.shared_root) in profile.file_write_roots
    for path in (package_root / "runtime.py", package_lock):
        assert sandbox_profile_allows(
            profile, scope=AccessScope.FILE, op="read", selectors={"path": str(path)}
        )
        assert not sandbox_profile_allows(
            profile, scope=AccessScope.FILE, op="write", selectors={"path": str(path)}
        )
    assert sandbox_profile_allows(
        profile,
        scope=AccessScope.FILE,
        op="read",
        selectors={"path": str(package_root.parent / "another-package.lock")},
    )


def test_step_output_spool_is_writable_inside_protected_run_runtime(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Keep the runtime scratch exception separate from confinement targets.
    scratch = tmp_path / "sandbox-scratch"
    scratch.mkdir()
    monkeypatch.setattr(access_profile, "SANDBOX_TEMPORARY_DIRECTORY", str(scratch))
    context_id, run_id = ContextId("context"), RunId("run")
    state = bind_responsible(
        ContextState(
            record=ContextRecord(
                context_id=context_id,
                parent_context_id=None,
                layer=AgentRole.PERSONAL,
                title="Context",
                instructions="",
            )
        )
    )
    state = admit_run(
        state,
        RunInvocation(
            context_id=context_id, run_id=run_id, operation_id=OperationId("admit")
        ),
        ContextLineage(nodes=(state.record,)),
        configuration=resolve_context(ContextLineage(nodes=(state.record,))),
        responsible=read_responsible(state),
        system_recovery_ceiling=3,
    )
    activation = RunActivation(
        file_policy=CurrentFilePolicy(
            instance_id=InstanceId("run-sandbox-profile"),
            context_id=state.record.context_id,
            goal_epoch=state.record.permission_goal_epoch,
            lineage=ContextLineage(nodes=(state.record,)),
        ),
        run=run_by_id(state, run_id),
        attempt=AttemptOrdinal(1),
        settings=ExecutionSettings(sandbox=SandboxMode.WORKSPACE_WRITE),
    )
    roots = ContextFilesystemRoots(
        workspace_namespace=FilesystemNamespace.TASK,
        workspace_owner_context_id=context_id,
        workspace=tmp_path / "workspace",
        shared=tmp_path / "shared",
    )
    projection = build_context_filesystem_projection(
        user_namespace=roots.workspace_namespace,
        user_owner_context_id=roots.workspace_owner_context_id,
        context_id=context_id,
        run_id=run_id,
        roots=roots,
        user_root=(roots).workspace,
    )
    runtime_root = projection.shared_root / "runtime"
    environment_root = runtime_environment_root(
        runtime_root,
    )
    environment_root.mkdir(parents=True)
    shared_native = tmp_path / "shared-native"
    shared_native.mkdir()
    native_library = shared_native / "native.so"
    native_library.write_bytes(b"shared native library")
    native_link = environment_root / "native.so"
    native_link.symlink_to(native_library)
    resolver = ContextRunSandboxProfileResolver(
        instance_root=tmp_path / "instance",
        task_environment_cache_root=tmp_path / "task-environments",
        host_environment=real_host_execution_snapshot(),
        host_execution=HostExecutionPolicy(
            host_filesystem=HostFilesystemMode.RUNTIME_MINIMAL
        ),
        protected_storage_roots=lambda: (runtime_root,),
        protected_storage_directories=lambda: (),
        sealed_runtime_roots=lambda root: (shared_native,),
        plugin_packages=lambda activation: (),
    )

    profile = resolver(
        activation=activation,
        projection=projection,
        runtime_root=runtime_root,
        environment_root=runtime_root,
        media_inputs_root=runtime_root / "artifacts" / "media-inputs",
        constructor_private_tmp=False,
    ).profile
    spool_root = step_output_root(runtime_root / "artifacts")
    spool_file = spool_root / "step.txt"
    identity = derive_run_runtime_identity(context_id, run_id, activation.attempt)
    dump = core_dump_path(runtime_root / "artifacts", identity)
    for path in (dump, dump.with_suffix(".json.tmp")):
        assert not sandbox_profile_allows(
            profile,
            scope=AccessScope.FILE,
            op="write",
            selectors={"path": str(path.resolve())},
        )
    other_dump = core_dump_path(runtime_root / "artifacts", "another-residency")
    assert not sandbox_profile_allows(
        profile,
        scope=AccessScope.FILE,
        op="write",
        selectors={"path": str(other_dump.resolve())},
    )

    assert str(runtime_root.resolve()) in profile.runtime_ro_paths
    assert sandbox_profile_allows(
        profile,
        scope=AccessScope.FILE,
        op="write",
        selectors={"path": str(environment_root / "lib" / "package.py")},
    )
    assert sandbox_profile_allows(
        profile,
        scope=AccessScope.FILE,
        op="delete",
        selectors={"path": str(native_link.absolute())},
    )
    for operation in ("write", "delete"):
        assert not sandbox_profile_allows(
            profile,
            scope=AccessScope.FILE,
            op=operation,
            selectors={"path": str(native_link.resolve())},
        )
    foreign_environment = runtime_environment_root(tmp_path / "sibling-run" / "runtime")
    assert not sandbox_profile_allows(
        profile,
        scope=AccessScope.FILE,
        op="write",
        selectors={"path": str(foreign_environment / "lib" / "package.py")},
    )
    assert str(spool_root.resolve()) in profile.runtime_rw_paths
    assert sandbox_profile_allows(
        profile,
        scope=AccessScope.FILE,
        op="write",
        selectors={"path": str(spool_file.resolve())},
    )
    media_file = runtime_root / "artifacts" / "media-inputs" / "digest" / "input"
    assert sandbox_profile_allows(
        profile,
        scope=AccessScope.FILE,
        op="write",
        selectors={"path": str(media_file.resolve())},
    )
    assert not sandbox_profile_allows(
        profile,
        scope=AccessScope.FILE,
        op="write",
        selectors={
            "path": str((runtime_root / "artifacts" / "boot" / "profile.txt").resolve())
        },
    )
    assert not sandbox_profile_allows(
        profile,
        scope=AccessScope.FILE,
        op="write",
        selectors={
            "path": str(
                tmp_path
                / "sibling-run"
                / "runtime"
                / "artifacts"
                / "media-inputs"
                / "input"
            )
        },
    )


@pytest.mark.parametrize("staging_name", ("step-output", "media-inputs", "environment"))
@pytest.mark.parametrize("target_kind", ("boot", "sibling_run", "shared_native"))
def test_runtime_staging_symlink_cannot_export_a_protected_write_grant(
    tmp_path: Path, staging_name: str, target_kind: str
) -> None:
    context_id, run_id = ContextId("context"), RunId("run")
    state = bind_responsible(
        ContextState(
            record=ContextRecord(
                context_id=context_id,
                parent_context_id=None,
                layer=AgentRole.PERSONAL,
                title="Context",
                instructions="",
            )
        )
    )
    state = admit_run(
        state,
        RunInvocation(
            context_id=context_id, run_id=run_id, operation_id=OperationId("admit")
        ),
        ContextLineage(nodes=(state.record,)),
        configuration=resolve_context(ContextLineage(nodes=(state.record,))),
        responsible=read_responsible(state),
        system_recovery_ceiling=3,
    )
    activation = RunActivation(
        file_policy=CurrentFilePolicy(
            instance_id=InstanceId("run-sandbox-profile"),
            context_id=state.record.context_id,
            goal_epoch=state.record.permission_goal_epoch,
            lineage=ContextLineage(nodes=(state.record,)),
        ),
        run=run_by_id(state, run_id),
        attempt=AttemptOrdinal(1),
        settings=ExecutionSettings(sandbox=SandboxMode.WORKSPACE_WRITE),
    )
    roots = ContextFilesystemRoots(
        workspace_namespace=FilesystemNamespace.TASK,
        workspace_owner_context_id=context_id,
        workspace=tmp_path / "workspace",
        shared=tmp_path / "shared",
    )
    projection = build_context_filesystem_projection(
        user_namespace=roots.workspace_namespace,
        user_owner_context_id=roots.workspace_owner_context_id,
        context_id=context_id,
        run_id=run_id,
        roots=roots,
        user_root=(roots).workspace,
    )
    runtime_root = projection.shared_root / "runtime"
    artifacts = runtime_root / "artifacts"
    artifacts.mkdir(parents=True)
    sibling_runtime = tmp_path / "sibling-run" / "runtime"
    shared_native = tmp_path / "shared-native"
    targets = {
        "boot": artifacts / "boot",
        "sibling_run": sibling_runtime / "artifacts" / "boot",
        "shared_native": shared_native,
    }
    target = targets[target_kind]
    target.mkdir(parents=True)
    staging = (
        runtime_environment_root(runtime_root)
        if staging_name == "environment"
        else artifacts / staging_name
    )
    staging.parent.mkdir(parents=True, exist_ok=True)
    staging.symlink_to(target, target_is_directory=True)
    resolver = ContextRunSandboxProfileResolver(
        instance_root=tmp_path / "instance",
        task_environment_cache_root=tmp_path / "task-environments",
        host_environment=real_host_execution_snapshot(),
        host_execution=HostExecutionPolicy(
            host_filesystem=HostFilesystemMode.RUNTIME_MINIMAL
        ),
        protected_storage_roots=lambda: (runtime_root, sibling_runtime),
        protected_storage_directories=lambda: (),
        sealed_runtime_roots=lambda root: (shared_native,),
        plugin_packages=lambda activation: (),
    )

    refusal = (
        "environment root cannot be a symbolic link"
        if staging_name == "environment"
        else "artifact root cannot be a symbolic link"
    )
    with pytest.raises(ValueError, match=refusal):
        resolver(
            activation=activation,
            projection=projection,
            runtime_root=runtime_root,
            environment_root=runtime_root,
            media_inputs_root=runtime_root / "artifacts" / "media-inputs",
            constructor_private_tmp=False,
        )
