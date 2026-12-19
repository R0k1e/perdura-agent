"""Real constructor namespaces retain their source and never borrow Host names."""

import json
import os
import stat
import sys
from collections.abc import AsyncIterator, Iterator
from contextlib import ExitStack, asynccontextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import MagicMock
from uuid import uuid4

import anyio
import pytest
from helpers.native_filesystem_views import acquired_native_filesystem_view
from helpers.plugin_acquisition_context import (
    CurrentLineage,
    CurrentPermissionOperations,
)
from helpers.process_scratch import process_scratch_for_tests
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.subprocess_environment import subprocess_environment
from helpers.verified_routes import bind_filesystem_admission, route_for
from perdura.abi.execution.context import StepKernelCtx
from perdura.abi.execution.filesystem_identity import FilesystemNamespace
from perdura.abi.execution.sandbox import (
    SandboxFileRange,
    SandboxProcessHome,
    SandboxProfile,
)
from perdura.abi.execution.sandbox_policy import ApprovalPolicy
from perdura.abi.execution.workdir import FileAccess
from perdura.abi.plugin.permission import (
    FilesystemObjectExtent,
    FilesystemPermissionObject,
    PermissionDeniedError,
    PermissionLevel,
    PermissionRequirement,
)
from perdura.abi.tool.availability import AgentRole
from perdura.app.context_live_permissions import ContextLivePermissions
from perdura.app.plugin_scaffold import PluginScaffoldRequest, render_plugin_scaffold
from perdura.infra.plugin.package_archive import CanonicalPluginArchiveAdapter
from perdura.infra.process.managed_process import (
    ManagedProcess,
    ManagedProcessKind,
    ProcessRegistry,
)
from perdura.infra.runtime.sandbox.filesystem_bind_plan import PlannedFilesystemBinding
from perdura.infra.runtime.sandbox.filesystem_launch_lease import (
    NativeFilesystemLaunchLease,
)
from perdura.infra.runtime.sandbox.held_filesystem_view import (
    NativeFilesystemViews,
    NativeFilesystemViewUnavailable,
    RetainedFilesystemDirectory,
)
from perdura.infra.runtime.sandbox.isolation import build_bwrap_cmd
from perdura.infra.runtime.sandbox.native_seccomp import native_seccomp_launch
from perdura.infra.runtime.sandbox.process_home import ProcessHomeRegistry
from perdura.infra.runtime.sandbox.task_namespace_entry import (
    ORDINARY_UID,
    NamespaceCredential,
)
from perdura.kernel.context.file_permissions import CurrentFilePolicy
from perdura.kernel.context.filesystem_sources import (
    FilesystemSourceRegistry,
    source_binding,
)
from perdura.kernel.context.models import ContextRecord
from perdura.primitive.identities import ContextId, InstanceId, RunId

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = [
    pytest.mark.contract_family("runtime.sandbox"),
    pytest.mark.skipif(
        sys.platform != "linux", reason="Real Linux namespace source proof"
    ),
]

_INSTANCE = InstanceId("constructor-source-instance")
_CONTEXT = ContextId("constructor-source-context")
_RUN = RunId("constructor-source-run")


@pytest.fixture
def source_root() -> Iterator[Path]:
    # This is deliberately inside the constructor's /tmp placement even when
    # the test runner puts its general scratch trees on a separate RAM disk.
    with TemporaryDirectory(prefix="perdura-source-lease-", dir="/tmp") as temporary:
        yield Path(temporary).resolve()


def _admit_ordinary_parent_search(root: Path) -> None:
    """Let the ordinary Shell look up this synthetic scratch parent.

    The privileged runner's mkdtemp directory is root-owned mode 0700. The
    Shell joins the Task user namespace, keeps supplementary group 0 when the
    runner has it, and setresuid to the ordinary uid before bubblewrap opens
    the merged overlay. Group permissions win over the other class while that
    supplementary group remains, so neither class can be left without search.
    Search is the whole change: listing stays owner-only, and the product
    layers keep the modes mkdir gave them.
    """

    metadata = root.stat()
    root.chmod(stat.S_IMODE(metadata.st_mode) | stat.S_IXGRP | stat.S_IXOTH)


def _ownership(path: str) -> PermissionRequirement:
    return PermissionRequirement(
        object=FilesystemPermissionObject(
            instance_id=_INSTANCE,
            namespace=FilesystemNamespace.TASK,
            owner_context_id=_CONTEXT,
            path=path,
            extent=FilesystemObjectExtent.DIRECTORY,
        ),
        level=PermissionLevel.READ_WRITE,
    )


