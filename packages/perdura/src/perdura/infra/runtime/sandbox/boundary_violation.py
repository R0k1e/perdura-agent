"""Structural detection of shell sandbox boundary violations.

The shell runs inside a process boundary; out-of-boundary access is denied by
the kernel (EACCES/EROFS/ENOENT/EPERM) and the runtime cannot structurally sniff
the offending path or address from outside. It CAN read the command's exit code
and stderr and surface the failure as a structured boundary violation. With
``LC_ALL=C`` forced in the shell environment, libc errno text is stable enough
to recover the denied path best-effort. The kernel — not this module — enforces
the boundary; this is a pure, read-only classifier over the command result.

Three boundaries can refuse a command. A file refusal retains the best-effort
path and distinguishes a proven write from an ambiguous access. Stderr cannot
prove a canonical filesystem identity or mint a permission request. Withheld
roots remain structural restrictions. A socket refusal on a
platform that admits only the Task's own network environment names no path at
all: the kernel refuses ``bind``, ``listen`` or ``connect`` before the runtime
observes anything, and without recognising the shape the Agent would read a bare
``Operation not permitted`` as a filesystem denial. A syscall refusal is the
third: the boundary's own syscall filter denies by default with the same errno,
and names the path the call was made on rather than the syscall it refused, so
``cp -p`` reads as a write-protected directory. Like the socket shape it names
no path and offers no permission request, because no file permission lifts a
syscall the filter does not admit. Recognition is best-effort by nature — it
reads a failure pattern rather than an observed syscall — so the result never
claims the operation succeeded, that the address is reachable, or that a given
EPERM was the filter's rather than the filesystem's.

A write the Host's read-only system tree refused is a fourth shape. Neither the
ordinary Shell nor ``shell.sudo`` writes there: both run in the Task's view, in
which the Host root is mounted read-only. The refusal says so structurally, as
``ShellRefusalKind.READ_ONLY_SYSTEM_PATH``, and names ``shell.external``, which
runs an approved command as the Host identity outside the Task's boundary, as
the path that installs system software. No file permission lifts it.

A protected key or credential path is a fifth. A command in the sandbox never
opens one, whatever is allowed, so the refusal names the file and
``shell.external`` as ``ShellRefusalKind.PROTECTED_PATH``. Some tools do not say
which file they missed: one asks for a user name, another says that nobody is
logged in. ``PROTECTED_HOME_FILES`` states what each says. When the tool's own credential file is there and protected,
the result names it as the likely cause.
"""

from __future__ import annotations

import os
import re
from collections.abc import Callable

from perdura.abi.execution.process_boundary import (
    ProcessBoundaryKind,
    ResolvedProcessBoundary,
)
from perdura.abi.execution.sandbox_policy import PROTECTED_HOME_FILES
from perdura.abi.plugin.shell_denial import ShellRefusalKind, ShellRefusalRoute
from perdura.infra.runtime.sandbox.syscall_refusal import (
    explain_syscall_refusal,
    operation_named_in,
)

# EROFS is the one marker that names the refused operation: only a write meets it.
_READ_ONLY_FILE_SYSTEM_MARKER = "Read-only file system"
# Markers that unambiguously signal a kernel/permission denial. A boundary
# violation is reported for these even when no path can be parsed.
_HARD_DENIAL_MARKERS: tuple[str, ...] = (
    "Permission denied",
    _READ_ONLY_FILE_SYSTEM_MARKER,
    "Operation not permitted",
)
# ENOENT is ambiguous (an ordinary missing file reads the same), so it only
# counts as a boundary violation when a parsed path lands outside the roots.
_ENOENT_MARKER = "No such file or directory"

_QUOTED_PATH = re.compile(r"['\"]([^'\"]+)['\"]")
# An absolute path a tool names inside its own sentence, as dpkg and apt do:
# `unable to access the dpkg database directory /var/lib/dpkg: ...`.
_ABSOLUTE_PATH = re.compile(r"(?<![\w.~])(/[^\s'\"():]+)")
_EXEC_REFUSAL = re.compile(
    r"(?:[^:]+/)?(?:bash: (?:line \d+: )?|env: )(?P<program>.+): "
    r"(?:Permission denied|Operation not permitted)$"
)

