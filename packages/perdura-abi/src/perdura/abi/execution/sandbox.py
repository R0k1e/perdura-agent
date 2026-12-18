"""Sandbox-boundary Protocol contracts (the sandbox ABI).

Defines the structural Protocols for the sandbox boundary: subprocess surface,
ZMQ hub, and execution context. These are cross-boundary contracts: the kernel
depends on them, and the concrete sandbox adapter under
``perdura.infra.runtime.sandbox`` implements them.

Interfaces:
  IZmqHub          -- ZMQ communication hub surface injected into SandboxProcess
  ISandboxCtx      -- sandbox execution context injected into Tool.setup()
"""

from __future__ import annotations

import os
import posixpath
import stat
from collections.abc import Callable
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.execution.file_write_capture import CapturedFileWrite
from perdura.abi.execution.namespace import ITaskExecutionNamespace
from perdura.abi.execution.python_value import HandleResultRef, PythonValueTransfer
from perdura.abi.execution.syscall import SandboxSyscallReply, SandboxSyscallRequest
from perdura.abi.plugin.capability import (
    AccessScope,
)
from perdura.abi.plugin.permission import FilesystemObjectExtent, PermissionLevel
from perdura.abi.tool.specification import ToolSpec
from perdura.primitive.identities import (
    ContextId,
    OccurredAt,
    RunId,
    StepId,
)
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

if TYPE_CHECKING:
    from perdura.abi.tool.documentation_snapshot import ToolDocsSnapshot
    from perdura.abi.tool.handle import BaseHandle


class OnSyscallCallback(Protocol):
    """Dispatch one durable sandbox operation."""

    async def __call__(
        self,
        request: SandboxSyscallRequest,
    ) -> SandboxSyscallReply: ...

    async def record_resolved_writes(
        self,
        *,
        step_id: StepId,
        deadline_at: OccurredAt | None,
        writes: tuple[CapturedFileWrite, ...],
    ) -> None:
        """Land already-resolved write-capture entries carried on this message.

        `SandboxProcess` holds no other channel into the kernel, so a write
        the sandbox has already fully resolved -- and chooses to surface early
        on a message the Step is already sending, rather than wait for the
        once-per-Step flush -- needs a capability here to be landed durably.
        `writes` is always already-resolved; a still-pending entry is never
        passed here. Implementations reuse whatever machinery the ordinary
        once-per-Step path already uses to land a captured write in the
        Operation authority, so a write carried here and the same write later
        finalized through that ordinary path are the same recorded fact, not
        two. A no-op implementation (never called with a non-empty `writes`,
        or one that simply returns) is a fully conforming implementor that
        opts out of the early-carry optimization and loses nothing: every such
        write still lands with the Step's `exec_result`.
        """


class SyscallHandlerStepAbort(Exception):
    """One resolved operation whose handler requires the Step to end.

    The operation reached its terminal fact and ``reply`` is that fact's answer.
    The boundary must deliver ``reply`` unchanged — a repeated matching
    operation answers from the same recorded fact — and only then end the Step.
    """

    def __init__(self, message: str, *, reply: SandboxSyscallReply) -> None:
        super().__init__(message)
        self.reply = reply


class AuthorizationWaitSuspended(BaseException):
    """Host stop left a live authorization wait without a decision.

    This is not a grant and not a structural refusal. It is a ``BaseException``
    so handlers that record ``Exception`` leave the operation where it is. A
    closed Context, a changed goal, or a caller that is no longer live still
    raises ``PermissionUnavailableError``. The boundary must not deliver a
    result: a reply would finish the call, and returning normally would grant it.
    """


# Type-boundary rationale: syscall reply values cross the process boundary and are owned by the
# registered resource driver rather than this ABI package.
type SandboxBoundaryValue = Any


class ProcessMode(StrEnum):
    """Whether an external execution profile permits subprocess creation."""

    DENY = "deny"
    ALLOW = "allow"


