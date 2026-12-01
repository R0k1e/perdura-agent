"""The seccomp program bubblewrap loads before a native Linux command.

A native Shell or one-shot command is exec'd by bubblewrap itself. Bubblewrap
reads a raw BPF program from ``--seccomp FD`` and loads it immediately before
that exec, after setting ``no_new_privs``. The program is the native variant of
the one policy the Task Python process loads in-process
(``build_linux_seccomp_filter``): process creation and every socket domain are
admitted, because the command already runs inside bubblewrap's namespaces.

It depends only on the kernel architecture, so a Host process exports it once.
Each launch then receives its own descriptor at offset zero: bubblewrap reads
from the descriptor's current offset, so a description shared by two launches
would leave the second one an empty or truncated program.
"""

from __future__ import annotations

import os
import sys
import threading
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from typing import Final

from perdura.abi.execution.sandbox import ProcessMode
from perdura.infra.process.descriptor_tokens import descriptor_token
from perdura.infra.runtime.sandbox.patches import build_linux_seccomp_filter

# Rendered in place of the descriptor number. A launch replaces it with its own
# descriptor's token; an argv that reaches bubblewrap unreplaced is refused by
# bubblewrap as an invalid descriptor, so a missed launch site fails closed.
NATIVE_SECCOMP_PROGRAM_SLOT: Final = "@native-seccomp-program"

# struct sock_filter is 8 bytes: u16 code, u8 jt, u8 jf, u32 k.
_BPF_INSTRUCTION_BYTES: Final = 8

_program_lock = threading.Lock()
_program: bytes | None = None


def native_seccomp_program() -> bytes:
    """Return the exported native program, building it on first use.

    One process-wide owner: concurrent callers wait on the same build, and a
    failed build publishes nothing, so a later call builds again.
    """

    global _program
    with _program_lock:
        if _program is None:
            _program = _export_native_program()
        return _program


def _program_descriptor(name: str) -> int:
    # Only a Linux bwrap argv carries the slot; no other platform loads it.
    if sys.platform != "linux":
        raise RuntimeError(
            "native_seccomp.py:_program_descriptor: the native seccomp program "
            f"exists only for Linux bubblewrap; platform={sys.platform!r}"
        )
    return os.memfd_create(name, os.MFD_CLOEXEC)


def _export_native_program() -> bytes:
    policy = build_linux_seccomp_filter(ProcessMode.ALLOW, allow_network=True)
    descriptor = _program_descriptor("perdura-native-seccomp-export")
    with os.fdopen(descriptor, "w+b", buffering=0) as exported:
        policy.export_bpf(exported)
        exported.seek(0)
        program = exported.readall()
    if not program or len(program) % _BPF_INSTRUCTION_BYTES:
        raise RuntimeError(
            "native_seccomp.py:_export_native_program: the exported seccomp "
            f"program is not a whole BPF program; size={len(program)}"
        )
    return program


@contextmanager
def native_seccomp_launch(
    argv: Sequence[str],
) -> Iterator[tuple[tuple[str, ...], tuple[int, ...]]]:
    """Give one launch its own unread descriptor of the native program.

    Yields the argv with the program slot replaced by that descriptor's token
    and the descriptors the launch must pass. The caller keeps this context open
    until the spawn has handed the descriptor to the launched process; closing
    it then releases only the Host's copy. An argv without the slot passes
    through unchanged with no descriptor.
    """

    if NATIVE_SECCOMP_PROGRAM_SLOT not in argv:
        yield tuple(argv), ()
        return
    program = native_seccomp_program()
    descriptor = _program_descriptor("perdura-native-seccomp")
    try:
        remaining = memoryview(program)
        while remaining:
            remaining = remaining[os.write(descriptor, remaining) :]
        os.lseek(descriptor, 0, os.SEEK_SET)
        token = descriptor_token(descriptor)
        yield (
            tuple(
                token if item == NATIVE_SECCOMP_PROGRAM_SLOT else item for item in argv
            ),
            (descriptor,),
        )
    finally:
        os.close(descriptor)


__all__ = [
    "NATIVE_SECCOMP_PROGRAM_SLOT",
    "native_seccomp_launch",
    "native_seccomp_program",
]
