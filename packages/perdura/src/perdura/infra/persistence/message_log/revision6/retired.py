"""Read and write a Context partition under its pre-revision-6 name.

The transforms before the object merge act on the partitions as revision 5
named them; each current kind contract still names the partition its records
were stored under then, and decodes their payloads.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from hashlib import sha256

from perdura.kernel.messaging.actor_state_contracts import (
    ActorStatePartitionContract,
    PartitionKind,
)
from perdura.kernel.messaging.json_codec import canonical_model_json
from pydantic import BaseModel

from ..record_payload import unpack_record_payload


def stored_under(contract: PartitionKind) -> str:
    """The partition name a kind's records had before revision 6."""

    name = contract.retired_partition
    if name is None:
        raise ValueError(
            f"Partition kind names no retired partition: {contract.partition.value}"
        )
    return name


def retired_payloads[PayloadT: BaseModel](
    connection: sqlite3.Connection,
    contract: ActorStatePartitionContract[PayloadT],
) -> Iterator[PayloadT]:
    """Every payload stored under a kind's retired partition, in ordinal order."""

    for (payload,) in connection.execute(
        "SELECT payload_json FROM actor_state_record "
        "WHERE partition = ? ORDER BY ordinal",
        (stored_under(contract),),
    ):
        yield contract.decode_payload(unpack_record_payload(payload))


def captured_payload(payload: BaseModel) -> tuple[str, str]:
    """The canonical payload text a record stores, and its digest."""

    text = canonical_model_json(payload)
    return text, sha256(text.encode("utf-8")).hexdigest()


__all__ = ["captured_payload", "retired_payloads", "stored_under"]