# The socket operations a process boundary refuses before the runtime observes
# anything. `bind` and `listen` are how a Task starts a service; `connect` is
# how it reaches one. A traceback frame spells them with a call, a C tool with a
# leading label, and curl with its own phrase (`Immediate connect fail for
# 127.0.0.1: Operation not permitted`), so every spelling is recognised.
_REFUSED_SOCKET_OPERATION = re.compile(
    r"(?:\b(?:bind|listen|connect)\s*[:(])|(?:\.(?:bind|listen|connect)\()"
    r"|(?:\bconnect fail\b)",
    re.IGNORECASE,
)
# EPERM is the marker both non-filesystem shapes share: it is what the kernel
# returns for a refused socket and what the syscall filter's default action
# returns for a syscall it does not admit.
_EPERM_MARKER = "Operation not permitted"


def _first_marker_line(stderr: str) -> tuple[str, str, bool] | None:
    """Return (line, marker, is_hard) for the first denial marker in *stderr*."""
    for line in stderr.splitlines():
        for marker in _HARD_DENIAL_MARKERS:
            if marker in line:
                return line, marker, True
        if _ENOENT_MARKER in line:
            return line, _ENOENT_MARKER, False
    return None


def _resolve_candidate(raw: str, cwd: str) -> str:
    text = raw.strip()
    if text.startswith("/"):
        return os.path.normpath(text)
    return os.path.normpath(os.path.join(cwd, text))


def _extract_denied_path(line: str, marker: str, cwd: str) -> str | None:
    """Best-effort recovery of the offending path from a single stderr line."""
    quoted = _QUOTED_PATH.search(line)
    if quoted is not None:
        return _resolve_candidate(quoted.group(1), cwd)
    before_marker = line.split(marker, 1)[0].rstrip().rstrip(":").rstrip()
    if not before_marker:
        return None
    candidate = before_marker.rsplit(": ", 1)[-1].strip()
    if not candidate or candidate == line.split(":", 1)[0].strip():
        return None
    if not candidate.startswith(("/", ".")) and any(
        character.isspace() for character in candidate
    ):
        # A sentence rather than a path: the last absolute path it names.
        named = _ABSOLUTE_PATH.findall(before_marker)
        return os.path.normpath(named[-1]) if named else None
    if "/" not in candidate and not candidate.startswith("."):
        return None
    return _resolve_candidate(candidate, cwd)


def _within_roots(path_value: str, roots: tuple[str, ...]) -> bool:
    for root in roots:
        if path_value == root or path_value.startswith(root.rstrip("/") + "/"):
            return True
    return False


def _is_a_proven_write(
    denied_path: str,
    marker: str,
    *,
    readable_roots: tuple[str, ...],
    read_allowed: Callable[[str], bool] | None = None,
) -> bool:
    """Whether this refusal can only have been a write.

    The caller has already established that the path is outside the writable
    roots and under no withheld root. A read is admitted under a readable
    root, so a refusal there was not a read; everywhere else the boundary
    refuses a read and a write alike, and only the kernel's own read-only
    wording tells them apart. ``read_allowed`` replaces the root list when the
    caller has the profile's own read judgement.
    """

    if marker == _READ_ONLY_FILE_SYSTEM_MARKER:
        return True
    if read_allowed is not None:
        return read_allowed(denied_path)
    return _within_roots(denied_path, readable_roots)


def _guidance(denied_path: str | None, writable_roots: tuple[str, ...]) -> str:
    roots_text = ", ".join(writable_roots) if writable_roots else "(none)"
    if denied_path is not None:
        return (
            f"Path {denied_path!r} is outside the shell's reachable task roots "
            f"[{roots_text}]. This command result cannot prove that the requested "
            "content is absent."
        )
    return (
        f"A command failed on a path outside the shell's writable roots "
        f"[{roots_text}], but the offending path could not be parsed, so no "
        f"permission can be named for it. Re-run a command that names the "
        f"intended absolute path."
    )


