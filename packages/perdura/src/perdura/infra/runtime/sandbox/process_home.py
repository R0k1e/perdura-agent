"""One Task-private home at the Host home's path, per Task.

The view exposes ordinary Host home files through a read-only lower. ``~``
still names the directory the person means, and a CLI writes caches and session
files only into the Context-private upper. The final process profile masks
protected and scoped sources after mounting this view. A file the Task itself
created stays in the upper, for both reads and writes.

Exactly one overlay mount exists per Task. The kernel gives undefined behaviour
to two overlay mounts sharing an upper directory, and a Task normally runs its
Python process and one or more Shell sessions at the same time, so the mount
lives in one Task-owned mount namespace that every process of that Task joins.
The namespace is assembled once by a short-lived setup process, kept alive by
the descriptors this registry holds, and destroyed when the last process of
that Task releases its lease.

The credential files of the Host home are hidden one layer below the Task's
upper, by a second overlay the Task never writes to. A file the Host does not
have is a whiteout there, so a program meets it as absent, and removing a file
of the same name from the upper never uncovers one the person made meanwhile.
The kernel stacks two filesystems at most, so a Host home that is itself on an
overlay, as in a container, has no room for that layer. There each file is
covered in the upper by a mask that cannot be opened, also where none exists.

A host that cannot prove both a read-only lower and an isolated writable upper
raises before any process is spawned. There is no writable-Host-home fallback
and no alternative ``HOME``. A mode that releases isolation does not assemble
this view.
"""

from __future__ import annotations

import asyncio
import os
import shutil
import stat
import sys
from collections.abc import Callable
from concurrent.futures import Future
from contextlib import ExitStack, suppress
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from threading import Lock as ThreadLock
from threading import Thread
from typing import Protocol

import psutil
from anyio import CancelScope, Lock, fail_after
from perdura.abi.execution.sandbox import (
    SandboxProcessHome,
    SandboxProfile,
    credential_mask_layer,
    masked_home_view,
    process_home_has_host_lower,
    process_home_private_roots,
    task_upper_entry,
)
from perdura.infra.process.launch_backstop import LAUNCH_BACKSTOP_SECONDS
from perdura.infra.process.managed_process import (
    ManagedProcess,
    ManagedProcessKind,
    ProcessRegistry,
)
from perdura.infra.process.process_liveness import capture_process_identity
from perdura.infra.runtime.sandbox.held_filesystem_view import HeldDirectoryAnchor
from perdura.infra.runtime.sandbox.isolation import ProcessIsolationUnavailable
from perdura.infra.runtime.sandbox.task_namespace_entry import (
    ABSENT_DESCRIPTOR,
    CONSTRUCTOR_PATH,
    HOME_SETUP_COMMAND,
    NAMESPACE_READY_MARKER,
    NamespaceCredential,
)
from perdura.infra.runtime.sandbox.task_namespace_launch import (
    join_command,
)
from perdura.primitive.durable_io import make_directories
from pydantic import BaseModel, ConfigDict

_destruction_results: dict[Path, Future[None]] = {}
_destruction_lock = ThreadLock()