def _workspace(root: Path) -> Path:
    workspace = root / "workspace"
    workspace.mkdir()
    return workspace


def _retained_consumer_context(directory: RetainedFilesystemDirectory):
    """Adapt a retained File resource, never an exited process's native view.

    Only unused Step services are doubles. Source selection, requirements,
    alias checks and admission all use actual held descriptors and production
    current-policy methods.
    """
    lineage = CurrentLineage(
        ContextRecord(
            context_id=_CONTEXT,
            parent_context_id=None,
            layer=AgentRole.PERSONAL,
            instructions="Use retained home",
        )
    )
    live = ContextLivePermissions(_CONTEXT, lineage)

    @asynccontextmanager
    async def policy() -> AsyncIterator[CurrentFilePolicy]:
        yield CurrentFilePolicy(
            instance_id=_INSTANCE,
            context_id=_CONTEXT,
            goal_epoch=lineage.record.permission_goal_epoch,
            lineage=await lineage.lineage(_CONTEXT),
        )

    def prepare(
        path, *, extent=FilesystemObjectExtent.EXACT, follow_final_symlink=True
    ):
        return directory.prepare_entry(
            str(Path(path).relative_to(directory.source_path)),
            extent=extent,
            follow_final_symlink=follow_final_symlink,
        )

    ctx = MagicMock(spec=StepKernelCtx)
    ctx.instance_id, ctx.context_id, ctx.run_id = _INSTANCE, _CONTEXT, _RUN
    ctx.filesystem_ownership = directory.ownership
    ctx.file_policy_resolver = policy
    ctx.prepare_filesystem_target = prepare
    ctx.require_permissions = CurrentPermissionOperations(live).require_permissions
    bind_filesystem_admission(ctx)
    return ctx, lineage


async def _ordinary_principal(process: ManagedProcess) -> None:
    if process.stderr is None:
        raise RuntimeError("Constructor has no actual principal report")
    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        principal = json.loads(await process.stderr.readline())
    assert principal == {"uid": ORDINARY_UID, "euid": ORDINARY_UID}


@pytest.mark.asyncio
async def test_missing_constructor_tmp_does_not_read_or_modify_a_host_namesake(
    source_root: Path,
) -> None:
    root = source_root
    workspace = _workspace(root)
    views = NativeFilesystemViews()
    with TemporaryDirectory(prefix="perdura-host-namesake-", dir="/tmp") as temporary:
        secret = Path(temporary) / "secret.txt"
        secret.write_bytes(b"Host-only secret")
        async with acquired_native_filesystem_view(
            bindings=(
                source_binding(
                    _INSTANCE,
                    workspace,
                    FilesystemNamespace.TASK,
                    _CONTEXT,
                    logical_root="/workspace",
                    resolve=Path.resolve,
                ),
            ),
            ownership=(_ownership("/workspace"), _ownership("/tmp")),
            instance_id=_INSTANCE,
            context_id=_CONTEXT,
            run_id=_RUN,
            views=views,
            profile=SandboxProfile(
                profile_id="born-tmp-selection", file_write_roots=(str(workspace),)
            ),
            private_tmp=True,
            after_ack=_ordinary_principal,
        ) as view:
            with pytest.raises(FileNotFoundError):
                view.host_resources.prepare_target(
                    str(secret), FilesystemObjectExtent.EXACT
                )
            prospective = view.host_resources.prepare_creation(str(secret))
            try:
                assert prospective.identity.namespace is FilesystemNamespace.TASK
                assert prospective.identity.path == str(secret)
            finally:
                prospective.close()
            host = view.host_resources.prepare_host_target(str(secret))
            try:
                assert host.identity.namespace is FilesystemNamespace.HOST
            finally:
                host.close()
        await views.settle_sources(_CONTEXT)
        assert secret.read_bytes() == b"Host-only secret"


