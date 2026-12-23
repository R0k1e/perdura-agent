"""_install_patches() and _install_seccomp() for the sandbox subprocess."""

from __future__ import annotations

import builtins
import concurrent.futures
import concurrent.futures.thread
import contextvars
import ctypes
import ctypes.util
import functools
import importlib
import io as _io
import mimetypes
import os
import platform as _platform
import shutil
import signal
import socket as _socket
import stat
import subprocess
import sys
import threading
import types
from collections.abc import Callable, Iterator, Mapping
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from types import TracebackType
from typing import (
    Any,  # Type-boundary rationale: ZMQ IPC message; schema defined by sandbox subprocess protocol
    BinaryIO,
    ClassVar,
    Final,
    Never,
    Protocol,
    runtime_checkable,
)

from loguru import logger
from perdura.abi.execution.file_content_capture import (
    DEFAULT_WRITE_CAPTURE_THRESHOLD_BYTES,
)
from perdura.abi.execution.file_read_capture import FILE_READ_OP_OPEN_READ
from perdura.abi.execution.file_write_capture import (
    FILE_WRITE_OP_OPEN_WRITE,
    FILE_WRITE_OP_OS_REPLACE,
    FILE_WRITE_OP_OS_TRUNCATE,
    FILE_WRITE_OP_RENAME,
    FILE_WRITE_OP_RMDIR,
    FILE_WRITE_OP_RMTREE,
    FILE_WRITE_OP_UNLINK,
    WriteContentCaptureStatus,
)
from perdura.abi.execution.process_boundary import (
    ProcessBoundaryGuarantee,
)
from perdura.abi.execution.process_environment import SANDBOX_TEMPORARY_DIRECTORY
from perdura.abi.execution.sandbox import (
    ProcessMode,
    SandboxFileBoundary,
    SandboxFileGrant,
    SandboxProcessHome,
    SandboxProfile,
    private_home_read_crosses,
    sandbox_profile_allows,
    sandbox_profile_excludes_path,
    sandbox_profile_write_veto,
)
from perdura.abi.plugin.capability import AccessScope
from perdura.infra.persistence.context.layout import (
    runtime_environment_root,
    writable_artifact_roots,
)
from perdura.infra.process.parent_death import arm_parent_death_signal
from perdura.infra.runtime.sandbox import python_file_io
from perdura.infra.runtime.sandbox.blob_store import shared_blob_journal_directory
from perdura.infra.runtime.sandbox.code_run_protocol import CODE_RUN_FILENAME_PREFIX
from perdura.infra.runtime.sandbox.deadline_stop import (
    AGENT_CODE_FILENAME,
    FrameOwner,
    nearest_frame_owner,
)
from perdura.infra.runtime.sandbox.process_state import (
    CURRENT_SUBMISSION_SCOPE,
    SandboxProcessContext,
)
from perdura.primitive.identities import ContextId, RunId
from pydantic import BaseModel, ConfigDict, Field

type _OpenPath = str | bytes | int | os.PathLike[str] | os.PathLike[bytes]
type _OpenFdFactory = Callable[[str, int], int]

_PROCESS_CREATION_AUDIT_EVENTS = frozenset(
    {
        "subprocess.Popen",
        "os.system",
        "os.fork",
        "os.forkpty",
        "os.exec",
        "os.posix_spawn",
        "_posixsubprocess.fork_exec",
        "_winapi.CreateProcess",
    }
)


def _reject_python_process_creation(event: str, _args: tuple[object, ...]) -> None:
    if event not in _PROCESS_CREATION_AUDIT_EVENTS:
        return
    _reject_native_process_creation()


PROCESS_CREATION_REFUSAL = (
    "Agent Python process creation denied. Run a command through a shell "
    "session: `session = await shell.new_session()`, then "
    "`await session.spawn([...])` with the argv as a list."
)


def _install_python_process_creation_guard(process_mode: ProcessMode) -> None:
    if process_mode is ProcessMode.ALLOW:
        return
    sys.addaudithook(_reject_python_process_creation)
    for module_name, member in (
        ("_posixsubprocess", "fork_exec"),
        ("_winapi", "CreateProcess"),
    ):
        module = sys.modules.get(module_name)
        if module is not None and member in module.__dict__:
            module.__dict__[member] = _reject_native_process_creation
    if "_fork_exec" in subprocess.__dict__:
        subprocess.__dict__["_fork_exec"] = _reject_native_process_creation


def _reject_native_process_creation(*_args: object, **_kwargs: object) -> Never:
    raise PermissionError(PROCESS_CREATION_REFUSAL)


# The status `os.system` returns when no shell ran the command: libc `system`
# reports a shell it could not start as that shell exiting 127, and a failed
# child creation as -1.
_SHELL_DID_NOT_RUN_EXIT_CODE = 127
_SYSTEM_PROBE_SHELL = "/bin/sh"


def _shell_did_not_run(status: int) -> bool:
    return status == -1 or (
        os.WIFEXITED(status) and os.WEXITSTATUS(status) == _SHELL_DID_NOT_RUN_EXIT_CODE
    )


def _install_os_system_refusal() -> None:
    """Make ``os.system`` raise when the boundary refuses process creation.

    Every other spawn route raises ``PermissionError`` under a boundary that
    refuses a new process. ``os.system`` alone returns: libc hands back the
    status of a command that was not found, so a refusal reads as a command
    that ran and failed. A status that says no shell ran is therefore put to
    the kernel, by spawning the shell directly. A boundary that admits process
    creation runs that probe and the status stands, so ``os.system`` is
    unchanged wherever it works; one that refuses raises the kernel's own
    error number from here.
    """

    if not hasattr(os, "posix_spawn"):
        return
    real_system = os.system

    @functools.wraps(real_system)
    def system(command: str | bytes | os.PathLike[str] | os.PathLike[bytes]) -> int:
        status = real_system(command)
        if not _shell_did_not_run(status):
            return status
        try:
            probe_pid = os.posix_spawn(
                _SYSTEM_PROBE_SHELL, [_SYSTEM_PROBE_SHELL, "-c", ":"], {}
            )
        except PermissionError as refusal:
            raise PermissionError(refusal.errno, refusal.strerror) from None
        except OSError:
            return status
        os.waitpid(probe_pid, 0)
        return status

    os.__dict__["system"] = system


@runtime_checkable
class _SeccompFilter(Protocol):
    def add_rule(self, action: object, syscall: str, *conditions: object) -> None: ...

    def load(self) -> None: ...

    def export_bpf(self, file: BinaryIO) -> None: ...


class _SeccompAdapter:
    """Typed boundary around pyseccomp's untyped dynamic module."""

    def __init__(self, module: types.ModuleType) -> None:
        self._module = module

    def _constant(self, name: str) -> object:
        return getattr(self._module, name)

    @property
    def allow(self) -> object:
        return self._constant("ALLOW")

    @property
    def kill_process(self) -> object:
        return self._constant("KILL_PROCESS")

    def permission_error_action(self) -> object:
        errno_module = self._module.errno
        permission_error = errno_module.EPERM
        errno_factory = self._module.ERRNO
        if not callable(errno_factory):
            raise TypeError("pyseccomp.ERRNO is not callable")
        return errno_factory(permission_error)

    def syscall_filter(self, default_action: object) -> _SeccompFilter:
        filter_factory = self._module.SyscallFilter
        if not callable(filter_factory):
            raise TypeError("pyseccomp.SyscallFilter is not callable")
        result = filter_factory(defaction=default_action)
        if not isinstance(result, _SeccompFilter):
            raise TypeError("pyseccomp.SyscallFilter returned an invalid filter")
        return result

    def argument_equals(self, index: int, value: int) -> object:
        argument_factory = self._module.Arg
        if not callable(argument_factory):
            raise TypeError("pyseccomp.Arg is not callable")
        return argument_factory(index, self._constant("EQ"), value)

    def argument_masked_equals(self, index: int, mask: int, value: int) -> object:
        argument_factory = self._module.Arg
        if not callable(argument_factory):
            raise TypeError("pyseccomp.Arg is not callable")
        return argument_factory(index, self._constant("MASKED_EQ"), mask, value)


class _OnErrorCallback(Protocol):
    def __call__(
        self,
        function: Callable[..., Any],
        path: str,
        _excinfo: tuple[type[BaseException], BaseException, TracebackType],
        /,
    ) -> object: ...


class _OnExcCallback(Protocol):
    def __call__(
        self,
        function: Callable[..., Any],
        path: str,
        exc: BaseException,
        /,
    ) -> object: ...


class _RmtreeCallable(Protocol):
    def __call__(
        self,
        path: str | bytes | os.PathLike[str] | os.PathLike[bytes],
        ignore_errors: bool = False,
        *,
        onerror: _OnErrorCallback | None = None,
        onexc: _OnExcCallback | None = None,
        dir_fd: int | None = None,
    ) -> None: ...


class _ConfinementChecker(Protocol):
    def __call__(
        self,
        path: str | bytes | os.PathLike[str] | os.PathLike[bytes],
        *,
        is_write: bool,
    ) -> None: ...


_resource: types.ModuleType | None = None
try:
    import resource as _resource_mod

    _resource = _resource_mod
except ImportError:
    pass

_wintypes: types.ModuleType | None = None
try:
    import ctypes.wintypes as _wintypes_mod

    _wintypes = _wintypes_mod
except ImportError:
    pass

# Pre-import pyseccomp at module load time (before builtins.open is patched) so
# that its import-time call to ctypes.util.find_library / NamedTemporaryFile does
# not hit the sandboxed open which blocks /tmp access.  Only attempted on Linux
# where seccomp is used; ImportError is surfaced at call-site if missing.
_pyseccomp: _SeccompAdapter | None = None
if _platform.system() == "Linux":
    try:
        _pyseccomp = _SeccompAdapter(importlib.import_module("pyseccomp"))
    except ImportError:
        pass


def _path_in_any_root(resolved_path: str, roots: list[str]) -> bool:
    return any(
        resolved_path == root or resolved_path.startswith(root + os.sep)
        for root in roots
    )


def _is_read_only_open_mode(mode: str) -> bool:
    return not any(flag in mode for flag in ("w", "a", "x", "+"))