class UnreleasedProcessHome(BaseModel):
    """One Task's copy-on-write namespace a bounded shutdown could not confirm released.

    Carries exactly the identity the next start needs to reclaim it: which
    Task, and which overlay layers.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    runtime_identity: str
    process_home: SandboxProcessHome


class ProcessHomeUnavailable(ProcessIsolationUnavailable):
    """This host cannot present a Task-private copy-on-write Host home.

    One typed family covers every way the requested isolation cannot be
    satisfied, so a caller that refuses before spawn catches one name.
    """


@dataclass
class _NamespaceDestruction:
    result: Future[None] | None = None


def _scratch_paths(process_home: SandboxProcessHome) -> tuple[Path, ...]:
    return tuple(
        dict.fromkeys(
            (Path(process_home.work).resolve(), Path(process_home.merged).resolve())
        )
    )


def _pending_destructions_locked(paths: tuple[Path, ...]) -> tuple[Future[None], ...]:
    return tuple(
        dict.fromkeys(
            _destruction_results[path] for path in paths if path in _destruction_results
        )
    )


def _begin_destruction_locked(
    paths: tuple[Path, ...], destroy: Callable[[], None]
) -> Future[None]:
    previous_results = _pending_destructions_locked(paths)
    result: Future[None] = Future()
    for path in paths:
        _destruction_results[path] = result

    def run() -> None:
        try:
            for previous in previous_results:
                previous.result()
            destroy()
        except BaseException as error:
            result.set_exception(error)
        else:
            with _destruction_lock:
                result.set_result(None)
                for path in paths:
                    if _destruction_results.get(path) is result:
                        del _destruction_results[path]

    try:
        Thread(target=run, name="process-home-destroy", daemon=True).start()
    except BaseException as error:
        result.set_exception(error)
    return result


async def _await_destruction(result: Future[None]) -> None:
    await asyncio.shield(asyncio.wrap_future(result))


async def _await_pending_destructions(process_home: SandboxProcessHome) -> None:
    paths = _scratch_paths(process_home)
    while True:
        with _destruction_lock:
            results = _pending_destructions_locked(paths)
        if not results:
            return
        for result in results:
            await _await_destruction(result)


@dataclass(frozen=True)
class TaskProcessHomeNamespace:
    """The one mount namespace every process of a Task joins."""

    runtime_identity: str
    process_home: SandboxProcessHome
    user_namespace_fd: int
    mount_namespace_fd: int
    merged_anchor: HeldDirectoryAnchor
    _destruction: _NamespaceDestruction = field(
        default_factory=_NamespaceDestruction, init=False, repr=False, compare=False
    )

    @property
    def pass_fds(self) -> tuple[int, ...]:
        return (self.user_namespace_fd, self.mount_namespace_fd)

    def wrap(
        self,
        argv: tuple[str, ...] | list[str],
        *,
        credential: NamespaceCredential = NamespaceCredential.ORDINARY,
    ) -> tuple[str, ...]:
        """Run one command inside this Task's namespaces.

        The join happens in a freshly executed process rather than in a
        between-fork-and-exec callback, because entering a user namespace
        requires a single-threaded caller and a libuv-spawned child is not one.
        """

        return join_command(
            user_namespace_fd=self.user_namespace_fd,
            mount_namespace_fd=self.mount_namespace_fd,
            network_namespace_fd=ABSENT_DESCRIPTOR,
            credential=credential,
            argv=tuple(argv),
        )

    async def aclose(self) -> None:
        """Destroy this Task's namespace without stalling the event loop.

        Dropping the last descriptor is what unmounts the overlay and tears the
        namespace down, so the close syscall carries that whole cost: on a Host
        with a large mount table it measures in seconds, which is why it never
        runs on the loop that also serves the Host's HTTP surface.

        Each caller joins one thread-owned result, including callers in later
        Host lifetimes or event loops. Cancelling a waiter cannot abandon the
        worker or repeat close syscalls against recycled descriptors.
        """

        await _await_destruction(self.begin_close())

    def begin_close(self) -> Future[None]:
        """Begin the one registry-owned destruction; async owners join it."""
        paths = _scratch_paths(self.process_home)
        with _destruction_lock:
            if self._destruction.result is None:
                self._destruction.result = _begin_destruction_locked(
                    paths, self._destroy
                )
            result = self._destruction.result
        return result

    def _destroy(self) -> None:
        self.merged_anchor.close()
        for descriptor in (self.mount_namespace_fd, self.user_namespace_fd):
            with suppress(OSError):
                os.close(descriptor)
        _discard_overlay_scratch(self.process_home)


def _observe_release_result(task: asyncio.Task[None]) -> None:
    # A cancelled waiter may leave a failed result for the next owner to join.
    if not task.cancelled():
        task.exception()


class ProcessHomeLease:
    """One process's claim on its Task's copy-on-write Host home."""

    def __init__(
        self,
        registry: ProcessHomeRegistry,
        namespace: TaskProcessHomeNamespace,
    ) -> None:
        self._registry = registry
        self._namespace = namespace
        self._release_task: asyncio.Task[None] | None = None
        self._closed_synchronously = False
        self._last_resource_claim = False

    @property
    def pass_fds(self) -> tuple[int, ...]:
        return self._namespace.pass_fds

    @property
    def user_namespace_fd(self) -> int:
        return self._namespace.user_namespace_fd

    @property
    def mount_namespace_fd(self) -> int:
        return self._namespace.mount_namespace_fd

    @property
    def merged_anchor(self) -> HeldDirectoryAnchor:
        """The overlay object pinned while its actual setup owner was alive."""
        self._namespace.merged_anchor.require_current()
        return self._namespace.merged_anchor

    def wrap(
        self,
        argv: tuple[str, ...] | list[str],
        *,
        credential: NamespaceCredential = NamespaceCredential.ORDINARY,
    ) -> tuple[str, ...]:
        return self._namespace.wrap(argv, credential=credential)

    async def release(self) -> None:
        if self._closed_synchronously:
            if self._last_resource_claim:
                await self._registry.release(self._namespace)
            return
        if self._release_task is None:
            self._release_task = asyncio.create_task(
                self._registry.release(self._namespace),
                name=f"process-home-release:{self._namespace.runtime_identity}",
            )
            self._release_task.add_done_callback(_observe_release_result)
        await asyncio.shield(self._release_task)

    def retain(self) -> ProcessHomeLease:
        """Claim this exact live namespace for an independently owned resource."""
        if self._release_task is not None or self._closed_synchronously:
            raise ProcessHomeUnavailable("The namespace claim has ended")
        return self._registry.retain_existing(self._namespace)

    def close(self) -> None:
        """Drop a resource claim; the registry owns and joins final destruction."""
        if self._release_task is None and not self._closed_synchronously:
            self._closed_synchronously = True
            self._last_resource_claim = self._registry.release_resource(self._namespace)


@dataclass
class _RegisteredNamespace:
    namespace: TaskProcessHomeNamespace
    leases: int


class ProcessHomeNamespaceFactory(Protocol):
    """Construct a namespace whose lifetime is transferred to the registry."""

    async def __call__(
        self,
        *,
        runtime_identity: str,
        process_home: SandboxProcessHome,
        credential_files: tuple[Path, ...],
    ) -> TaskProcessHomeNamespace: ...


@dataclass(frozen=True)
class _AssembledView:
    """The namespaces one setup process made, with the overlay it mounted."""

    user_namespace_fd: int
    mount_namespace_fd: int
    anchor: HeldDirectoryAnchor


class ProcessHomeRegistry:
    """Own one copy-on-write Host home namespace per live Task."""

    def __init__(
        self,
        process_registry: ProcessRegistry,
        *,
        namespace_factory: ProcessHomeNamespaceFactory | None = None,
    ) -> None:
        """Own namespaces built by the native constructor or a supplied factory."""
        self._process_registry = process_registry
        self._namespace_factory = namespace_factory or self._create
        self._namespaces: dict[str, _RegisteredNamespace] = {}
        self._lock = Lock()
        self._closing = False

    async def acquire(
        self,
        *,
        runtime_identity: str,
        process_home: SandboxProcessHome,
        profile: SandboxProfile | None = None,
    ) -> ProcessHomeLease:
        """Return this Task's namespace, creating it on the first claim."""

        while True:
            async with self._lock:
                if self._closing:
                    raise ProcessHomeUnavailable("The process-home registry is closing")
                registered = self._namespaces.get(process_home.upper)
                if registered is None:
                    await _await_pending_destructions(process_home)
                    credential_files: tuple[Path, ...] = ()
                    if profile is not None:
                        if profile.process_home != process_home:
                            raise ProcessHomeUnavailable(
                                "Home masks belong to another view"
                            )
                        hidden = _credential_files_to_hide(profile)
                        stacked = _is_on_a_stacked_filesystem(process_home.lower)
                        _prepare_masked_home_entries(
                            profile, covered_files=hidden if stacked else ()
                        )
                        credential_files = () if stacked else hidden
                    namespace = await self._namespace_factory(
                        runtime_identity=runtime_identity,
                        process_home=process_home,
                        credential_files=credential_files,
                    )
                    self._namespaces[process_home.upper] = _RegisteredNamespace(
                        namespace=namespace,
                        leases=1,
                    )
                    return ProcessHomeLease(self, namespace)
                if registered.namespace.process_home != process_home:
                    raise ProcessHomeUnavailable(
                        "process_home.py:ProcessHomeRegistry.acquire: a Task's "
                        "copy-on-write Host home cannot change while it is in "
                        f"use; runtime_identity={runtime_identity!r} "
                        f"active={registered.namespace.process_home!r} "
                        f"requested={process_home!r}"
                    )
                if registered.leases > 0:
                    registered.leases += 1
                    return ProcessHomeLease(self, registered.namespace)
            await self._close_registered(process_home.upper, registered)

    async def release(self, namespace: TaskProcessHomeNamespace) -> None:
        """Give back one claim only to the namespace that issued it."""

        upper = namespace.process_home.upper
        registered = self._namespaces.get(upper)
        if registered is None or registered.namespace is not namespace:
            return
        if registered.leases > 0:
            registered.leases -= 1
        if registered.leases > 0:
            return
        await self._close_registered(upper, registered)

    def retain_existing(self, namespace: TaskProcessHomeNamespace) -> ProcessHomeLease:
        """Retain a constructor-owned namespace, never create one from a path.

        Registry transitions run on its event loop. This no-await transition
        cannot interleave with creation or final release; a closing/zero-claim
        entry is refused rather than resurrected.
        """
        registered = self._namespaces.get(namespace.process_home.upper)
        if (
            self._closing
            or registered is None
            or registered.namespace is not namespace
            or registered.leases <= 0
        ):
            raise ProcessHomeUnavailable("The constructed namespace is not live")
        registered.leases += 1
        return ProcessHomeLease(self, namespace)

    def release_resource(self, namespace: TaskProcessHomeNamespace) -> bool:
        registered = self._namespaces.get(namespace.process_home.upper)
        if registered is None or registered.namespace is not namespace:
            return False
        if registered.leases <= 0:
            if self._closing:
                return False
            raise ProcessHomeUnavailable("The namespace resource claim has ended")
        registered.leases -= 1
        if registered.leases == 0:
            # Keep the entry and its result owned by this registry. A subsequent
            # acquire and Host shutdown both join this exact destruction before
            # removing it or assembling another overlay over its upper/work.
            namespace.begin_close()
            return True
        return False

    async def _close_registered(
        self, upper: str, registered: _RegisteredNamespace
    ) -> None:
        registered.leases = 0
        await registered.namespace.aclose()
        if self._namespaces.get(upper) is registered:
            del self._namespaces[upper]

    async def aclose(self) -> None:
        """Best-effort close every registered namespace, in no particular order.

        Each entry is dropped from bookkeeping only once its own close
        returns, never in a batch at the end: a caller that bounds this with
        an external deadline and gets cut off partway through leaves exactly
        the not-yet-closed entries behind in ``self._namespaces``, which
        ``unreleased_namespaces()`` then reports by identity.
        """
        self.begin_close()
        if self._lock.locked():
            # A creation in progress lands under the lock; begin its close too.
            async with self._lock:
                self.begin_close()
        for upper, registered in tuple(self._namespaces.items()):
            await self._close_registered(upper, registered)

    def begin_close(self) -> None:
        """Refuse new homes and begin every registered destruction, now.

        Nothing here waits, so a stop whose budget is already spent still
        starts each release; only the wait for confirmation is bounded. An
        entry stays listed until its own close is confirmed.
        """
        self._closing = True
        for registered in self._namespaces.values():
            registered.leases = 0
            registered.namespace.begin_close()

    def unreleased_namespaces(self) -> tuple[UnreleasedProcessHome, ...]:
        """Namespaces this registry cannot currently confirm were closed."""
        return tuple(
            UnreleasedProcessHome(
                runtime_identity=registered.namespace.runtime_identity,
                process_home=registered.namespace.process_home,
            )
            for registered in self._namespaces.values()
        )

    async def _create(
        self,
        *,
        runtime_identity: str,
        process_home: SandboxProcessHome,
        credential_files: tuple[Path, ...],
    ) -> TaskProcessHomeNamespace:
        if sys.platform != "linux":
            raise ProcessHomeUnavailable(
                "process_home.py:ProcessHomeRegistry._create: a copy-on-write "
                "Host home needs Linux user and mount namespaces; "
                f"platform={sys.platform!r} runtime_identity={runtime_identity!r}"
            )
        _prepare_layers(process_home)
        with ExitStack() as below:
            masked: _AssembledView | None = None
            if credential_files:
                work, view = _prepare_credential_masks(process_home, credential_files)
                masked = await self._assemble(
                    (
                        CONSTRUCTOR_PATH,
                        HOME_SETUP_COMMAND,
                        process_home.lower,
                        credential_mask_layer(process_home),
                        str(work),
                        str(view),
                    ),
                    merged=str(view),
                    runtime_identity=runtime_identity,
                    process_home=process_home,
                )
                # The Task's own namespace keeps the mount below it alive.
                below.callback(os.close, masked.user_namespace_fd)
                below.callback(os.close, masked.mount_namespace_fd)
                below.callback(masked.anchor.close)
            command = (
                CONSTRUCTOR_PATH,
                HOME_SETUP_COMMAND,
                process_home.lower
                if masked is None
                else masked_home_view(process_home),
                process_home.upper,
                process_home.work,
                process_home.merged,
            )
            assembled = await self._assemble(
                command
                if masked is None
                else join_command(
                    user_namespace_fd=masked.user_namespace_fd,
                    mount_namespace_fd=masked.mount_namespace_fd,
                    network_namespace_fd=ABSENT_DESCRIPTOR,
                    credential=NamespaceCredential.ELEVATED,
                    argv=command,
                ),
                merged=process_home.merged,
                runtime_identity=runtime_identity,
                process_home=process_home,
                pass_fds=()
                if masked is None
                else (masked.user_namespace_fd, masked.mount_namespace_fd),
            )
        return TaskProcessHomeNamespace(
            runtime_identity=runtime_identity,
            process_home=process_home,
            user_namespace_fd=assembled.user_namespace_fd,
            mount_namespace_fd=assembled.mount_namespace_fd,
            merged_anchor=assembled.anchor,
        )

    async def _assemble(
        self,
        command: tuple[str, ...],
        *,
        merged: str,
        runtime_identity: str,
        process_home: SandboxProcessHome,
        pass_fds: tuple[int, ...] = (),
    ) -> _AssembledView:
        """Run one setup process and take what it built before it ends."""

        setup = await ManagedProcess.spawn(
            command,
            kind=ManagedProcessKind.SETUP,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            registry=self._process_registry,
            pass_fds=pass_fds,
        )
        with ExitStack() as acquired:
            try:
                await _await_ready(
                    setup, runtime_identity=runtime_identity, process_home=process_home
                )
                descriptors = _open_namespace_descriptors(setup.pid)
                for namespace_descriptor in descriptors:
                    acquired.callback(os.close, namespace_descriptor)
                identity = setup.identity
                if (
                    identity is None
                    or not setup.is_alive
                    or capture_process_identity(identity.pid) != identity
                ):
                    raise ProcessHomeUnavailable("Home setup owner is unavailable")
                descriptor = os.open(
                    f"/proc/{identity.pid}/root{merged}",
                    getattr(os, "O_PATH", os.O_RDONLY) | os.O_DIRECTORY | os.O_CLOEXEC,
                )
                try:
                    anchor = HeldDirectoryAnchor(descriptor)
                    acquired.callback(anchor.close)
                finally:
                    os.close(descriptor)
                if (
                    not setup.is_alive
                    or capture_process_identity(identity.pid) != identity
                ):
                    raise ProcessHomeUnavailable("Home setup exited during capture")
            finally:
                with CancelScope(shield=True):
                    await setup.hard_kill(wait_timeout=5.0)
            if setup.is_alive:
                raise ProcessHomeUnavailable("Home setup release is unconfirmed")
            acquired.pop_all()
            return _AssembledView(*descriptors, anchor)


