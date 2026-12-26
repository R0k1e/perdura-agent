"""Seatbelt-admitted metadata syscalls and operations shared with refusal checks.

Shared between ``isolation`` (Host-side Seatbelt profile rendering) and
``syscall_refusal`` (sandbox-side refusal explanation) so the sandbox does not
import the Host-side isolation profile builder.
"""

from __future__ import annotations

from typing import Final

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

__all__ = [
    "SEATBELT_ADMITTED_OPERATIONS",
    "SEATBELT_ADMITTED_SYSCALLS",
]