@pytest.mark.asyncio
@pytest.mark.parametrize("credential", tuple(NamespaceCredential))
async def test_a_retained_native_directory_keeps_its_full_source_forest_after_exit(
    source_root: Path,
    credential: NamespaceCredential,
) -> None:
    if credential is NamespaceCredential.ELEVATED and os.geteuid() != 0:
        pytest.skip("The elevated source proof requires the privileged Linux runner")
    root = source_root
    workspace = _workspace(root)
    nested = workspace / "nested.txt"
    nested.write_bytes(b"nested constructor source")
    task_directory = f"/tmp/perdura-native-source-{uuid4().hex}"
    views = NativeFilesystemViews()

    async def principal(process: ManagedProcess) -> None:
        if process.stderr is None:
            raise RuntimeError("Constructor has no actual principal report")
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            observed = json.loads(await process.stderr.readline())
        expected = ORDINARY_UID if credential is NamespaceCredential.ORDINARY else 0
        assert observed == {"uid": expected, "euid": expected}

    async with acquired_native_filesystem_view(
        bindings=(
            source_binding(
                _INSTANCE,
                workspace,
                FilesystemNamespace.TASK,
                _CONTEXT,
                logical_root="/workspace",
                resolve=Path.resolve,
            ),
        ),
        ownership=(_ownership("/workspace"), _ownership("/tmp")),
        instance_id=_INSTANCE,
        context_id=_CONTEXT,
        run_id=_RUN,
        views=views,
        profile=SandboxProfile(
            profile_id="retained-native-sources", file_write_roots=(str(workspace),)
        ),
        private_tmp=True,
        task_tmp_directory=task_directory,
        after_ack=principal,
        credential=credential,
    ) as view:
        target = view.prepare_target("/tmp", FilesystemObjectExtent.DIRECTORY)
        try:
            retained = target.retain_directory(target.observe_route())
        finally:
            target.close()
        host_parent = view.host_resources.prepare_host_target(
            "/tmp", FilesystemObjectExtent.DIRECTORY
        )
        try:
            retained_host = host_parent.retain_directory(host_parent.observe_route())
        finally:
            host_parent.close()
    try:
        with pytest.raises(NativeFilesystemViewUnavailable):
            views.lookup(_INSTANCE, _CONTEXT, _RUN)
        with pytest.raises(NativeFilesystemViewUnavailable):
            _ = retained.host_path
        owned = retained.prepare_entry(
            str(Path(task_directory).relative_to("/tmp") / "owned.txt")
        )
        try:
            assert owned.identity.namespace is FilesystemNamespace.TASK
            assert (
                owned.read_bytes(route_for(owned), limit=100)
                == b"constructor private bytes"
            )
        finally:
            owned.close()
        nested.write_bytes(b"updated actual nested source")
        relative = str(nested.relative_to("/tmp"))
        entry = retained.prepare_entry(relative)
        try:
            assert entry.identity.path == "/workspace/nested.txt"
            assert entry.observe_route().requested_identity == entry.identity
            assert (
                entry.read_bytes(route_for(entry), limit=100)
                == b"updated actual nested source"
            )
        finally:
            entry.close()
        host_entry = retained_host.prepare_entry(relative)
        try:
            assert host_entry.identity.namespace is FilesystemNamespace.TASK
            assert host_entry.identity.path == "/workspace/nested.txt"
            assert host_entry.observe_route().requested_identity == host_entry.identity
            assert (
                host_entry.read_bytes(route_for(host_entry), limit=100)
                == b"updated actual nested source"
            )
        finally:
            host_entry.close()
    finally:
        retained_host.close()
        retained.close()
        await views.settle_sources(_CONTEXT)