def _native_view_path(path: str) -> str:
    if not path.startswith("/") or "\x00" in path:
        raise ValueError("Filesystem boundary requires an absolute native-view path")
    return posixpath.normpath("/" + path.lstrip("/"))


class SandboxFileRange(BaseModel):
    """A compiled native-view range, without permission or source inference."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    path: str
    extent: FilesystemObjectExtent

    @field_validator("path")
    @classmethod
    def _canonical_native_path(cls, value: str) -> str:
        if _native_view_path(value) != value:
            raise ValueError("Filesystem boundary path must be lexically canonical")
        return value

    def contains(self, path: str) -> bool:
        target = _native_view_path(path)
        return target == self.path or (
            self.extent is FilesystemObjectExtent.DIRECTORY
            and target.startswith(self.path.rstrip("/") + "/")
        )


class SandboxFileGrant(SandboxFileRange):
    """A positive compiled range retaining exact-object coverage."""

    level: PermissionLevel
    excluded_ranges: tuple[SandboxFileRange, ...] = ()

    @model_validator(mode="after")
    def _contained_exclusions(self) -> SandboxFileGrant:
        if self.excluded_ranges and self.extent is FilesystemObjectExtent.EXACT:
            raise ValueError("An exact file grant has no descendant ranges")
        if any(
            item.path == self.path or not self.contains(item.path)
            for item in self.excluded_ranges
        ):
            raise ValueError("Grant exclusions must be proper contained ranges")
        return self

    def covers(self, path: str) -> bool:
        return self.contains(path) and not any(
            item.contains(path) for item in self.excluded_ranges
        )

    @field_validator("level")
    @classmethod
    def _positive_level(cls, value: PermissionLevel) -> PermissionLevel:
        if value is PermissionLevel.NONE:
            raise ValueError("A filesystem grant requires a positive permission level")
        return value


class SandboxFileBoundary(SandboxFileRange):
    """A refusal clipped only by the compiler's distinct-source binding ranges."""

    excluded_ranges: tuple[SandboxFileRange, ...] = ()

    @model_validator(mode="after")
    def _contained_exclusions(self) -> SandboxFileBoundary:
        if self.excluded_ranges and self.extent is FilesystemObjectExtent.EXACT:
            raise ValueError("An exact file refusal has no descendant ranges")
        if any(
            item.path == self.path or not self.contains(item.path)
            for item in self.excluded_ranges
        ):
            raise ValueError("Refusal exclusions must be proper contained ranges")
        return self

    def refuses(self, path: str) -> bool:
        return self.contains(path) and not any(
            item.contains(path) for item in self.excluded_ranges
        )


