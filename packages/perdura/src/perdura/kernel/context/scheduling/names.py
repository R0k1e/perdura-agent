"""Schedule message names that wait settlement can import.

``scheduling.models`` imports task models, and loading a wait can already be
on that path. The cancellation name therefore lives here, with no model import.
"""

from __future__ import annotations

from perdura.abi.notice.message_name import parse_message_name

SCHEDULE_CANCELLED = parse_message_name("schedule.cancelled")

__all__ = ["SCHEDULE_CANCELLED"]
