from __future__ import annotations

import uuid

from perdura.infra.runtime.sandbox.blob_store import (
    shared_blob_journal_directory,
    write_python_value_shm,
    write_raw_shm,
)
from perdura.infra.runtime.sandbox.process_state import SandboxProcessContext
from perdura.infra.runtime.sandbox.syscall_bus import write_msg


def shm_put_raw_impl(
    ctx: SandboxProcessContext,
    data: bytes | memoryview,
    *,
    purpose: str,
) -> str:
    """Hand ``data`` to the Host as one segment of exactly its size."""
    uid = write_raw_shm(
        data,
        namespace=ctx.blob_namespace,
        journal_directory=shared_blob_journal_directory(ctx.patch),
    )
    write_msg(
        ctx,
        {
            "type": "shm_created",
            "uid": uid,
            "purpose": purpose,
            "request_id": uuid.uuid4().hex,
        },
    )
    return uid


def shm_put_python_value_impl(
    ctx: SandboxProcessContext,
    value: object,
    *,
    purpose: str,
) -> str:
    uid = write_python_value_shm(
        value,
        namespace=ctx.blob_namespace,
        journal_directory=shared_blob_journal_directory(ctx.patch),
    )
    write_msg(
        ctx,
        {
            "type": "shm_created",
            "uid": uid,
            "purpose": purpose,
            "request_id": uuid.uuid4().hex,
        },
    )
    return uid
