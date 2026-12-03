"""Real Linux syscalls observe refusal masks and independently sourced holes."""

import errno
import json
import os
import shutil
import subprocess
import sys
from collections.abc import Iterator
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.subprocess_environment import subprocess_environment
from perdura.abi.execution.filesystem_identity import (
    FilesystemIdentity,
    FilesystemNamespace,
)
from perdura.abi.execution.process_boundary import SandboxMode
from perdura.abi.execution.sandbox import (
    SandboxFileBoundary,
    SandboxFileGrant,
    SandboxFileRange,
    SandboxProfile,
)
from perdura.abi.plugin.permission import FilesystemObjectExtent, PermissionLevel
from perdura.infra.process.descriptor_tokens import substitute_descriptor_tokens
from perdura.infra.runtime.sandbox.access_profile import (
    access_seed_from_sandbox,
    base_sandbox_profile,
)
from perdura.infra.runtime.sandbox.filesystem_bind_plan import (
    NativeFilesystemBinding,
    NativeFilesystemDenialMask,
)
from perdura.infra.runtime.sandbox.filesystem_facts import FilesystemFacts
from perdura.infra.runtime.sandbox.isolation import build_bwrap_cmd
from perdura.infra.runtime.sandbox.native_seccomp import native_seccomp_launch
from perdura.infra.runtime.sandbox.task_namespace_entry import (
    ORDINARY_UID,
    NamespaceCredential,
)
from perdura.primitive.identities import InstanceId

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = [
    pytest.mark.contract_family("runtime.sandbox"),
    pytest.mark.skipif(
        sys.platform != "linux",
        reason="The refusal mask requires a real Linux bubblewrap boundary",
    ),
]

_PROGRAM = """
import json, os, sys
root, child = sys.argv[1:]
results = {'uid': os.getuid(), 'euid': os.geteuid()}
with open('/proc/self/status') as status:
    fields = {key: value.strip() for key, _, value in (line.partition(':') for line in status)}
results['capabilities'] = {
    key: int(fields[key], 16)
    for key in ('CapEff', 'CapPrm', 'CapInh', 'CapBnd', 'CapAmb')
}
results['no_new_privs'] = fields['NoNewPrivs']
results['seccomp'] = fields['Seccomp']
for name, operation in (
    ('parent-list', lambda: os.listdir(root)),
    ('parent-read', lambda: open(root + '/secret.txt', 'rb').read().hex()),
    ('parent-chmod', lambda: os.chmod(root, 0o700)),
    ('child-read', lambda: open(child + '/public.txt', 'rb').read().decode()),
    ('child-write', lambda: open(child + '/public.txt', 'wb').write(b'updated')),
    ('child-chmod', lambda: os.chmod(child + '/public.txt', 0o600)),
    ('child-create', lambda: open(child + '/new.txt', 'xb').write(b'new')),
    ('child-unlink', lambda: os.unlink(child + '/new.txt')),
    ('inner-read', lambda: open(child + '/private.txt', 'rb').read().hex()),
    ('inner-write', lambda: open(child + '/private.txt', 'wb').write(b'changed')),
    ('inner-chmod', lambda: os.chmod(child + '/private.txt', 0o600)),
    ('inner-unlink', lambda: os.unlink(child + '/private.txt')),
):
    try:
        results[name] = {'value': operation()}
    except OSError as error:
        results[name] = {'errno': error.errno}
print(json.dumps(results))
"""

_NOBODY = 65534


