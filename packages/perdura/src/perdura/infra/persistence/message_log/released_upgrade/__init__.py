"""Revision 1 to the current one: the state the native runtime reads.

Released builds wrote revision 1; no other revision was released before the
current one, and until a release ships it any change to the stored format
moves the current revision rather than adding a step. One
step runs every transform below on the unpublished upgrade copy, in this fixed
order. Every log row stays as it was, at its position; only the facts that
settle work a stopped Host left open are appended. Each transform is its own module and acts
only on a store whose scope it concerns. The first transforms bring the
retired Run and Step records to the shapes the later ones read; the next three
read partitions that later transforms merge, so they run before the merge. The
Inbox settles once every released Run has become an Inference, still before
the merge. Each hand-off a released Agent left open becomes its delegation once
the Runs are Inferences, before the Inbox settles. The grants of released Contexts become always-allow entries of the
Instance, and their rules leave each Context, before the merge too. The
Instance's objects become rows last.
"""

from __future__ import annotations

import sqlite3

from ..format_identity import PERSISTENCE_FORMAT_REVISION
from ..generation_upgrade import StructuralUpgrade, register_generation_migrator
from ..grounded_write_upgrade import materialize_grounded_write_versions
from ..packed_history_upgrade import pack_history_and_current_steps
from ..retired_waits_and_actions_upgrade import retire_waits_and_event_actions
from ..settled_input_upgrade import release_settled_input_and_prompt_copies
from .active_work import activate_created_work_items
from .deliveries import convert_deliveries
from .inbox import build_inbox
from .instance_rows import write_instance_rows
from .legacy_execution import move_legacy_execution
from .message_index import index_context_messages
from .object_merge import merge_context_objects
from .object_tables import create_object_tables
from .pending_event_firings import materialize_pending_event_firings
from .permission_entries import (
    add_released_grants_to_always_allow,
    drop_rules_that_decide_nothing,
)
from .results import move_results
from .retired_work import convert_retired_work
from .seal import seal_released_upgrade
from .settled_inbox import settle_inbox
from .value_index import index_values
from .work_terminal_index import materialize_work_terminal_index
from .workspace_delegations import delegate_open_hand_offs

RELEASED_UPGRADE_TRANSFORMS: tuple[StructuralUpgrade, ...] = (
    release_settled_input_and_prompt_copies,
    pack_history_and_current_steps,
    retire_waits_and_event_actions,
    materialize_grounded_write_versions,
    materialize_pending_event_firings,
    materialize_work_terminal_index,
    index_context_messages,
    build_inbox,
    move_results,
    index_values,
    move_legacy_execution,
    activate_created_work_items,
    convert_retired_work,
    delegate_open_hand_offs,
    settle_inbox,
    convert_deliveries,
    drop_rules_that_decide_nothing,
    merge_context_objects,
    create_object_tables,
    add_released_grants_to_always_allow,
    write_instance_rows,
    seal_released_upgrade,
)


@register_generation_migrator(
    from_generation=1, to_generation=PERSISTENCE_FORMAT_REVISION
)
def upgrade_to_native_runtime(connection: sqlite3.Connection) -> None:
    for transform in RELEASED_UPGRADE_TRANSFORMS:
        transform(connection)


__all__ = ["RELEASED_UPGRADE_TRANSFORMS", "upgrade_to_native_runtime"]
