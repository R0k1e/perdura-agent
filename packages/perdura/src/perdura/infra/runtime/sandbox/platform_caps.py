"""Platform-varying process primitives (Linux vs macOS/other)."""

from __future__ import annotations

import os
import platform


def process_cwd(pid: int, fallback: str) -> str:
    """Return the live working directory of a running process.

    Linux exposes it via ``/proc/<pid>/cwd``. Other platforms have no portable
    equivalent, so the known ``fallback`` is returned.
    """
    if platform.system() != "Linux":
        return fallback
    try:
        return os.readlink(f"/proc/{pid}/cwd")
    except OSError:
        return fallback