@pytest.fixture
def mask_root() -> Iterator[Path]:
    # The constructor replaces /dev/shm; CI's general temporary directory can
    # live there, so retain these actual test sources under its /tmp bind.
    with TemporaryDirectory(prefix="perdura-refusal-", dir="/tmp") as directory:
        yield Path(directory)


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The fixed native syscall probe only reads and attempts mutations of temporary fixture paths under a bubblewrap boundary.",
)
@pytest.mark.parametrize("credential", tuple(NamespaceCredential))
def test_a_denied_parent_restores_a_held_child_and_refuses_its_inner_file(
    mask_root: Path,
    credential: NamespaceCredential,
) -> None:
    if credential is NamespaceCredential.ELEVATED and os.geteuid() != 0:
        pytest.skip("The elevated kernel proof requires the privileged Linux runner")
    assert shutil.which("bwrap") is not None, "The Linux proof requires bubblewrap"
    root = mask_root.resolve()
    parent = root / "denied"
    child = parent / "independent"
    child.mkdir(parents=True)
    (parent / "secret.txt").write_bytes(b"parent secret")
    (child / "public.txt").write_bytes(b"independent source")
    private = child / "private.txt"
    private.write_bytes(b"inner secret")
    # The held source differs from the Host directory at the destination. A
    # path-based restore would expose the decoy instead of this source.
    source = root / "held-source"
    source.mkdir()
    (source / "public.txt").write_bytes(b"held source")
    (source / "private.txt").write_bytes(b"held private")
    hole = SandboxFileRange(path=str(child), extent=FilesystemObjectExtent.DIRECTORY)
    inner = SandboxFileBoundary(path=str(private), extent=FilesystemObjectExtent.EXACT)
    profile = SandboxProfile(
        profile_id="native-mask-proof",
        file_write_roots=(str(root),),
        file_refusals=(
            SandboxFileBoundary(
                path=str(parent),
                extent=FilesystemObjectExtent.DIRECTORY,
                excluded_ranges=(hole,),
            ),
            inner,
        ),
    )
    with ExitStack() as release:
        source_fd = os.open(source, os.O_RDONLY | os.O_DIRECTORY)
        release.callback(os.close, source_fd)
        mask_fd = os.memfd_create("perdura-test-denial", os.MFD_CLOEXEC)
        release.callback(os.close, mask_fd)
        os.fchmod(mask_fd, 0)
        binding = NativeFilesystemBinding(
            destination=hole,
            identity=FilesystemIdentity(
                instance_id=InstanceId("native-mask-instance"),
                namespace=FilesystemNamespace.HOST,
                owner_context_id=None,
                path=str(source),
            ),
            level=PermissionLevel.READ_WRITE,
            source_fd=source_fd,
        )
        command = build_bwrap_cmd(
            [sys.executable, "-I", "-c", _PROGRAM, str(parent), str(child)],
            root,
            extra_ro_paths=[
                sys.prefix,
                sys.base_prefix,
                str(Path(__file__).parents[5]),
            ],
            credential=credential,
            native_hardening=True,
            sandbox_profile=profile,
            file_bindings=(binding,),
            file_denial_masks=(
                NativeFilesystemDenialMask(destination=inner, source_fd=mask_fd),
            ),
        )
        with native_seccomp_launch(command) as (launch_argv, (seccomp_fd,)):
            completed = subprocess.run(
                substitute_descriptor_tokens(
                    launch_argv,
                    {source_fd: source_fd, mask_fd: mask_fd, seccomp_fd: seccomp_fd},
                ),
                pass_fds=(source_fd, mask_fd, seccomp_fd),
                capture_output=True,
                text=True,
                timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS,
                env=subprocess_environment(),
                check=False,
            )
    assert completed.returncode == 0, completed.stderr
    observed = json.loads(completed.stdout)
    expected_uid = ORDINARY_UID if credential is NamespaceCredential.ORDINARY else 0
    assert (observed["uid"], observed["euid"]) == (expected_uid, expected_uid)
    # Actual post-exec capability sets, rather than the planned argv, prove
    # UID 0 cannot reacquire DAC bypass or unmount the refusal boundary.
    forbidden = (1 << 1) | (1 << 2) | (1 << 21)
    for actual in observed["capabilities"].values():
        assert actual & forbidden == 0, observed
    assert (observed["no_new_privs"], observed["seccomp"]) == ("1", "2")
    if credential is NamespaceCredential.ELEVATED:
        # Ownership and principal changes used by package installation remain
        # available; this is elevated execution rather than an ordinary UID.
        installation = (1 << 0) | (1 << 6) | (1 << 7) | (1 << 31)
        assert observed["capabilities"]["CapEff"] & installation == installation
    assert observed["child-read"] == {"value": "held source"}
    assert observed["child-write"] == {"value": 7}
    assert observed["child-create"] == {"value": 3}
    for name in ("child-chmod", "child-unlink"):
        assert observed[name] == {"value": None}, observed
    for name in ("parent-list", "inner-read"):
        assert observed[name]["errno"] == 13, observed
    # A mode 000 read-only bind refuses open(wb). Linux reports EROFS (30)
    # for that mount and EACCES (13) when DAC denies the same write. Either
    # errno is a refused write: the original bytes and inode stay in place.
    assert observed["inner-write"]["errno"] in (13, 30), observed
    assert observed["parent-read"]["errno"] in (2, 13), observed
    for name in ("parent-chmod", "inner-chmod", "inner-unlink"):
        assert "errno" in observed[name], observed
    assert private.read_bytes() == b"inner secret"
    assert (source / "private.txt").read_bytes() == b"held private"
    assert (source / "public.txt").read_bytes() == b"updated"
    assert (child / "public.txt").read_bytes() == b"independent source"
    assert (parent / "secret.txt").read_bytes() == b"parent secret"
    assert not (source / "new.txt").exists()