def _reject_dir_fd_relative_call(
    op_name: str, *dir_fds: int | None, suppressed: bool
) -> None:
    """Refuse a dir_fd-relative call rather than resolve it against the wrong root.

    Every sandboxed write wrapper below resolves and ledgers ``path`` (and
    ``check_workdir_confinement``s it) against ``workdir_path``. A non-null
    ``dir_fd`` makes the real syscall resolve that same path relative to an
    open directory file descriptor instead, so confining and ledgering it
    against ``workdir_path`` names a different path than the one the OS
    actually acts on (F-100). The Agent has no legitimate use for ``dir_fd``
    -- it exists in POSIX to let a C program avoid a TOCTOU race across
    several path-based syscalls, a concern Python's ``open()``/``os.*``
    composition does not share -- so this refuses the call outright, before
    any resolution or ledgering runs, rather than attempting to resolve it.

    ``suppressed`` is ``ctx._write_capture_suppressed`` at the call site: the
    sole legitimate dir_fd-relative caller in this process is CPython's own
    `shutil.rmtree` safe-fd descent (`_rmtree_safe_fd`, active whenever
    ``os.open``/``os.unlink``/``os.rmdir``/``os.stat`` all support ``dir_fd``,
    true on this platform), reached only from `_sandboxed_rmtree`'s own
    `real_rmtree(...)` call, which is the one place this suppression flag is
    ever set. That recursion's dir_fd chain is rooted at a path
    `_sandboxed_rmtree` already confinement-checked before suppressing, and
    every entry it removes is already ledgered as one whole-tree write before
    the recursion starts, so letting it proceed does not reopen the gap this
    refusal closes for every unsuppressed (Agent-authored or otherwise
    direct) caller.
    """
    if suppressed:
        return
    for dir_fd in dir_fds:
        if dir_fd is not None:
            raise PermissionError(
                f"{op_name}: dir_fd-relative calls are refused; dir_fd={dir_fd!r}"
            )


def _sys_path_read_roots() -> list[str]:
    roots: list[str] = []
    for entry in sys.path:
        if not entry:
            continue
        resolved = os.path.realpath(entry)
        if os.path.isdir(resolved) and resolved not in roots:
            roots.append(resolved)
    return roots


# What ``build_patch_config`` sends to this process.
type _PatchConfig = dict[str, Any]


def _init_patch_runtime(
    cfg: _PatchConfig, ctx: SandboxProcessContext
) -> tuple[str, list[str]]:
    mimetypes.init()
    ctx.patch.update(cfg)
    ctx.workdir = cfg.get("workdir", ".")
    raw_private_root = cfg.get("private_root")
    if not isinstance(raw_private_root, str) or not raw_private_root:
        raise ValueError(
            "patches._init_patch_runtime: bootstrap config requires a non-empty "
            f"private_root; actual={raw_private_root!r} context_id={ctx.context_id!r} run_id={ctx.run_id!r}"
        )
    ctx.private_root = os.path.realpath(raw_private_root)
    raw_runtime_artifacts_root = cfg.get("runtime_artifacts_root")
    if (
        not isinstance(raw_runtime_artifacts_root, str)
        or not raw_runtime_artifacts_root
    ):
        raise ValueError(
            "patches._init_patch_runtime: bootstrap config requires a non-empty "
            f"runtime_artifacts_root; actual={raw_runtime_artifacts_root!r} "
            f"context_id={ctx.context_id!r} run_id={ctx.run_id!r} workdir={ctx.workdir!r}"
        )
    ctx.runtime_artifacts_root = os.path.realpath(raw_runtime_artifacts_root)
    environment_root = _required_root(
        cfg.get("environment_root"), "environment_root", ctx
    )
    ctx.media_inputs_root = _required_root(
        cfg.get("media_inputs_root"), "media_inputs_root", ctx
    )
    context_id = cfg["context_id"]
    run_id = cfg["run_id"]
    if not isinstance(context_id, str) or not context_id:
        raise ValueError("Sandbox bootstrap requires a non-empty ContextId")
    if run_id is not None and (not isinstance(run_id, str) or not run_id):
        raise ValueError("Sandbox bootstrap RunId must be non-empty or None")
    ctx.context_id = ContextId(context_id)
    ctx.run_id = None if run_id is None else RunId(run_id)
    raw_timeout = cfg["step_timeout"]
    ctx.step_timeout = (
        float(raw_timeout) if raw_timeout and float(raw_timeout) > 0 else None
    )
    workdir_path = os.path.realpath(ctx.workdir)
    # Runtime-owned exceptions kept out of the profile: sys.path entries are
    # read-only importable, and the private tmp is read/write scratch. Writes
    # under the Task-private home stay in that scratch too; an uncovered read
    # is decided later from the shipped process home.
    sys_path_roots: list[str] = _sys_path_read_roots()
    ctx.runtime_code_roots = tuple(
        root
        for root in (
            *sys_path_roots,
            os.path.realpath(sys.base_prefix),
            environment_root,
            ctx.runtime_artifacts_root,
        )
        if not _path_in_any_root(workdir_path, [root])
        and not _path_in_any_root(ctx.private_root, [root])
    )
    tmp_roots: list[str] = [SANDBOX_TEMPORARY_DIRECTORY]
    return workdir_path, tmp_roots


def _configured_process_home(
    cfg: Mapping[str, object],
) -> SandboxProcessHome | None:
    raw = cfg.get("process_home")
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ValueError(
            "patches._configured_process_home: process_home must be an object or "
            f"null; actual={type(raw).__name__}"
        )
    return SandboxProcessHome.model_validate(raw)


def _required_root(raw: object, key: str, ctx: SandboxProcessContext) -> str:
    if not isinstance(raw, str) or not raw:
        raise ValueError(
            "patches._init_patch_runtime: bootstrap config requires a non-empty "
            f"{key}; actual={raw!r} context_id={ctx.context_id!r} "
            f"run_id={ctx.run_id!r}"
        )
    return os.path.realpath(raw)


def _build_workdir_confinement_checker(
    workdir_path: str,
    sys_path_roots: list[str],
    tmp_roots: list[str],
    profile_read_roots: list[str],
    profile_write_roots: list[str],
    profile_runtime_roots: list[str],
    profile_excluded_roots: list[str],
    runtime_artifacts_root: str,
    environment_directory: str,
    media_inputs_root: str,
    *,
    profile_scoped_roots: tuple[str, ...] = (),
    profile_scoped_grants: tuple[str, ...] = (),
    journal_directory: Path | None = None,
    profile_file_refusals: tuple[SandboxFileBoundary, ...] = (),
    profile_file_grants: tuple[SandboxFileGrant, ...] = (),
    protected_write_roots: tuple[str, ...] = (),
    process_home: SandboxProcessHome | None = None,
) -> _ConfinementChecker:
    environment_root = runtime_environment_root(Path(environment_directory))
    if environment_root.is_symlink():
        raise ValueError("Run environment root cannot be a symbolic link")
    # Single boundary-definition authority: the sandbox_profile roots, judged by
    # the same sandbox_profile_allows the kernel VFS layer uses. sys.path (read)
    # and tmp (read/write) are the two runtime-owned exceptions checked first.
    confinement_profile = SandboxProfile(
        profile_id="sandbox-confinement",
        file_read_roots=tuple(profile_read_roots),
        file_write_roots=tuple(profile_write_roots),
        runtime_ro_paths=tuple(profile_runtime_roots),
        runtime_rw_paths=tuple(
            str(root.resolve())
            for root in (
                environment_root,
                *writable_artifact_roots(
                    Path(runtime_artifacts_root),
                    Path(media_inputs_root),
                    is_symlink=Path.is_symlink,
                ),
            )
        )
        + (() if journal_directory is None else (str(journal_directory),)),
        file_excluded_roots=tuple(profile_excluded_roots),
        file_scoped_roots=profile_scoped_roots,
        file_scoped_grants=profile_scoped_grants,
        file_refusals=profile_file_refusals,
        file_grants=profile_file_grants,
        file_protected_write_roots=protected_write_roots,
        process_home=process_home,
    )
    home = None if process_home is None else os.path.normpath(process_home.host_home)
    native_lstat = os.lstat

    def _view_entry(path: str) -> os.stat_result | None:
        # The merged home, not the upper directory: this process may not have
        # the upper mounted, and the view is what a native read would open.
        try:
            return native_lstat(path)
        except OSError:
            return None

    def _under_home(path: str) -> bool:
        if home is None:
            return False
        if home == os.sep:
            return path.startswith(os.sep)
        return path == home or path.startswith(home + os.sep)

    def _check(
        path: str | bytes | os.PathLike[str] | os.PathLike[bytes],
        *,
        is_write: bool,
    ) -> None:
        path_str = os.fsdecode(path) if isinstance(path, bytes) else str(path)
        resolved = os.path.realpath(os.path.join(workdir_path, path_str))
        spelling = os.path.abspath(os.path.join(workdir_path, path_str))
        if any(
            boundary.refuses(spelling) or boundary.refuses(resolved)
            for boundary in profile_file_refusals
        ):
            raise PermissionError(f"Path requires Host File resolution: {path!r}")
        if sandbox_profile_excludes_path(
            confinement_profile,
            path=resolved,
            op="write" if is_write else "read",
        ):
            raise PermissionError(
                f"Path is private to the Host: {path!r}. No path or grant reaches "
                "it, so do not request access or retry. Read your own earlier "
                "records with me.history."
            )
        if is_write and sandbox_profile_write_veto(confinement_profile, resolved):
            raise PermissionError(
                f"Path is protected Host storage: {path!r}. No path or grant makes "
                "it writable. Write in your workspace or temporary directory."
            )
        if not is_write and _path_in_any_root(resolved, sys_path_roots):
            return
        if is_write and (
            _path_in_any_root(resolved, tmp_roots)
            or (home is not None and _path_in_any_root(resolved, [home]))
        ):
            return
        if not is_write and _path_in_any_root(resolved, tmp_roots):
            return
        if not is_write and _under_home(resolved):
            if private_home_read_crosses(
                confinement_profile, resolved, exists=_view_entry
            ):
                raise PermissionError(f"Path requires Host File resolution: {path!r}")
            return
        allowed = sandbox_profile_allows(
            confinement_profile,
            scope=AccessScope.FILE,
            op="write" if is_write else "read",
            selectors={"path": resolved},
        )
        if not allowed:
            raise PermissionError(f"Path escapes workdir: {path!r} → {resolved!r}")

    return _check


def _configured_checker(cfg: _PatchConfig, tmp_roots: list[str]) -> _ConfinementChecker:
    """The check one boundary configuration asks for."""

    def roots(key: str) -> list[str]:
        return [os.path.realpath(str(root)) for root in cfg.get(key, [])]

    return _build_workdir_confinement_checker(
        os.path.realpath(cfg.get("workdir", ".")),
        _sys_path_read_roots(),
        tmp_roots,
        roots("file_read_roots"),
        roots("file_write_roots"),
        roots("runtime_ro_paths"),
        roots("file_excluded_roots"),
        os.path.realpath(cfg["runtime_artifacts_root"]),
        os.path.realpath(cfg["environment_root"]),
        os.path.realpath(cfg["media_inputs_root"]),
        profile_scoped_roots=tuple(roots("file_scoped_roots")),
        profile_scoped_grants=tuple(roots("file_scoped_grants")),
        journal_directory=shared_blob_journal_directory(cfg),
        profile_file_grants=tuple(
            SandboxFileGrant.model_validate(item) for item in cfg["file_grants"]
        ),
        profile_file_refusals=tuple(
            SandboxFileBoundary.model_validate(item) for item in cfg["file_refusals"]
        ),
        protected_write_roots=tuple(
            str(item) for item in cfg.get("file_protected_write_roots", ())
        ),
        process_home=_configured_process_home(cfg),
    )


