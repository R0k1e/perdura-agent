"""The form of a process identity in records every released version reads.

A rollback starts an earlier version on the current data, and earlier versions
refuse a record with a field they do not know. The boot id and start ticks are
therefore left out here, and a reader compares with ``same_process``, which
says when the start time alone cannot decide.
"""

from __future__ import annotations

from typing import Annotated

from perdura.infra.process.process_liveness import ProcessIdentity
from pydantic import PlainSerializer


def _released_form(identity: ProcessIdentity) -> dict[str, int | float]:
    return {"pid": identity.pid, "create_time": identity.create_time}


StoredProcessIdentity = Annotated[ProcessIdentity, PlainSerializer(_released_form)]

__all__ = ["StoredProcessIdentity"]