def _proven_write_guidance(denied_path: str, writable_roots: tuple[str, ...]) -> str:
    roots_text = ", ".join(writable_roots) if writable_roots else "(none)"
    return (
        f"Path {denied_path!r} was refused a write: it is outside the shell's "
        f"writable task roots [{roots_text}]."
    )


def _unproven_guidance(denied_path: str, writable_roots: tuple[str, ...]) -> str:
    roots_text = ", ".join(writable_roots) if writable_roots else "(none)"
    return (
        f"Path {denied_path!r} is outside the shell's reachable task roots "
        f"[{roots_text}]. The refusal does not show whether the command was "
        "reading or writing it, and this command result cannot prove that the "
        "requested content is absent."
    )


def _read_only_system_guidance(denied_path: str) -> str:
    return (
        f"Path {denied_path!r} is on the Host's system tree, which this Task's "
        "view mounts read-only: neither this Shell nor shell.sudo can write it, "
        "and no permission changes that. Installing system software, such as "
        "with apt or dpkg, goes through shell.external, which runs the approved "
        "command as the Host identity outside the Task's boundary."
    )


def _withheld_guidance(denied_path: str) -> str:
    return (
        f"Path {denied_path!r} is under a root this Task's sandbox withholds "
        "whatever is granted, so no permission can be asked for it."
    )


def _refused_protected_path(
    stderr: str, cwd: str, protected: Callable[[str], bool]
) -> str | None:
    """The first protected path a refusal in the diagnostics names.

    Go programs, docker among them, spell the errno in lower case.
    """

    for line in stderr.splitlines():
        for marker in _HARD_DENIAL_MARKERS:
            for spelling in (marker, marker.lower()):
                if spelling not in line:
                    continue
                path = _extract_denied_path(line, spelling, cwd)
                if path is not None and protected(path):
                    return path
    return None


def _protected_guidance(denied_path: str, *, named: bool) -> str:
    found = "" if named else "The command names no file, but one it uses is hidden. "
    return (
        f"{found}Path {denied_path!r} is a protected key or credential path. No command "
        "in this sandbox opens it. shell.external asks the person and runs the "
        "approved command with it; name the file in its justification. Python's "
        "open() of the path asks for that file alone."
    )


def _missed_credential(output: str, credential_files: tuple[str, ...]) -> str | None:
    """The protected file a tool most likely missed, when it is there."""

    for file in PROTECTED_HOME_FILES:
        if file.missed is None or file.missed.search(output) is None:
            continue
        for path in credential_files:
            if path.endswith("/" + file.path) and os.path.lexists(path):
                return path
    return None


def _names_a_refused_socket_operation(stderr: str) -> bool:
    """Whether this failure reads as a socket the boundary refused.

    Best-effort by construction: a traceback names the call one line above the
    errno, and a C tool names it as a label on the same line, so the whole of
    stderr is read rather than the marker line alone.
    """

    return _REFUSED_SOCKET_OPERATION.search(stderr) is not None


def _socket_guidance(process_boundary: ResolvedProcessBoundary) -> str:
    """Name the boundary that refused a socket and what it admits."""

    recognition = (
        "This is recognised from the failure pattern rather than from an "
        "observed syscall: the operation did not succeed, and nothing here says "
        "the address is reachable."
    )
    if process_boundary.isolates_the_task_network:
        return (
            f"The {process_boundary.kind.value} process boundary refused a socket "
            "operation with 'Operation not permitted'. This Task holds its own "
            "network environment: every port of it is the Task's own and needs no "
            "permission, and an address outside it leaves through the Task's "
            f"Network permissions rather than through a socket here. {recognition}"
        )
    return (
        f"The {process_boundary.kind.value} process boundary refused a socket "
        "operation with 'Operation not permitted'. This Host does not isolate the "
        "Task network environment, so the boundary admits exactly one address "
        "class for bind, listen and connect: the Task's own network environment, "
        "spelled 'localhost' at every port. Every other address is refused by the "
        "kernel before this runtime observes it, and no Network permission widens "
        "what this boundary admits — a Task's authorized egress is carried by the "
        f"Web, Browser and Task egress paths instead. {recognition}"
    )


