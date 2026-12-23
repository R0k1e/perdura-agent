"""Revision 5 to 6: the current state the native runtime reads.

The released revision 5 lacks three projections the native runtime keeps:
outstanding callback firings, the Work terminal index with native wait
positions, and the authority of historical native Inferences. One step derives
all three from the retained log on the unpublished upgrade copy, in that order,
and leaves the log as it was.
"""

from __future__ import annotations

import sqlite3

from .generation_upgrade import register_generation_migrator
from .held_messages import index_context_messages
from .inference_admission_upgrade import materialize_inference_admissions
from .pending_event_firings_upgrade import materialize_pending_event_firings
from .work_terminal_upgrade import materialize_work_terminal_index


@register_generation_migrator(from_generation=5, to_generation=6)
def upgrade_to_native_runtime(connection: sqlite3.Connection) -> None:
    materialize_pending_event_firings(connection)
    materialize_work_terminal_index(connection)
    materialize_inference_admissions(connection)
    index_context_messages(connection)
    connection.execute("PRAGMA user_version = 6")


__all__ = ["upgrade_to_native_runtime"]