def code_run_file_check(boot: _PatchConfig, limit: _PatchConfig) -> _ConfinementChecker:
    """Hold one CodeRun's file functions below what its process may do.

    It decides for Python's file functions only. The process's OS sandbox
    stays the wider one, so it is no boundary against native code.
    """

    # Only a process with a private temporary directory may write there freely.
    private_tmp = boot.get("process_home") is not None
    check = _configured_checker(
        {**boot, **limit, "process_home": boot.get("process_home")},
        [SANDBOX_TEMPORARY_DIRECTORY] if private_tmp else [],
    )

    def limited(
        path: str | bytes | os.PathLike[str] | os.PathLike[bytes], *, is_write: bool
    ) -> None:
        if os.fspath(path) in (os.devnull, os.fsencode(os.devnull)):
            return
        try:
            check(path, is_write=is_write)
        except PermissionError as error:
            raise PermissionError(f"{error}. {limit['reason']}") from None

    return limited


# The native mutations no capture wrapper covers, with the path each writes.
_UNCAPTURED_MUTATIONS = (
    ("mkdir", 0, "path"),
    ("symlink", 1, "dst"),
    ("link", 1, "dst"),
    ("chmod", 0, "path"),
    ("utime", 0, "path"),
)


def _limit_uncaptured_mutations() -> None:
    """Apply a CodeRun's own file limit to the calls nothing else checks."""

    def limited(function: str, position: int, name: str) -> Callable[..., object]:
        native = os.__dict__[function]

        @functools.wraps(native)
        def call(*args: object, **kwargs: object) -> object:
            check = _running_file_limit()
            if check is not None:
                path = args[position] if len(args) > position else kwargs[name]
                given = path.__fspath__() if isinstance(path, os.PathLike) else path
                if not isinstance(given, str | bytes) or any(
                    kwargs.get(key) is not None for key in ("dir_fd", "dst_dir_fd")
                ):
                    raise PermissionError(
                        f"os.{function} needs a path while this code's file "
                        "permissions are narrower than its process's"
                    )
                check(given, is_write=True)
            return native(*args, **kwargs)

        return call

    for function, position, name in _UNCAPTURED_MUTATIONS:
        os.__dict__[function] = limited(function, position, name)


class _SubmissionThread(threading.Thread):
    """A thread that runs in the context of the code that started it."""

    def start(self) -> None:
        if CURRENT_SUBMISSION_SCOPE.get() is not None:
            self._submission = contextvars.copy_context()
        super().start()

    def run(self) -> None:
        context = getattr(self, "_submission", None)
        if context is None:
            super().run()
        else:
            context.run(super().run)


class _SubmissionThreadPoolExecutor(ThreadPoolExecutor):
    """A pool whose calls run in the context of the code that submits them."""

    def submit[**P, T](
        self, fn: Callable[P, T], /, *args: P.args, **kwargs: P.kwargs
    ) -> Future[T]:
        if CURRENT_SUBMISSION_SCOPE.get() is None:
            return super().submit(fn, *args, **kwargs)
        context = contextvars.copy_context()
        return super().submit(functools.partial(context.run, fn, *args, **kwargs))


def _carry_the_submission_into_threads() -> None:
    """Run a thread or pooled call that code starts in that code's context.

    A plain thread or an executor does not copy the caller's context, so a
    file it writes would name no CodeRun and escape that CodeRun's file limit.
    Outside a submission nothing changes.
    """

    threading.__dict__["Thread"] = _SubmissionThread
    for module in (concurrent.futures, concurrent.futures.thread):
        module.__dict__["ThreadPoolExecutor"] = _SubmissionThreadPoolExecutor


def _running_file_limit() -> _ConfinementChecker | None:
    """The limit of the CodeRun whose code calls, None for the runtime's own."""

    scope = CURRENT_SUBMISSION_SCOPE.get()
    if scope is None or scope.file_limit is None:
        return None
    owner = nearest_frame_owner(
        sys._getframe(2),
        ignored_filenames=(__file__, python_file_io.__file__),
        agent_filename_prefix=CODE_RUN_FILENAME_PREFIX,
    )
    return None if owner is FrameOwner.RUNTIME else scope.file_limit


def _permissive_confinement_checker() -> _ConfinementChecker:
    """A confinement checker that allows every path.

    Selected, not configured: it carries no root list of its own. Used under
    ``FILESYSTEM_ISOLATION`` (bwrap, Seatbelt) and under a mode that releases isolation,
    where an OS namespace or an explicit operator opt-out already decides
    which paths are reachable at all -- the Python layer contributes no
    second refusal for the one concern it can genuinely replace, while write
    grounding holds on every boundary.
    """

    def _check(
        path: str | bytes | os.PathLike[str] | os.PathLike[bytes],
        *,
        is_write: bool,
    ) -> None:
        return None

    return _check


def _captures_agent_read(ctx: SandboxProcessContext) -> bool:
    """A runtime-owned file access is not evidence of an Agent observing bytes."""
    return (
        ctx.read_capture_active()
        and nearest_frame_owner(
            sys._getframe(2),
            ignored_filenames=(__file__, python_file_io.__file__),
            agent_filename_prefix=(AGENT_CODE_FILENAME, CODE_RUN_FILENAME_PREFIX),
        )
        is not FrameOwner.RUNTIME
    )


def _build_patch_open(
    workdir_path: str,
    check_workdir_confinement: _ConfinementChecker,
    ctx: SandboxProcessContext,
) -> Callable[..., object]:
    real_open = builtins.open

    def _sandboxed_open(
        path: _OpenPath,
        mode: str = "r",
        buffering: int = -1,
        encoding: str | None = None,
        errors: str | None = None,
        newline: str | None = None,
        closefd: bool = True,
        opener: _OpenFdFactory | None = None,
    ) -> object:
        if isinstance(path, int):
            return real_open(
                path,
                mode,
                buffering,
                encoding,
                errors,
                newline,
                closefd=closefd,
                opener=opener,
            )
        path_str = str(path)
        is_write = not _is_read_only_open_mode(mode)
        resolved = os.path.realpath(os.path.join(workdir_path, path_str))
        check_workdir_confinement(path_str, is_write=is_write)
        # W3c: capture whole-file before-content for a write-mode open, ledgered
        # pending -- the after-content is not known until the caller closes the
        # returned file object, so resolution happens once at Step end
        # (SandboxProcessContext.resolved_step_file_writes). Only Agent-authored
        # code is captured; sandbox infrastructure writes (SHM payloads, etc.)
        # are not agent-visible facts and stay out of the ledger.
        if is_write and ctx.write_capture_active():
            before = ctx.capture_write_before(resolved)
            before_status, before_text, before_sha256 = (
                before.status,
                before.text,
                before.sha256,
            )
            ctx.resolve_pending_write_before(
                path=resolved,
                before_status=before_status,
                before_text=before_text,
                before_sha256=before_sha256,
            )
            ctx.authorize_write_before_mutation(
                path=resolved,
                before_status=before_status,
                before_sha256=before_sha256,
            )
            ctx.record_pending_write(
                op_name=FILE_WRITE_OP_OPEN_WRITE,
                path=resolved,
                before_status=before_status,
                before_text=before_text,
                before_sha256=before_sha256,
            )
        elif not is_write and _captures_agent_read(ctx):
            # Read-operation capture (the write-capture design applied to
            # the read direction):
            # the whole record is known the moment the read happens -- there
            # is no after-state to wait for -- so this ledgers directly and
            # completely, at open time. No path-based secret handling
            # (OPEN-POLICY-001/CANDIDATE-A): every read is recorded
            # identically regardless of path.
            captured = ctx.capture_read_content(resolved)
            if captured is not None:
                content_hash, byte_size = captured
                ctx.record_captured_read(
                    op_name=FILE_READ_OP_OPEN_READ,
                    path=resolved,
                    content_hash=content_hash,
                    byte_size=byte_size,
                )
        return real_open(
            resolved,
            mode,
            buffering,
            encoding,
            errors,
            newline,
            closefd=closefd,
            opener=opener,
        )

    return _sandboxed_open


def _build_patch_fileio(
    workdir_path: str,
    check_workdir_confinement: _ConfinementChecker,
    ctx: SandboxProcessContext,
) -> Callable[..., object]:
    """Mediate ``io.FileIO`` on the same terms as ``_sandboxed_open`` (WRITE-GROUNDING-004).

    CPython's ``FileIO`` constructor issues the ``open`` syscall itself; it
    never calls ``builtins.open``, ``io.open``, or ``os.open``, so patching
    those three names alone leaves it a writable-descriptor factory no
    patched name observes. Same confinement check, same capture, same
    ``authorize_write_before_mutation`` call, same ``FILE_WRITE_OP_OPEN_WRITE``/
    ``FILE_READ_OP_OPEN_READ`` op names as the corresponding ``open`` branch.
    """
    real_fileio = _io.FileIO

    def _sandboxed_fileio(
        file: _OpenPath,
        mode: str = "r",
        closefd: bool = True,
        opener: _OpenFdFactory | None = None,
    ) -> object:
        if isinstance(file, int):
            return real_fileio(file, mode, closefd=closefd, opener=opener)
        path_str = str(file)
        is_write = not _is_read_only_open_mode(mode)
        resolved = os.path.realpath(os.path.join(workdir_path, path_str))
        check_workdir_confinement(path_str, is_write=is_write)
        if is_write and ctx.write_capture_active():
            before = ctx.capture_write_before(resolved)
            before_status, before_text, before_sha256 = (
                before.status,
                before.text,
                before.sha256,
            )
            ctx.resolve_pending_write_before(
                path=resolved,
                before_status=before_status,
                before_text=before_text,
                before_sha256=before_sha256,
            )
            ctx.authorize_write_before_mutation(
                path=resolved,
                before_status=before_status,
                before_sha256=before_sha256,
            )
            ctx.record_pending_write(
                op_name=FILE_WRITE_OP_OPEN_WRITE,
                path=resolved,
                before_status=before_status,
                before_text=before_text,
                before_sha256=before_sha256,
            )
        elif not is_write and _captures_agent_read(ctx):
            captured = ctx.capture_read_content(resolved)
            if captured is not None:
                content_hash, byte_size = captured
                ctx.record_captured_read(
                    op_name=FILE_READ_OP_OPEN_READ,
                    path=resolved,
                    content_hash=content_hash,
                    byte_size=byte_size,
                )
        return real_fileio(resolved, mode, closefd=closefd, opener=opener)

    return _sandboxed_fileio


