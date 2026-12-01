from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import pytest
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.subprocess_environment import subprocess_environment
from perdura.abi.execution.process_boundary import (
    ProcessBoundaryGuarantee,
    ProcessBoundaryKind,
    ResolvedProcessBoundary,
)
from perdura.abi.execution.sandbox import (
    ProcessMode,
    SandboxFileBoundary,
    SandboxFileRange,
    SandboxProcessHome,
    SandboxProfile,
    private_home_hides_without_bind,
    sandbox_profile_allows,
)
from perdura.abi.execution.workdir import FileAccess
from perdura.abi.plugin.capability import AccessScope
from perdura.abi.plugin.permission import FilesystemObjectExtent
from perdura.infra.persistence.context.layout import (
    context_runtime_root,
)
from perdura.infra.process.managed_process import (
    ManagedProcess,
    ManagedProcessKind,
    ProcessOutput,
    ProcessRegistry,
)
from perdura.infra.runtime.sandbox.access_profile import (
    SandboxAccessSeed,
    base_sandbox_profile,
)
from perdura.infra.runtime.sandbox.filesystem_facts import FilesystemFacts
from perdura.infra.runtime.sandbox.isolation import (
    IsolationRequest,
    ProcessIsolationUnavailable,
    select_isolation_backend,
)
from perdura.primitive.identities import ContextId, RunId

_CONTEXT_ID = ContextId("sandbox-isolation-context")
_RUN_ID = RunId("sandbox-isolation-run")


def _runtime_root(instance_root: Path) -> Path:
    return context_runtime_root(instance_root, _CONTEXT_ID)


def _seatbelt_boundary(*, network_isolation: bool = False) -> ResolvedProcessBoundary:
    guarantees = (
        ProcessBoundaryGuarantee.PROCESS_LIFECYCLE,
        ProcessBoundaryGuarantee.FILESYSTEM_ISOLATION,
        ProcessBoundaryGuarantee.SYSCALL_RESTRICTIONS,
    )
    if network_isolation:
        guarantees = (*guarantees, ProcessBoundaryGuarantee.NETWORK_ISOLATION)
    return ResolvedProcessBoundary(
        kind=ProcessBoundaryKind.SEATBELT,
        executable=Path("/usr/bin/sandbox-exec"),
        guarantees=guarantees,
    )


@pytest.mark.parametrize(
    "event",
    (
        "subprocess.Popen",
        "os.system",
        "os.fork",
        "os.forkpty",
        "os.exec",
        "os.posix_spawn",
        "_posixsubprocess.fork_exec",
        "_winapi.CreateProcess",
    ),
)
async def test_python_process_creation_guard_rejects_process_audit_events(
    event: str,
    tmp_path: Path,
    process_registry: ProcessRegistry,
) -> None:
    assert await _audit_is_refused(event, tmp_path, process_registry)


async def test_python_process_creation_guard_ignores_unrelated_audit_events(
    tmp_path: Path,
    process_registry: ProcessRegistry,
) -> None:
    assert not await _audit_is_refused("open", tmp_path, process_registry)