_CWD_PROGRAM = """
import json, os
here = os.stat('.')
results = {'cwd': os.getcwd(), 'identity': [here.st_dev, here.st_ino]}
results['marker'] = open('marker.txt').read()
try:
    results['nested'] = {'value': open('refused/inner.txt').read()}
except OSError as error:
    results['nested'] = {'errno': error.errno}
try:
    os.rmdir(os.getcwd())
except OSError as error:
    results['rmdir'] = error.errno
print(json.dumps(results))
"""


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The fixed program only reads its working directory's markers and attempts to remove that directory under a bubblewrap boundary.",
)
@pytest.mark.parametrize("credential", tuple(NamespaceCredential))
def test_the_command_starts_in_the_held_working_directory(
    mask_root: Path,
    credential: NamespaceCredential,
) -> None:
    if credential is NamespaceCredential.ELEVATED and os.geteuid() != 0:
        pytest.skip("The elevated kernel proof requires the privileged Linux runner")
    root = mask_root.resolve()
    # Either credential may traverse the fixture and remove its entries, so the
    # removal below reaches the mount check rather than a permission check.
    root.chmod(0o777)
    # The destination path shows a decoy; only the held source is approved.
    destination = root / "work"
    (destination / "refused").mkdir(parents=True)
    (destination / "marker.txt").write_text("decoy", encoding="utf-8")
    source = root / "held"
    (source / "refused").mkdir(parents=True)
    (source / "marker.txt").write_text("held", encoding="utf-8")
    (source / "refused" / "inner.txt").write_text("inner", encoding="utf-8")
    work = SandboxFileRange(
        path=str(destination), extent=FilesystemObjectExtent.DIRECTORY
    )
    nested = SandboxFileBoundary(
        path=str(destination / "refused"), extent=FilesystemObjectExtent.DIRECTORY
    )
    profile = SandboxProfile(
        profile_id="native-cwd-proof",
        file_write_roots=(str(root),),
        file_refusals=(nested,),
    )
    with ExitStack() as release:
        source_fd = os.open(source, os.O_RDONLY | os.O_DIRECTORY)
        release.callback(os.close, source_fd)
        cwd_fd = os.dup(source_fd)
        release.callback(os.close, cwd_fd)
        binding = NativeFilesystemBinding(
            destination=work,
            identity=FilesystemIdentity(
                instance_id=InstanceId("native-cwd-instance"),
                namespace=FilesystemNamespace.HOST,
                owner_context_id=None,
                path=str(source),
            ),
            level=PermissionLevel.READ_WRITE,
            source_fd=source_fd,
        )
        command = build_bwrap_cmd(
            [sys.executable, "-I", "-c", _CWD_PROGRAM],
            root,
            extra_ro_paths=[sys.prefix, sys.base_prefix],
            credential=credential,
            native_hardening=True,
            sandbox_profile=profile.model_copy(
                update={
                    "file_grants": (
                        SandboxFileGrant(
                            path=str(destination),
                            extent=FilesystemObjectExtent.DIRECTORY,
                            level=PermissionLevel.READ_WRITE,
                        ),
                    )
                }
            ),
            chdir=destination,
            file_bindings=(binding,),
            cwd_descriptor=cwd_fd,
        )
        descriptors = {source_fd: source_fd, cwd_fd: cwd_fd}
        with native_seccomp_launch(command) as (launch_argv, (seccomp_fd,)):
            completed = subprocess.run(
                substitute_descriptor_tokens(
                    launch_argv, {**descriptors, seccomp_fd: seccomp_fd}
                ),
                pass_fds=(source_fd, cwd_fd, seccomp_fd),
                capture_output=True,
                text=True,
                timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS,
                env=subprocess_environment(),
                check=False,
            )
        held = os.fstat(cwd_fd)
    assert completed.returncode == 0, completed.stderr
    observed = json.loads(completed.stdout)
    assert observed["cwd"] == str(destination)
    assert observed["marker"] == "held"
    assert observed["identity"][1] == held.st_ino
    # A refusal beneath the working directory still lands on top of it.
    assert "errno" in observed["nested"], observed
    assert observed["rmdir"] == errno.EBUSY, observed
    assert (source / "marker.txt").read_text(encoding="utf-8") == "held"


