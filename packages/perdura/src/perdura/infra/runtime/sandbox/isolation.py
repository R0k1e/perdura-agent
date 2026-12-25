"""Render an already-resolved process boundary into a subprocess command."""

from __future__ import annotations

import json
import os
import stat
from collections.abc import Iterable
from pathlib import Path
from typing import Final, Protocol, runtime_checkable

from perdura.abi.execution.process_boundary import (
    ProcessBoundaryGuarantee,
    ProcessBoundaryKind,
    ResolvedProcessBoundary,
)
from perdura.abi.execution.process_environment import SANDBOX_TEMPORARY_DIRECTORY
from perdura.abi.execution.sandbox import (
    ProcessMode,
    SandboxFileGrant,
    SandboxFileRange,
    SandboxProfile,
    credential_mask_entry,
    private_home_hides_without_bind,
    process_home_has_host_lower,
    task_upper_entry,
)
from perdura.abi.plugin.permission import FilesystemObjectExtent, PermissionLevel
from perdura.infra.process.descriptor_tokens import descriptor_token
from perdura.infra.runtime.sandbox.filesystem_bind_plan import (
    NativeFilesystemBinding,
    NativeFilesystemDenialMask,
)
from perdura.infra.runtime.sandbox.filesystem_facts import FilesystemFacts
from perdura.infra.runtime.sandbox.native_seccomp import NATIVE_SECCOMP_PROGRAM_SLOT
from perdura.infra.runtime.sandbox.task_namespace_entry import (
    BWRAP_COMMAND,
    CONSTRUCTOR_PATH,
    ORDINARY_UID,
    NamespaceCredential,
)
from perdura.infra.runtime.sandbox.task_namespace_launch import SHARED_MEMORY_DIRECTORY
from pydantic import BaseModel, ConfigDict, Field

_TMP_PATH = SANDBOX_TEMPORARY_DIRECTORY
_HOST_ROOT = os.sep
_RESOLVER_PATH = os.path.join(os.sep, "etc", "resolv.conf")
# Bubblewrap 0.9 drops the bounding set only together with --unshare-user, which
# an elevated command cannot use without losing its installation uid map. The
# system setpriv clears these bits while CAP_SETPCAP is still effective, then
# execs the command; no_new_privs and the seccomp program are already in force.
SETPRIV_PATH = "/usr/bin/setpriv"
_ELEVATED_FORBIDDEN_CAPABILITIES = (
    "CAP_DAC_OVERRIDE",
    "CAP_DAC_READ_SEARCH",
    "CAP_SYS_ADMIN",
)

# The sole authority for macOS process-visibility policy (no second in-process
# sandbox_init layer exists; see patches.install_sandbox_restrictions).
#
# Process operations are enumerated explicitly instead of the `(allow
# process*)` wildcard: that wildcard also matches `process-trace` (ptrace) and
# unscoped `process-info*` (list/inspect every process owned by the same user
# on the host), which macOS has no PID-namespace equivalent to structurally
# hide. `process-info*`/`signal` are scoped to `(target same-sandbox)` so a
# sandboxed process can only see and signal processes inside its own sandbox
# instance — the SBPL analogue of bwrap's `--unshare-pid`. `process-trace`
# is denied by omission, matching the Linux seccomp KILL rule on `ptrace`.
# The generic runtime rules below follow the pinned Codex 0.150.1 Seatbelt
# baseline. They are intentionally capability-shaped: no executable name,
# package-manager path, or product metadata appears here.
_SEATBELT_GENERIC_RUNTIME_BASELINE = (
    # CPython and common native runtimes need a small, stable hardware/OS
    # inventory. Keep this enumerated; unrestricted sysctl-read would turn the
    # generic compatibility baseline into a host-introspection grant.
    '(allow sysctl-read (sysctl-name "hw.activecpu"))',
    '(allow sysctl-read (sysctl-name "hw.busfrequency_compat"))',
    '(allow sysctl-read (sysctl-name "hw.byteorder"))',
    '(allow sysctl-read (sysctl-name "hw.cacheconfig"))',
    '(allow sysctl-read (sysctl-name "hw.cachelinesize_compat"))',
    '(allow sysctl-read (sysctl-name "hw.cpufamily"))',
    '(allow sysctl-read (sysctl-name "hw.cpufrequency_compat"))',
    '(allow sysctl-read (sysctl-name "hw.cputype"))',
    '(allow sysctl-read (sysctl-name "hw.l1dcachesize_compat"))',
    '(allow sysctl-read (sysctl-name "hw.l1icachesize_compat"))',
    '(allow sysctl-read (sysctl-name "hw.l2cachesize_compat"))',
    '(allow sysctl-read (sysctl-name "hw.l3cachesize_compat"))',
    '(allow sysctl-read (sysctl-name "hw.logicalcpu_max"))',
    '(allow sysctl-read (sysctl-name "hw.machine"))',
    '(allow sysctl-read (sysctl-name "hw.memsize"))',
    '(allow sysctl-read (sysctl-name "hw.ncpu"))',
    '(allow sysctl-read (sysctl-name "hw.nperflevels"))',
    '(allow sysctl-read (sysctl-name-prefix "hw.optional.arm."))',
    '(allow sysctl-read (sysctl-name-prefix "hw.optional.armv8_"))',
    '(allow sysctl-read (sysctl-name "hw.packages"))',
    '(allow sysctl-read (sysctl-name "hw.pagesize_compat"))',
    '(allow sysctl-read (sysctl-name "hw.pagesize"))',
    '(allow sysctl-read (sysctl-name "hw.physicalcpu"))',
    '(allow sysctl-read (sysctl-name "hw.physicalcpu_max"))',
    '(allow sysctl-read (sysctl-name "hw.logicalcpu"))',
    '(allow sysctl-read (sysctl-name "hw.cpufrequency"))',
    '(allow sysctl-read (sysctl-name "hw.tbfrequency_compat"))',
    '(allow sysctl-read (sysctl-name "hw.vectorunit"))',
    '(allow sysctl-read (sysctl-name "machdep.cpu.brand_string"))',
    '(allow sysctl-read (sysctl-name "kern.argmax"))',
    '(allow sysctl-read (sysctl-name "kern.hostname"))',
    '(allow sysctl-read (sysctl-name "kern.maxfilesperproc"))',
    '(allow sysctl-read (sysctl-name "kern.maxproc"))',
    '(allow sysctl-read (sysctl-name "kern.osproductversion"))',
    '(allow sysctl-read (sysctl-name "kern.osrelease"))',
    '(allow sysctl-read (sysctl-name "kern.ostype"))',
    '(allow sysctl-read (sysctl-name "kern.osvariant_status"))',
    '(allow sysctl-read (sysctl-name "kern.osversion"))',
    '(allow sysctl-read (sysctl-name "kern.secure_kernel"))',
    '(allow sysctl-read (sysctl-name "kern.sysv.semmns"))',
    '(allow sysctl-read (sysctl-name "kern.usrstack64"))',
    '(allow sysctl-read (sysctl-name "kern.version"))',
    '(allow sysctl-read (sysctl-name "sysctl.proc_cputype"))',
    '(allow sysctl-read (sysctl-name "vm.loadavg"))',
    '(allow sysctl-read (sysctl-name-prefix "hw.perflevel"))',
    '(allow sysctl-read (sysctl-name-prefix "kern.proc.pgrp."))',
    '(allow sysctl-read (sysctl-name-prefix "kern.proc.pid."))',
    '(allow sysctl-read (sysctl-name-prefix "net.routetable."))',
    '(allow sysctl-write (sysctl-name "kern.grade_cputype"))',
    '(allow iokit-open (iokit-registry-entry-class "RootDomainUserClient"))',
    '(allow mach-lookup (global-name "com.apple.system.opendirectoryd.libinfo"))',
    "(allow ipc-posix-sem)",
    '(allow ipc-posix-shm-read-data (ipc-posix-name-regex #"^/__KMP_REGISTERED_LIB_[0-9]+$"))',
    '(allow ipc-posix-shm-write-create (ipc-posix-name-regex #"^/__KMP_REGISTERED_LIB_[0-9]+$"))',
    '(allow ipc-posix-shm-write-unlink (ipc-posix-name-regex #"^/__KMP_REGISTERED_LIB_[0-9]+$"))',
    '(allow mach-lookup (global-name "com.apple.PowerManagement.control"))',
    "(allow pseudo-tty)",
    '(allow file-read* file-write* file-ioctl (literal "/dev/ptmx"))',
    '(allow file-read* file-write* (require-all (regex #"^/dev/ttys[0-9]+") (extension "com.apple.sandbox.pty")))',
    '(allow file-ioctl (regex #"^/dev/ttys[0-9]+"))',
    '(allow file-read* (literal "/dev/null"))',
    '(allow file-read* (literal "/dev/zero"))',
    '(allow file-read* (literal "/dev/random"))',
    '(allow file-read* (literal "/dev/urandom"))',
    # This is Codex's intentionally narrow character-device write rule. In
    # particular, it does not grant arbitrary file-write* to /dev/zero or to
    # another host device.
    '(allow file-write-data (require-all (literal "/dev/null") (vnode-type CHARACTER-DEVICE)))',
)