def _build_patch_open_code(
    workdir_path: str,
    check_workdir_confinement: _ConfinementChecker,
    ctx: SandboxProcessContext,
) -> Callable[[str], object]:
    """Mediate ``io.open_code`` (WRITE-GROUNDING-004).

    Always read-only: ``open_code`` exists for the import system to read
    source/bytecode, and takes no mode. Confined and read-captured on the
    same terms as a read-mode ``open`` call.
    """
    real_open_code = _io.open_code

    def _sandboxed_open_code(path: str) -> object:
        path_str = str(path)
        resolved = os.path.realpath(os.path.join(workdir_path, path_str))
        check_workdir_confinement(path_str, is_write=False)
        if _captures_agent_read(ctx):
            captured = ctx.capture_read_content(resolved)
            if captured is not None:
                content_hash, byte_size = captured
                ctx.record_captured_read(
                    op_name=FILE_READ_OP_OPEN_READ,
                    path=resolved,
                    content_hash=content_hash,
                    byte_size=byte_size,
                )
        return real_open_code(resolved)

    return _sandboxed_open_code


def _build_rmtree_with_callbacks(
    check_workdir_confinement: _ConfinementChecker,
    real_rmtree: Callable[..., None],
    ctx: SandboxProcessContext,
    resolve_capture_path: Callable[
        [str | bytes | os.PathLike[str] | os.PathLike[bytes]], str
    ],
) -> _RmtreeCallable:
    @contextmanager
    def _capture_unsuppressed() -> Iterator[None]:
        """Lift suppression only for the duration of one Agent-supplied callback.

        `_write_capture_suppressed` exists to keep `real_rmtree`'s own internal
        `os.unlink`/`os.rmdir` calls from double-ledgering the tree
        `_sandboxed_rmtree` already recorded as one top-level entry. An
        Agent-supplied `onexc`/`onerror` callback is not that internal
        bookkeeping -- it is Agent code the caller chose to run, and a write it
        performs must reach the ledger like any other Agent write, so
        suppression is narrowed to exclude exactly this window.
        """
        previously_suppressed = ctx._write_capture_suppressed
        ctx._write_capture_suppressed = False
        try:
            yield
        finally:
            ctx._write_capture_suppressed = previously_suppressed

    def _wrap_onexc(onexc: _OnExcCallback) -> _OnExcCallback:
        def _wrapped(
            function: Callable[..., Any], path: str, exc: BaseException, /
        ) -> object:
            with _capture_unsuppressed():
                return onexc(function, path, exc)

        return _wrapped

    def _wrap_onerror(onerror: _OnErrorCallback) -> _OnErrorCallback:
        def _wrapped(
            function: Callable[..., Any],
            path: str,
            excinfo: tuple[type[BaseException], BaseException, TracebackType],
            /,
        ) -> object:
            with _capture_unsuppressed():
                return onerror(function, path, excinfo)

        return _wrapped

    def _sandboxed_rmtree(
        path: str | bytes | os.PathLike[str] | os.PathLike[bytes],
        ignore_errors: bool = False,
        *,
        onerror: _OnErrorCallback | None = None,
        onexc: _OnExcCallback | None = None,
        dir_fd: int | None = None,
    ) -> None:
        _reject_dir_fd_relative_call(
            FILE_WRITE_OP_RMTREE, dir_fd, suppressed=ctx._write_capture_suppressed
        )
        check_workdir_confinement(path, is_write=True)
        capture = ctx.write_capture_active()
        if capture:
            ctx.record_completed_write(
                op_name=FILE_WRITE_OP_RMTREE,
                path=resolve_capture_path(path),
                before_status=WriteContentCaptureStatus.NOT_A_REGULAR_FILE,
                before_text=None,
                after_status=WriteContentCaptureStatus.ABSENT,
                after_text=None,
            )
        # `real_rmtree`'s own implementation removes every file and the
        # directory itself through `os.unlink`/`os.rmdir` -- already-patched
        # names -- so capture is suppressed for the duration of this one call:
        # the ledger entry above already accounts for the whole tree, using
        # the accurate top-level path the Agent named, and the internal calls
        # would otherwise duplicate it, sometimes with an fd-relative path this
        # checker cannot resolve against `workdir_path`. An Agent-supplied
        # `onexc`/`onerror` callback runs inside this same call, so it is
        # wrapped to lift suppression for exactly its own duration -- a write
        # it performs is not rmtree's own bookkeeping and must not be swallowed.
        ctx._write_capture_suppressed = True
        try:
            if onexc is not None:
                real_rmtree(
                    path,
                    ignore_errors=ignore_errors,
                    onexc=_wrap_onexc(onexc),
                    dir_fd=dir_fd,
                )
                return
            if onerror is not None:
                real_rmtree(
                    path,
                    ignore_errors=ignore_errors,
                    onerror=_wrap_onerror(onerror),
                    dir_fd=dir_fd,
                )
                return
            real_rmtree(path, ignore_errors=ignore_errors, dir_fd=dir_fd)
        finally:
            ctx._write_capture_suppressed = False

    return _sandboxed_rmtree


class _OSOpenCallable(Protocol):
    def __call__(
        self,
        path: str | bytes | os.PathLike[str] | os.PathLike[bytes],
        flags: int,
        mode: int = 0o777,
        *,
        dir_fd: int | None = None,
    ) -> int: ...


class _RemovePathCallable(Protocol):
    def __call__(
        self,
        path: str | bytes | os.PathLike[str] | os.PathLike[bytes],
        *,
        dir_fd: int | None = None,
    ) -> None: ...


class _TruncateCallable(Protocol):
    def __call__(
        self,
        path: int | str | bytes | os.PathLike[str] | os.PathLike[bytes],
        length: int,
    ) -> None: ...


class _MovePathCallable(Protocol):
    def __call__(
        self,
        src: str | bytes | os.PathLike[str] | os.PathLike[bytes],
        dst: str | bytes | os.PathLike[str] | os.PathLike[bytes],
        *,
        src_dir_fd: int | None = None,
        dst_dir_fd: int | None = None,
    ) -> None: ...


class _CapturePathResolver(Protocol):
    def __call__(
        self,
        path: str | bytes | os.PathLike[str] | os.PathLike[bytes],
    ) -> str: ...


def _os_open_is_write(flags: int) -> bool:
    write_flags = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_APPEND | os.O_TRUNC
    return bool(flags & write_flags)


def _record_source_path_removed(
    *,
    ctx: SandboxProcessContext,
    op_name: str,
    resolved_src: str,
    src_before_status: WriteContentCaptureStatus,
    src_before_text: str | None,
    src_before_sha256: str | None,
) -> None:
    """Ledger that a move/replace's source path is gone.

    A rename or replace moves content; it does not merely add it at the
    destination. Without this, the source path's disappearance was
    invisible to the audit trail and to any whole-file diff -- a move looked
    exactly like a new file appearing out of nowhere. `after_status` is
    always `ABSENT`: the source path no longer names anything once the
    real call has returned. This is a change fact, not a Diff
    (a whole-file Diff has no after-content for a deletion): the downstream
    projection (`perdura.app.file_diffs`) already classifies any
    `after_status != CAPTURED` record as `CHANGE_NO_DIFF` rather than
    fabricating one.
    """
    ctx.record_completed_write(
        op_name=op_name,
        path=resolved_src,
        before_status=src_before_status,
        before_text=src_before_text,
        before_sha256=src_before_sha256,
        after_status=WriteContentCaptureStatus.ABSENT,
        after_text=None,
    )


def _build_patch_os_open(
    *,
    ctx: SandboxProcessContext,
    check_workdir_confinement: _ConfinementChecker,
    resolve_capture_path: _CapturePathResolver,
    real_os_open: _OSOpenCallable,
) -> _OSOpenCallable:
    def _sandboxed_os_open(
        path: str | bytes | os.PathLike[str] | os.PathLike[bytes],
        flags: int,
        mode: int = 0o777,
        *,
        dir_fd: int | None = None,
    ) -> int:
        _reject_dir_fd_relative_call(
            "os.open", dir_fd, suppressed=ctx._write_capture_suppressed
        )
        is_write = _os_open_is_write(flags)
        check_workdir_confinement(path, is_write=is_write)
        if ctx.write_capture_active() and is_write:
            resolved = resolve_capture_path(path)
            before = ctx.capture_write_before(resolved)
            before_status, before_text, before_sha256 = (
                before.status,
                before.text,
                before.sha256,
            )
            ctx.resolve_pending_write_before(
                path=resolved,
                before_status=before_status,
                before_text=before_text,
                before_sha256=before_sha256,
            )
            ctx.authorize_write_before_mutation(
                path=resolved,
                before_status=before_status,
                before_sha256=before_sha256,
            )
            ctx.record_pending_write(
                op_name=FILE_WRITE_OP_OPEN_WRITE,
                path=resolved,
                before_status=before_status,
                before_text=before_text,
                before_sha256=before_sha256,
            )
        elif not is_write and _captures_agent_read(ctx):
            # Read-operation capture: mirrors the `_sandboxed_open` branch
            # above for the `os.open` entry point (OPEN-POLICY-001/
            # CANDIDATE-A: no path-based secret handling).
            resolved = resolve_capture_path(path)
            try:
                captured = ctx.capture_read_content(resolved)
            except IsADirectoryError:
                # `os.open`, unlike `open`, opens a directory. That reads no
                # content, so there is none to record.
                captured = None
            if captured is not None:
                content_hash, byte_size = captured
                ctx.record_captured_read(
                    op_name=FILE_READ_OP_OPEN_READ,
                    path=resolved,
                    content_hash=content_hash,
                    byte_size=byte_size,
                )
        if dir_fd is None:
            return real_os_open(path, flags, mode)
        return real_os_open(path, flags, mode, dir_fd=dir_fd)

    return _sandboxed_os_open


