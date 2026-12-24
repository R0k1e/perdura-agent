"""Record, once per run, the context bounds that run started with.

The command identity carries both the resolved bounds and the instant the run
started, so a restart under the same configuration appends a second manifest
(one per run, which is what a trajectory needs to be attributed) while an
identical resubmission inside one run is the ordinary structural no-op.
"""

from __future__ import annotations

from typing import Protocol

from perdura.kernel.instance.run_manifest import (
    RECORD_RUN_MANIFEST,
    RecordRunManifest,
    RunContextBounds,
    project_run_manifest,
)
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.idempotency import (
    derive_ingress_command_id,
    derive_message_id,
)
from perdura.kernel.messaging.message_log import AppendReceipt
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import OccurredAt


class RunManifestRuntime(Protocol):
    """The exact composition-root capability recording a manifest needs."""

    def command_time(self) -> OccurredAt: ...

    async def submit_instance(self, command: Command) -> AppendReceipt: ...


async def record_run_manifest(
    runtime: RunManifestRuntime,
    *,
    bounds: RunContextBounds,
) -> AppendReceipt:
    """Commit the one durable fact stating what this run holds."""

    started_at = runtime.command_time()
    # Built inline so the derived-id audit can read the key: `bounds` is the
    # content field `RecordRunManifest`'s fingerprint covers, and the key
    # names it here.
    command_id = derive_ingress_command_id(
        IdempotencyKey(
            f"run-manifest:{started_at}:"
            f"{project_run_manifest(bounds).model_dump_json()}"
        ),
        RECORD_RUN_MANIFEST,
    )
    return await runtime.submit_instance(
        Command(
            command_id=command_id,
            name=RECORD_RUN_MANIFEST,
            data=RecordRunManifest(
                bounds=bounds,
                message_id=derive_message_id(command_id, 0),
                occurred_at=started_at,
            ),
        )
    )


__all__ = [
    "RunManifestRuntime",
    "record_run_manifest",
]