@pytest.mark.asyncio
@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The fixed inode probe and native Shell read only synthetic overlay fixtures; Plugin capture parses frozen fixture archives without executing their code, and no interpreter or dependency is acquired.",
)
async def test_a_directory_retains_the_existing_overlay_namespace_after_its_run(
    source_root: Path,
    process_registry: ProcessRegistry,
) -> None:
    if os.geteuid() != 0:
        pytest.skip("The overlay source proof requires the privileged Linux runner")
    root = source_root
    _admit_ordinary_parent_search(root)
    workspace = _workspace(root)
    home = root / "host-home"
    home.mkdir()
    (home / "secret.txt").write_bytes(b"Host home stays separate")
    host_private = home / "private"
    host_private.mkdir()
    (host_private / "owned.txt").write_bytes(b"Host decoy bytes")
    archive = CanonicalPluginArchiveAdapter(process_scratch_for_tests())
    packages = []
    for name in ("private-home", "host-decoy"):
        initialized = archive.initialize(
            private_root=root / name,
            scaffold=render_plugin_scaffold(
                PluginScaffoldRequest(name=name, version="1.0.0")
            ),
        )
        package_path = initialized["path"]
        assert isinstance(package_path, str)
        packages.append(archive.build(Path(package_path)))
    private_package, host_package = packages
    (host_private / "package.zip").write_bytes(host_package.content)
    profile_home = SandboxProcessHome(
        host_home=str(home),
        lower=str(root / "empty-lower"),
        upper=str(root / "upper"),
        work=str(root / "overlay-work"),
        merged=str(root / "merged"),
    )
    registry = ProcessHomeRegistry(process_registry)
    views = NativeFilesystemViews()
    resources = ExitStack()
    try:
        async with acquired_native_filesystem_view(
            bindings=(
                source_binding(
                    _INSTANCE,
                    workspace,
                    FilesystemNamespace.TASK,
                    _CONTEXT,
                    logical_root="/workspace",
                    resolve=Path.resolve,
                ),
                source_binding(
                    _INSTANCE,
                    home,
                    FilesystemNamespace.TASK,
                    _CONTEXT,
                    logical_root="/home",
                    resolve=Path.resolve,
                ),
            ),
            ownership=(
                _ownership("/workspace"),
                _ownership("/home"),
                _ownership("/tmp"),
            ),
            instance_id=_INSTANCE,
            context_id=_CONTEXT,
            run_id=_RUN,
            views=views,
            profile=(
                profile := SandboxProfile(
                    profile_id="retained-overlay",
                    file_write_roots=(str(workspace),),
                    process_home=profile_home,
                )
            ),
            private_tmp=True,
            task_tmp_directory=str(home / "private"),
            home_registry=registry,
            after_ack=_ordinary_principal,
        ) as view:
            target = view.prepare_target(
                str(home / "private"), FilesystemObjectExtent.DIRECTORY
            )
            try:
                retained = target.retain_directory(target.observe_route())
                resources.callback(retained.close)
            finally:
                target.close()
            creation = retained.prepare_creation("package.zip")
            try:
                with creation.create_descriptor(
                    route_for(creation), os.O_WRONLY
                ) as descriptor:
                    assert os.write(descriptor, private_package.content) == len(
                        private_package.content
                    )
            finally:
                creation.close()
        try:
            with pytest.raises(NativeFilesystemViewUnavailable):
                views.lookup(_INSTANCE, _CONTEXT, _RUN)
            ctx, lineage = _retained_consumer_context(retained)
            lineage.grant(
                PermissionRequirement(
                    object=FilesystemPermissionObject(
                        instance_id=_INSTANCE,
                        namespace=FilesystemNamespace.HOST,
                        owner_context_id=None,
                        path=str(host_private),
                        extent=FilesystemObjectExtent.DIRECTORY,
                    ),
                    level=PermissionLevel.READ_WRITE,
                )
            )
            captured = await archive.capture_agent_source(
                ctx=ctx, path=str(host_private / "package.zip")
            )
            assert captured.package.content_digest == private_package.content_digest
            assert captured.package.content_digest != host_package.content_digest
            assert captured.requirements
            for requirement in captured.requirements:
                assert isinstance(requirement.object, FilesystemPermissionObject)
                assert requirement.object.namespace is FilesystemNamespace.TASK
                assert requirement.object.owner_context_id == _CONTEXT
                assert requirement.object.path == "/home/private/package.zip"
            entry = retained.prepare_entry("owned.txt")
            try:
                assert entry.identity.path == "/home/private/owned.txt"
                assert (
                    entry.read_bytes(route_for(entry), limit=100)
                    == b"constructor private bytes"
                )
            finally:
                entry.close()
            reused = await registry.acquire(
                runtime_identity="next-run", process_home=profile_home
            )
            try:

                async def prepared_shell() -> bytes:
                    # The cwd keeps its exact observation requirement; a
                    # separate current DIRECTORY read proves the existing
                    # projection needed by the native launch mechanism.
                    cwd_requirement = (
                        await ctx.admit_filesystem(
                            retained, required_access=FileAccess.READ_ONLY
                        )
                    ).requirement
                    directory_requirement = (
                        await ctx.admit_filesystem(
                            retained,
                            required_access=FileAccess.READ_ONLY,
                            extent=FilesystemObjectExtent.DIRECTORY,
                        )
                    ).requirement
                    await ctx.require_permissions(
                        (cwd_requirement, directory_requirement),
                        ownership=retained.ownership,
                    )
                    async with ctx.admit_filesystem_route(
                        retained, required_access=FileAccess.READ_ONLY
                    ):
                        native = NativeFilesystemLaunchLease.acquire(
                            sources=FilesystemSourceRegistry(
                                instance_id=_INSTANCE,
                                bindings=(
                                    source_binding(
                                        _INSTANCE,
                                        home,
                                        FilesystemNamespace.TASK,
                                        _CONTEXT,
                                        logical_root="/home",
                                        resolve=Path.resolve,
                                    ),
                                ),
                            ),
                            bindings=(
                                PlannedFilesystemBinding(
                                    destination=SandboxFileRange(
                                        path=str(host_private),
                                        extent=FilesystemObjectExtent.DIRECTORY,
                                    ),
                                    identity=retained.identity,
                                    level=directory_requirement.level,
                                ),
                            ),
                            profile=profile,
                            process_home_lease=reused,
                            constructor_private_tmp=False,
                            launch_directory=retained,
                        )
                        try:
                            command = build_bwrap_cmd(
                                ["/bin/sh", "-c", "cat owned.txt"],
                                workspace,
                                extra_ro_paths=[
                                    sys.prefix,
                                    sys.base_prefix,
                                    str(Path(__file__).parents[5]),
                                ],
                                sandbox_profile=profile,
                                chdir=host_private,
                                credential=NamespaceCredential.ORDINARY,
                                native_hardening=True,
                                file_bindings=native.file_bindings,
                                cwd_descriptor=native.cwd_bind_descriptor,
                            )
                            with native_seccomp_launch(
                                reused.wrap(
                                    tuple(command),
                                    credential=NamespaceCredential.ORDINARY,
                                )
                            ) as (launch_argv, seccomp_descriptors):
                                shell = await ManagedProcess.spawn(
                                    launch_argv,
                                    kind=ManagedProcessKind.SHELL,
                                    registry=process_registry,
                                    cwd_descriptor=native.cwd_descriptor,
                                    pass_fds=tuple(
                                        dict.fromkeys(
                                            (
                                                *reused.pass_fds,
                                                *native.pass_fds,
                                                *seccomp_descriptors,
                                            )
                                        )
                                    ),
                                    stdout=-1,
                                    stderr=-1,
                                    env=subprocess_environment(),
                                )
                            try:
                                output = await shell.communicate(
                                    timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS
                                )
                                assert output.returncode == 0, output.stderr
                                return output.stdout
                            finally:
                                await shell.terminate(grace_s=0.1)
                                await shell.finalize()
                        finally:
                            native.close()

                assert await prepared_shell() == b"constructor private bytes"
                # A stored rule is not a sandbox authority. A protected read
                # the approval policy never allows is the refusal, and it
                # reaches the retained directory after its run.
                lineage.approval = ApprovalPolicy.NEVER
                lineage.protected_read_roots = (retained.identity.path,)
                with pytest.raises(PermissionDeniedError):
                    await archive.capture_agent_source(
                        ctx=ctx, path=str(host_private / "package.zip")
                    )
                with pytest.raises(PermissionDeniedError):
                    await prepared_shell()
                # Reuse must reach the same actual overlay, not a second mount
                # assembled over an upper still held by the watch's source.
                command = reused.wrap(
                    (
                        sys.executable,
                        "-I",
                        "-c",
                        "import os,sys; print(os.stat(sys.argv[1]).st_ino)",
                        profile_home.merged + "/private/owned.txt",
                    ),
                    credential=NamespaceCredential.ELEVATED,
                )
                process = await ManagedProcess.spawn(
                    command,
                    kind=ManagedProcessKind.PROBE,
                    registry=process_registry,
                    stdout=-1,
                    stderr=-1,
                    pass_fds=reused.pass_fds,
                    env=subprocess_environment(),
                )
                try:
                    output = await process.communicate(
                        timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS
                    )
                    assert output.returncode == 0, output.stderr
                finally:
                    await process.terminate(grace_s=0.1)
                    await process.finalize()
                target = retained.prepare_entry("owned.txt")
                try:
                    with target.borrow_descriptor(route_for(target)) as descriptor:
                        assert int(output.stdout.strip()) == os.fstat(descriptor).st_ino
                finally:
                    target.close()
            finally:
                await reused.release()
        finally:
            resources.close()
            await views.settle_sources(_CONTEXT)
        assert (home / "secret.txt").read_bytes() == b"Host home stays separate"
        assert (host_private / "owned.txt").read_bytes() == b"Host decoy bytes"
        assert (host_private / "package.zip").read_bytes() == host_package.content
    finally:
        resources.close()
        await views.settle_sources(_CONTEXT)
        await registry.aclose()