def _build_patch_unlink(
    *,
    ctx: SandboxProcessContext,
    check_workdir_confinement: _ConfinementChecker,
    resolve_capture_path: _CapturePathResolver,
    real_os_unlink: _RemovePathCallable,
) -> _RemovePathCallable:
    def _sandboxed_unlink(
        path: str | bytes | os.PathLike[str] | os.PathLike[bytes],
        *,
        dir_fd: int | None = None,
    ) -> None:
        _reject_dir_fd_relative_call(
            FILE_WRITE_OP_UNLINK, dir_fd, suppressed=ctx._write_capture_suppressed
        )
        check_workdir_confinement(path, is_write=True)
        if ctx.write_capture_active():
            resolved = resolve_capture_path(path)
            before = ctx.capture_write_before(resolved)
            before_status, before_text, before_sha256 = (
                before.status,
                before.text,
                before.sha256,
            )
            ctx.resolve_pending_write_before(
                path=resolved,
                before_status=before_status,
                before_text=before_text,
                before_sha256=before_sha256,
            )
            ctx.record_completed_write(
                op_name=FILE_WRITE_OP_UNLINK,
                path=resolved,
                before_status=before_status,
                before_text=before_text,
                before_sha256=before_sha256,
                after_status=WriteContentCaptureStatus.ABSENT,
                after_text=None,
            )
        if dir_fd is None:
            real_os_unlink(path)
            return
        real_os_unlink(path, dir_fd=dir_fd)

    return _sandboxed_unlink


def _build_patch_os_truncate(
    *,
    ctx: SandboxProcessContext,
    check_workdir_confinement: _ConfinementChecker,
    resolve_capture_path: _CapturePathResolver,
    real_os_truncate: _TruncateCallable,
) -> _TruncateCallable:
    def _sandboxed_os_truncate(
        path: int | str | bytes | os.PathLike[str] | os.PathLike[bytes],
        length: int,
    ) -> None:
        """Confine and ground a path-form truncate (STATED-GUARANTEE-002).

        `os.truncate` is the one content-mutating entrypoint on the `os`
        surface that names a path and needs no `open`, so without this it
        reaches the filesystem without passing the open-time gate every other
        write passes. The descriptor form is a different call already
        confined and grounded by the write-mode `open`/`os.open` that
        produced the descriptor: `check_workdir_confinement` takes a path and
        cannot judge an int (it would stringify and resolve
        `<workdir>/<fd>`, wrongly allowing), so a descriptor is passed
        through to the real syscall unchanged rather than "checked" by a
        check that cannot see it.
        """
        if isinstance(path, int):
            real_os_truncate(path, length)
            return
        check_workdir_confinement(path, is_write=True)
        if ctx.write_capture_active():
            resolved = resolve_capture_path(path)
            before = ctx.capture_write_before(resolved)
            before_status, before_text, before_sha256 = (
                before.status,
                before.text,
                before.sha256,
            )
            ctx.resolve_pending_write_before(
                path=resolved,
                before_status=before_status,
                before_text=before_text,
                before_sha256=before_sha256,
            )
            ctx.authorize_write_before_mutation(
                path=resolved,
                before_status=before_status,
                before_sha256=before_sha256,
            )
            real_os_truncate(path, length)
            after = ctx.capture_write_before(resolved)
            after_status, after_text, after_sha256 = (
                after.status,
                after.text,
                after.sha256,
            )
            ctx.record_completed_write(
                op_name=FILE_WRITE_OP_OS_TRUNCATE,
                path=resolved,
                before_status=before_status,
                before_text=before_text,
                before_sha256=before_sha256,
                after_status=after_status,
                after_text=after_text,
                after_sha256=after_sha256,
            )
            return
        real_os_truncate(path, length)

    return _sandboxed_os_truncate


def _build_patch_rename(
    *,
    ctx: SandboxProcessContext,
    check_workdir_confinement: _ConfinementChecker,
    resolve_capture_path: _CapturePathResolver,
    real_os_rename: _MovePathCallable,
) -> _MovePathCallable:
    def _sandboxed_rename(
        src: str | bytes | os.PathLike[str] | os.PathLike[bytes],
        dst: str | bytes | os.PathLike[str] | os.PathLike[bytes],
        *,
        src_dir_fd: int | None = None,
        dst_dir_fd: int | None = None,
    ) -> None:
        _reject_dir_fd_relative_call(
            FILE_WRITE_OP_RENAME,
            src_dir_fd,
            dst_dir_fd,
            suppressed=ctx._write_capture_suppressed,
        )
        check_workdir_confinement(src, is_write=True)
        check_workdir_confinement(dst, is_write=True)
        capture = ctx.write_capture_active()
        resolved_dst = resolve_capture_path(dst) if capture else ""
        resolved_src = resolve_capture_path(src) if capture else ""
        before_status = WriteContentCaptureStatus.ABSENT
        before_text: str | None = None
        src_before_status = WriteContentCaptureStatus.ABSENT
        src_before_text: str | None = None
        if capture:
            # Both ends are workspace effects: the destination gains content
            # and the source path is removed, so each is grounded before the
            # first of the two is touched.
            before = ctx.capture_write_before(resolved_dst)
            before_status, before_text, before_sha256 = (
                before.status,
                before.text,
                before.sha256,
            )
            src_before = ctx.capture_write_before(resolved_src)
            src_before_status, src_before_text, src_before_sha256 = (
                src_before.status,
                src_before.text,
                src_before.sha256,
            )
            ctx.resolve_pending_write_before(
                path=resolved_dst,
                before_status=before_status,
                before_text=before_text,
                before_sha256=before_sha256,
            )
            ctx.resolve_pending_write_before(
                path=resolved_src,
                before_status=src_before_status,
                before_text=src_before_text,
                before_sha256=src_before_sha256,
            )
            ctx.authorize_write_before_mutation(
                path=resolved_dst,
                before_status=before_status,
                before_sha256=before_sha256,
            )
            ctx.authorize_write_before_mutation(
                path=resolved_src,
                before_status=src_before_status,
                before_sha256=src_before_sha256,
            )
        if src_dir_fd is None and dst_dir_fd is None:
            real_os_rename(src, dst)
        else:
            real_os_rename(src, dst, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)
        if capture:
            after = ctx.capture_write_before(resolved_dst)
            after_status, after_text, after_sha256 = (
                after.status,
                after.text,
                after.sha256,
            )
            ctx.record_completed_write(
                op_name=FILE_WRITE_OP_RENAME,
                path=resolved_dst,
                before_status=before_status,
                before_text=before_text,
                before_sha256=before_sha256,
                after_status=after_status,
                after_text=after_text,
                after_sha256=after_sha256,
            )
            _record_source_path_removed(
                ctx=ctx,
                op_name=FILE_WRITE_OP_RENAME,
                resolved_src=resolved_src,
                src_before_status=src_before_status,
                src_before_text=src_before_text,
                src_before_sha256=src_before_sha256,
            )

    return _sandboxed_rename


def _build_patch_replace(
    *,
    ctx: SandboxProcessContext,
    check_workdir_confinement: _ConfinementChecker,
    resolve_capture_path: _CapturePathResolver,
    real_os_replace: _MovePathCallable,
) -> _MovePathCallable:
    def _sandboxed_replace(
        src: str | bytes | os.PathLike[str] | os.PathLike[bytes],
        dst: str | bytes | os.PathLike[str] | os.PathLike[bytes],
        *,
        src_dir_fd: int | None = None,
        dst_dir_fd: int | None = None,
    ) -> None:
        _reject_dir_fd_relative_call(
            FILE_WRITE_OP_OS_REPLACE,
            src_dir_fd,
            dst_dir_fd,
            suppressed=ctx._write_capture_suppressed,
        )
        check_workdir_confinement(src, is_write=True)
        check_workdir_confinement(dst, is_write=True)
        capture = ctx.write_capture_active()
        resolved_dst = resolve_capture_path(dst) if capture else ""
        resolved_src = resolve_capture_path(src) if capture else ""
        before_status = WriteContentCaptureStatus.ABSENT
        before_text: str | None = None
        src_before_status = WriteContentCaptureStatus.ABSENT
        src_before_text: str | None = None
        if capture:
            # Both ends are workspace effects: the destination gains content
            # and the source path is removed, so each is grounded before the
            # first of the two is touched.
            before = ctx.capture_write_before(resolved_dst)
            before_status, before_text, before_sha256 = (
                before.status,
                before.text,
                before.sha256,
            )
            src_before = ctx.capture_write_before(resolved_src)
            src_before_status, src_before_text, src_before_sha256 = (
                src_before.status,
                src_before.text,
                src_before.sha256,
            )
            ctx.resolve_pending_write_before(
                path=resolved_dst,
                before_status=before_status,
                before_text=before_text,
                before_sha256=before_sha256,
            )
            ctx.resolve_pending_write_before(
                path=resolved_src,
                before_status=src_before_status,
                before_text=src_before_text,
                before_sha256=src_before_sha256,
            )
            ctx.authorize_write_before_mutation(
                path=resolved_dst,
                before_status=before_status,
                before_sha256=before_sha256,
            )
            ctx.authorize_write_before_mutation(
                path=resolved_src,
                before_status=src_before_status,
                before_sha256=src_before_sha256,
            )
        if src_dir_fd is None and dst_dir_fd is None:
            real_os_replace(src, dst)
        else:
            real_os_replace(src, dst, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)
        if capture:
            after = ctx.capture_write_before(resolved_dst)
            after_status, after_text, after_sha256 = (
                after.status,
                after.text,
                after.sha256,
            )
            ctx.record_completed_write(
                op_name=FILE_WRITE_OP_OS_REPLACE,
                path=resolved_dst,
                before_status=before_status,
                before_text=before_text,
                before_sha256=before_sha256,
                after_status=after_status,
                after_text=after_text,
                after_sha256=after_sha256,
            )
            _record_source_path_removed(
                ctx=ctx,
                op_name=FILE_WRITE_OP_OS_REPLACE,
                resolved_src=resolved_src,
                src_before_status=src_before_status,
                src_before_text=src_before_text,
                src_before_sha256=src_before_sha256,
            )

    return _sandboxed_replace


def _build_patch_rmdir(
    *,
    ctx: SandboxProcessContext,
    check_workdir_confinement: _ConfinementChecker,
    resolve_capture_path: _CapturePathResolver,
    real_os_rmdir: _RemovePathCallable,
) -> _RemovePathCallable:
    def _sandboxed_rmdir(
        path: str | bytes | os.PathLike[str] | os.PathLike[bytes],
        *,
        dir_fd: int | None = None,
    ) -> None:
        _reject_dir_fd_relative_call(
            FILE_WRITE_OP_RMDIR, dir_fd, suppressed=ctx._write_capture_suppressed
        )
        check_workdir_confinement(path, is_write=True)
        if ctx.write_capture_active():
            # The write-grounding call is correctly absent here: a directory
            # has no content to be grounded against, and
            # authorize_write_before_mutation returns early for the
            # NOT_A_REGULAR_FILE status this site records.
            ctx.record_completed_write(
                op_name=FILE_WRITE_OP_RMDIR,
                path=resolve_capture_path(path),
                before_status=WriteContentCaptureStatus.NOT_A_REGULAR_FILE,
                before_text=None,
                after_status=WriteContentCaptureStatus.ABSENT,
                after_text=None,
            )
        if dir_fd is None:
            real_os_rmdir(path)
            return
        real_os_rmdir(path, dir_fd=dir_fd)

    return _sandboxed_rmdir


