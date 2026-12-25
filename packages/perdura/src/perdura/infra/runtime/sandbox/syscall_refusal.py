"""Whether the boundary's syscall filter admits the syscalls an operation makes.

The Linux seccomp-BPF filter denies by default with a permission error, so a
syscall it does not admit fails with ``Operation not permitted`` and names the
path the call was made on rather than the syscall that was refused. Read as a
filesystem denial it sends an Agent looking for a permission that was never
involved: that is exactly what happened to a ``shutil.copy2`` refused at
``utimensat``.

The guarantee here is one-directional by construction, and that bound is the
whole contract of this module. The kernel returns a bare errno; nothing in this
runtime observes which syscall the filter refused, and the same EPERM is
returned by a read-only mount, a Landlock ruleset and an ordinary permission
bit. So this module answers only the question it can answer -- whether this
boundary admits the syscalls a named operation issues -- and never asserts that
a particular EPERM was the filter's. When the operation's syscalls are admitted
it says nothing at all, and the caller's existing classification is reached
unchanged.

``SECCOMP_ADMITTED_SYSCALLS`` is the filter's own list, read from the module
that builds the rules from it, so an explanation cannot name a syscall the
filter has meanwhile begun to admit.
"""

from __future__ import annotations

import types
from collections.abc import Mapping
from typing import Final

from perdura.infra.runtime.sandbox.isolation import (
    SEATBELT_ADMITTED_OPERATIONS,
    SEATBELT_ADMITTED_SYSCALLS,
)
from perdura.infra.runtime.sandbox.patches import (
    SECCOMP_ADMITTED_SYSCALLS,
    SECCOMP_CONDITIONALLY_ADMITTED_OPERATIONS,
)

# The timestamp syscalls behind every "preserve mtime" operation. An
# architecture implements only some of them (arm64 has utimensat alone), which
# is why an operation maps to the whole family rather than to one name.
_TIMESTAMP_SYSCALLS: Final[tuple[str, ...]] = (
    "utimensat",
    "utimes",
    "utime",
    "futimesat",
)
_XATTR_READ_SYSCALLS: Final[tuple[str, ...]] = (
    "listxattr",
    "llistxattr",
    "flistxattr",
    "getxattr",
    "lgetxattr",
    "fgetxattr",
)
_XATTR_WRITE_SYSCALLS: Final[tuple[str, ...]] = (
    "setxattr",
    "lsetxattr",
    "fsetxattr",
)
_XATTR_REMOVE_SYSCALLS: Final[tuple[str, ...]] = (
    "removexattr",
    "lremovexattr",
    "fremovexattr",
)
_MODE_SYSCALLS: Final[tuple[str, ...]] = ("chmod", "fchmod", "fchmodat", "fchmodat2")
_MKNOD_SYSCALLS: Final[tuple[str, ...]] = ("mknod", "mknodat")
_CHROOT_SYSCALLS: Final[tuple[str, ...]] = ("chroot",)
_PRIORITY_SYSCALLS: Final[tuple[str, ...]] = ("setpriority",)

# Operation -> the syscalls that carry its metadata work: the calls whose
# admission decides whether it succeeds, not a complete syscall trace of it.
# Keys are what a surface can actually observe -- the Python callable an Agent
# writes, or the operation label a C tool prints beside its errno -- because
# neither surface ever sees the syscall itself.
_OPERATION_SYSCALLS: Final[Mapping[str, tuple[str, ...]]] = {
    "shutil.copy2": (
        *_TIMESTAMP_SYSCALLS,
        *_MODE_SYSCALLS,
        *_XATTR_READ_SYSCALLS,
        *_XATTR_WRITE_SYSCALLS,
    ),
    "shutil.copystat": (
        *_TIMESTAMP_SYSCALLS,
        *_MODE_SYSCALLS,
        *_XATTR_READ_SYSCALLS,
        *_XATTR_WRITE_SYSCALLS,
    ),
    "os.chmod": _MODE_SYSCALLS,
    "os.utime": _TIMESTAMP_SYSCALLS,
    "os.setxattr": _XATTR_WRITE_SYSCALLS,
    "os.listxattr": _XATTR_READ_SYSCALLS,
    "os.getxattr": _XATTR_READ_SYSCALLS,
    "os.removexattr": _XATTR_REMOVE_SYSCALLS,
    "os.mknod": _MKNOD_SYSCALLS,
    "os.mkfifo": _MKNOD_SYSCALLS,
    "os.chroot": _CHROOT_SYSCALLS,
    "os.setpriority": _PRIORITY_SYSCALLS,
    # The labels cp, tar and rsync print for the same calls.
    "preserving times for": _TIMESTAMP_SYSCALLS,
    "Cannot utime": _TIMESTAMP_SYSCALLS,
    "failed to set times on": _TIMESTAMP_SYSCALLS,
}