async def _await_ready(
    setup: ManagedProcess,
    *,
    runtime_identity: str,
    process_home: SandboxProcessHome,
) -> None:
    stdout = setup.stdout
    if stdout is None:
        raise ProcessHomeUnavailable(
            "process_home.py:_await_ready: the setup process has no output "
            f"stream; runtime_identity={runtime_identity!r}"
        )
    try:
        # The setup child's exit closes this stream, so the wait ends on its
        # readiness or its exit; the backstop is only for a hung setup.
        with fail_after(LAUNCH_BACKSTOP_SECONDS):
            announced = await stdout.readline()
    except TimeoutError as timeout:
        raise ProcessHomeUnavailable(
            "process_home.py:_await_ready: the copy-on-write Host home setup "
            "neither reported readiness nor exited within the launch backstop; "
            f"pid={setup.pid!r} awaited='readiness line' "
            f"backstop_seconds={LAUNCH_BACKSTOP_SECONDS!r} "
            f"runtime_identity={runtime_identity!r} lower={process_home.lower!r} "
            f"merged={process_home.merged!r}"
        ) from timeout
    if announced.decode("utf-8", errors="replace").strip() == NAMESPACE_READY_MARKER:
        return
    raise ProcessHomeUnavailable(
        "process_home.py:_await_ready: this host cannot assemble a Task-private "
        f"copy-on-write Host home; runtime_identity={runtime_identity!r} "
        f"lower={process_home.lower!r} upper={process_home.upper!r} "
        f"work={process_home.work!r} merged={process_home.merged!r} "
        f"reason={await _bounded_setup_error(setup)!r}"
    )