def _install_interception_patches(
    ctx: SandboxProcessContext,
    workdir_path: str,
    check_workdir_confinement: _ConfinementChecker,
    write_capture_threshold_bytes: int = DEFAULT_WRITE_CAPTURE_THRESHOLD_BYTES,
) -> None:
    """Patch every file/path mutation and read surface that reaches the filesystem.

    Named for what it installs, not for one of its three concerns: path
    confinement, write/read
    capture, and pre-write grounding. Only confinement is genuinely redundant
    under an OS filesystem namespace (bwrap, Seatbelt already refuse an
    out-of-root write at the kernel); write capture and grounding are not --
    the namespace records no content and knows nothing about what the Agent
    has observed -- so this installer, and the checker it receives, run on
    every resolved process boundary and every ``SandboxMode``. The caller
    (``install_patches``) selects a root-checking checker when confinement is
    not redundant and a permissive one otherwise; every intercepted call below
    closes over the single ``check_workdir_confinement`` reference, so that one
    substitution governs all fourteen installed names uniformly. Every write
    entry point additionally captures whole-file before/after content and
    ledgers a typed write operation -- gated on ``ctx.in_agent_exec``
    so sandbox-infrastructure writes never pollute the Agent-visible audit
    surface.
    """
    # Captured before any patching below replaces builtins.open; reused by
    # configure_write_capture so a capture read never re-enters a patched
    # syscall or the confinement check it is auditing.
    real_open_for_capture = builtins.open

    sandboxed_open = _build_patch_open(
        workdir_path=workdir_path,
        check_workdir_confinement=check_workdir_confinement,
        ctx=ctx,
    )
    builtins.__dict__["open"] = sandboxed_open
    _io.__dict__["open"] = sandboxed_open

    sandboxed_fileio = _build_patch_fileio(
        workdir_path=workdir_path,
        check_workdir_confinement=check_workdir_confinement,
        ctx=ctx,
    )
    _io.__dict__["FileIO"] = sandboxed_fileio

    sandboxed_open_code = _build_patch_open_code(
        workdir_path=workdir_path,
        check_workdir_confinement=check_workdir_confinement,
        ctx=ctx,
    )
    _io.__dict__["open_code"] = sandboxed_open_code

    real_os_open = os.open
    real_os_unlink = os.unlink
    real_os_rename = os.rename
    real_os_replace = os.replace
    real_os_rmdir = os.rmdir
    real_os_write = os.write
    real_os_close = os.close
    real_os_stat = os.stat
    real_os_truncate = os.truncate
    real_rmtree = shutil.rmtree

    ctx.configure_write_capture(
        real_open=real_open_for_capture,
        real_stat=real_os_stat,
        threshold_bytes=write_capture_threshold_bytes,
    )

    def _resolve_capture_path(
        path: str | bytes | os.PathLike[str] | os.PathLike[bytes],
    ) -> str:
        path_str = os.fsdecode(path) if isinstance(path, bytes) else str(path)
        return os.path.realpath(os.path.join(workdir_path, path_str))

    _sandboxed_os_open = _build_patch_os_open(
        ctx=ctx,
        check_workdir_confinement=check_workdir_confinement,
        resolve_capture_path=_resolve_capture_path,
        real_os_open=real_os_open,
    )

    def _sandboxed_os_write(fd: int, data: bytes | bytearray | memoryview) -> int:
        return real_os_write(fd, data)

    def _sandboxed_os_close(fd: int) -> None:
        real_os_close(fd)

    def _sandboxed_os_stat(
        path: str | bytes | os.PathLike[str] | os.PathLike[bytes],
        *,
        dir_fd: int | None = None,
        follow_symlinks: bool = True,
    ) -> os.stat_result:
        if ctx.write_capture_active():
            check_workdir_confinement(path, is_write=False)
        return real_os_stat(
            path,
            dir_fd=dir_fd,
            follow_symlinks=follow_symlinks,
        )

    _sandboxed_unlink = _build_patch_unlink(
        ctx=ctx,
        check_workdir_confinement=check_workdir_confinement,
        resolve_capture_path=_resolve_capture_path,
        real_os_unlink=real_os_unlink,
    )

    _sandboxed_os_truncate = _build_patch_os_truncate(
        ctx=ctx,
        check_workdir_confinement=check_workdir_confinement,
        resolve_capture_path=_resolve_capture_path,
        real_os_truncate=real_os_truncate,
    )

    _sandboxed_rename = _build_patch_rename(
        ctx=ctx,
        check_workdir_confinement=check_workdir_confinement,
        resolve_capture_path=_resolve_capture_path,
        real_os_rename=real_os_rename,
    )

    _sandboxed_replace = _build_patch_replace(
        ctx=ctx,
        check_workdir_confinement=check_workdir_confinement,
        resolve_capture_path=_resolve_capture_path,
        real_os_replace=real_os_replace,
    )

    _sandboxed_rmdir = _build_patch_rmdir(
        ctx=ctx,
        check_workdir_confinement=check_workdir_confinement,
        resolve_capture_path=_resolve_capture_path,
        real_os_rmdir=real_os_rmdir,
    )

    sandboxed_rmtree = _build_rmtree_with_callbacks(
        check_workdir_confinement=check_workdir_confinement,
        real_rmtree=real_rmtree,
        ctx=ctx,
        resolve_capture_path=_resolve_capture_path,
    )

    # Retained runtime patch owner: sandbox confinement must override the
    # imported os/shutil call surface in-place so agent code cannot bypass the
    # workdir boundary by keeping old module references alive.
    os.__dict__["open"] = _sandboxed_os_open
    os.__dict__["write"] = _sandboxed_os_write
    os.__dict__["close"] = _sandboxed_os_close
    os.__dict__["stat"] = _sandboxed_os_stat
    os.__dict__["unlink"] = _sandboxed_unlink
    os.__dict__["remove"] = _sandboxed_unlink
    os.__dict__["truncate"] = _sandboxed_os_truncate
    os.__dict__["rename"] = _sandboxed_rename
    os.__dict__["replace"] = _sandboxed_replace
    os.__dict__["rmdir"] = _sandboxed_rmdir
    shutil.__dict__["rmtree"] = sandboxed_rmtree


def install_patches(
    cfg: _PatchConfig, ctx: SandboxProcessContext
) -> None:  # Type-boundary rationale: ZMQ IPC message; schema defined by sandbox subprocess protocol
    """Apply sandbox runtime patches to the sandbox subprocess.

    The write interception layer -- path confinement, write/read capture, and
    pre-write grounding -- installs on every resolved process boundary and
    every ``SandboxMode``, so write grounding holds on every boundary. Only
    confinement, the one concern an OS filesystem namespace genuinely
    replaces, stays conditional on the boundary: a root-checking checker is
    selected when the resolved boundary does not carry ``FILESYSTEM_ISOLATION``
    and the mode does not release isolation, and a permissive checker is
    selected otherwise, because bwrap and Seatbelt already refuse an
    out-of-root write at the kernel. Write capture and grounding are not
    redundant under any boundary -- an OS namespace enforces a path but hands
    this layer no content and knows nothing about what the Agent has
    observed -- so both configure and run unconditionally, and the grant
    projection seeded on every Code run
    (``extend_grounded_write_grants``) is finally consulted by the writes
    it was projected for. A write through a subprocess or a native extension
    does not cross this Python grounding check.
    """
    workdir_path, tmp_roots = _init_patch_runtime(cfg, ctx)
    isolation_released = cfg.get("isolation_released", False)
    if not isolation_released:
        check_workdir_confinement = _configured_checker(cfg, tmp_roots)
    else:
        check_workdir_confinement = _permissive_confinement_checker()
    raw_threshold = cfg.get(
        "write_capture_threshold_bytes", DEFAULT_WRITE_CAPTURE_THRESHOLD_BYTES
    )

    def capture_confinement(
        path: str | bytes | os.PathLike[str] | os.PathLike[bytes], *, is_write: bool
    ) -> None:
        # Runtime staging uses the profile's writable artifact roots. Agent
        # calls and direct boundary tests still cross the native checker.
        owner = nearest_frame_owner(
            sys._getframe(1),
            ignored_filenames=(__file__, python_file_io.__file__),
        )
        if owner is not FrameOwner.RUNTIME:
            check_workdir_confinement(path, is_write=is_write)
        if (file_limit := _running_file_limit()) is not None:
            file_limit(path, is_write=is_write)

    _install_interception_patches(
        ctx,
        workdir_path=workdir_path,
        check_workdir_confinement=capture_confinement,
        write_capture_threshold_bytes=int(raw_threshold),
    )
    _limit_uncaptured_mutations()
    _carry_the_submission_into_threads()
    python_file_io.install_python_file_io(ctx, check_workdir_confinement)


def install_pdeathsig() -> None:
    """Ensure this process is killed when its parent exits.

    If the process that owns the sandbox crashes or is killed, the sandbox
    subprocess receives SIGKILL immediately rather than becoming an orphan that
    continues executing agent code.

    This is the 'die-with-parent' guarantee.  Without it, a crash leaves
    sandboxes running indefinitely — they hold file locks, consume memory, and
    may continue making external API calls with no one listening.

    Called at the very start of _async_main(), before ZMQ connections are
    established, so there is no window during which the parent can die and the
    sandbox keeps running uninitialised.

    How the kernel is asked belongs to `perdura.infra.process.parent_death`,
    which the process broker also uses to arm itself. Both callers arm a live
    process after exec; neither arms one from a fork callback.
    """
    if arm_parent_death_signal(signal.SIGKILL):
        logger.debug("[sandbox] die-with-parent enabled (SIGKILL)")
        return
    errno = ctypes.get_errno()
    logger.warning(
        "[sandbox] die-with-parent could not be armed; "
        f"platform={_platform.system()!r} errno={errno}, continuing without it"
    )