class SandboxProfile(BaseModel):
    """The file and process authority one sandboxed process runs under.

    ``runtime_ro_paths`` are readable and never writable, even inside a write
    root: no write within one, and no write to a directory above one, since
    renaming that directory would give the same files a writable path. A write
    root nested inside one stays writable: the most specific root decides.
    Every boundary that renders a profile enforces it.

    ``file_excluded_roots`` are reached by no file operation, even inside a
    read or write root that holds them: a credential store an approved
    directory would otherwise expose is one. Every boundary that renders a
    profile refuses them too.

    ``file_scoped_roots`` are private by default, including future children.
    Only ``file_scoped_grants`` derived by the Host expose paths inside them;
    ordinary File permissions never override this rule or hard exclusions.

    ``file_refusals`` carry already-resolved native-view geometry. Scoped
    grants never override them; only compiler-supplied distinct-source ranges
    clip an enclosing refusal.

    ``network`` is whether a raw socket may reach the host network. The
    default denies it, so a profile that does not state a lineage keeps the
    empty network namespace the capability probe proves. The run compiler
    sets it from the lineage, whose default is allowed. A confined profile
    with this false is rendered as a seatbelt denial and, without an already
    joined Host-controlled Task gateway, bwrap ``--unshare-net``. A joined
    controlled namespace is retained so its admission can enforce the switch
    and applicable grants. full-access does not render an OS profile.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    profile_id: str
    version: int = 0
    file_read_roots: tuple[str, ...] = ()
    file_write_roots: tuple[str, ...] = ()
    file_protected_write_roots: tuple[str, ...] = ()
    file_refusals: tuple[SandboxFileBoundary, ...] = ()
    file_grants: tuple[SandboxFileGrant, ...] = ()
    process_mode: ProcessMode = ProcessMode.DENY
    network: bool = False
    runtime_ro_paths: tuple[str, ...] = ()
    protected_directory_paths: tuple[str, ...] = ()
    runtime_rw_paths: tuple[str, ...] = ()
    file_excluded_roots: tuple[str, ...] = ()
    file_scoped_roots: tuple[str, ...] = ()
    file_scoped_grants: tuple[str, ...] = ()
    shared_memory_namespace: str | None = Field(
        default=None, pattern=r"^[A-Za-z0-9_-]{22}$"
    )
    process_home: SandboxProcessHome | None = None

    @property
    def read_only_paths(self) -> tuple[str, ...]:
        """All runtime read-only roots, independent of their bind discipline."""
        return (*self.runtime_ro_paths, *self.protected_directory_paths)


class SandboxProcessHome(BaseModel):
    """One Task's private home directory, presented at the Host home's path.

    ``lower`` is the read-only Host home. The process profile masks protected
    and scoped sources after presenting it. ``upper`` and ``work`` are Task-private, so two
    Tasks never share a layer and a Task's writes survive a workspace unmount.
    ``merged`` is the volatile mount point the view is assembled at; the
    process sees it at ``host_home``, the same absolute path the Host home
    occupies, so ``~`` names the directory a person means. What a Task may read
    under the Host home is bound over it from the profile.

    A backend that cannot prove both a read-only lower and an isolated writable
    upper must refuse a profile carrying this rather than degrade it.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    host_home: str
    lower: str
    upper: str
    work: str
    merged: str


def sandbox_profile_allows(
    profile: SandboxProfile,
    *,
    scope: AccessScope,
    op: str,
    selectors: dict[str, object],
) -> bool:
    if scope is AccessScope.PROCESS:
        return op in {"spawn", "read_output", "signal"} and (
            profile.process_mode is ProcessMode.ALLOW
        )
    if scope is not AccessScope.FILE:
        return True
    path_value = selectors.get("path")
    if not isinstance(path_value, str) or not path_value.strip():
        return False
    if not path_value.startswith("/") or "\x00" in path_value:
        return False
    normalized_path = _native_view_path(path_value)
    if any(boundary.refuses(normalized_path) for boundary in profile.file_refusals):
        return False
    if sandbox_profile_excludes_path(profile, path=normalized_path, op=op):
        return False
    host_home = _process_host_home(profile)
    if op in {"write", "delete"}:
        if _holds_read_only_runtime_path(
            normalized_path,
            profile.read_only_paths,
            (*profile.file_write_roots, *profile.runtime_rw_paths),
        ):
            return False
        return any(
            grant.level is PermissionLevel.READ_WRITE and grant.covers(normalized_path)
            for grant in profile.file_grants
        ) or _path_within_roots(
            normalized_path,
            (*profile.file_write_roots, *profile.runtime_rw_paths),
            host_home=host_home,
        )
    if op in {"read", "list"}:
        return any(
            grant.covers(normalized_path) for grant in profile.file_grants
        ) or _path_within_roots(
            normalized_path,
            (
                *profile.file_read_roots,
                *profile.file_write_roots,
                *profile.runtime_rw_paths,
                *profile.read_only_paths,
            ),
            host_home=None if process_home_has_host_lower(profile) else host_home,
        )
    return False