async def _bounded_setup_error(setup: ManagedProcess) -> str:
    stderr = setup.stderr
    if stderr is None:
        return ""
    try:
        with fail_after(5.0):
            return (await stderr.read(4096)).decode("utf-8", errors="replace").strip()
    except TimeoutError:
        return ""


def _open_namespace_descriptors(pid: int) -> tuple[int, int]:
    user_fd = os.open(f"/proc/{pid}/ns/user", os.O_RDONLY)
    try:
        mount_fd = os.open(f"/proc/{pid}/ns/mnt", os.O_RDONLY)
    except OSError:
        os.close(user_fd)
        raise
    # Both descriptors are handed to every process of this Task, so they must
    # survive the exec that hands them over.
    os.set_inheritable(user_fd, True)
    os.set_inheritable(mount_fd, True)
    return user_fd, mount_fd


def _discard_overlay_scratch(process_home: SandboxProcessHome) -> None:
    """Remove what only the mount needed, keeping the Task-private upper.

    The kernel leaves the overlay work directory holding an entry with no
    permissions at all, which an ordinary recursive delete cannot enter; a Task
    deletion would fail on it long after the mount is gone. Every directory is
    made traversable first, so one ordinary delete then succeeds. A mount point
    is a bare directory once the namespace is destroyed. The credential masks
    are built anew for each namespace and leave with it.
    """

    scratch = (Path(process_home.work), _credential_masks_root(process_home))
    mount_points = (Path(process_home.merged), Path(masked_home_view(process_home)))
    for work in scratch:
        _discard_scratch_tree(work)
    for mount_point in mount_points:
        with suppress(FileNotFoundError):
            mount_point.rmdir()
    for path in (*scratch, *mount_points):
        try:
            path.lstat()
        except FileNotFoundError:
            continue
        raise OSError(f"Process-home scratch remains after release: {path}")


