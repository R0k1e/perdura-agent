"""Revision 1 to 6: the current state the native runtime reads.

Released builds wrote revision 1; revisions 2 to 5 were never released. One
step runs every transform below on the unpublished upgrade copy, in this fixed
order, and leaves the log as it was. Each transform is its own module and acts
only on a store whose scope it concerns. The first transforms bring the
retired Run and Step records to the shapes the later ones read; the next three
read partitions that later transforms merge, so they run before the merge. The
Inbox settles last: its rule reads the whole Context, which only the merged
store reads as one state.
"""

from __future__ import annotations

import sqlite3

from ..generation_upgrade import StructuralUpgrade, register_generation_migrator
from ..grounded_write_upgrade import materialize_grounded_write_versions
from ..packed_history_upgrade import pack_history_and_current_steps
from ..retired_waits_and_actions_upgrade import retire_waits_and_event_actions
from ..settled_input_upgrade import release_settled_input_and_prompt_copies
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

REVISION6_TRANSFORMS: tuple[StructuralUpgrade, ...] = (
    release_settled_input_and_prompt_copies,
    pack_history_and_current_steps,
    retire_waits_and_event_actions,
    materialize_grounded_write_versions,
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
    settle_inbox,
    seal_revision6,
)


@register_generation_migrator(from_generation=1, to_generation=6)
def upgrade_to_native_runtime(connection: sqlite3.Connection) -> None:
    for transform in REVISION6_TRANSFORMS:
        transform(connection)


__all__ = ["REVISION6_TRANSFORMS", "upgrade_to_native_runtime"]