# Perdura-specific runtime rules remain separate from the generic baseline. They
# describe the Task runtime and Host-like Shell read posture, not a CLI list.
_SEATBELT_PERDURA_RUNTIME_BASELINE = (
    "(allow process-info* (target same-sandbox))",
    "(allow signal (target same-sandbox))",
    # CPython opens this read-write while probing for a dtrace helper and
    # continues either way; denying it costs a startup round trip and nothing
    # else, but it is denied loudly enough to bury the log.
    '(allow file-read* (literal "/dev/dtracehelper"))',
    '(allow file-write* (literal "/dev/dtracehelper"))',
    '(allow file-ioctl (literal "/dev/dtracehelper"))',
    # A named lookup, not a grant of what the service can do: the notification
    # centre is where CoreFoundation registers before it will initialise, and it
    # is reached both by name and through a shared memory segment.
    '(allow mach-lookup (global-name "com.apple.system.notification_center"))',
    '(allow ipc-posix-shm-read-data (ipc-posix-name "apple.shm.notification_center"))',
    # Host Shell process substitution and package-manager environment helpers
    # address the current process through `/dev/fd/<n>`; expose that descriptor
    # view read-only instead of special-casing the helper or Shell name.
    '(allow file-read* (subpath "/dev/fd"))',
    # Logging and system configuration, consulted by CoreFoundation during
    # startup. Denied they are retried and reported, which buries the log.
    '(allow mach-lookup (global-name "com.apple.logd"))',
    '(allow mach-lookup (global-name "com.apple.SystemConfiguration.configd"))',
    # dyld walks these while resolving a library, and one unreadable element
    # refuses the walk. They are directory metadata only -- `file-read-metadata`
    # answers `lstat`, not `open` -- so nothing under them becomes readable.
    *(f'(allow file-read-metadata (literal "{path}"))' for path in ("/var", "/etc")),
)

# The machine's system software, which a Task reads as its user does:
# the macOS counterpart of
# `_build_bwrap_base_mounts`. It is one stated set rather than the paths some
# tool was once seen to need, so a program the operating system ships finds
# its libraries, its selector links and its developer directory without a
# rule of its own. Read-only: nothing here grants a write, and whether a Task
# may execute what it reads is its `ProcessMode`. The root directory is here
# because path resolution reaches it before any subpath rule can apply.
_SEATBELT_SYSTEM_SOFTWARE_ROOTS = (
    "/System",
    "/usr",
    "/bin",
    "/sbin",
    "/Library",
    "/Applications",
    "/opt",
    "/private/etc",
    "/private/var/select",
    "/private/var/db/timezone",
    "/private/var/db/xcode_select_link",
)
_SEATBELT_SYSTEM_SOFTWARE = (
    '(allow file-read* (literal "/"))',
    *(
        f'(allow file-read* (subpath "{root}"))'
        for root in _SEATBELT_SYSTEM_SOFTWARE_ROOTS
    ),
    # Resolution walks these to reach the entries above; they answer `lstat`
    # and nothing under them is listed or read.
    *(
        f'(allow file-read-metadata (literal "{path}"))'
        for path in ("/private", "/private/var", "/private/var/db")
    ),
)

# What the set above holds that is user data or a secret rather than software.
# They are rendered after every grant, so no read root -- not even `/` --
# reaches them. `/System/Volumes` holds the mount points of the other volumes,
# among them the Data volume of every user's files; the operating-system
# cryptexes dyld loads system libraries from live under it and are admitted
# again after the denial.
_SEATBELT_SYSTEM_CARVE_OUTS = (
    "/System/Volumes",
    "/Library/Keychains",
    "/Library/Application Support/com.apple.TCC",
)
_SEATBELT_SYSTEM_CARVE_OUT_EXCEPTIONS = (
    '(allow file-read* (subpath "/System/Volumes/Preboot/Cryptexes"))',
    # dyld walks these on the way to a cryptex library; one unreadable element
    # refuses the walk. Metadata only, so no volume is listed or read.
    *(
        f'(allow file-read-metadata (literal "{path}"))'
        for path in (
            "/System/Volumes",
            "/System/Volumes/Preboot",
            "/System/Volumes/Data",
        )
    ),
)

# Standard character devices that must remain openable inside the sandbox. The
# base mount creates a synthetic /dev via `--dev /dev`, but a profile that binds
# a parent of /dev (e.g. `--bind / /`) overlays it and leaves these nodes
# inaccessible (open() returns EACCES). Re-binding the host nodes AFTER all other
# mounts deterministically restores them; they are side-effect-free devices.
#
_STANDARD_DEV_NODES = (
    "/dev/null",
    "/dev/zero",
    "/dev/full",
    "/dev/tty",
    "/dev/random",
    "/dev/urandom",
)


def _reassert_standard_dev_nodes() -> list[str]:
    args: list[str] = []
    for node in _STANDARD_DEV_NODES:
        args.extend(["--dev-bind-try", node, node])
    return args


class ProcessIsolationUnavailable(RuntimeError):
    """Raised when the configured isolation tier cannot be satisfied on this host."""


class IsolationRequest(BaseModel):
    """Authoritative input for wrapping a command with process isolation.

    Field set mirrors the authoritative sandbox launch inputs.
    ``extra_ro_paths`` is already-resolved by the caller (e.g. ``sys.path`` plus
    discovered venv runtime paths); a degraded backend ignores it.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    base_cmd: tuple[str, ...]
    workdir: Path
    runtime_identity: str
    extra_ro_paths: tuple[str, ...] = ()
    ipc_socket_paths: tuple[str, ...] = ()
    sandbox_profile: SandboxProfile | None = None
    # In-namespace directory to chdir into. Defaults to ``workdir`` when None;
    # set to restore a session's working directory across a sandbox restart.
    chdir: Path | None = None
    # Set for a process that runs inside the Task's own network environment and
    # may therefore listen on and connect to any port of it. On a platform that
    # gives the Task a network namespace this is realized by entering that
    # namespace; on a platform that has none it is realized by admitting the
    # `localhost` address class, which is the whole of that platform's Task
    # network environment.
    task_network_environment: bool = False
    # The loopback port of the session's own HTTP egress proxy, on a platform
    # that mediates a Shell's HTTP through it rather than through a gateway.
    # With network off it is the one address such a process may connect to.
    http_egress_proxy_port: int | None = Field(default=None, ge=1, le=65535)
    required_guarantees: tuple[ProcessBoundaryGuarantee, ...] = ()
    # Set when the spawning process has already entered a Task network
    # namespace that holds the transparent gateway. Creating a fresh namespace
    # here would replace the one route out of the Task with none at all.
    joined_network_namespace: bool = False
    # The ephemeral resolver the Task namespace's private DNS stub answers.
    resolver_file: Path | None = None
    credential: NamespaceCredential = NamespaceCredential.ORDINARY
    # A native Shell command is exec'd by bwrap itself, so bwrap also loads the
    # native seccomp program before that exec. Bootstrap Python loads the same
    # policy in-process and leaves this false.
    native_hardening: bool = False
    file_bindings: tuple[NativeFilesystemBinding, ...] = ()
    file_denial_masks: tuple[NativeFilesystemDenialMask, ...] = ()
    # The Host's held descriptor of the working directory. bwrap binds it over
    # the chdir path, so the command starts in that object by construction.
    cwd_descriptor: int | None = None


@runtime_checkable
class IsolationBackend(Protocol):
    def isolate(self, request: IsolationRequest) -> tuple[str, ...]:
        """Wrap ``request.base_cmd`` with this backend's isolation policy."""

    def describe(self) -> str:
        """Human-readable one-line summary for the startup log."""


# ── Bubblewrap command construction (migrated from process_launch) ──────────────


