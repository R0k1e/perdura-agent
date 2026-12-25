"""Canonical Work Message payload catalog and state reducer adapter."""

from __future__ import annotations

from perdura.abi.notice.message_name import MessageName, parse_message_name
from perdura.kernel.context.work.models import (
    WorkCancelled,
    WorkCompleted,
    WorkCreated,
    WorkStarted,
    WorkUpdated,
)
from perdura.kernel.context.work.runtime_message import WORK_COMPLETED
from pydantic import BaseModel

WORK_CREATED = parse_message_name("work.created")
WORK_STARTED = parse_message_name("work.started")
WORK_UPDATED = parse_message_name("work.updated")
WORK_CANCELLED = parse_message_name("work.cancelled")


WORK_MESSAGE_PAYLOADS: tuple[tuple[MessageName, type[BaseModel]], ...] = (
    (WORK_CREATED, WorkCreated),
    (WORK_STARTED, WorkStarted),
    (WORK_UPDATED, WorkUpdated),
    (WORK_COMPLETED, WorkCompleted),
    (WORK_CANCELLED, WorkCancelled),
)


__all__ = [
    "WORK_CANCELLED",
    "WORK_COMPLETED",
    "WORK_CREATED",
    "WORK_MESSAGE_PAYLOADS",
    "WORK_STARTED",
    "WORK_UPDATED",
]
