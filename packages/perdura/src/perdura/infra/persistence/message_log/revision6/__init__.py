"""Revision 5 to 6: the current state the native runtime reads.

One step runs every transform below on the unpublished upgrade copy, in this
fixed order, and leaves the log as it was. Each transform is its own module and
acts only on a store whose scope it concerns. The first three read partitions
that later transforms merge, so they run first. The Inbox settles last: its
rule reads the whole Context, which only the merged store reads as one state.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from pathlib import Path

from ..generation_upgrade import register_generation_migrator
from .inbox import build_inbox
from .inference_admissions import materialize_inference_admissions
from .instance_merge import merge_instance_objects
from .legacy_execution import move_legacy_execution
from .message_index import index_context_messages
from .object_merge import merge_context_objects
from .pending_event_firings import materialize_pending_event_firings
from .results import move_results
from .seal import seal_revision6
from .settled_inbox import settle_inbox
from .value_index import index_values
from .work_terminal_index import materialize_work_terminal_index

REVISION6_TRANSFORMS: tuple[Callable[[sqlite3.Connection], None], ...] = (
    materialize_pending_event_firings,
    materialize_work_terminal_index,
    materialize_inference_admissions,
    index_context_messages,
    build_inbox,
    move_results,
    index_values,
    move_legacy_execution,
    merge_context_objects,
    merge_instance_objects,
)


@register_generation_migrator(from_generation=5, to_generation=6)
def upgrade_to_native_runtime(
    connection: sqlite3.Connection, owner_database: Path
) -> None:
    for transform in REVISION6_TRANSFORMS:
        transform(connection)
    settle_inbox(connection, owner_database)
    seal_revision6(connection)


__all__ = ["REVISION6_TRANSFORMS", "upgrade_to_native_runtime"]