def build_bwrap_cmd(
    base_cmd: list[str],
    workdir: Path,
    extra_ro_paths: list[str] | None = None,
    ipc_socket_paths: list[str] | None = None,
    sandbox_profile: SandboxProfile | None = None,
    chdir: Path | None = None,
    joined_network_namespace: bool = False,
    resolver_file: Path | None = None,
    credential: NamespaceCredential = NamespaceCredential.ORDINARY,
    native_hardening: bool = False,
    file_bindings: tuple[NativeFilesystemBinding, ...] = (),
    file_denial_masks: tuple[NativeFilesystemDenialMask, ...] = (),
    cwd_descriptor: int | None = None,
) -> list[str]:
    """Build the bwrap wrapper command for the sandbox bootstrap subprocess."""
    workdir_str = str(workdir.resolve())
    chdir_str = (
        str(chdir)
        if cwd_descriptor is not None and chdir is not None
        else str(chdir.resolve())
        if chdir is not None
        else workdir_str
    )
    profile = sandbox_profile or SandboxProfile(profile_id="default")
    rw_bound = _mutable_bound_paths(profile)

    # The Host root comes first so the synthetic /proc, /dev and private tmpfs
    # that follow are not shadowed by it, and so every narrower profile mount
    # lands on top of it rather than under it.
    # Keep the launcher lifecycle and namespace setup explicit, matching the
    # Codex bwrap order. The command is never allowed to inherit the caller's
    # session, PID/IPC namespaces, or capabilities by accident.
    cmd = ["bwrap", "--new-session", *_resolve_host_root_mount(profile, file_bindings)]
    cmd.extend(_build_bwrap_base_mounts()[1:])
    cmd.extend(_resolve_tmp_mounts())
    # Like the private tmp, the private shared memory precedes every profile
    # grant, so a granted directory beneath it lands on top instead of being
    # hidden by it.
    cmd.extend(["--tmpfs", SHARED_MEMORY_DIRECTORY])
    cmd.extend(_resolve_process_home_mount(profile))
    cmd.extend(_resolve_profile_mounts(profile, file_bindings))
    cmd.extend(_resolve_scoped_mounts(profile))
    cmd.extend(_resolve_resolver_mount(resolver_file))
    if credential is NamespaceCredential.ORDINARY:
        cmd.append("--unshare-user")
    cmd.extend(("--unshare-pid", "--unshare-ipc"))
    cmd.extend(
        _resolve_network_namespace_flag(
            profile,
            joined_network_namespace=joined_network_namespace,
        )
    )
    cmd.append("--die-with-parent")
    if credential is NamespaceCredential.ORDINARY:
        cmd.extend(("--uid", str(ORDINARY_UID), "--gid", str(ORDINARY_UID)))
    cmd.extend(["--chdir", chdir_str])
    cmd.extend(
        _collect_extra_ro_bind_args(
            extra_ro_paths or [],
            rw_bound,
            host_tree_roots=_host_tree_roots(profile),
            hidden_roots=_hidden_roots(profile),
            bound_destinations=_bind_destinations(cmd),
        )
    )
    cmd.extend(_collect_ipc_socket_bind_args(ipc_socket_paths or []))
    cmd.extend(_resolve_excluded_mounts(profile))
    cmd.extend(_resolve_file_refusals(profile, file_bindings, file_denial_masks))
    # Re-assert the standard /dev nodes LAST so no profile/root bind above can
    # leave them shadowed and unopenable. This includes /dev/random and
    # /dev/urandom: C libraries may require real entropy during sandbox startup.
    cmd.extend(_reassert_standard_dev_nodes())
    cmd = _without_unreachable_optional_binds(cmd)
    capability_operation = (
        "--cap-drop" if credential is NamespaceCredential.ORDINARY else "--cap-add"
    )
    cmd.extend((capability_operation, "ALL"))
    if credential is NamespaceCredential.ELEVATED:
        # UID 0 remains available for package ownership and installation. It
        # must not bypass DAC refusal masks or remove their read-only mounts.
        # --cap-drop clears effective, permitted, inheritable, and ambient;
        # the setpriv prefix below clears the same bits from the bounding set.
        for capability in _ELEVATED_FORBIDDEN_CAPABILITIES:
            cmd.extend(("--cap-drop", capability))
    command = list(base_cmd)
    if native_hardening:
        # bwrap sets no_new_privs and loads this program immediately before it
        # execs the command; the launch site supplies a fresh descriptor.
        cmd.extend(("--seccomp", NATIVE_SECCOMP_PROGRAM_SLOT))
        if credential is NamespaceCredential.ELEVATED:
            command = [
                SETPRIV_PATH,
                "--bounding-set",
                ",".join(
                    "-" + capability.removeprefix("CAP_").lower()
                    for capability in _ELEVATED_FORBIDDEN_CAPABILITIES
                ),
                "--",
                *command,
            ]
    cmd.append("--")
    if cwd_descriptor is not None:
        cmd = _bind_held_working_directory(
            cmd, chdir=chdir_str, descriptor=cwd_descriptor
        )
    return [CONSTRUCTOR_PATH, BWRAP_COMMAND, credential.value, *cmd, *command]


# bwrap options this renderer emits, by argument count. A mount option names its
# destination last; the rest configure the process or modify a mount in place.
_BWRAP_BIND_MOUNTS = frozenset(
    {
        "--bind",
        "--bind-try",
        "--dev-bind",
        "--dev-bind-try",
        "--ro-bind",
        "--ro-bind-try",
        "--bind-fd",
        "--ro-bind-fd",
    }
)
_BWRAP_REPLACING_MOUNTS = {
    "--tmpfs": 1,
    "--proc": 1,
    "--dev": 1,
    "--dir": 1,
    "--mqueue": 1,
    "--symlink": 2,
    "--file": 2,
    "--bind-data": 2,
    "--ro-bind-data": 2,
}
_BWRAP_OTHER_OPTIONS = {
    "bwrap": 0,
    "--new-session": 0,
    "--die-with-parent": 0,
    "--unshare-user": 0,
    "--unshare-pid": 0,
    "--unshare-ipc": 0,
    "--unshare-net": 0,
    "--unshare-uts": 0,
    "--unshare-cgroup": 0,
    "--disable-userns": 0,
    "--": 0,
    "--remount-ro": 1,
    "--perms": 1,
    "--size": 1,
    "--uid": 1,
    "--gid": 1,
    "--chdir": 1,
    "--cap-add": 1,
    "--cap-drop": 1,
    "--seccomp": 1,
    "--chmod": 2,
    "--setenv": 2,
}


def _bind_destinations(cmd: list[str]) -> frozenset[str]:
    """The destinations the bind mounts rendered so far place in the sandbox."""

    destinations: set[str] = set()
    index = 0
    while index < len(cmd):
        option = cmd[index]
        if option in _BWRAP_BIND_MOUNTS:
            destinations.add(cmd[index + 2])
            width = 2
        elif option in _BWRAP_REPLACING_MOUNTS:
            width = _BWRAP_REPLACING_MOUNTS[option]
        elif option in _BWRAP_OTHER_OPTIONS:
            width = _BWRAP_OTHER_OPTIONS[option]
        else:
            raise ProcessIsolationUnavailable(f"Unrecognized bwrap option: {option}")
        index += width + 1
    return frozenset(destinations)


def _without_unreachable_optional_binds(cmd: list[str]) -> list[str]:
    """Leave out each optional read-only bind whose source the Task cannot reach.

    bwrap resolves a bind source as the Task's own identity: the Host's uid and
    groups, mapped into a user namespace that holds no capability over a file
    owned by any other account. A source under another account's private
    directory -- a root Host's PATH naming `/home/<user>/...` -- therefore fails
    with EACCES, and `--ro-bind-try` forgives only a missing source, so that one
    entry would stop the whole sandbox. The Task could not traverse to that
    path inside the sandbox either, so leaving the bind out removes nothing it
    could reach. A required bind keeps failing loudly.
    """

    kept: list[str] = []
    index = 0
    while index < len(cmd):
        option = cmd[index]
        if option in _BWRAP_BIND_MOUNTS:
            width = 2
        elif option in _BWRAP_REPLACING_MOUNTS:
            width = _BWRAP_REPLACING_MOUNTS[option]
        elif option in _BWRAP_OTHER_OPTIONS:
            width = _BWRAP_OTHER_OPTIONS[option]
        else:
            raise ProcessIsolationUnavailable(f"Unrecognized bwrap option: {option}")
        entry = cmd[index : index + width + 1]
        if option != "--ro-bind-try" or _task_reaches(entry[1]):
            kept.extend(entry)
        index += width + 1
    return kept


def _task_reaches(path: str) -> bool:
    """Whether the Host's uid and groups, with no capability, can resolve `path`.

    A non-root Host is that identity, so the kernel answers, ACLs included. A
    root Host's own DAC capabilities would answer yes to everything, so each
    directory on the way is judged by its mode for the Task's ids instead.
    """

    parent = os.path.dirname(path)
    if os.geteuid() != 0:
        return os.access(parent, os.X_OK)
    groups = {os.getegid(), *os.getgroups()}
    parts = Path(parent).parts
    for depth in range(1, len(parts) + 1):
        try:
            metadata = os.stat(os.path.join(*parts[:depth]))
        except FileNotFoundError:
            # A missing source is what `--ro-bind-try` already forgives.
            return True
        if metadata.st_uid == 0:
            search = stat.S_IXUSR
        elif metadata.st_gid in groups:
            search = stat.S_IXGRP
        else:
            search = stat.S_IXOTH
        if not metadata.st_mode & search:
            return False
    return True


