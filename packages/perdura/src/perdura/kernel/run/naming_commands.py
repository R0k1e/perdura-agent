"""Decode names recorded by the retired Run naming path."""

from __future__ import annotations

from perdura.abi.notice.message_name import parse_message_name
from perdura.kernel.run.name_record import RunNameRecord
from perdura.primitive.identities import (
    ContextId,
    RunId,
)
from pydantic import BaseModel, ConfigDict

RUN_NAMED = parse_message_name("run.named")


class RunNamed(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    context_id: ContextId
    run_id: RunId
    record: RunNameRecord


__all__ = [
    "RUN_NAMED",
    "RunNamed",
]