def _syscall_guidance(
    process_boundary: ResolvedProcessBoundary,
    explanation: str,
) -> str:
    """Name the syscall the boundary does not admit, and what that does not say."""

    return (
        f"The {process_boundary.kind.value} process boundary refused this "
        f"command with 'Operation not permitted'. {explanation} This is "
        "recognised from the failure pattern rather than from an observed "
        "syscall: the operation did not succeed, and nothing here says the path "
        "is writable or that any permission would lift this."
    )


def _protected_evidence(
    denied_path: str, writable_roots: tuple[str, ...], *, named: bool
) -> dict[str, object]:
    return {
        "boundary_violation": True,
        "writable_roots": list(writable_roots),
        "denied_path": denied_path,
        "refusal_kind": ShellRefusalKind.PROTECTED_PATH.value,
        "route": ShellRefusalRoute.SHELL_EXTERNAL.value,
        "guidance": _protected_guidance(denied_path, named=named),
    }


def detect_boundary_violation(
    *,
    exit_code: int | None,
    stderr: str,
    writable_roots: tuple[str, ...],
    cwd: str,
    process_boundary: ResolvedProcessBoundary,
    readable_roots: tuple[str, ...] = (),
    withheld_roots: tuple[str, ...] = (),
    home_miss: Callable[[str], bool] | None = None,
    read_allowed: Callable[[str], bool] | None = None,
    withheld: Callable[[str], bool] | None = None,
    system_path: Callable[[str], bool] | None = None,
    protected: Callable[[str], bool] | None = None,
    credential_files: tuple[str, ...] = (),
    stdout: str = "",
) -> dict[str, object] | None:
    """Report structural sandbox refusal evidence without inventing authority.

    Read roots distinguish a proven write from an ambiguous path refusal.
    Withheld roots remain ungrantable. ``withheld`` is the profile's own
    judgement that no file operation reaches a path whatever root holds it,
    such as Host storage beneath the Task's private temporary directory; the
    session does not own such a path even inside one of its writable roots.
    Stderr is diagnostic evidence only; canonical permissions and automatic
    requests come from live authorization. ``system_path`` is the profile's
    judgement that a path is reached only through the read-only Host root, so
    a read-only refusal there points to ``shell.external``. ``protected`` says
    which paths are protected key or credential paths, and ``credential_files``
    are those a tool may miss without naming them.
    """
    if exit_code is None:
        return None
    refused = (
        None if protected is None else _refused_protected_path(stderr, cwd, protected)
    )
    if refused is not None:
        return _protected_evidence(refused, writable_roots, named=True)
    if exit_code != 0:
        missed = _missed_credential(f"{stderr}\n{stdout}", credential_files)
        if missed is not None:
            return _protected_evidence(missed, writable_roots, named=False)
    marker_hit = _first_marker_line(stderr)
    if marker_hit is None:
        return None
    line, marker, is_hard = marker_hit
    execution = _EXEC_REFUSAL.fullmatch(line) if exit_code == 126 else None
    if execution is not None:
        program = execution.group("program")
        guidance = (
            f"The shell could not execute {program!r}. Check whether the program "
            "is executable under this Task's process boundary."
        )
        if (
            process_boundary.kind is ProcessBoundaryKind.SEATBELT
            and program == "/bin/ps"
        ):
            guidance += (
                " macOS refuses to launch the setuid system ps inside Seatbelt. "
                "Use the shell Handle to observe or stop an invocation."
            )
        return {
            "boundary_violation": True,
            "guidance": guidance,
        }
    denied_path = _extract_denied_path(line, marker, cwd)
    if (
        denied_path is None
        and marker == _EPERM_MARKER
        and _names_a_refused_socket_operation(stderr)
    ):
        # A refused socket names no path, so the file guidance below would
        # describe the wrong boundary entirely.
        return {
            "boundary_violation": True,
            "writable_roots": list(writable_roots),
            "denied_path": None,
            "guidance": _socket_guidance(process_boundary),
        }
    if marker == _EPERM_MARKER:
        refused_operation = operation_named_in(stderr)
        explanation = (
            explain_syscall_refusal(refused_operation)
            if refused_operation is not None
            else None
        )
        if refused_operation is not None and explanation is not None:
            # A syscall the filter does not admit names the path it was called
            # on, so the file branch below would file a permission request that
            # could never lift it.
            return {
                "boundary_violation": True,
                "writable_roots": list(writable_roots),
                "denied_path": None,
                "guidance": _syscall_guidance(process_boundary, explanation),
            }
    if (
        marker == _ENOENT_MARKER
        and denied_path is not None
        and denied_path in credential_files
    ):
        # Whether a credential file exists is no secret: a tool that finds none
        # goes on. One the person made after this command's view of the home was
        # built is hidden there as absent.
        if not os.path.lexists(denied_path):
            return None
        return _protected_evidence(denied_path, writable_roots, named=True)
    profile_withheld = (
        denied_path is not None and withheld is not None and withheld(denied_path)
    )
    if (
        denied_path is not None
        and not profile_withheld
        and _within_roots(denied_path, writable_roots)
    ):
        # An ordinary error on a path the session already owns is not a boundary
        # violation (e.g. a genuinely missing file under the workdir). A private
        # home contains that writable root, so an uncovered miss there is asked
        # before this short-circuit; a Task-owned miss is not. A path the
        # profile withholds is never the session's own, whatever root holds it.
        if not (
            marker == _ENOENT_MARKER
            and home_miss is not None
            and home_miss(denied_path)
        ):
            return None
    if denied_path is None and not is_hard:
        return None
    if denied_path is None:
        return {
            "boundary_violation": True,
            "writable_roots": list(writable_roots),
            "denied_path": None,
            "guidance": _guidance(None, writable_roots),
        }
    if profile_withheld or _within_roots(denied_path, withheld_roots):
        # No grant changes a withheld root, so nothing is offered for it.
        return {
            "boundary_violation": True,
            "writable_roots": list(writable_roots),
            "denied_path": denied_path,
            "guidance": _withheld_guidance(denied_path),
        }
    if marker == _ENOENT_MARKER and (
        read_allowed(denied_path)
        if read_allowed is not None
        else _within_roots(denied_path, readable_roots)
    ):
        # An admitted read can fail because its target simply does not exist.
        # Unlike EROFS or EACCES, ENOENT is not evidence of a refused write.
        return None
    if (
        marker == _READ_ONLY_FILE_SYSTEM_MARKER
        and system_path is not None
        and system_path(denied_path)
    ):
        return {
            "boundary_violation": True,
            "writable_roots": list(writable_roots),
            "denied_path": denied_path,
            "refusal_kind": ShellRefusalKind.READ_ONLY_SYSTEM_PATH.value,
            "route": ShellRefusalRoute.SHELL_EXTERNAL.value,
            "guidance": _read_only_system_guidance(denied_path),
        }
    if _is_a_proven_write(
        denied_path,
        marker,
        readable_roots=readable_roots,
        read_allowed=read_allowed,
    ):
        return {
            "boundary_violation": True,
            "writable_roots": list(writable_roots),
            "denied_path": denied_path,
            "guidance": _proven_write_guidance(denied_path, writable_roots),
        }
    return {
        "boundary_violation": True,
        "writable_roots": list(writable_roots),
        "denied_path": denied_path,
        "guidance": _unproven_guidance(denied_path, writable_roots),
    }


__all__ = ["detect_boundary_violation"]