def private_home_read_crosses(
    profile: SandboxProfile,
    path: str,
    *,
    exists: Callable[[str], os.stat_result | None],
) -> bool:
    """Whether an uncovered read under the private home must use Host file I/O.

    A covered path stays on the native view. Anything else crosses only when the
    deepest private entry is a Host-shaped directory: the home itself, or a
    directory under it that is a strict ancestor of a root inside the home. A
    file, a symlink, or an overlay whiteout stays native, and so does a path
    whose private view never reaches the home.
    """

    home = _process_host_home(profile)
    if home is None:
        return False
    normalized = os.path.normpath(path)
    if normalized != home and not _is_strict_ancestor(home, normalized):
        return False
    if sandbox_profile_allows(
        profile,
        scope=AccessScope.FILE,
        op="read",
        selectors={"path": normalized},
    ):
        return False
    current = normalized
    while True:
        found = exists(current)
        if found is not None:
            if _is_overlay_whiteout(found) or not stat.S_ISDIR(found.st_mode):
                return False
            return _is_host_shaped_directory(profile, current, home)
        if current == home:
            return False
        parent = os.path.dirname(current)
        if parent == current:
            return False
        current = parent


def task_upper_entry(
    process_home: SandboxProcessHome, path: str
) -> os.stat_result | None:
    """The Task upper's own entry for ``path``, without following links.

    ``None`` means the upper has no such name. An overlay whiteout is returned
    as its stat result so a caller can treat that name as absent; it is not a
    directory and must not be read as Host bytes.
    """

    relative = _upper_relative(process_home, path)
    if relative is None:
        return None
    descriptors: list[int] = []
    try:
        descriptor = os.open(
            process_home.upper, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        )
        descriptors.append(descriptor)
        parts = tuple(part for part in relative.split(os.sep) if part)
        if not parts:
            return os.fstat(descriptor)
        for part in parts[:-1]:
            descriptor = os.open(
                part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=descriptor
            )
            descriptors.append(descriptor)
        return os.stat(parts[-1], dir_fd=descriptor, follow_symlinks=False)
    except OSError:
        return None
    finally:
        for descriptor in reversed(descriptors):
            os.close(descriptor)


def private_home_hides_without_bind(profile: SandboxProfile, path: str) -> bool:
    """Whether a mount of ``path`` would only advertise that a home name exists.

    The private home already hides that name. Only a root strictly inside the
    home still needs the mount, because that bind would otherwise show the
    entry. A root equal to the home does not. The filesystem root does not
    count as such a bind.
    """

    home = _process_host_home(profile)
    if home is None:
        return False
    if process_home_has_host_lower(profile):
        # A Host lower contains real entries: protected and scoped masks must
        # be rendered even when no narrower positive bind names their parent.
        return False
    normalized = os.path.normpath(path)
    if normalized != home and not _is_strict_ancestor(home, normalized):
        return False
    return not any(
        normalized == root or _is_strict_ancestor(root, normalized)
        for root in _roots_inside_home(profile, home)
    )


def process_home_has_host_lower(profile: SandboxProfile) -> bool:
    """Whether this COW view contains the Host's ordinary home entries."""
    home = profile.process_home
    return home is not None and os.path.normpath(home.lower) == os.path.normpath(
        home.host_home
    )


def _process_host_home(profile: SandboxProfile) -> str | None:
    process_home = profile.process_home
    if process_home is None:
        return None
    return os.path.normpath(process_home.host_home)


def _upper_relative(process_home: SandboxProcessHome, path: str) -> str | None:
    home = os.path.normpath(process_home.host_home)
    normalized = os.path.normpath(path)
    if normalized == home:
        return ""
    if home == os.sep:
        if not normalized.startswith(os.sep):
            return None
        return normalized.lstrip(os.sep)
    prefix = home + os.sep
    if not normalized.startswith(prefix):
        return None
    return normalized[len(prefix) :]