def _discard_scratch_tree(work: Path) -> None:
    """Delete one tree of overlay scratch, with the entries nobody may enter.

    A credential mask keeps a linked folder of the Host home as a link. A link is
    deleted and never followed: what it leads to is not scratch.
    """

    if work.is_dir():
        work.chmod(0o700)
        for directory, subdirectories, _files in os.walk(work):
            # Each child is made traversable before the walk descends into it,
            # because a directory with no permissions cannot be listed and would
            # otherwise never be reached at all.
            for name in (".", *subdirectories):
                child = Path(directory, name)
                if not child.is_symlink():
                    with suppress(FileNotFoundError):
                        child.chmod(0o700)
        with suppress(FileNotFoundError):
            shutil.rmtree(work)


async def reclaim_process_home(entry: UnreleasedProcessHome) -> None:
    """Confirm removal of one previous lifetime's overlay scratch."""
    paths = _scratch_paths(entry.process_home)
    with _destruction_lock:
        pending = _pending_destructions_locked(paths)
        results = pending or (
            _begin_destruction_locked(
                paths, partial(_discard_overlay_scratch, entry.process_home)
            ),
        )
    for result in results:
        await _await_destruction(result)


def _prepare_layers(process_home: SandboxProcessHome) -> None:
    lower = Path(process_home.lower)
    host_lower = lower == Path(process_home.host_home)
    if host_lower and not lower.is_dir():
        raise ProcessHomeUnavailable(
            "The Host home lower must be an existing directory"
        )
    if not host_lower:
        make_directories(lower)
    if not host_lower and any(lower.iterdir()):
        raise ProcessHomeUnavailable(
            "process_home.py:_prepare_layers: the private home's lower layer must "
            f"be empty so no Host home content shows; lower={process_home.lower!r}"
        )
    # A Host that was killed while a view was mounted leaves the scratch behind
    # with an entry no ordinary delete can enter, which would later fail the
    # Task's own removal. It is scratch either way, so it starts clean.
    _discard_overlay_scratch(process_home)
    for value in (process_home.upper, process_home.work, process_home.merged):
        make_directories(Path(value))