def _bind_held_working_directory(
    cmd: list[str],
    *,
    chdir: str,
    descriptor: int,
) -> list[str]:
    """Bind the held working directory right after the mount that shows its path.

    That mount is the last bind whose destination is the working directory or
    one of its parents. The held directory takes its level and goes directly on
    top of it, so every later mount beneath the working directory -- refusals,
    holes and nested grants -- still lands on top, and a later read-only remount
    of a parent still covers it. bwrap verifies after mounting that the path
    shows the descriptor's own device and inode, so the command starts in the
    approved object by construction. The directory is then a mount point inside
    the sandbox: removing or renaming it reports EBUSY. A working directory last
    shown by a tmpfs, symlink or other replacing mount is not the held object
    and is refused.
    """

    working_directory = Path(chdir)
    provider: tuple[int, str] | None = None
    index = 0
    while index < len(cmd):
        option = cmd[index]
        if option in _BWRAP_BIND_MOUNTS:
            width = 2
            if working_directory.is_relative_to(cmd[index + 2]):
                provider = (index + 3, option)
        elif option in _BWRAP_REPLACING_MOUNTS:
            width = _BWRAP_REPLACING_MOUNTS[option]
            if working_directory.is_relative_to(cmd[index + width]):
                provider = (index + width + 1, option)
        elif option in _BWRAP_OTHER_OPTIONS:
            width = _BWRAP_OTHER_OPTIONS[option]
        else:
            raise ProcessIsolationUnavailable(
                f"Unrecognized bwrap option around a held working directory: {option}"
            )
        index += width + 1
    if provider is None or provider[1] not in _BWRAP_BIND_MOUNTS:
        raise ProcessIsolationUnavailable(
            "The held working directory is not shown by a bind mount"
        )
    position, option = provider
    bind = "--ro-bind-fd" if option.startswith("--ro-") else "--bind-fd"
    return [*cmd[:position], bind, descriptor_token(descriptor), chdir, *cmd[position:]]


def _build_bwrap_base_mounts() -> list[str]:
    return [
        "bwrap",
        "--ro-bind-try",
        "/usr",
        "/usr",
        "--ro-bind-try",
        "/lib",
        "/lib",
        "--ro-bind-try",
        "/lib64",
        "/lib64",
        "--ro-bind-try",
        "/lib32",
        "/lib32",
        "--ro-bind-try",
        "/bin",
        "/bin",
        "--ro-bind-try",
        "/sbin",
        "/sbin",
        "--ro-bind-try",
        "/opt",
        "/opt",
        "--ro-bind",
        "/etc",
        "/etc",
        "--proc",
        "/proc",
        "--dev",
        "/dev",
    ]


def _mutable_bound_paths(profile: SandboxProfile) -> list[str]:
    return [
        path
        for path in (*profile.file_write_roots, *profile.runtime_rw_paths)
        if path != SANDBOX_TEMPORARY_DIRECTORY
    ]


def _resolve_host_root_mount(
    profile: SandboxProfile,
    bindings: tuple[NativeFilesystemBinding, ...],
) -> list[str]:
    """Bind the Host root read-only when the effective profile grants it."""

    root_grants = [grant for grant in profile.file_grants if grant.path == _HOST_ROOT]
    if root_grants:
        grant = max(
            root_grants, key=lambda item: item.level is PermissionLevel.READ_WRITE
        )
        mounts = _render_held_binding(grant, bindings, level=grant.level)
        for hole in grant.excluded_ranges:
            mounts.extend(_render_held_binding(hole, bindings))
        return mounts
    if _HOST_ROOT not in profile.file_read_roots:
        return []
    if _HOST_ROOT in profile.file_write_roots:
        return ["--bind", _HOST_ROOT, _HOST_ROOT]
    return ["--ro-bind", _HOST_ROOT, _HOST_ROOT]


def _resolve_process_home_mount(profile: SandboxProfile) -> list[str]:
    """Present the assembled copy-on-write view at the Host home's own path.

    The source is the merged mount point in the Task's own mount namespace, and
    bwrap resolves bind sources against the namespace it was launched in, so a
    later profile bind of a real Host path under the home still reaches the real
    path rather than this view.
    """

    process_home = profile.process_home
    if process_home is None:
        return []
    return ["--bind", process_home.merged, process_home.host_home]


def _resolve_tmp_mounts() -> list[str]:
    """Render the mandatory private tmpfs in every bwrap profile."""
    return ["--tmpfs", _TMP_PATH]


def _resolve_profile_mounts(
    profile: SandboxProfile,
    bindings: tuple[NativeFilesystemBinding, ...],
) -> list[str]:
    mounts: list[str] = []
    rw_paths = set(profile.file_write_roots) | set(profile.runtime_rw_paths)
    ro_paths = {
        _read_root_bind_destination(path, profile)
        for path in (set(profile.file_read_roots) - rw_paths)
    } | set(profile.read_only_paths)
    positive: dict[str, SandboxFileGrant] = {}
    for grant in profile.file_grants:
        previous = positive.get(grant.path)
        if previous is None or grant.level is PermissionLevel.READ_WRITE:
            positive[grant.path] = grant
    rw_paths.update(
        grant.path
        for grant in positive.values()
        if grant.level is PermissionLevel.READ_WRITE
    )
    ro_paths.update(
        grant.path for grant in positive.values() if grant.level is PermissionLevel.READ
    )
    # Parents precede children, retaining runtime read-only mounts inside grants.
    excluded = {_HOST_ROOT, SANDBOX_TEMPORARY_DIRECTORY}
    for path, writable in _nested_order(rw_paths - excluded, ro_paths - excluded):
        grant = positive.get(path)
        if grant is not None:
            mode = PermissionLevel.READ_WRITE if writable else PermissionLevel.READ
            if any(Path(path).is_relative_to(root) for root in profile.read_only_paths):
                mode = PermissionLevel.READ
            mounts.extend(_render_held_binding(grant, bindings, level=mode))
            for hole in grant.excluded_ranges:
                mounts.extend(_render_held_binding(hole, bindings))
            continue
        flag = (
            "--bind"
            if writable
            else (
                "--ro-bind"
                if path in profile.protected_directory_paths
                else "--ro-bind-try"
            )
        )
        mounts.extend([flag, path, path])
    return mounts


def _render_held_binding(
    destination: SandboxFileRange,
    bindings: tuple[NativeFilesystemBinding, ...],
    *,
    level: PermissionLevel | None = None,
) -> list[str]:
    matches = [
        item
        for item in bindings
        if item.destination.path == destination.path
        and item.destination.extent is destination.extent
    ]
    if len(matches) != 1:
        raise ProcessIsolationUnavailable(
            "Filesystem range requires one held native binding"
        )
    binding = matches[0]
    if destination.extent is FilesystemObjectExtent.EXACT and stat.S_ISDIR(
        os.fstat(binding.source_fd).st_mode
    ):
        raise ProcessIsolationUnavailable(
            "An exact directory grant requires a metadata-only native boundary"
        )
    mode = binding.level if level is None else level
    if mode is PermissionLevel.READ_WRITE and binding.level is not mode:
        raise ProcessIsolationUnavailable(
            "Native binding does not carry write authority"
        )
    # bwrap mounts a -fd source, verifies the mounted inode against it and
    # closes it before exec, so the held source never reaches the command.
    return [
        "--bind-fd" if mode is PermissionLevel.READ_WRITE else "--ro-bind-fd",
        descriptor_token(binding.source_fd),
        destination.path,
    ]


def _read_root_bind_destination(path: str, profile: SandboxProfile) -> str:
    """Where a read root that is spelled through a symbolic link is bound.

    bwrap resolves a bind destination inside the namespace it is building, so
    a destination that the mounted Host tree already shows as an absolute
    symbolic link resolves outside that namespace and the bind fails. There
    the Host's own link already leads to the target, so the target is bound
    instead. Where no Host entry shows -- the Task-private home, the private
    tmpfs or a scoped root -- the spelling itself is bound, so it leads to the
    same bytes.
    """

    real = os.path.realpath(path)
    if real == path or not _shown_by_host_tree(path, profile):
        return path
    return real


def _shown_by_host_tree(path: str, profile: SandboxProfile) -> bool:
    replaced = (
        *_hidden_roots(profile),
        *(
            ()
            if profile.process_home is None or process_home_has_host_lower(profile)
            else (profile.process_home.host_home,)
        ),
    )
    return any(
        Path(path).is_relative_to(root) for root in _host_tree_roots(profile)
    ) and not any(Path(path).is_relative_to(root) for root in replaced)


def _resolve_excluded_mounts(profile: SandboxProfile) -> list[str]:
    """Hide each excluded root that exists under whatever bind reached it.

    Rendered after every bind, so no read or write root re-exposes it: a
    directory becomes an empty read-only tmpfs, a file becomes `/dev/null`.
    A root that does not exist has nothing to hide. A credential file the
    private home already presents as absent stays absent.
    """

    mounts: list[str] = []
    for path in sorted(
        set(profile.file_excluded_roots)
        | {
            _read_root_bind_destination(path, profile)
            for path in profile.file_excluded_roots
        }
    ):
        if private_home_hides_without_bind(profile, path) or _behind_a_home_link(
            profile, path
        ):
            continue
        if any(
            Path(path).is_relative_to(root) for root in profile.file_scoped_roots
        ) and not any(
            Path(path).is_relative_to(grant) for grant in profile.file_scoped_grants
        ):
            continue
        if _absent_in_private_home(profile, path):
            continue
        upper = (
            None
            if profile.process_home is None
            else task_upper_entry(profile.process_home, path)
        )
        directory = (
            os.path.isdir(path) if upper is None else stat.S_ISDIR(upper.st_mode)
        )
        if directory:
            mounts.extend(["--tmpfs", path, "--remount-ro", path])
        elif upper is not None or os.path.lexists(path):
            mounts.extend(["--ro-bind", os.devnull, path])
    return mounts