_HOST_FILE_PROGRAM = """
import json, os, sys
results = {'uid': os.getuid()}
for path in sys.argv[1:]:
    try:
        with open(path, 'rb') as handle:
            results[path] = len(handle.read())
    except OSError as error:
        results[path] = -error.errno
print(json.dumps(results))
"""


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The fixed program only opens Host credential files for reading under a bubblewrap boundary.",
)
@pytest.mark.parametrize("credential", tuple(NamespaceCredential))
def test_a_root_hosts_task_reads_no_system_credential(
    mask_root: Path,
    credential: NamespaceCredential,
) -> None:
    if os.geteuid() != 0:
        pytest.skip(
            "A root Host's credential masks require the privileged Linux runner"
        )
    root = mask_root.resolve()
    workdir, agentdir, personal, runtime = (
        root / name for name in ("work", "agent", "user", "runtime")
    )
    for directory in (workdir, agentdir, personal, runtime):
        directory.mkdir()
    # Every Linux Host has the shadow file; SSH host keys join when installed.
    host_keys = sorted(
        str(path)
        for path in Path("/etc/ssh").glob("ssh_host_*_key")
        if path.is_file() and path.stat().st_size
    )
    targets = ["/etc/shadow", *host_keys]
    profile = base_sandbox_profile(
        facts=FilesystemFacts(),
        access_seed=access_seed_from_sandbox(
            SandboxMode.WORKSPACE_WRITE,
            workdir=workdir,
            agent_root=agentdir,
            personal_root=personal,
        ),
        workdir=workdir,
        runtime_root=runtime,
        storage_dir=agentdir,
    )
    command = build_bwrap_cmd(
        [sys.executable, "-I", "-c", _HOST_FILE_PROGRAM, *targets],
        workdir,
        extra_ro_paths=[sys.prefix, sys.base_prefix],
        credential=credential,
        native_hardening=True,
        sandbox_profile=profile,
    )
    with native_seccomp_launch(command) as (launch_argv, (seccomp_fd,)):
        completed = subprocess.run(
            substitute_descriptor_tokens(launch_argv, {seccomp_fd: seccomp_fd}),
            pass_fds=(seccomp_fd,),
            capture_output=True,
            text=True,
            timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS,
            env=subprocess_environment(),
            check=False,
        )
    assert completed.returncode == 0, completed.stderr
    observed = json.loads(completed.stdout)
    # The elevated credential keeps the root Host's uid; neither reads a byte.
    expected_uid = ORDINARY_UID if credential is NamespaceCredential.ORDINARY else 0
    assert observed["uid"] == expected_uid
    assert all(Path(target).stat().st_size for target in targets)
    # The mask is the null device on a nodev view, so opening it is refused;
    # either way no byte of the Host file is read.
    for target in targets:
        assert observed[target] in (0, -errno.EACCES), observed


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The fixed program only prints a marker under a bubblewrap boundary.",
)
@pytest.mark.parametrize("credential", tuple(NamespaceCredential))
def test_a_read_root_the_task_cannot_reach_leaves_the_sandbox_starting(
    mask_root: Path,
    credential: NamespaceCredential,
) -> None:
    if credential is NamespaceCredential.ELEVATED and os.geteuid() != 0:
        pytest.skip("The elevated command requires the privileged Linux runner")
    root = mask_root.resolve()
    workdir, agentdir, personal, runtime = (
        root / name for name in ("work", "agent", "user", "runtime")
    )
    for directory in (workdir, agentdir, personal, runtime):
        directory.mkdir()
    # A private home on PATH that the Task's ids cannot search, holding an
    # install's bin: another account's on a root Host, the Host's own with no
    # search bit elsewhere.
    private = root / "private-home"
    unreachable = private / "tool" / "bin"
    unreachable.mkdir(parents=True)
    profile = base_sandbox_profile(
        facts=FilesystemFacts(),
        access_seed=access_seed_from_sandbox(
            SandboxMode.WORKSPACE_WRITE,
            workdir=workdir,
            agent_root=agentdir,
            personal_root=personal,
        ),
        workdir=workdir,
        runtime_root=runtime,
        storage_dir=agentdir,
    )
    if os.geteuid() == 0:
        os.chown(private, _NOBODY, _NOBODY)
        private.chmod(0o750)
    else:
        private.chmod(0o600)
    try:
        command = build_bwrap_cmd(
            [sys.executable, "-I", "-c", "print('started')"],
            workdir,
            extra_ro_paths=[sys.prefix, sys.base_prefix, str(unreachable)],
            credential=credential,
            native_hardening=True,
            sandbox_profile=profile,
        )
        with native_seccomp_launch(command) as (launch_argv, (seccomp_fd,)):
            completed = subprocess.run(
                substitute_descriptor_tokens(launch_argv, {seccomp_fd: seccomp_fd}),
                pass_fds=(seccomp_fd,),
                capture_output=True,
                text=True,
                timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS,
                env=subprocess_environment(),
                check=False,
            )
    finally:
        if os.geteuid() == 0:
            os.chown(private, 0, 0)
        private.chmod(0o700)
    assert completed.returncode == 0, completed.stderr
    assert completed.stdout.strip() == "started"
