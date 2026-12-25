"""Canonical internal Schedule Message payload catalog and reducer adapter."""

from __future__ import annotations

from perdura.abi.notice.message_name import parse_message_name
from perdura.kernel.context.scheduling.names import SCHEDULE_CANCELLED

SCHEDULE_REGISTERED = parse_message_name("schedule.registered")
SCHEDULE_FIRED = parse_message_name("schedule.fired")


__all__ = [
    "SCHEDULE_CANCELLED",
    "SCHEDULE_FIRED",
    "SCHEDULE_REGISTERED",
]