def _unadmitted(operation: str, *, platform: str | None = None) -> tuple[str, ...]:
    if platform == "darwin":
        if operation in SEATBELT_ADMITTED_OPERATIONS:
            return ()
        admitted: tuple[str, ...] = SEATBELT_ADMITTED_SYSCALLS
    else:
        if operation in SECCOMP_CONDITIONALLY_ADMITTED_OPERATIONS:
            return ()
        admitted = SECCOMP_ADMITTED_SYSCALLS
    return tuple(
        syscall
        for syscall in _OPERATION_SYSCALLS.get(operation, ())
        if syscall not in admitted
    )


def _joined(names: tuple[str, ...]) -> str:
    if len(names) == 1:
        return names[0]
    return f"{', '.join(names[:-1])} or {names[-1]}"


def operation_named_in(text: str) -> str | None:
    """The operation *text* names, if it names one this module knows.

    Reads the surface each caller already has: the Agent's own failing source
    line, or a command's stderr. It reports what was written, never what ran.
    """

    for operation in _OPERATION_SYSCALLS:
        if operation in text:
            return operation
    return None


def operation_at_raise_site(exc: BaseException) -> str | None:
    """The innermost frame of *exc*'s traceback that names a known operation.

    A C-implemented callable such as ``os.utime`` contributes no traceback frame
    at all, so a direct ``os.utime`` call leaves nothing here to read and the
    caller pairs this with :func:`operation_named_in` over the failing line. A
    ``shutil.copy2`` does leave one -- it raises inside ``shutil.copystat`` --
    and the innermost such frame is the closest attribution the traceback holds.
    """

    candidates: list[str] = []
    tb: types.TracebackType | None = exc.__traceback__
    while tb is not None:
        frame = tb.tb_frame
        module_name = frame.f_globals.get("__name__")
        if isinstance(module_name, str):
            candidates.append(f"{module_name}.{frame.f_code.co_name}")
        tb = tb.tb_next
    for candidate in reversed(candidates):
        if candidate in _OPERATION_SYSCALLS:
            return candidate
    return None


def explain_syscall_refusal(
    operation: str,
    *,
    platform: str | None = None,
) -> str | None:
    """Name the syscalls this boundary does not admit for *operation*.

    ``None`` when the operation is unknown here, and ``None`` when every
    syscall it issues is admitted on the active platform's rule table -- an
    EPERM there is somebody else's to explain, and this module says nothing
    about it.
    """

    unadmitted = _unadmitted(operation, platform=platform)
    if not unadmitted:
        return None
    return (
        f"This process boundary's syscall filter does not admit "
        f"{_joined(unadmitted)}, the syscalls behind {operation!r}. A syscall "
        "the filter does not admit fails with 'Operation not permitted' and names "
        "the path the call was made on rather than the syscall, so it reads "
        "exactly like a write-protected path. The refused syscall is never "
        "observed by this runtime, so nothing here says the filter is what "
        "refused this call: the operation without its metadata step -- "
        "an ordinary write, or a plain copy that preserves nothing -- succeeds "
        "when the path was writable all along."
    )


__all__ = [
    "explain_syscall_refusal",
    "operation_at_raise_site",
    "operation_named_in",
]