def _absent_in_private_home(profile: SandboxProfile, path: str) -> bool:
    """Whether the private home shows no Host credential file at this name.

    Its mask layer decides, not the Host now: a file the person makes later
    stays absent for as long as the view lives. What the Task itself put at
    such a name is its own.
    """

    home = profile.process_home
    if (
        home is None
        or not process_home_has_host_lower(profile)
        or path not in profile.file_excluded_files
        or not Path(path).is_relative_to(home.host_home)
    ):
        return False
    mask = credential_mask_entry(home, path)
    own = task_upper_entry(home, path)
    if mask is None:
        # No mask hides this name below, so the bind has to.
        return False
    return not stat.S_ISREG(mask.st_mode) or (
        own is not None and not stat.S_ISREG(own.st_mode)
    )


def _behind_a_home_link(profile: SandboxProfile, path: str) -> bool:
    """Whether a link in the private home stands above this spelling.

    bwrap cannot bind through it. The path it leads to is excluded and hidden
    under its own name.
    """

    home = profile.process_home
    if home is None or not Path(path).is_relative_to(home.host_home):
        return False
    return any(
        entry is not None and stat.S_ISLNK(entry.st_mode)
        for parent in Path(path).parents
        if parent != Path(home.host_home) and parent.is_relative_to(home.host_home)
        for entry in (task_upper_entry(home, str(parent)),)
    )


def _resolve_file_refusals(
    profile: SandboxProfile,
    bindings: tuple[NativeFilesystemBinding, ...],
    masks: tuple[NativeFilesystemDenialMask, ...],
) -> list[str]:
    mounts: list[str] = []
    for boundary in sorted(
        profile.file_refusals, key=lambda item: len(Path(item.path).parts)
    ):
        if any(
            outer.path != boundary.path
            and outer.refuses(boundary.path)
            and not any(
                boundary.contains(hole.path) or hole.contains(boundary.path)
                for hole in outer.excluded_ranges
            )
            for outer in profile.file_refusals
        ):
            continue
        # These checks only veto an unsafe namespace construction. They do not
        # classify a source or prove that a Host spelling is the Task's view.
        native_path = Path(boundary.path)
        if any(path.is_symlink() for path in (native_path, *native_path.parents)):
            raise ProcessIsolationUnavailable(
                "Filesystem refusal requires its resolved native target"
            )
        if boundary.extent is FilesystemObjectExtent.DIRECTORY:
            if not os.path.isdir(boundary.path):
                raise ProcessIsolationUnavailable(
                    "Directory refusal requires its existing native target"
                )
            # Search permission reaches independently sourced child mounts;
            # directory enumeration and mutation remain unavailable.
            mounts.extend(["--perms", "0111", "--tmpfs", boundary.path])
        else:
            if not os.path.isfile(boundary.path):
                raise ProcessIsolationUnavailable(
                    "Exact file refusal requires its existing native target"
                )
            matching_masks = tuple(
                mask
                for mask in masks
                if mask.destination.path == boundary.path
                and mask.destination.extent is boundary.extent
            )
            if len(matching_masks) != 1:
                raise ProcessIsolationUnavailable(
                    "File refusal requires one launch-owned denial mask"
                )
            mask = matching_masks[0]
            metadata = os.fstat(mask.source_fd)
            if not stat.S_ISREG(metadata.st_mode) or stat.S_IMODE(metadata.st_mode):
                raise ProcessIsolationUnavailable(
                    "File refusal requires an inaccessible regular denial mask"
                )
            # Bubblewrap 0.9 resolves --ro-bind and --ro-bind-fd with
            # realpath(/proc/self/fd/N). A deleted memfd has no name there, so
            # the lookup fails while the descriptor is still open. --ro-bind-data
            # copies that descriptor, and its default mode is 0600, which would
            # make the denial readable. --perms 000 keeps the copy inaccessible;
            # the readonly bind then rejects chmod, write, and unlink.
            mounts.extend(
                [
                    "--perms",
                    "000",
                    "--ro-bind-data",
                    descriptor_token(mask.source_fd),
                    boundary.path,
                ]
            )
        for hole in boundary.excluded_ranges:
            mounts.extend(_render_held_binding(hole, bindings))
        if boundary.extent is FilesystemObjectExtent.DIRECTORY:
            mounts.extend(["--remount-ro", boundary.path])
    return mounts


def _resolve_scoped_mounts(profile: SandboxProfile) -> list[str]:
    """Hide whole private trees, then expose only Host-derived capabilities."""
    mounts: list[str] = []
    for root in sorted(profile.file_scoped_roots):
        upper = (
            None
            if profile.process_home is None
            else task_upper_entry(profile.process_home, root)
        )
        if os.path.isdir(root) or (upper is not None and stat.S_ISDIR(upper.st_mode)):
            mounts.extend(["--tmpfs", root])
    writable = set(profile.file_write_roots) | set(profile.runtime_rw_paths)
    readonly = set(profile.read_only_paths)
    grant_writes: set[str] = set()
    grant_reads: set[str] = set()
    for grant in sorted(profile.file_scoped_grants):
        holding = [
            (root, allowed)
            for roots, allowed in ((writable, True), (readonly, False))
            for root in roots
            if Path(grant).is_relative_to(root)
        ]
        allowed_writes = (
            bool(holding)
            and max(
                holding, key=lambda entry: (len(Path(entry[0]).parts), not entry[1])
            )[1]
        )
        (grant_writes if allowed_writes else grant_reads).add(grant)
    nested_writes = {
        root
        for root in writable
        if any(Path(root).is_relative_to(grant) for grant in profile.file_scoped_grants)
    }
    nested_reads = {
        root
        for root in readonly
        if any(Path(root).is_relative_to(grant) for grant in profile.file_scoped_grants)
    }
    for path, allowed in _nested_order(
        grant_writes | nested_writes, grant_reads | nested_reads
    ):
        mounts.extend(["--bind" if allowed else "--ro-bind-try", path, path])
    for root in sorted(profile.file_scoped_roots):
        upper = (
            None
            if profile.process_home is None
            else task_upper_entry(profile.process_home, root)
        )
        if os.path.isdir(root) or (upper is not None and stat.S_ISDIR(upper.st_mode)):
            mounts.extend(["--remount-ro", root])
    return mounts


def _resolve_network_namespace_flag(
    profile: SandboxProfile,
    *,
    joined_network_namespace: bool,
) -> list[str]:
    """Deny host network only when the profile says network is off.

    ``--unshare-net`` gives the sandbox an empty netns so a raw socket cannot
    reach the host network. ``AF_UNIX`` IPC is a VFS object, not the AF_INET
    stack, so the syscall bus still crosses that boundary. A profile that
    permits network does not add the flag: a process that already entered a
    Task network namespace keeps it, and any other process uses the host
    network. A joined namespace belongs to the Host's controlled Task gateway:
    its admission still enforces network-off and explicit grants. Replacing
    that namespace would discard the gateway route, including approved traffic.
    full-access does not render this command.
    """

    if profile.network or joined_network_namespace:
        return []
    return ["--unshare-net"]


def _resolve_resolver_mount(resolver_file: Path | None) -> list[str]:
    """Present the Task's ephemeral resolver where the sandbox will read it.

    ``/etc/resolv.conf`` is frequently a symlink, and bwrap resolves a bind
    destination inside the namespace it is building, so binding the literal path
    fails whenever the link's target is not itself mounted. The already-resolved
    target is therefore the destination, and its parent is created first so the
    link still leads somewhere.
    """

    if resolver_file is None:
        return []
    destination = os.path.realpath(_RESOLVER_PATH)
    return [
        "--dir",
        os.path.dirname(destination),
        "--ro-bind",
        str(resolver_file),
        destination,
    ]


def _host_tree_roots(profile: SandboxProfile) -> list[str]:
    """Roots whose mount shows the Host's own entries, symbolic links included.

    A Host-backed COW lower preserves those entries. An explicitly empty
    private lower still replaces them, as `_shown_by_host_tree` accounts for.
    """

    shown = _HOST_ROOT in profile.file_read_roots or any(
        grant.path == _HOST_ROOT for grant in profile.file_grants
    )
    return [_HOST_ROOT] if shown else []


def _hidden_roots(profile: SandboxProfile) -> list[str]:
    """Roots a tmpfs replaces, so nothing of the Host tree shows beneath them."""

    return [SANDBOX_TEMPORARY_DIRECTORY, "/dev", *profile.file_scoped_roots]


def _collect_extra_ro_bind_args(
    extra_ro_paths: list[str],
    rw_bound: list[str],
    *,
    host_tree_roots: list[str],
    hidden_roots: list[str],
    bound_destinations: frozenset[str] = frozenset(),
) -> list[str]:
    binds: list[str] = []
    symlinks: list[str] = []
    seen_bind: set[str] = set()
    seen_symlink_dest: set[str] = set()
    symlink_roots: list[str] = []
    for path_value in extra_ro_paths:
        path_real = os.path.realpath(path_value)
        if _is_vendor_path(path_real):
            continue
        if _is_child_of_any(path_real, rw_bound):
            continue
        if _is_parent_of_any(path_real, rw_bound):
            continue
        if _is_child_of_any(path_value, symlink_roots):
            continue
        if path_real not in seen_bind:
            seen_bind.add(path_real)
            binds += ["--ro-bind-try", path_real, path_real]
        if path_value == path_real:
            continue
        if path_value in seen_symlink_dest:
            continue
        seen_symlink_dest.add(path_value)
        symlink_roots.append(path_value)
        # Bubblewrap before 0.8 refuses a --symlink where the entry already
        # exists, and a mounted Host tree already shows this spelling.
        if any(
            Path(path_value).is_relative_to(root) for root in host_tree_roots
        ) and not any(Path(path_value).is_relative_to(root) for root in hidden_roots):
            continue
        # A profile bind at this very spelling already shows the same bytes:
        # bwrap followed its link and made a directory there, so a --symlink
        # at that entry would be refused.
        if path_value in bound_destinations:
            continue
        symlinks += ["--symlink", path_real, path_value]
    return binds + symlinks


