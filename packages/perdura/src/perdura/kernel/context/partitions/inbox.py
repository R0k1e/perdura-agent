"""The Inbox: live entries, and the settled ones a Context opens without."""

from __future__ import annotations

from perdura.kernel.context.state import ContextState
from perdura.kernel.inbox.models import InboxEntry
from perdura.kernel.messaging.actor_current_state import actor_state_record_key
from perdura.kernel.messaging.actor_state_contracts import (
    ActorStatePartitionDeclaration,
    KindedPartitionDeclaration,
    keyed_partition_contract,
)
from perdura.kernel.messaging.actor_state_partitions import ActorStatePartition
from perdura.kernel.messaging.actor_state_planning import ActorStatePartitionProjection

# Settled entries come first: they are only appended, so a live entry that
# settles moves no settled record.
CONTEXT_INBOX_SETTLED = keyed_partition_contract(
    ActorStatePartition.CONTEXT_INBOX,
    InboxEntry,
    # The source and fact name in the key tell a Context opened without its
    # settled inputs which Messages it received and what each was.
    lambda item: actor_state_record_key(
        str(item.message_id),
        str(item.source_context_id),
        str(item.source_message_id),
        str(item.name),
    ),
    kind="settled",
    retired="context.inbox_settled",
)

CONTEXT_INBOX_ENTRY = keyed_partition_contract(
    ActorStatePartition.CONTEXT_INBOX,
    InboxEntry,
    lambda item: actor_state_record_key(str(item.message_id)),
    kind="entry",
    retired="context.inbox_entry",
)


CONTRACTS: tuple[ActorStatePartitionDeclaration, ...] = (
    KindedPartitionDeclaration(
        ActorStatePartition.CONTEXT_INBOX,
        (CONTEXT_INBOX_SETTLED, CONTEXT_INBOX_ENTRY),
    ),
)
PROJECTIONS: tuple[ActorStatePartitionProjection[ContextState], ...] = (
    ActorStatePartitionProjection[ContextState](
        partition=ActorStatePartition.CONTEXT_INBOX,
        read_segments=lambda state: (
            CONTEXT_INBOX_SETTLED.segment(state.inbox.settled),
            CONTEXT_INBOX_ENTRY.segment(state.inbox.entries),
        ),
    ),
)
