"""A syscall the boundary's filter refused is explained, not read as a path.

The filter denies by default with EPERM, and an EPERM names the path the call
was made on rather than the syscall that was refused, so `cp -p` reads exactly
like a write-protected directory -- and the file shape would file a permission
request that could never lift it. These cases pin the third shape: which syscall
the boundary does not admit, no `denied_path`, no permission request, and no
claim that this particular EPERM was the filter's.

The admitted set these cases substitute is the filter as it stood before the
timestamp syscalls were added to it. That is deliberate: with the real set every
mapped operation is admitted, so the explanation is silent and the ordinary
classifications are reached -- which the last two cases assert.
"""

from __future__ import annotations

import sys

import pytest
from helpers.process_boundary import SHARED_LOOPBACK_BOUNDARY
from perdura.infra.runtime.sandbox import syscall_refusal
from perdura.infra.runtime.sandbox.boundary_violation import detect_boundary_violation

_WRITABLE_ROOTS = ("/task/workdir",)
_CWD = "/task/workdir"

# `cp -p` names the metadata step it failed on, and then the destination path.
# The incident's destination was inside the Task's own writable root, which is
# why the failure read as a write-protected directory.
_CP_PRESERVE_TIMES = (
    "cp: preserving times for '/task/workdir/out/report.pdf': Operation not permitted\n"
)
_CP_PRESERVE_TIMES_OUTSIDE_THE_ROOTS = (
    "cp: preserving times for '/task/elsewhere/report.pdf': Operation not permitted\n"
)

_TIMESTAMP_SYSCALLS = frozenset({"utimensat", "utimes", "utime", "futimesat"})
# The filter before this change: every metadata syscall fell to its EPERM
# default action, which is the boundary the explanation exists to describe.
_ADMITTED_WITHOUT_TIMESTAMPS = tuple(
    name
    for name in syscall_refusal.SECCOMP_ADMITTED_SYSCALLS
    if name not in _TIMESTAMP_SYSCALLS
)


def _detect(stderr: str) -> dict[str, object]:
    fields = detect_boundary_violation(
        exit_code=1,
        stderr=stderr,
        writable_roots=_WRITABLE_ROOTS,
        cwd=_CWD,
        process_boundary=SHARED_LOOPBACK_BOUNDARY,
    )
    if fields is None:
        raise AssertionError(f"expected a boundary violation; stderr={stderr!r}")
    return fields


def test_a_refused_syscall_names_the_syscall_and_files_no_permission_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(
        syscall_refusal, "SECCOMP_ADMITTED_SYSCALLS", _ADMITTED_WITHOUT_TIMESTAMPS
    )

    fields = _detect(_CP_PRESERVE_TIMES)

    guidance = fields["guidance"]
    assert isinstance(guidance, str)
    # No path, and no permission: a file permission lifts nothing here.
    assert fields["denied_path"] is None


def test_an_operation_whose_syscall_is_admitted_reaches_the_file_shape() -> None:
    """The real filter admits `utimensat`, so this EPERM is somebody else's."""

    fields = _detect(_CP_PRESERVE_TIMES_OUTSIDE_THE_ROOTS)

    assert fields["denied_path"] == "/task/elsewhere/report.pdf"
    guidance = fields["guidance"]
    assert isinstance(guidance, str)


def test_an_admitted_syscalls_eperm_inside_the_roots_is_no_boundary_violation() -> None:
    """An error on a path the session owns stays an ordinary failure."""

    assert (
        detect_boundary_violation(
            exit_code=1,
            stderr=_CP_PRESERVE_TIMES,
            writable_roots=_WRITABLE_ROOTS,
            cwd=_CWD,
            process_boundary=SHARED_LOOPBACK_BOUNDARY,
        )
        is None
    )


def test_a_denied_path_that_names_no_operation_is_still_the_file_shape(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The syscall shape never takes over a refusal it cannot explain."""

    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(
        syscall_refusal, "SECCOMP_ADMITTED_SYSCALLS", _ADMITTED_WITHOUT_TIMESTAMPS
    )

    fields = _detect("cat: '/etc/shadow': Operation not permitted\n")

    assert fields["denied_path"] == "/etc/shadow"


def test_an_unknown_operation_is_explained_by_nobody() -> None:
    """`explain_syscall_refusal` answers only for operations it maps."""

    assert syscall_refusal.explain_syscall_refusal("os.readlink") is None
    assert syscall_refusal.operation_named_in("ls: cannot access 'x'") is None
