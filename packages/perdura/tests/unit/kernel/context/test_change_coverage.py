"""Coverage is exact, bounded, disposable and independent of state recovery."""

from helpers.long_context_history import long_context
from perdura.abi.notice.message_definition import MessageScope
from perdura.kernel.context.change_coverage import ContextChangeCoverage
from perdura.kernel.messaging.actor_current_state import (
    ActorStateCommitPlan,
    ActorStateOwnerId,
    ActorStatePartitionDelta,
    actor_state_record_key,
)
from perdura.kernel.messaging.actor_state_partitions import ActorStatePartition
from perdura.primitive.identities import LogPosition


def commit(start, end, keys=()):
    return ActorStateCommitPlan(
        scope=MessageScope.CONTEXT,
        owner_id=ActorStateOwnerId("long-context"),
        expected_position=LogPosition(start),
        resulting_position=LogPosition(end),
        required_partitions=(ActorStatePartition.CONTEXT_STEP,),
        partition_deltas=(
            ActorStatePartitionDelta(
                partition=ActorStatePartition.CONTEXT_STEP,
                record_count=0,
                deletes=tuple(actor_state_record_key(key) for key in keys),
            ),
        ),
    )


def test_only_a_contiguous_interval_from_this_incarnation_is_reusable():
    state = long_context(runs=1, steps_per_run=1, messages_per_run=0).state
    ring = ContextChangeCoverage(capacity=2, key_capacity=3)
    initial = ring.capture(state, None)
    assert initial.changes is None
    assert ring.capture(state, initial.cursor).changes == ()
    ring.publish(commit(state.log_position, state.log_position + 3, ("one", "two")))
    later = state.model_copy(
        update={"log_position": LogPosition(state.log_position + 3)}
    )
    captured = ring.capture(later, initial.cursor)
    assert captured.changes is not None
    assert {row.key for row in captured.changes} == {
        actor_state_record_key("one"),
        actor_state_record_key("two"),
    }
    assert captured.state is later
    assert ContextChangeCoverage().capture(later, captured.cursor).changes is None
    ring.clear()
    assert ring.capture(later, initial.cursor).changes is None
    ring.publish(commit(later.log_position + 1, later.log_position + 2, ("gap",)))
    ahead = later.model_copy(
        update={"log_position": LogPosition(later.log_position + 2)}
    )
    assert ring.capture(ahead, captured.cursor).changes is None


def test_key_and_commit_overflow_require_rebuild_instead_of_partial_coverage():
    state = long_context(runs=1, steps_per_run=1, messages_per_run=0).state
    ring = ContextChangeCoverage(capacity=1, key_capacity=1)
    cursor = ring.capture(state, None).cursor
    start = state.log_position
    ring.publish(commit(start, start + 1, ("one", "two")))
    first = state.model_copy(update={"log_position": LogPosition(start + 1)})
    assert ring.capture(first, cursor).changes is None
    first_cursor = ring.capture(first, None).cursor
    ring.publish(commit(start + 1, start + 2, ("one",)))
    ring.publish(commit(start + 2, start + 3, ("two",)))
    last = state.model_copy(update={"log_position": LogPosition(start + 3)})
    assert ring.capture(last, first_cursor).changes is None