def _is_on_a_stacked_filesystem(directory: str) -> bool:
    """Whether the kernel counts this directory's filesystem as one stack level."""

    path = Path(directory).resolve()
    holding = max(
        (
            partition
            for partition in psutil.disk_partitions(all=True)
            if path.is_relative_to(partition.mountpoint)
        ),
        # The later of two mounts on one directory is the one that shows.
        key=lambda partition: len(Path(partition.mountpoint).parts),
        default=None,
    )
    return holding is not None and holding.fstype in {"overlay", "ecryptfs"}


def _prepare_masked_home_entries(
    profile: SandboxProfile, *, covered_files: tuple[Path, ...]
) -> None:
    """Fix mask destinations in owned upper state before the namespace opens.

    A live Host symlink or a later Host directory cannot replace these lexical
    entries. All mutations stay below a no-follow descriptor of the Task upper.
    A folder above a mask that the Host has as a link is kept as that link, as
    it is now: what it leads to has its own mask. Of the credential files only
    ``covered_files`` get an entry; their own layer hides the others.
    """
    home = profile.process_home
    if home is None or not process_home_has_host_lower(profile):
        return
    _prepare_layers(home)
    base = Path(home.host_home)
    roots = sorted(
        {
            Path(root)
            for root in (*profile.file_excluded_roots, *profile.file_scoped_roots)
            if (root not in profile.file_excluded_files or Path(root) in covered_files)
            and Path(root) != base
            and Path(root).is_relative_to(base)
        },
        key=lambda root: len(root.parts),
    )
    selected: list[Path] = []
    for root in roots:
        if not any(root.is_relative_to(parent) for parent in selected):
            selected.append(root)
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    with ExitStack() as acquired:
        upper = os.open(home.upper, flags)
        acquired.callback(os.close, upper)
        for root in selected:
            descriptor = upper
            parts = root.relative_to(base).parts
            for index, name in enumerate(parts):
                if name in {"", ".", ".."}:
                    raise ProcessHomeUnavailable("Home mask is not a canonical child")
                final = index == len(parts) - 1
                lower_name = base.joinpath(*parts[: index + 1])
                try:
                    entry = os.stat(name, dir_fd=descriptor, follow_symlinks=False)
                except FileNotFoundError:
                    entry = None
                if not final and lower_name.is_symlink():
                    if entry is None or stat.S_ISLNK(entry.st_mode):
                        if entry is not None:
                            os.unlink(name, dir_fd=descriptor)
                        os.symlink(lower_name.readlink(), name, dir_fd=descriptor)
                        break
                if entry is not None and stat.S_ISLNK(entry.st_mode):
                    os.unlink(name, dir_fd=descriptor)
                    entry = None
                if entry is None and final and root in covered_files:
                    # A program meets a file it may not open, not a folder. The
                    # file itself is empty and readable for the Host.
                    os.close(
                        os.open(
                            name,
                            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC,
                            0o600,
                            dir_fd=descriptor,
                        )
                    )
                    break
                if entry is None:
                    os.mkdir(name, mode=0o700, dir_fd=descriptor)
                    entry = os.stat(name, dir_fd=descriptor, follow_symlinks=False)
                if final and stat.S_ISREG(entry.st_mode):
                    break
                if not stat.S_ISDIR(entry.st_mode):
                    raise ProcessHomeUnavailable(
                        "Home mask ancestor is not a directory"
                    )
                descriptor = os.open(name, flags, dir_fd=descriptor)
                acquired.callback(os.close, descriptor)