class SandboxComputeCeilings(BaseModel):
    """Compute ceilings a sandbox process on this platform actually runs under."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    rlimit_as_mb: float = Field(ge=0)
    rlimit_cpu_seconds: int = Field(ge=0)


_UNINSTALLABLE_COMPUTE_CEILINGS = SandboxComputeCeilings(
    rlimit_as_mb=0.0,
    rlimit_cpu_seconds=0,
)

_SIGXCPU = signal.Signals.__members__.get("SIGXCPU")

# A sandbox process that reaches its CPU ceiling is terminated by the kernel with
# SIGXCPU. A directly spawned child reports that as a negative return code; a
# process-boundary launcher (bwrap, seatbelt) reports it as 128 + signal.
CPU_CEILING_TERMINATION_RETURNCODES: frozenset[int] = (
    frozenset({-int(_SIGXCPU), 128 + int(_SIGXCPU)})
    if _SIGXCPU is not None
    else frozenset()
)

_CPU_CEILING_SIGNAL_GRACE_SECONDS = 1


def resolve_compute_ceilings(
    *,
    rlimit_as_mb: float,
    rlimit_cpu_seconds: int,
) -> SandboxComputeCeilings:
    """Project requested compute ceilings onto what this platform installs.

    Sole authority for the difference between a requested and an effective
    ceiling, and the only place this decision is made: the host calls this
    once and carries the result to the sandbox subprocess on patch_config,
    which the subprocess applies without recomputing it. The host also
    reports exactly what this returns in the sandbox boot record.
    """
    if _resource is None:
        return _UNINSTALLABLE_COMPUTE_CEILINGS
    if _platform.system() == "Darwin":
        # Darwin's kernel rejects RLIMIT_AS at any ceiling small
        # enough to matter (EINVAL), so the address-space ceiling is not
        # installable there. The CPU ceiling has no such known floor.
        return SandboxComputeCeilings(
            rlimit_as_mb=0.0,
            rlimit_cpu_seconds=rlimit_cpu_seconds,
        )
    return SandboxComputeCeilings(
        rlimit_as_mb=rlimit_as_mb,
        rlimit_cpu_seconds=rlimit_cpu_seconds,
    )


def _resource_limit(patch_cfg: dict[str, object], key: str) -> float:
    if key not in patch_cfg:
        raise ValueError(
            "[patches._resource_limit] bootstrap config is missing a declared "
            f"resource limit; key={key!r} present_keys={sorted(patch_cfg)!r}"
        )
    value = patch_cfg[key]
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(
            "[patches._resource_limit] resource limit must be a number; "
            f"key={key!r} actual={value!r} actual_type={type(value).__name__!r}"
        )
    if value < 0:
        raise ValueError(
            "[patches._resource_limit] resource limit must be non-negative; "
            f"key={key!r} actual={value!r} expected='>= 0'"
        )
    return float(value)


def install_rlimits(
    patch_cfg: _PatchConfig,
) -> None:  # Type-boundary rationale: ZMQ IPC message; schema defined by sandbox subprocess protocol
    """Apply OS-level resource limits to the current process (sandbox subprocess).

    Called before ZMQ connection and install_patches so limits are in place
    before any agent code or library initialisation runs.
    Zero values mean no limit is applied for that resource.
    No-op on Windows where the ``resource`` module is unavailable.

    rlimit_as_mb and rlimit_cpu_seconds arrive already resolved by
    resolve_compute_ceilings on the host side; this function applies them
    as given and performs no platform-based recomputation of its own.
    """
    if _resource is None:
        logger.debug(
            "[patches] install_rlimits: resource module not available on this platform, skipping"
        )
        return

    if mb := _resource_limit(patch_cfg, "rlimit_fsize_mb"):
        limit = int(mb * 1024 * 1024)
        _resource.setrlimit(_resource.RLIMIT_FSIZE, (limit, limit))
        logger.debug(f"[patches] RLIMIT_FSIZE set to {mb} MiB")

    if n := int(_resource_limit(patch_cfg, "rlimit_nofile")):
        _resource.setrlimit(_resource.RLIMIT_NOFILE, (n, n))
        logger.debug(f"[patches] RLIMIT_NOFILE set to {n}")

    if address_space_mb := _resource_limit(patch_cfg, "rlimit_as_mb"):
        address_space_bytes = int(address_space_mb * 1024 * 1024)
        _resource.setrlimit(
            _resource.RLIMIT_AS,
            (address_space_bytes, address_space_bytes),
        )
        logger.debug(f"[patches] RLIMIT_AS set to {address_space_mb} MiB")

    if cpu_seconds := int(_resource_limit(patch_cfg, "rlimit_cpu_seconds")):
        # The hard limit must stay strictly above the soft limit: the kernel
        # sends SIGKILL at the hard limit and SIGXCPU at the soft one, and only
        # SIGXCPU identifies the CPU ceiling as the cause of the exit.
        _resource.setrlimit(
            _resource.RLIMIT_CPU,
            (cpu_seconds, cpu_seconds + _CPU_CEILING_SIGNAL_GRACE_SECONDS),
        )
        logger.debug(f"[patches] RLIMIT_CPU set to {cpu_seconds}s")


# The syscalls the Linux seccomp-BPF filter admits regardless of process_mode.
# `_install_linux_seccomp` writes one ALLOW rule per name from this tuple and
# `syscall_refusal.explain_syscall_refusal` reads membership from the same one,
# so a refusal explanation cannot drift from what the filter actually admits.
# The process-creation names are not here: they are a function of process_mode
# and are resolved per call inside `_install_linux_seccomp`.
SECCOMP_ADMITTED_SYSCALLS: Final[tuple[str, ...]] = (
    "read",
    "write",
    "readv",
    "writev",
    "pread64",
    "pwrite64",
    "lseek",
    "fstat",
    "fstatfs",
    "statfs",
    "stat",
    "lstat",
    # newfstatat is the actual syscall glibc uses for stat()/lstat() on modern
    # kernels (x86_64 syscall 262). Without it, bash cannot search PATH for
    # external commands — every execve via PATH lookup fails with "command not found"
    # because the existence check returns EPERM. statx (332) is already allowed for
    # Python's own file operations; newfstatat covers the bash/subprocess path.
    "newfstatat",
    "statx",
    "open",
    "openat",
    "openat2",
    # creat is open(path, O_CREAT | O_WRONLY | O_TRUNC). glibc's creat() issues
    # it on an architecture that has it (x86-64) and openat elsewhere (arm64),
    # so `tar -cf` refused here fails only on x86-64. The per-name try/except
    # skips it where libseccomp cannot resolve it.
    "creat",
    "close",
    "dup",
    "dup2",
    "dup3",
    "fcntl",
    "flock",
    "ioctl",
    # The caller's own memory and the descriptors it already holds. Each call
    # here acts only on the calling process's address space or on a descriptor
    # the boundary already let it open, so it reaches no path, process or
    # resource the filter does not already admit. apt and dpkg flush their
    # mapped caches with msync.
    "mmap",
    "mprotect",
    "munmap",
    "mremap",
    "madvise",
    "msync",
    "mincore",
    "mlock",
    "munlock",
    "mlock2",
    "mlockall",
    "munlockall",
    "pkey_mprotect",
    "pkey_alloc",
    "pkey_free",
    "preadv",
    "pwritev",
    "preadv2",
    "pwritev2",
    "readahead",
    "sync_file_range",
    "copy_file_range",
    "brk",
    "futex",
    "nanosleep",
    "clock_gettime",
    "clock_nanosleep",
    "getpid",
    "getppid",
    "gettid",
    "getuid",
    "geteuid",
    "getgid",
    "getegid",
    "getgroups",
    "getresuid",
    "getresgid",
    "setuid",
    "setgid",
    "setreuid",
    "setregid",
    "setresuid",
    "setresgid",
    "setgroups",
    "rt_sigaction",
    "rt_sigprocmask",
    "rt_sigreturn",
    "sigaltstack",
    # The sandbox arms its own interval timer to stop a block's code at its
    # compute deadline (deadline_stop.py). setitimer takes no process argument
    # and signals only its caller.
    "setitimer",
    # alarm is setitimer(ITIMER_REAL) in whole seconds. glibc's alarm() issues
    # it on x86-64 and setitimer on arm64, so only x86-64 would refuse it.
    "alarm",
    "wait4",
    "waitid",
    # clone/clone3 cover Python's own thread creation (pthread_create) and
    # stay allowed regardless of process_mode; fork/vfork/execve/execveat
    # are the process-creation syscalls gated by process_mode below.
    "clone",
    "clone3",
    "exit",
    "exit_group",
    "getcwd",
    "chdir",
    "fchdir",
    "pipe",
    "pipe2",
    "poll",
    "select",
    "pselect6",
    "ppoll",
    "epoll_create",
    "epoll_create1",
    "epoll_ctl",
    "epoll_wait",
    "epoll_pwait",
    "eventfd",
    "eventfd2",
    "set_robust_list",
    "get_robust_list",
    "prctl",
    "arch_prctl",
    "readlink",
    "readlinkat",
    "mkdir",
    "mkdirat",
    "rmdir",
    "unlink",
    "unlinkat",
    "rename",
    "renameat",
    "renameat2",
    "link",
    "linkat",
    "symlink",
    "symlinkat",
    "getdents",
    "getdents64",
    "access",
    "faccessat",
    "faccessat2",
    "uname",
    "sysinfo",
    "gettimeofday",
    # C libraries and sandbox infrastructure need host entropy during
    # startup/import.
    "getrandom",
    "getrlimit",
    "setrlimit",
    "prlimit64",
    # Code reads its own CPU and peak RSS through getrusage(RUSAGE_SELF).
    "getrusage",
    "timerfd_create",
    "timerfd_settime",
    "timerfd_gettime",
    "signalfd",
    "signalfd4",
    "inotify_init",
    "inotify_init1",
    "inotify_add_watch",
    "inotify_rm_watch",
    "sendfile",
    "sendfile64",
    "tee",
    "splice",
    "fallocate",
    "fadvise64",
    "sync",
    "fsync",
    "fdatasync",
    "ftruncate",
    "truncate",
    "chmod",
    "fchmod",
    "fchmodat",
    # fchmodat2 is fchmodat with a flags argument (Linux 6.6). glibc 2.39 and
    # later issue it for lchmod and fchmodat(..., AT_SYMLINK_NOFOLLOW), so
    # `tar -x` restoring a symbolic link's mode reaches it. It changes a mode
    # exactly as the three calls above do.
    "fchmodat2",
    "chown",
    "fchown",
    "lchown",
    "fchownat",
    # The file metadata an ordinary copy preserves: timestamps and extended
    # attributes. shutil.copystat, shutil.copy2, cp -p, rsync -a and tar -x all
    # reach these, and the chmod/chown block above already admits the two more
    # consequential metadata classes. futimens is deliberately absent:
    # libseccomp cannot resolve it, because it is a glibc wrapper over utimensat
    # rather than a syscall, and the per-name try/except in
    # `_install_linux_seccomp` would swallow that into a debug log, leaving a
    # name in the list that admits nothing. That same tolerance is what lets
    # utime, utimes and futimesat be listed on an architecture that implements
    # only utimensat.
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
    "umask",
    "sched_yield",
    "sched_getaffinity",
    "sched_setaffinity",
    "capget",
    "capset",
    "set_tid_address",
    "seccomp",
    "rseq",
    # bash process management: needed by _PersistentShell (terminal.run) running in sandbox
    "kill",
    "tgkill",
    # bash reads its own process group while it initializes and exits when the
    # kernel refuses. `getpgrp` is a syscall only on x86-64; elsewhere (arm64)
    # glibc spells it `getpgid(0)`, which libseccomp resolves under its own name.
    "getpgrp",
    "getpgid",
    "setpgid",
    "setsid",
    # network — raw socket() is handled separately below (domain-filtered
    # when network access is denied: only AF_UNIX for Host-owned IPC
    # falls to the EPERM default action). connect/bind/send/recv stay allowed
    # unconditionally: without an AF_INET socket to operate on they cannot
    # reach the network, and the AF_UNIX bus needs them.
    "connect",
    "bind",
    "listen",
    "accept",
    "accept4",
    "send",
    "sendto",
    "sendmsg",
    "sendmmsg",
    "recv",
    "recvfrom",
    "recvmsg",
    "recvmmsg",
    "setsockopt",
    "getsockopt",
    "getpeername",
    "getsockname",
    "shutdown",
    "socketpair",
    "socketcall",
    # NOTE: getaddrinfo/getnameinfo are libc functions, not Linux kernel syscalls.
    # seccomp-BPF operates at the syscall level and cannot filter them; pyseccomp
    # raises EINVAL when these names are added. The underlying network syscalls
    # (socket, connect, bind, …) already cover any network access they perform.
)
"""Native filter admission shared with operation refusal diagnostics."""


def _install_linux_seccomp(
    process_mode: ProcessMode,
    *,
    allow_network: bool = False,
) -> None:
    """Install seccomp-BPF filter on Linux. Raises ImportError if pyseccomp is unavailable."""
    build_linux_seccomp_filter(process_mode, allow_network=allow_network).load()


def build_linux_seccomp_filter(
    process_mode: ProcessMode,
    *,
    allow_network: bool = False,
) -> _SeccompFilter:
    """State the one Linux seccomp policy without loading it.

    The Task Python process loads it in-process; the Host exports the native
    Shell variant once and bubblewrap loads that program before the command.
    Raises ImportError if pyseccomp is unavailable.
    """
    if _pyseccomp is None:
        raise ImportError("pyseccomp is not available; cannot build seccomp filter")
    seccomp = _pyseccomp
    f = seccomp.syscall_filter(seccomp.permission_error_action())

    # fork/vfork/execve/execveat: needed by bash (terminal_run) to launch child
    # processes when process_mode is ALLOW. Every subprocess-creation path — fork,
    # vfork, and the clone-based posix_spawn fast path alike — still has to reach
    # execve to load a new program image, so gating exactly these four syscalls on
    # process_mode denies raw process creation (subprocess.run, os.exec*) without
    # needing to distinguish clone's thread-vs-process flags.
    PROCESS_CREATION = (
        ("fork", "vfork", "execve", "execveat")
        if process_mode is ProcessMode.ALLOW
        else ()
    )
    allowed_syscalls = (*SECCOMP_ADMITTED_SYSCALLS, *PROCESS_CREATION)
    KILL = [
        "ptrace",
        "kexec_load",
        "kexec_file_load",
        "mount",
        "umount2",
        "init_module",
        "finit_module",
        "delete_module",
        "create_module",
        "query_module",
        "swapon",
        "swapoff",
        "reboot",
        "settimeofday",
    ]

    for name in allowed_syscalls:
        try:
            f.add_rule(seccomp.allow, name)
        except Exception as exc:
            logger.debug(f"[patches] seccomp ALLOW rule skipped for {name!r}: {exc}")

    # A named pipe is an ordinary filesystem IPC endpoint. Admit only its
    # file type; character/block device creation keeps the default denial.
    for name, mode_argument in (("mknod", 1), ("mknodat", 2)):
        try:
            f.add_rule(
                seccomp.allow,
                name,
                seccomp.argument_masked_equals(mode_argument, 0o170000, stat.S_IFIFO),
            )
        except Exception as exc:
            logger.warning(
                f"[patches] seccomp FIFO rule failed for {name!r}: {exc}; denying it"
            )

    # The Task Python process reaches the network through the typed egress
    # boundary alone, so it gets AF_UNIX only. Native Shell commands are
    # already inside bwrap's network namespace (and, where configured, the
    # Task gateway namespace); they need ordinary socket domains to use that
    # boundary, while filesystem/PID/IPC/capability isolation remains active.
    try:
        if allow_network:
            f.add_rule(seccomp.allow, "socket")
        else:
            f.add_rule(
                seccomp.allow,
                "socket",
                seccomp.argument_equals(0, int(_socket.AF_UNIX)),
            )
    except Exception as exc:
        logger.warning(
            f"[patches] seccomp socket rule failed: {exc}; denying socket() entirely"
        )

    for name in KILL:
        try:
            f.add_rule(seccomp.kill_process, name)
        except Exception as exc:
            # A failed KILL rule means a dangerous syscall may not be blocked — warn loudly.
            logger.warning(f"[patches] seccomp KILL rule skipped for {name!r}: {exc}")

    return f


def _install_windows_restrictions() -> None:
    """Assign the current process to a Windows Job Object for basic containment.

    Job Objects prevent child processes from escaping the job and enable
    kill-on-close semantics so all spawned children are cleaned up when the
    sandbox subprocess exits.
    """
    if _wintypes is None:
        return
    wt = _wintypes
    _WinDLL = ctypes.__dict__["WinDLL"]
    _get_last_error = ctypes.__dict__["get_last_error"]
    kernel32 = _WinDLL("kernel32", use_last_error=True)

    # HANDLE CreateJobObjectW(LPSECURITY_ATTRIBUTES, LPCWSTR)
    job: wt.HANDLE = kernel32.CreateJobObjectW(None, None)
    if not job:
        err = _get_last_error()
        logger.warning(
            f"[patches] CreateJobObjectW failed (error={err}); skipping Job Object setup"
        )
        return

    # JOBOBJECT_EXTENDED_LIMIT_INFORMATION layout (JobObjectExtendedLimitInformation = 9)
    JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
    JOB_OBJECT_LIMIT_DIE_ON_UNHANDLED_EXCEPTION = 0x00000400

    class _BasicLimitInfo(ctypes.Structure):
        _fields_: ClassVar[list[tuple[str, object]]] = [
            ("PerProcessUserTimeLimit", ctypes.c_int64),
            ("PerJobUserTimeLimit", ctypes.c_int64),
            ("LimitFlags", wt.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", wt.DWORD),
            ("Affinity", ctypes.c_void_p),
            ("PriorityClass", wt.DWORD),
            ("SchedulingClass", wt.DWORD),
        ]

    class _IoCounters(ctypes.Structure):
        _fields_: ClassVar[list[tuple[str, object]]] = [
            (f"_{i}", ctypes.c_uint64) for i in range(6)
        ]

    class _ExtendedLimitInfo(ctypes.Structure):
        _fields_: ClassVar[list[tuple[str, object]]] = [
            ("BasicLimitInformation", _BasicLimitInfo),
            ("IoInfo", _IoCounters),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    info = _ExtendedLimitInfo()
    info.BasicLimitInformation.LimitFlags = (
        JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE | JOB_OBJECT_LIMIT_DIE_ON_UNHANDLED_EXCEPTION
    )

    ok = kernel32.SetInformationJobObject(
        job,
        ctypes.c_int(9),  # JobObjectExtendedLimitInformation
        ctypes.byref(info),
        ctypes.c_ulong(ctypes.sizeof(info)),
    )
    if not ok:
        err = _get_last_error()
        logger.warning(f"[patches] SetInformationJobObject failed (error={err})")

    if not kernel32.AssignProcessToJobObject(job, kernel32.GetCurrentProcess()):
        err = _get_last_error()
        # ERROR_ACCESS_DENIED (5) occurs when the process is already in a job — common
        # under Task Scheduler, Visual Studio debugger, or nested invocations.
        if err != 5:
            logger.warning(f"[patches] AssignProcessToJobObject failed (error={err})")
    else:
        logger.debug("[patches] Windows Job Object assigned (kill-on-close enabled)")


def install_sandbox_restrictions(
    process_mode: ProcessMode,
    isolation_released: bool = False,
    *,
    guarantees: tuple[ProcessBoundaryGuarantee, ...],
) -> None:
    """Install the in-child restrictions selected by the resolved isolation realization.

    Linux   → seccomp-BPF only when the resolved boundary proves syscall restrictions
    macOS   → the Python audit guard refuses process creation before the outer
              Seatbelt boundary provides its syscall-level process/file/signal policy.
    Windows → Windows Job Object (kill-on-close; network isolation not available)
    Other   → logs a warning; no restrictions applied

    A mode that releases isolation deliberately omits the Python process guard and the
    platform syscall/process filter. It is still responsible for the Windows
    Job Object lifecycle hook.

    For every other mode, ``os.system`` raises where the boundary refuses a new
    process, and ``process_mode`` drives the Python audit guard. Linux
    additionally blocks ``fork``/``vfork``/``execve``/``execveat`` with
    seccomp on strict boundaries, while macOS omits ``process-fork`` and scopes ``process-exec`` in
    the outer profile.
    """
    system = _platform.system()

    if system == "Windows":
        _install_windows_restrictions()
    if isolation_released:
        logger.warning(
            "[patches] isolation_released={}: inner process and syscall restrictions "
            "not installed; outer runtime remains the boundary authority",
            isolation_released,
        )
        return

    _install_python_process_creation_guard(process_mode)
    _install_os_system_refusal()
    match system:
        case "Linux":
            if ProcessBoundaryGuarantee.SYSCALL_RESTRICTIONS in guarantees:
                _install_linux_seccomp(process_mode)
            else:
                logger.warning(
                    "[patches] Python process guards installed; this managed boundary "
                    "has no syscall filter or native network isolation"
                )
        case "Darwin":
            logger.debug(
                "[patches] macOS Python process guard installed; outer sandbox-exec "
                "profile remains the syscall/file/signal authority when enabled"
            )
        case "Windows":
            logger.debug(
                "[patches] Windows Job Object lifecycle restrictions installed"
            )
        case _:
            logger.warning(
                f"[patches] no sandbox restrictions available on platform {system!r}; "
                "running without OS-level syscall filtering"
            )