async def _audit_is_refused(event: str, root: Path, registry: ProcessRegistry) -> bool:
    child = await ManagedProcess.spawn(
        (
            sys.executable,
            "-c",
            """
import json
import sys
from perdura.abi.execution.sandbox import ProcessMode
from perdura.infra.runtime.sandbox.patches import install_sandbox_restrictions
install_sandbox_restrictions(ProcessMode.DENY, guarantees=())
try:
    sys.audit(sys.argv[1])
except PermissionError:
    denied = True
else:
    denied = False
print(json.dumps({"denied": denied}))
""",
            event,
        ),
        kind=ManagedProcessKind.PROBE,
        registry=registry,
        env=subprocess_environment(HOME=str(root)),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        output = await child.communicate(timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS)
    finally:
        await child.finalize()
    assert output.returncode == 0, output.stderr
    return json.loads(output.stdout)["denied"]


def test_private_scope_refuses_broad_permissions_and_preserves_exact_capabilities(
    tmp_path: Path,
) -> None:
    instance = tmp_path / "instance"
    own = instance / "contexts" / "own" / "workspace"
    secret = instance / "secrets"
    profile = SandboxProfile(
        profile_id="private-scope",
        file_read_roots=("/",),
        file_write_roots=("/",),
        file_scoped_roots=(str(instance),),
        file_scoped_grants=(str(own), str(secret)),
        file_excluded_roots=(str(secret),),
    )
    for operation in ("read", "list", "write", "delete"):
        assert sandbox_profile_allows(
            profile,
            scope=AccessScope.FILE,
            op=operation,
            selectors={"path": str(own / "notes.txt")},
        )
        for target in (secret / "token", instance / "future-private" / "state"):
            assert not sandbox_profile_allows(
                profile,
                scope=AccessScope.FILE,
                op=operation,
                selectors={"path": str(target)},
            )
    assert not sandbox_profile_allows(
        profile,
        scope=AccessScope.FILE,
        op="write",
        selectors={"path": str(instance.parent)},
    )


def _process_home(tmp_path: Path) -> SandboxProcessHome:
    host_home = tmp_path / "host-home"
    private = tmp_path / "task" / ".perdura" / "process-home"
    host_home.mkdir(parents=True, exist_ok=True)
    return SandboxProcessHome(
        host_home=str(host_home),
        lower=str(private / "lower"),
        upper=str(private / "upper"),
        work=str(private / "work"),
        merged=str(tmp_path / "merged"),
    )


def test_a_root_equal_to_the_private_home_grants_nothing_under_it(
    tmp_path: Path,
) -> None:
    """The home and a broader root do not grant; Documents still does.

    ``/`` continues to grant a path outside the home. The system root is not
    removed from the profile.
    """

    home = _process_home(tmp_path)
    host = home.host_home
    documents = str(Path(host) / "Documents")
    note = str(Path(documents) / "x.txt")
    sibling = str(Path(host) / "notes" / "plain.txt")
    outside = str(tmp_path / "outside.txt")
    covered = SandboxProfile(
        profile_id="equal-home",
        file_read_roots=("/", host),
        process_home=home,
    )

    assert sandbox_profile_allows(
        covered, scope=AccessScope.FILE, op="read", selectors={"path": outside}
    )
    assert not sandbox_profile_allows(
        covered, scope=AccessScope.FILE, op="read", selectors={"path": host}
    )
    assert not sandbox_profile_allows(
        covered, scope=AccessScope.FILE, op="read", selectors={"path": note}
    )
    assert not sandbox_profile_allows(
        covered, scope=AccessScope.FILE, op="read", selectors={"path": sibling}
    )

    granted = SandboxProfile(
        profile_id="documents",
        file_read_roots=("/", documents),
        process_home=home,
    )
    assert sandbox_profile_allows(
        granted, scope=AccessScope.FILE, op="read", selectors={"path": note}
    )
    assert sandbox_profile_allows(
        granted, scope=AccessScope.FILE, op="read", selectors={"path": outside}
    )
    assert not sandbox_profile_allows(
        granted, scope=AccessScope.FILE, op="read", selectors={"path": sibling}
    )
    assert not sandbox_profile_allows(
        granted, scope=AccessScope.FILE, op="read", selectors={"path": host}
    )


def _process_home_request(tmp_path: Path) -> IsolationRequest:
    workdir = tmp_path / "task" / "workdir"
    workdir.mkdir(parents=True, exist_ok=True)
    return IsolationRequest(
        base_cmd=("/bin/true",),
        workdir=workdir,
        runtime_identity="task-home",
        sandbox_profile=SandboxProfile(
            profile_id="host-cli",
            file_read_roots=("/",),
            file_write_roots=(str(workdir),),
            process_mode=ProcessMode.ALLOW,
            process_home=_process_home(tmp_path),
        ),
    )


def test_seatbelt_refuses_a_copy_on_write_host_home_before_spawn(
    tmp_path: Path,
) -> None:
    """macOS cannot prove the isolated upper, so it refuses rather than degrade."""

    backend = select_isolation_backend(_seatbelt_boundary(network_isolation=True))

    with pytest.raises(ProcessIsolationUnavailable):
        backend.isolate(_process_home_request(tmp_path))


def test_a_degraded_boundary_refuses_a_copy_on_write_host_home(
    tmp_path: Path,
) -> None:
    boundary = ResolvedProcessBoundary(
        kind=ProcessBoundaryKind.MANAGED_PROCESS,
        guarantees=(ProcessBoundaryGuarantee.PROCESS_LIFECYCLE,),
    )
    backend = select_isolation_backend(boundary)

    with pytest.raises(ProcessIsolationUnavailable):
        backend.isolate(_process_home_request(tmp_path))


def test_a_protected_directory_that_cannot_be_created_refuses_the_profile(
    tmp_path: Path,
) -> None:
    workdir = tmp_path / "workdir"
    workdir.mkdir()
    blocker = workdir / "file"
    blocker.write_text("occupied")
    protected = blocker / "private"
    with pytest.raises(ProcessIsolationUnavailable):
        base_sandbox_profile(
            facts=FilesystemFacts(),
            access_seed=SandboxAccessSeed(),
            workdir=workdir,
            runtime_root=tmp_path / "runtime",
            storage_dir=tmp_path / "storage",
            capability_roots=((workdir, FileAccess.READ_WRITE),),
            protected_storage_roots=(protected,),
            protected_storage_directories=(protected,),
        )


def test_seatbelt_denied_rejects_unverified_network_isolation(tmp_path: Path) -> None:
    request = IsolationRequest(
        base_cmd=("/bin/true",),
        workdir=tmp_path,
        runtime_identity="network-boundary",
        sandbox_profile=SandboxProfile(profile_id="network"),
    )
    with pytest.raises(ProcessIsolationUnavailable):
        select_isolation_backend(_seatbelt_boundary()).isolate(request)


def test_absent_protected_directory_is_created_and_bound_fail_closed(
    tmp_path: Path,
) -> None:
    workdir = tmp_path / "workdir"
    workdir.mkdir()
    protected = workdir / "private"
    base_sandbox_profile(
        facts=FilesystemFacts(),
        access_seed=SandboxAccessSeed(
            file_read_roots=(str(workdir),), file_write_roots=(str(workdir),)
        ),
        workdir=workdir,
        runtime_root=tmp_path / "runtime",
        storage_dir=tmp_path / "storage",
        capability_roots=((workdir, FileAccess.READ_WRITE),),
        protected_storage_roots=(protected,),
        protected_storage_directories=(protected,),
    )
    assert protected.is_dir()


async def _native_file_probe(
    root: Path,
    profile: SandboxProfile,
    command: tuple[str, ...],
    process_registry: ProcessRegistry,
) -> ProcessOutput:
    """Run the actual macOS backend; this does not prove a Linux namespace."""
    launch = root / "launch"
    launch.mkdir(exist_ok=True)
    request = IsolationRequest(
        base_cmd=command,
        workdir=launch,
        runtime_identity="native-file-probe",
        sandbox_profile=profile,
    )
    isolated = select_isolation_backend(
        _seatbelt_boundary(network_isolation=True)
    ).isolate(request)
    process = await ManagedProcess.spawn(
        isolated,
        kind=ManagedProcessKind.PROBE,
        registry=process_registry,
        cwd=str(launch),
        env=subprocess_environment(HOME=str(root)),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        return await process.communicate(timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS)
    finally:
        await process.finalize()


def _native_profile(root: Path, *refusals: SandboxFileBoundary) -> SandboxProfile:
    return SandboxProfile(
        profile_id="native-file-geometry",
        process_mode=ProcessMode.ALLOW,
        file_read_roots=(str(root),),
        file_write_roots=(str(root),),
        file_refusals=refusals,
    )


@pytest.mark.skipif(
    sys.platform != "darwin", reason="Actual Seatbelt filesystem effect requires macOS"
)
@pytest.mark.asyncio(loop_scope="session")
async def test_native_directory_refusal_and_distinct_source_hole(
    tmp_path: Path,
    process_registry: ProcessRegistry,
) -> None:
    root = tmp_path.resolve()
    vault = root / "vault"
    own = vault / "distinct-workspace"
    own.mkdir(parents=True)
    denied = vault / "private-key"
    allowed = own / "note"
    sibling = root / "vault-sibling"
    denied.write_text("private")
    allowed.write_text("allowed")
    sibling.write_text("sibling")
    profile = _native_profile(
        root,
        SandboxFileBoundary(
            path=str(vault),
            extent=FilesystemObjectExtent.DIRECTORY,
            excluded_ranges=(
                SandboxFileRange(
                    path=str(own), extent=FilesystemObjectExtent.DIRECTORY
                ),
            ),
        ),
    )
    admitted = await _native_file_probe(
        root, profile, ("/bin/cat", str(allowed)), process_registry
    )
    assert admitted.returncode == 0, admitted.stderr
    assert admitted.stdout == b"allowed"
    blocked = await _native_file_probe(
        root, profile, ("/bin/cat", str(denied)), process_registry
    )
    assert blocked.returncode != 0
    assert b"private" not in blocked.stdout
    untouched = await _native_file_probe(
        root, profile, ("/bin/cat", str(sibling)), process_registry
    )
    assert untouched.returncode == 0, untouched.stderr
    assert untouched.stdout == b"sibling"


@pytest.mark.skipif(
    sys.platform != "darwin", reason="Actual Seatbelt filesystem effect requires macOS"
)
@pytest.mark.asyncio(loop_scope="session")
async def test_native_exact_refusal_blocks_its_resolved_target_and_link(
    tmp_path: Path,
    process_registry: ProcessRegistry,
) -> None:
    root = tmp_path.resolve()
    target = root / "credential"
    target.write_text("private-key")
    link = root / "credential-link"
    link.symlink_to(target)
    sibling = root / "credential-copy"
    sibling.write_text("public-copy")
    # In this native Host view the fixture compiler has resolved the actual link.
    profile = _native_profile(
        root,
        SandboxFileBoundary(
            path=str(link.resolve(strict=True)), extent=FilesystemObjectExtent.EXACT
        ),
    )
    control = await _native_file_probe(
        root, profile, ("/bin/cat", str(sibling)), process_registry
    )
    assert control.returncode == 0, control.stderr
    assert control.stdout == b"public-copy"
    for path in (link, target):
        blocked = await _native_file_probe(
            root, profile, ("/bin/cat", str(path)), process_registry
        )
        assert blocked.returncode != 0
        assert b"private-key" not in blocked.stdout
    assert target.read_text() == "private-key"


@pytest.mark.skipif(
    sys.platform != "darwin", reason="Actual Seatbelt filesystem effect requires macOS"
)
@pytest.mark.asyncio(loop_scope="session")
async def test_native_hard_exclusion_and_inner_none_survive_a_compiled_hole(
    tmp_path: Path,
    process_registry: ProcessRegistry,
) -> None:
    root = tmp_path.resolve()
    vault = root / "vault"
    own = vault / "distinct-workspace"
    own.mkdir(parents=True)
    ordinary = own / "note"
    hard = own / "hard-private"
    inner = own / "inner-private"
    for path in (ordinary, hard, inner):
        path.write_text(path.name)
    profile = _native_profile(
        root,
        SandboxFileBoundary(
            path=str(vault),
            extent=FilesystemObjectExtent.DIRECTORY,
            excluded_ranges=(
                SandboxFileRange(
                    path=str(own), extent=FilesystemObjectExtent.DIRECTORY
                ),
            ),
        ),
        SandboxFileBoundary(path=str(inner), extent=FilesystemObjectExtent.EXACT),
    )
    profile = profile.model_copy(update={"file_excluded_roots": (str(hard),)})
    control = await _native_file_probe(
        root, profile, ("/bin/cat", str(ordinary)), process_registry
    )
    assert control.returncode == 0, control.stderr
    for path in (hard, inner):
        blocked = await _native_file_probe(
            root, profile, ("/bin/cat", str(path)), process_registry
        )
        assert blocked.returncode != 0
        write = await _native_file_probe(
            root,
            profile,
            ("/bin/sh", "-c", 'printf changed > "$1"', "probe", str(path)),
            process_registry,
        )
        assert write.returncode != 0
        assert path.read_text() == path.name


@pytest.mark.skipif(
    sys.platform != "darwin", reason="Actual Seatbelt filesystem effect requires macOS"
)
@pytest.mark.asyncio(loop_scope="session")
async def test_native_read_only_capability_can_be_read_but_not_written(
    tmp_path: Path,
    process_registry: ProcessRegistry,
) -> None:
    root = tmp_path.resolve()
    read_root = root / "read-capability"
    read_root.mkdir()
    source = read_root / "note"
    source.write_text("read-only")
    profile = SandboxProfile(
        profile_id="native-read-only",
        process_mode=ProcessMode.ALLOW,
        file_read_roots=(str(read_root),),
    )
    result = await _native_file_probe(
        root, profile, ("/bin/cat", str(source)), process_registry
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout == b"read-only"
    write = await _native_file_probe(
        root,
        profile,
        ("/bin/sh", "-c", 'printf changed > "$1"', "probe", str(source)),
        process_registry,
    )
    assert write.returncode != 0
    assert source.read_text() == "read-only"


def test_bwrap_launch_construction_refuses_a_refusal_beneath_a_symlinked_ancestor(
    tmp_path: Path,
) -> None:
    """This is a pre-spawn refusal, not Linux namespace enforcement evidence."""
    root = tmp_path.resolve()
    native = root / "native-source"
    private = native / "private"
    private.mkdir(parents=True)
    (private / "key").write_text("private")
    alias = root / "source-alias"
    alias.symlink_to(native, target_is_directory=True)
    boundary = ResolvedProcessBoundary(
        kind=ProcessBoundaryKind.BWRAP,
        executable=Path("/usr/bin/bwrap"),
        guarantees=(
            ProcessBoundaryGuarantee.FILESYSTEM_ISOLATION,
            ProcessBoundaryGuarantee.PRIVATE_TMP,
            ProcessBoundaryGuarantee.USER_NAMESPACE,
            ProcessBoundaryGuarantee.PID_NAMESPACE,
            ProcessBoundaryGuarantee.IPC_NAMESPACE,
            ProcessBoundaryGuarantee.NO_NEW_PRIVILEGES,
            ProcessBoundaryGuarantee.CAPABILITY_DROP,
            ProcessBoundaryGuarantee.NATIVE_SECCOMP,
            ProcessBoundaryGuarantee.NETWORK_ISOLATION,
        ),
    )
    backend = select_isolation_backend(boundary)
    unsafe = _native_profile(
        root,
        SandboxFileBoundary(
            path=str(alias / "private"), extent=FilesystemObjectExtent.DIRECTORY
        ),
    )
    request = IsolationRequest(
        base_cmd=("/bin/true",),
        workdir=root,
        runtime_identity="unsafe-alias-refusal",
        sandbox_profile=unsafe,
    )
    canonical = _native_profile(
        root,
        SandboxFileBoundary(path=str(private), extent=FilesystemObjectExtent.DIRECTORY),
    )
    backend.isolate(request.model_copy(update={"sandbox_profile": canonical}))
    with pytest.raises(ProcessIsolationUnavailable):
        backend.isolate(request)
    assert (private / "key").read_text() == "private"


@pytest.mark.skipif(
    sys.platform != "darwin", reason="Actual Seatbelt filesystem effect requires macOS"
)
@pytest.mark.asyncio(loop_scope="session")
async def test_native_refused_file_cannot_be_reached_by_renaming_its_parent(
    tmp_path: Path,
    process_registry: ProcessRegistry,
) -> None:
    root = tmp_path.resolve()
    folder = root / "folder"
    folder.mkdir()
    credential = folder / "credential"
    credential.write_text("private-key")
    moved = root / "moved"
    sibling = root / "ordinary-note"
    profile = _native_profile(
        root,
        SandboxFileBoundary(path=str(credential), extent=FilesystemObjectExtent.EXACT),
    )
    positive = await _native_file_probe(
        root,
        profile,
        ("/bin/sh", "-c", 'printf allowed > "$1"', "probe", str(sibling)),
        process_registry,
    )
    assert positive.returncode == 0, positive.stderr
    assert sibling.read_text() == "allowed"
    attempted = await _native_file_probe(
        root,
        profile,
        (
            "/bin/sh",
            "-c",
            '/bin/mv "$1" "$2" && /bin/cat "$2/credential"',
            "probe",
            str(folder),
            str(moved),
        ),
        process_registry,
    )
    assert attempted.returncode != 0
    assert b"private-key" not in attempted.stdout
    assert credential.read_text() == "private-key"
    assert not moved.exists()


def test_host_lower_reads_ordinary_home_but_keeps_masks_and_write_scope(
    tmp_path: Path,
) -> None:
    home = _process_home(tmp_path)
    home = home.model_copy(update={"lower": home.host_home})
    protected = str(Path(home.host_home) / ".ssh")
    private = str(Path(home.host_home) / ".perdura")
    profile = SandboxProfile(
        profile_id="host-lower",
        file_read_roots=("/",),
        process_home=home,
        file_excluded_roots=(protected,),
        file_scoped_roots=(private,),
    )
    ordinary = str(Path(home.host_home) / ".config" / "gh" / "hosts.yml")
    assert sandbox_profile_allows(
        profile, scope=AccessScope.FILE, op="read", selectors={"path": ordinary}
    )
    assert not sandbox_profile_allows(
        profile, scope=AccessScope.FILE, op="write", selectors={"path": ordinary}
    )
    for path in (
        str(Path(protected) / "id_fixture"),
        str(Path(private) / "future-sibling" / "domain.db"),
    ):
        assert not sandbox_profile_allows(
            profile, scope=AccessScope.FILE, op="read", selectors={"path": path}
        )
        assert not private_home_hides_without_bind(profile, path)
