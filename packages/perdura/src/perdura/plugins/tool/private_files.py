"""Writing bytes a tool returned into the Task's private directory."""

from __future__ import annotations

import base64
import uuid
from pathlib import Path

from perdura.primitive.durable_io import make_directories


def save_bytes_to_private(
    *, private_root: str, subdir: str, stem: str, extension: str, b64_data: str
) -> str:
    target_dir = Path(private_root) / subdir
    make_directories(target_dir)
    target_path = target_dir / f"{stem}-{uuid.uuid4().hex[:12]}.{extension}"
    target_path.write_bytes(base64.b64decode(b64_data))
    return str(target_path.resolve())


def save_bytes_at(*, workdir: str, path: str, b64_data: str) -> str:
    """Write the bytes at `path` as the calling Task's own process would.

    A relative path is under `workdir`. The write is this process's own, so
    whatever refuses the Task's `open(path, "wb")` refuses this one.
    """
    target_path = Path(workdir) / path
    target_path.parent.mkdir(parents=True, exist_ok=True)
    target_path.write_bytes(base64.b64decode(b64_data))
    return str(target_path.resolve())