def _is_vendor_path(path_real: str) -> bool:
    return path_real.startswith(("/usr", "/lib", "/bin", "/sbin", "/opt", "/etc"))


def _is_child_of_any(path_real: str, rw_bound: list[str]) -> bool:
    return any(path_real == rw or path_real.startswith(rw + os.sep) for rw in rw_bound)


def _is_parent_of_any(path_real: str, rw_bound: list[str]) -> bool:
    return any(rw.startswith(path_real + os.sep) for rw in rw_bound)


def _collect_ipc_socket_bind_args(ipc_socket_paths: list[str]) -> list[str]:
    binds: list[str] = []
    for socket_path in ipc_socket_paths:
        if os.path.exists(socket_path):
            binds += ["--bind", socket_path, socket_path]
    return binds


# ── Backends ────────────────────────────────────────────────────────────────


class BwrapIsolation:
    """Linux/WSL isolation via bubblewrap."""

    def __init__(self, boundary: ResolvedProcessBoundary) -> None:
        if (
            boundary.kind is not ProcessBoundaryKind.BWRAP
            or boundary.executable is None
        ):
            raise ValueError("BwrapIsolation requires a resolved bwrap boundary")
        required_guarantees = {
            ProcessBoundaryGuarantee.FILESYSTEM_ISOLATION,
            ProcessBoundaryGuarantee.PRIVATE_TMP,
            ProcessBoundaryGuarantee.USER_NAMESPACE,
            ProcessBoundaryGuarantee.PID_NAMESPACE,
            ProcessBoundaryGuarantee.IPC_NAMESPACE,
            ProcessBoundaryGuarantee.NO_NEW_PRIVILEGES,
            ProcessBoundaryGuarantee.CAPABILITY_DROP,
            ProcessBoundaryGuarantee.NATIVE_SECCOMP,
        }
        if not required_guarantees.issubset(boundary.guarantees):
            raise ProcessIsolationUnavailable(
                "[sandbox] refusing to render a partial bwrap profile; "
                "the startup resolver must select managed-process mode"
            )
        self._boundary = boundary

    def describe(self) -> str:
        return self._boundary.describe()

    def isolate(self, request: IsolationRequest) -> tuple[str, ...]:
        _require_requested_guarantees(self._boundary, request)
        _require_guarantees(
            self._boundary,
            request,
            (ProcessBoundaryGuarantee.NETWORK_ISOLATION,),
        )
        cmd = build_bwrap_cmd(
            list(request.base_cmd),
            request.workdir,
            extra_ro_paths=list(request.extra_ro_paths),
            ipc_socket_paths=list(request.ipc_socket_paths),
            sandbox_profile=request.sandbox_profile,
            chdir=request.chdir,
            joined_network_namespace=request.joined_network_namespace,
            resolver_file=request.resolver_file,
            credential=request.credential,
            native_hardening=request.native_hardening,
            file_bindings=request.file_bindings,
            file_denial_masks=request.file_denial_masks,
            cwd_descriptor=request.cwd_descriptor,
        )
        cmd[3] = str(self._boundary.executable)
        return tuple(cmd)


def _refuse_unprovable_process_home(
    request: IsolationRequest,
    *,
    backend: str,
) -> None:
    """Refuse a copy-on-write Host home this backend cannot actually assemble.

    Degrading is not available: a writable Host home would mutate the user's own
    state and a different ``HOME`` would hide the authentication the profile
    exists to expose.
    """

    profile = request.sandbox_profile
    if profile is None or profile.process_home is None:
        return
    raise ProcessIsolationUnavailable(
        "[sandbox] isolation.py:_refuse_unprovable_process_home: this backend "
        "cannot prove a read-only Host home lower and an isolated writable "
        f"upper; backend={backend!r} runtime_identity={request.runtime_identity!r} "
        f"host_home={profile.process_home.host_home!r}; set "
        "security.host_execution.host_filesystem to runtime_minimal to run "
        "without a Host-CLI profile"
    )


class ManagedProcessIsolation:
    """Explicit degraded boundary retaining managed subprocess lifecycle.

    This backend renders no OS-level path rule of its own: `isolate()` returns
    `request.base_cmd` unchanged, because there is no exec wrapper equivalent
    to bwrap or Seatbelt for this platform state. File confinement on this
    lane is the Python-interpreter checker only. The spawned process does not
    apply a Landlock ruleset.
    """

    def __init__(self, boundary: ResolvedProcessBoundary) -> None:
        if boundary.kind is not ProcessBoundaryKind.MANAGED_PROCESS:
            raise ValueError(
                "ManagedProcessIsolation requires managed-process boundary"
            )
        self._boundary = boundary

    def describe(self) -> str:
        return self._boundary.describe()

    def isolate(self, request: IsolationRequest) -> tuple[str, ...]:
        _require_requested_guarantees(self._boundary, request)
        _refuse_unprovable_process_home(request, backend="managed_process")
        return request.base_cmd


class SeatbeltIsolation:
    """Darwin isolation via sandbox-exec and a generated Seatbelt profile."""

    def __init__(self, boundary: ResolvedProcessBoundary) -> None:
        if (
            boundary.kind is not ProcessBoundaryKind.SEATBELT
            or boundary.executable is None
        ):
            raise ValueError("SeatbeltIsolation requires a resolved seatbelt boundary")
        required_guarantees = {
            ProcessBoundaryGuarantee.FILESYSTEM_ISOLATION,
            ProcessBoundaryGuarantee.SYSCALL_RESTRICTIONS,
        }
        if not required_guarantees.issubset(boundary.guarantees):
            raise ProcessIsolationUnavailable(
                "[sandbox] refusing to render a partial Seatbelt profile; "
                "location=SeatbeltIsolation.__init__; "
                f"reason=missing guarantees {sorted(required_guarantees - set(boundary.guarantees))!r}; "
                f"context={{'backend': {boundary.kind.value!r}}}"
            )
        self._boundary = boundary

    def describe(self) -> str:
        return self._boundary.describe()

    def isolate(self, request: IsolationRequest) -> tuple[str, ...]:
        _require_requested_guarantees(self._boundary, request)
        _require_guarantees(
            self._boundary,
            request,
            (ProcessBoundaryGuarantee.NETWORK_ISOLATION,),
        )
        _refuse_unprovable_process_home(request, backend="seatbelt")
        return (
            str(self._boundary.executable),
            "-p",
            _render_seatbelt_profile(request),
            *request.base_cmd,
        )


def _seatbelt_spellings(paths: Iterable[str]) -> set[str]:
    """Both names a path can be reached by, because a rule matches only one.

    Measured on macOS: granting a symlinked prefix alone is refused, granting
    only its target is refused when the caller spells the symlinked form, and
    granting both admits either. A virtualenv's `bin/python` is a link into a
    package manager's versionless prefix, and it has to be spelled that way --
    executing the resolved interpreter instead would leave `pyvenv.cfg` unread
    and the environment inert -- so both spellings are what the rule set carries.

    Both name one file, so admitting both widens nothing.
    """
    spellings: set[str] = set()
    for value in paths:
        spellings.add(os.path.abspath(value))
        spellings.add(os.path.realpath(value))
    return spellings


def _seatbelt_symlink_spellings(path: str, facts: FilesystemFacts) -> set[str]:
    """Return the path and every spelling in its symlink chain.

    ``realpath`` skips an intermediate package-manager alias. Seatbelt matches
    the path spelling used during ``execvp`` as well as the resolved target, so
    that alias has to remain visible when constructing the process-exec scope.
    A task venv is itself commonly a directory symlink, so expand symlinks in
    every parent as well as the final interpreter entry. Each expansion keeps
    the interpreter basename, producing the complete spelling whose install
    root must be admitted.
    """
    pending = [Path(os.path.abspath(path))]
    spellings: set[str] = set()
    visited: set[Path] = set()
    while pending:
        current = pending.pop()
        if current in visited:
            continue
        visited.add(current)
        current_text = os.path.abspath(current)
        spellings.add(current_text)
        spellings.add(str(facts.resolved(current_text)))
        for ancestor in (current, *current.parents):
            if not facts.is_symlink(ancestor):
                continue
            target = facts.readlink(ancestor)
            if not target.is_absolute():
                target = ancestor.parent / target
            suffix = current.relative_to(ancestor)
            pending.append(target / suffix)
    return spellings