def _roots_inside_home(profile: SandboxProfile, home: str) -> tuple[str, ...]:
    kept: list[str] = []
    for root in (
        *profile.file_read_roots,
        *profile.file_write_roots,
        *(grant.path for grant in profile.file_grants),
        *profile.runtime_rw_paths,
        *profile.read_only_paths,
    ):
        normalized = os.path.normpath(root)
        if normalized == os.sep:
            continue
        if _is_home_itself(normalized, home):
            continue
        if _is_strict_descendant_of_home(normalized, home):
            kept.append(normalized)
    return tuple(kept)


def _is_host_shaped_directory(
    profile: SandboxProfile, directory: str, home: str
) -> bool:
    if directory == home:
        return True
    if not _is_strict_ancestor(home, directory):
        return False
    return any(
        _is_strict_ancestor(directory, root)
        for root in _roots_inside_home(profile, home)
    )


def _is_overlay_whiteout(result: os.stat_result) -> bool:
    return stat.S_ISCHR(result.st_mode) and result.st_rdev == 0


def sandbox_profile_excludes_path(
    profile: SandboxProfile, *, path: str, op: str
) -> bool:
    """Apply private storage boundaries before any runtime or permission grant."""
    normalized_path = str(Path(path))
    if _path_within_roots(normalized_path, profile.file_excluded_roots):
        return True
    if _path_within_roots(normalized_path, profile.file_scoped_roots) and not (
        _path_within_roots(normalized_path, profile.file_scoped_grants)
    ):
        return True
    return op in {"write", "delete"} and any(
        normalized_path == "/" or root.startswith(normalized_path + "/")
        for root in (*profile.file_scoped_roots, *profile.file_excluded_roots)
    )


def sandbox_profile_write_veto(profile: SandboxProfile, path: str) -> bool:
    return _holds_read_only_runtime_path(
        path,
        profile.file_protected_write_roots,
        (*profile.file_write_roots, *profile.runtime_rw_paths),
    )


def _holds_read_only_runtime_path(
    path_value: str,
    roots: tuple[str, ...],
    write_roots: tuple[str, ...],
) -> bool:
    """Whether ``path_value`` is within a read-only runtime path or above one.

    The most specific root decides, as the OS boundaries render it: a write
    root nested inside a read-only path stays writable.
    """

    if any(path_value == "/" or root.startswith(path_value + "/") for root in roots):
        return True
    holding = [root for root in roots if _path_within_roots(path_value, (root,))]
    if not holding:
        return False
    innermost = max(holding, key=len)
    return not any(
        write_root != innermost
        and _path_within_roots(write_root, (innermost,))
        and _path_within_roots(path_value, (write_root,))
        for write_root in write_roots
    )


def _path_within_roots(
    path_value: str,
    roots: tuple[str, ...],
    *,
    host_home: str | None = None,
) -> bool:
    return any(_root_reaches(root, path_value, host_home) for root in roots)


def _root_reaches(root: str, path_value: str, host_home: str | None) -> bool:
    """Whether ``root`` grants ``path_value``.

    With a private home, a root that contains that home, and a root equal to
    the home, do not reach the home or anything inside it. A root strictly
    inside the home still does. Paths outside the home keep the ordinary
    rule, including a filesystem-root grant.
    """

    if host_home is not None and _path_is_home_or_inside(path_value, host_home):
        normalized_root = os.path.normpath(root)
        root_holds_home = _is_strict_ancestor_of_home(normalized_root, host_home)
        root_is_home = _is_home_itself(normalized_root, host_home)
        root_inside_home = _is_strict_descendant_of_home(normalized_root, host_home)
        if root_holds_home or root_is_home or not root_inside_home:
            return False
    if root == "/":
        return True
    return path_value == root or path_value.startswith(root + "/")


def _path_is_home_or_inside(path_value: str, home: str) -> bool:
    return _is_home_itself(path_value, home) or _is_strict_descendant_of_home(
        path_value, home
    )


def _is_home_itself(path_value: str, home: str) -> bool:
    normalized = os.path.normpath(path_value)
    host_home = os.path.normpath(home)
    return normalized == host_home or os.path.realpath(normalized) == os.path.realpath(
        host_home
    )