def _credential_masks_root(process_home: SandboxProcessHome) -> Path:
    return Path(credential_mask_layer(process_home)).parent


def _credential_files_to_hide(profile: SandboxProfile) -> tuple[Path, ...]:
    """The credential files in the Host home that no hidden folder covers."""

    home = profile.process_home
    if home is None or not process_home_has_host_lower(profile):
        return ()
    base = Path(home.host_home)
    files = tuple(Path(path) for path in profile.file_excluded_files)
    folders = tuple(
        Path(root)
        for root in (*profile.file_excluded_roots, *profile.file_scoped_roots)
        if Path(root) not in files
    )
    hidden = tuple(
        file
        for file in dict.fromkeys(files)
        if file != base
        and file.is_relative_to(base)
        and not any(file.is_relative_to(folder) for folder in folders)
    )
    if hidden and not set(process_home_private_roots(home)) <= set(
        profile.file_excluded_roots
    ):
        raise ProcessHomeUnavailable("The profile leaves the home masks reachable")
    return hidden


def _prepare_credential_masks(
    process_home: SandboxProcessHome, credential_files: tuple[Path, ...]
) -> tuple[Path, Path]:
    """Write the mask layer; answer its overlay work directory and mount point.

    A folder above a mask that the Host has as a link is kept as that link, as
    it is now: what it leads to has its own mask.
    """

    _discard_scratch_tree(_credential_masks_root(process_home))
    base = Path(process_home.host_home)
    layer = Path(credential_mask_layer(process_home))
    work, view = layer.with_name("work"), Path(masked_home_view(process_home))
    for directory in (layer, work, view):
        make_directories(directory)
    for file in credential_files:
        _write_credential_mask(base, layer, file.relative_to(base).parts)
    return work, view


def _write_credential_mask(base: Path, layer: Path, parts: tuple[str, ...]) -> None:
    source, target = base, layer
    for index, name in enumerate(parts):
        if name in {"", ".", ".."}:
            raise ProcessHomeUnavailable("Home mask is not a canonical child")
        source, target = source / name, target / name
        final = index == len(parts) - 1
        if not final and source.is_symlink():
            if not os.path.lexists(target):
                target.symlink_to(source.readlink())
            return
        if not (os.path.exists(source) if final else os.path.isdir(source)):
            # An overlay whiteout: nothing of this name shows from below.
            if not os.path.lexists(target):
                os.mknod(target, stat.S_IFCHR, os.makedev(0, 0))
            return
        if final:
            target.touch(mode=0o600)
        else:
            target.mkdir(mode=0o700, exist_ok=True)


__all__ = [
    "ProcessHomeLease",
    "ProcessHomeRegistry",
    "ProcessHomeUnavailable",
    "TaskProcessHomeNamespace",
    "UnreleasedProcessHome",
    "reclaim_process_home",
    "task_upper_entry",
]