def _seatbelt_process_exec_rule(
    request: IsolationRequest,
    profile: SandboxProfile,
) -> str:
    """What this Task may execute, which is not the same as what it may read.

    `ProcessMode.DENY` means agent code cannot start a program outside the typed
    `shell.spawn` kernel op, and the Linux filter delivers that by refusing
    `execve` outright. The launch profile cannot simply refuse it here: the
    sandbox child is exec'd into under this very profile, so a blanket denial
    would stop the Task from existing.

    macOS scopes the operation instead. Naming the interpreter's own tree admits
    the one exec the launch needs and refuses every other program, which is what
    `subprocess.run('/bin/echo')` was reaching. A second in-process narrowing
    would have been the closer analogue of seccomp, but macOS refuses
    `sandbox_init` to an already-sandboxed process -- measured, `Operation not
    permitted` -- so the decision has to be made here, where it is still
    expressible.
    """
    if profile.process_mode is ProcessMode.ALLOW:
        return "(allow process-exec)"
    # Both spellings of the interpreter's own home, and nothing else -- the read
    # roots are libraries, and readable is not executable. A venv's `bin/python`
    # is a symlink to an interpreter living elsewhere and exec resolves it, so
    # naming only the venv admits a path the kernel never sees; naming only the
    # binary refuses the launch, because that `bin/python` is a trampoline that
    # spawns the real interpreter.
    interpreter = request.base_cmd[0]
    launchable = {
        os.path.dirname(os.path.dirname(spelling))
        for spelling in _seatbelt_symlink_spellings(interpreter, FilesystemFacts())
    }
    scoped = " ".join(f"(subpath {_sbpl_string(path)})" for path in sorted(launchable))
    return f"(allow process-exec {scoped})"


def interpreter_install_roots(path: str, facts: FilesystemFacts) -> set[str]:
    """Return the install root of every spelling of an interpreter's symlink chain.

    The one statement of what a Task reads to run its interpreter, used for the
    process launched (`base_cmd`) and for the Task environment's interpreter
    every Task process may run. The interpreter may point through a package
    manager's versionless alias. That alias is itself a symlink, but its
    directory entry must still be readable before Seatbelt can follow the link
    to the versioned install.
    """
    if not facts.is_symlink(path):
        return set()
    roots: set[str] = set()
    for spelling in _seatbelt_symlink_spellings(path, facts):
        root = Path(os.path.dirname(os.path.dirname(spelling)))
        if facts.is_dir(root):
            roots.add(str(root))
    return roots


def _seatbelt_ancestors(paths: Iterable[str]) -> set[str]:
    """Every directory path resolution walks through on the way to a grant.

    A `subpath` rule admits what is under it, not the walk that reaches it:
    `realpath` lstats each element in turn, and one unreadable element refuses
    the whole call. The root already had a rule for this reason -- without it
    even `/usr/bin/true` aborts -- but the same argument applies to every
    element between the root and the grant, which is why a Python whose home
    sat under an ungranted `/opt` refused to start while the directory holding
    it was granted in full.
    """
    ancestors: set[str] = set()
    for value in paths:
        for ancestor in Path(value).parents:
            ancestors.add(str(ancestor))
    return ancestors


def _seatbelt_movable_ancestors(
    read_only_roots: set[str],
    write_roots: set[str],
) -> set[str]:
    """Every directory above a read-only root that a write root lets a Task rename.

    A rule matches the path a call names, so renaming a directory that holds a
    read-only root into a writable place would reach the same files under a
    writable name -- measured, it wrote through. Denying a directory's own path
    refuses that rename and chmod while writes inside the directory stay
    governed by their own rules.
    """
    movable: set[str] = set()
    for root in read_only_roots:
        for ancestor in Path(root).parents:
            ancestor_text = str(ancestor)
            if any(
                grant == "/"
                or ancestor_text == grant
                or ancestor_text.startswith(grant + "/")
                for grant in write_roots
            ):
                movable.add(ancestor_text)
    return movable


# The whole of the Task network environment on a platform with no network
# namespace. Measured against this baseline on darwin 25.5.0: `network-bind`
# alone lets `bind` pass and `listen` fail with `Operation not permitted`;
# `network-inbound` completes the listener; `network-outbound` reaches the
# loopback on both families while `1.1.1.1:443` stays denied. `localhost` is a
# distinct address class in the profile language and is *not* covered by the
# `*:*` wildcard, so admitting it opens nothing external. A connect needs
# `network-bind` too, because it binds a local port implicitly.
#
# The language has no subtraction — a `deny` after an `allow` collapses the
# whole allow — so this admits every loopback service on the machine, including
# this runtime's own HTTP planes. That is the residual exposure such a platform
# accepts, and it is why it never reports ISOLATED_TASK_NETWORK.
_SEATBELT_TASK_NETWORK_ENVIRONMENT = (
    '(allow network-bind (local ip "localhost:*"))',
    '(allow network-inbound (local ip "localhost:*"))',
    '(allow network-outbound (remote ip "localhost:*"))',
    # `localhost` has to be a name before it can be an address class a command
    # writes: measured here, `getaddrinfo("localhost")` answers with both
    # families off this file alone and fails with EAI_NONAME without it, while
    # an external name stays unresolvable either way because the resolver
    # service is not looked up. Without it `curl http://localhost:PORT` fails
    # to resolve while a literal address works, which would make the meaning of
    # `localhost` depend on how a command spelled it.
    '(allow file-read* (literal "/private/etc/hosts"))',
)


def _seatbelt_task_network_rules(request: IsolationRequest) -> tuple[str, ...]:
    if not request.task_network_environment:
        return ()
    return _SEATBELT_TASK_NETWORK_ENVIRONMENT


def _seatbelt_network_rules(request: IsolationRequest) -> tuple[str, ...]:
    """Allow host network only when the profile says so.

    Seatbelt starts from ``(deny default)``. A confined profile with network
    off adds no network allow, so a raw socket cannot leave. Unix sockets for
    the syscall bus are a later rule. A profile that does not set ``network``
    keeps the denial the capability probe proves.

    A Shell whose HTTP is mediated by the session's egress proxy still reaches
    that proxy with network off: it is where an endpoint is asked for. Only
    connecting to its exact loopback port is admitted -- no bind, no listener
    and no other port -- so every destination still leaves through the proxy's
    authority. Measured on darwin 25.6.0, a connect needs no `network-bind`.
    """

    profile = request.sandbox_profile
    if profile is None or not profile.network:
        port = request.http_egress_proxy_port
        if port is None:
            return ()
        return (f'(allow network-outbound (remote ip "localhost:{port}"))',)
    return (
        "(allow network-outbound)",
        "(allow network-inbound)",
        "(allow network-bind)",
        *_seatbelt_task_network_rules(request),
    )


# File metadata and FIFO operations admitted by Seatbelt's `(allow file-read* ...)`
# and `(allow file-write* ...)` rules on writable roots in `_render_seatbelt_profile`.
# Shared with `syscall_refusal` so an ordinary EPERM on an unowned file never
# blames the Seatbelt profile for a call it admits.
SEATBELT_ADMITTED_SYSCALLS: Final[tuple[str, ...]] = (
    "chmod",
    "fchmod",
    "fchmodat",
    "fchmodat2",
    "utimensat",
    "utimes",
    "utime",
    "futimesat",
    "listxattr",
    "llistxattr",
    "flistxattr",
    "getxattr",
    "lgetxattr",
    "fgetxattr",
    "setxattr",
    "lsetxattr",
    "fsetxattr",
    "removexattr",
    "lremovexattr",
    "fremovexattr",
)
SEATBELT_ADMITTED_OPERATIONS: Final[frozenset[str]] = frozenset({"os.mkfifo"})