def _is_strict_ancestor_of_home(ancestor: str, home: str) -> bool:
    return _is_strict_ancestor(
        os.path.normpath(ancestor), os.path.normpath(home)
    ) or _is_strict_ancestor(os.path.realpath(ancestor), os.path.realpath(home))


def _is_strict_descendant_of_home(path_value: str, home: str) -> bool:
    if _is_home_itself(path_value, home):
        return False
    return _is_strict_ancestor(
        os.path.normpath(home), os.path.normpath(path_value)
    ) or _is_strict_ancestor(os.path.realpath(home), os.path.realpath(path_value))


def _is_strict_ancestor(ancestor: str, descendant: str) -> bool:
    if ancestor == "/":
        return descendant != "/"
    return descendant.startswith(ancestor.rstrip("/") + "/")


class SuspendSignal(BaseException):
    """Unwind one sandbox step after its suspend request is recorded."""

    def __init__(self, mailbox_match: dict[str, object] | None = None) -> None:
        normalized_match = mailbox_match or {}
        super().__init__(normalized_match)
        self.mailbox_match = normalized_match


class StepDeadlineExceeded(BaseException):
    """Raised into a block's own code when its compute deadline is reached.

    Derived from ``BaseException`` directly so ``except Exception`` does not
    catch it. It is not uncatchable: code that catches it and keeps running
    has it raised again until the code ends.
    """

    def __init__(self) -> None:
        super().__init__("the Step's code was stopped at its compute deadline.")


class SandboxStartProfile(BaseModel, frozen=True):
    """Host-observed timings for one sandbox process startup."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    bootstrap_entry_ms: float = 0.0
    pre_main_ms: float = 0.0
    module_import_ms: float = 0.0
    zmq_init_ms: float = 0.0
    dealer_connect_ms: float = 0.0
    connected_send_ms: float = 0.0
    spawn_ms: float = 0.0
    connected_wait_ms: float = 0.0
    ready_send_ms: float = 0.0
    ready_wait_ms: float = 0.0


class IZmqEndpoint(Protocol):
    """Narrow ZMQ surface injected into Agent/TaskIO.

    Exposes only send/await operations — NOT register/unregister.
    Agents should not be able to unregister other Agents' ZMQ handlers.

    Process-boundary invariant: ZMQHub is shared across parent and child Agents.
    Sharing the full IZmqHub would let any Agent call unregister(other_task_id),
    breaking another Agent's ZMQ channel.  IZmqEndpoint exposes only the subset
    an Agent legitimately needs.  SandboxProcess still receives the full IZmqHub
    because it must register/unregister on sandbox start/stop.
    Rejected: per-Agent ZMQHub instance — prohibitively expensive; ZMQ sockets
    must be multiplexed at the hub level.
    """

    cmd_addr: str
    evt_addr: str

    async def ensure_started(self) -> None: ...

    async def await_connected(self, task_id: str, timeout: float) -> dict[str, Any]: ...

    async def await_ready(self, task_id: str, timeout: float) -> dict[str, Any]: ...

    async def send_to(
        self,
        task_id: str,
        msg: dict[str, Any],
        *,
        deadline: LocalDeadline,
    ) -> None: ...


class SandboxPeerCapability(BaseModel):
    """Private transport identity for exactly one live sandbox registration."""

    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)

    token: str = Field(
        repr=False, min_length=43, max_length=43, pattern=r"^[A-Za-z0-9_-]{43}$"
    )


class IZmqHub(IZmqEndpoint, Protocol):
    """Full ZMQ communication hub surface injected into SandboxProcess.

    Extends IZmqEndpoint with lifecycle (stop) and handler registration
    methods needed by SandboxProcess to own its own ZMQ channel lifetime.
    """

    async def stop(self) -> None: ...

    def register(
        self, task_id: str, handler: Callable[[dict[str, Any]], None]
    ) -> SandboxPeerCapability: ...

    def unregister(self, task_id: str) -> None: ...

    def probe_peer_addressable(self, task_id: str) -> None:
        """Raise unless the channel can still route to this task's peer."""
        ...


class ISandboxCtx(Protocol):
    """Sandbox execution context injected into Tool.setup().

    Concrete implementation: SandboxCtxBus (sandbox/syscall_bus.py).
    Zero project-internal imports needed by tool files — only import this Protocol.
    """

    @property
    def namespace_ref(
        self,
    ) -> (
        ITaskExecutionNamespace | None
    ):  # Type-boundary rationale: live task execution namespace; set by bootstrap after namespace build so task-visible runtime state can be updated in place
        ...

    @property
    def tool_docs_snapshot(self) -> ToolDocsSnapshot | None: ...

    @property
    def context_id(self) -> ContextId: ...

    @property
    def run_id(self) -> RunId | None:
        """The actual Run, absent only for autonomous Context code execution."""
        ...

    @property
    def workdir(self) -> str:
        """The absolute workdir for the agent that owns this sandbox context."""
        ...

    @property
    def private(self) -> str:
        """The absolute Task-private root for non-workspace tool outputs."""
        ...

    @property
    def timezone_name(self) -> str | None:
        """The configured user timezone for the owning agent scope."""
        ...

    @property
    def execution_mode(self) -> str:
        """Whether this context is an Agent Step or a managed Code program."""
        ...

    async def sys_call(
        self, op: str, args: dict[str, Any] | None = None
    ) -> SandboxBoundaryValue:
        """The one kernel-crossing verb — a named one-shot kernel op."""
        ...

    def export_python_value(
        self,
        value: object,
    ) -> PythonValueTransfer:
        """Export one runtime value graph for Host admission before a syscall."""
        ...

    def value_excerpt(self, value: object) -> str:
        """Bound one live runtime value into display text the Host can record.

        The Host holds no Agent-authored classes and never loads a durable
        value graph, so a value that leaves this process can only be described
        from here, while it is still live.
        """
        ...

    async def import_python_value(
        self,
        transfer: PythonValueTransfer,
    ) -> object:
        """Materialize one Host-projected runtime value graph."""
        ...

    def restore_local_handle(self, reference: HandleResultRef) -> BaseHandle:
        """Bind a Host-returned local identity to the sandbox's declared Handle."""
        ...

    def record_suspend_request(self, *, timeout_seconds: float | None = None) -> None:
        """Record that this step asked to park, before the signal is raised.

        SuspendSignal is a BaseException travelling through the Agent's own
        frames, and Agent code may legally catch it. The verdict is therefore
        recorded here, where nothing the Agent writes can reach it.
        """
        ...

    def mark_work_item_started(self, item_id: str) -> None:
        """Record a successful ``work.start`` for this live Step."""
        ...

    def mark_work_item_terminal(self, item_id: str) -> None:
        """Record a successful terminal WorkItem transition for this Step."""
        ...

    def register_grounded_write_grant(self, *, path: str, sha256: str) -> None:
        """Seed this-Task create grounding for a Host kernel write.

        ``wiki.write`` mutates the file on the Host, so the sandbox never
        saw a create. After a successful ``memory.write_entry``, the tool
        registers the after-content hash so a same-Task ``Path.write_text``
        on that absolute path is grounded.
        """
        ...

    def visible_message(self, message_id: str) -> object | None:
        """The object this Step binds for one committed Message id.

        A Mailbox item under ``me.mailbox``, or ``me.task`` for the Task's own
        ``task.created`` record; None outside an Agent Step or when no bound
        view holds the id. It reads what the Step already binds and performs
        no syscall.
        """
        ...


@runtime_checkable
class ToolRuntime(Protocol):
    """Runtime-loaded tool instance owned by the sandbox bootstrap."""

    @property
    def spec(self) -> ToolSpec: ...

    def setup(self, ctx: ISandboxCtx) -> None: ...