def _render_seatbelt_profile(
    request: IsolationRequest,
) -> str:
    profile = request.sandbox_profile or SandboxProfile(profile_id="default")
    lines = [
        "(version 1)",
        "(deny default)",
        _seatbelt_process_exec_rule(request, profile),
        *(
            ("(allow process-fork)",)
            if profile.process_mode is ProcessMode.ALLOW
            else ()
        ),
        *_SEATBELT_GENERIC_RUNTIME_BASELINE,
        *_SEATBELT_PERDURA_RUNTIME_BASELINE,
        *_SEATBELT_SYSTEM_SOFTWARE,
        *_seatbelt_network_rules(request),
    ]
    write_roots = _seatbelt_spellings(
        (
            *profile.file_write_roots,
            *profile.runtime_rw_paths,
        )
    )
    interpreter_roots = interpreter_install_roots(
        request.base_cmd[0], FilesystemFacts()
    )
    read_roots = (
        _seatbelt_spellings(
            (
                *profile.file_read_roots,
                *profile.read_only_paths,
                *request.extra_ro_paths,
            )
        )
        - write_roots
    )
    read_roots.update(interpreter_roots)
    ipc_sockets = _seatbelt_spellings(request.ipc_socket_paths)
    # The interpreter is granted process-exec separately from file-read. Its
    # venv path is commonly a symlink into a package-manager runtime, so
    # realpath must still be able to walk both spellings before Seatbelt can
    # apply the exec rule.
    interpreter_paths = _seatbelt_spellings((request.base_cmd[0],))
    # The walk that reaches a grant, not the grant itself: every element between
    # the root and a granted path has to be readable for `realpath` to arrive.
    traversed = (
        _seatbelt_ancestors(
            (
                *read_roots,
                *write_roots,
                *ipc_sockets,
                *interpreter_paths,
                *(grant.path for grant in profile.file_grants),
            )
        )
        - read_roots
        - write_roots
    )
    for path in sorted(traversed):
        # `literal`, so only the directory entry itself -- nothing under it
        # becomes readable. `file-read-metadata` is not enough: CPython's import
        # machinery lists each `sys.path` element and its parents to build its
        # directory cache, which is `readdir`, not `lstat`.
        lines.append(f"(allow file-read* (literal {_sbpl_string(path)}))")
    for path in sorted(read_roots):
        lines.append(f"(allow file-read* (subpath {_sbpl_string(path)}))")
    for path in sorted(write_roots):
        lines.append(f"(allow file-read* (subpath {_sbpl_string(path)}))")
    for path in sorted(ipc_sockets):
        literal_path = _sbpl_string(path)
        lines.append(f"(allow file-read* (literal {literal_path}))")
        lines.append(f"(allow file-write* (literal {literal_path}))")
    for path in sorted(ipc_sockets):
        lines.append(
            "(allow network-outbound "
            f"(remote unix-socket (literal {_sbpl_string(path)})))"
        )
    # The last matching rule decides, so writes are rendered parents first: a
    # read-only runtime path stays unwritable inside the write root that
    # contains it, and a write root inside that read-only path stays writable.
    read_only_roots = _seatbelt_spellings(profile.read_only_paths)
    for grant in profile.file_grants:
        selector = _seatbelt_file_range(grant)
        if grant.excluded_ranges:
            holes = " ".join(
                _seatbelt_file_range(item) for item in grant.excluded_ranges
            )
            selector = f"(require-all {selector} (require-not (require-any {holes})))"
        if grant.extent is FilesystemObjectExtent.EXACT:
            lines.append(f"(allow file-read-metadata {selector})")
            selector = f"(require-all {selector} (require-not (vnode-type DIRECTORY)))"
        lines.append(f"(allow file-read* {selector})")
        if grant.level is PermissionLevel.READ_WRITE:
            protected = " ".join(
                f"(subpath {_sbpl_string(path)})" for path in sorted(read_only_roots)
            )
            if protected:
                selector = (
                    f"(require-all {selector} (require-not (require-any {protected})))"
                )
            lines.append(f"(allow file-write* {selector})")
    for path, writable in _nested_order(write_roots, read_only_roots):
        verdict = "allow" if writable else "deny"
        lines.append(f"({verdict} file-write* (subpath {_sbpl_string(path)}))")
    movable_write_roots = write_roots | {
        grant.path
        for grant in profile.file_grants
        if grant.level is PermissionLevel.READ_WRITE
    }
    for path in sorted(
        _seatbelt_movable_ancestors(read_only_roots, movable_write_roots)
    ):
        lines.append(f"(deny file-write* (literal {_sbpl_string(path)}))")
    lines.extend(_seatbelt_scoped_rules(profile))
    lines.extend(_seatbelt_excluded_rules(profile))
    lines.extend(_seatbelt_file_refusals(profile))
    return "\n".join(lines) + "\n"


def _seatbelt_file_refusals(profile: SandboxProfile) -> list[str]:
    rules: list[str] = []
    for boundary in profile.file_refusals:
        selector = _seatbelt_file_range(boundary)
        if boundary.excluded_ranges:
            holes = " ".join(
                _seatbelt_file_range(item) for item in boundary.excluded_ranges
            )
            selector = f"(require-all {selector} (require-not (require-any {holes})))"
        rules.append(f"(deny file-read* file-write* {selector})")
    writable = _seatbelt_spellings(
        (
            *profile.file_write_roots,
            *profile.runtime_rw_paths,
            *(
                grant.path
                for grant in profile.file_grants
                if grant.level is PermissionLevel.READ_WRITE
            ),
        )
    )
    rules.extend(
        f"(deny file-write* (literal {_sbpl_string(path)}))"
        for path in sorted(
            _seatbelt_movable_ancestors(
                {boundary.path for boundary in profile.file_refusals}, writable
            )
        )
    )
    return rules


def _seatbelt_file_range(boundary: SandboxFileRange) -> str:
    kind = "literal" if boundary.extent is FilesystemObjectExtent.EXACT else "subpath"
    return f"({kind} {_sbpl_string(boundary.path)})"


def _seatbelt_excluded_rules(profile: SandboxProfile) -> list[str]:
    """What no grant reaches, rendered after every grant so the denial holds.

    The last matching rule decides, so a read root of `/` -- or an approved
    directory that holds a keychain -- cannot re-admit a path denied here.
    """
    excluded = sorted(
        {
            *_SEATBELT_SYSTEM_CARVE_OUTS,
            *_seatbelt_spellings(profile.file_excluded_roots),
        }
    )
    return [
        *(
            f"(deny file-read* file-write* (subpath {_sbpl_string(path)}))"
            for path in excluded
        ),
        # An absent credential file stays absent to a program that looks for it.
        *(
            f"(allow file-read-metadata (literal {_sbpl_string(path)}))"
            for path in sorted(_seatbelt_spellings(profile.file_excluded_files))
        ),
        *_SEATBELT_SYSTEM_CARVE_OUT_EXCEPTIONS,
    ]


def _seatbelt_scoped_rules(profile: SandboxProfile) -> list[str]:
    grants = _seatbelt_spellings(profile.file_scoped_grants)
    rules: list[str] = []
    for root in sorted(_seatbelt_spellings(profile.file_scoped_roots)):
        nested_grants = sorted(
            grant for grant in grants if grant.startswith(root + "/")
        )
        scope = f"(subpath {_sbpl_string(root)})"
        if nested_grants:
            exceptions = " ".join(
                f"(subpath {_sbpl_string(grant)})" for grant in nested_grants
            )
            scope = f"(require-all {scope} (require-not (require-any {exceptions})))"
        rules.append(f"(deny file-read* file-write* {scope})")
    scoped_roots = _seatbelt_spellings(profile.file_scoped_roots)
    rules.extend(
        f"(allow file-read-metadata (literal {_sbpl_string(path)}))"
        for path in sorted(_seatbelt_ancestors(grants) - grants)
        if any(Path(path).is_relative_to(root) for root in scoped_roots)
    )
    roots = _seatbelt_spellings(
        (*profile.file_scoped_roots, *profile.file_excluded_roots)
    )
    writable = _seatbelt_spellings(
        (
            *profile.file_write_roots,
            *profile.runtime_rw_paths,
            *(
                grant.path
                for grant in profile.file_grants
                if grant.level is PermissionLevel.READ_WRITE
            ),
        )
    )
    rules.extend(
        f"(deny file-write* (literal {_sbpl_string(path)}))"
        for path in sorted(_seatbelt_movable_ancestors(roots, writable))
    )
    return rules


def _nested_order(
    writable: set[str],
    read_only: set[str],
) -> list[tuple[str, bool]]:
    """Every root once, each after every root that contains it.

    A root that is both writable and read-only is read-only: it sorts after
    its own write grant.
    """

    return sorted(
        (
            *((path, True) for path in writable),
            *((path, False) for path in read_only),
        ),
        key=lambda item: (Path(item[0]).parts, not item[1]),
    )


def _require_requested_guarantees(
    boundary: ResolvedProcessBoundary,
    request: IsolationRequest,
) -> None:
    _require_guarantees(boundary, request, request.required_guarantees)


def _require_guarantees(
    boundary: ResolvedProcessBoundary,
    request: IsolationRequest,
    required_guarantees: tuple[ProcessBoundaryGuarantee, ...],
) -> None:
    missing = tuple(
        guarantee
        for guarantee in required_guarantees
        if guarantee not in boundary.guarantees
    )
    if not missing:
        return
    degradation = boundary.degradation
    degradation_detail = (
        "none"
        if degradation is None
        else f"{degradation.code.value}: {degradation.detail}"
    )
    missing_values = tuple(guarantee.value for guarantee in missing)
    resolved_values = tuple(guarantee.value for guarantee in boundary.guarantees)
    raise ProcessIsolationUnavailable(
        "[sandbox] isolation.py:_require_requested_guarantees: required process "
        "boundary guarantee is unavailable; "
        f"backend={boundary.kind.value!r} missing={missing_values!r} "
        f"resolved={resolved_values!r} degradation={degradation_detail!r} "
        f"runtime_identity={request.runtime_identity!r}"
    )


def _sbpl_string(value: str) -> str:
    """Encode one filesystem value as a quoted SBPL string literal."""
    return json.dumps(value, ensure_ascii=False)


def select_isolation_backend(
    boundary: ResolvedProcessBoundary,
) -> IsolationBackend:
    """Select the renderer for the immutable startup resolution."""
    if boundary.kind is ProcessBoundaryKind.BWRAP:
        return BwrapIsolation(boundary)
    if boundary.kind is ProcessBoundaryKind.SEATBELT:
        return SeatbeltIsolation(boundary)
    return ManagedProcessIsolation(boundary)
