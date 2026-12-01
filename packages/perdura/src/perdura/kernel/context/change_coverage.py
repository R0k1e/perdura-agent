"""Disposable, contiguous committed record-key coverage for a Context owner."""

from collections import deque
from uuid import uuid4

from perdura.kernel.context.state import ContextState
from perdura.kernel.messaging.actor_current_state import (
    ActorStateCommitPlan,
    ActorStateRecordKey,
)
from perdura.kernel.messaging.actor_state_partitions import ActorStatePartition
from perdura.primitive.identities import LogPosition
from pydantic import BaseModel, ConfigDict, InstanceOf


class ContextChangeCursor(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    incarnation: str
    position: LogPosition


class ChangedContextRecord(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    partition: ActorStatePartition
    key: ActorStateRecordKey


class ContextReadSnapshot(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    # The Actor has already validated this frozen state; capture checks its type
    # without re-running graph validation on a read.
    state: InstanceOf[ContextState]
    cursor: ContextChangeCursor
    # None states that the requested interval is not covered.
    changes: tuple[ChangedContextRecord, ...] | None


class _CommittedKeys(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    start: LogPosition
    end: LogPosition
    keys: tuple[ChangedContextRecord, ...]


class ContextChangeCoverage:
    def __init__(self, *, capacity: int = 256, key_capacity: int = 16384) -> None:
        if capacity <= 0 or key_capacity <= 0:
            raise ValueError("Context change coverage capacities must be positive")
        self._incarnation = uuid4().hex
        self._capacity = capacity
        self._key_capacity = key_capacity
        self._keys = 0
        self._commits: deque[_CommittedKeys] = deque()

    def publish(self, plan: ActorStateCommitPlan) -> None:
        keys = tuple(
            ChangedContextRecord(partition=delta.partition, key=key)
            for delta in plan.partition_deltas
            for key in (*(row.record_key for row in delta.upserts), *delta.deletes)
        )
        if len(keys) > self._key_capacity:
            self.clear()
            return
        self._commits.append(
            _CommittedKeys(
                start=plan.expected_position, end=plan.resulting_position, keys=keys
            )
        )
        self._keys += len(keys)
        while len(self._commits) > self._capacity or self._keys > self._key_capacity:
            self._keys -= len(self._commits.popleft().keys)

    def clear(self) -> None:
        self._commits.clear()
        self._keys = 0

    def capture(
        self, state: ContextState, after: ContextChangeCursor | None
    ) -> ContextReadSnapshot:
        cursor = ContextChangeCursor(
            incarnation=self._incarnation, position=state.log_position
        )
        changes: tuple[ChangedContextRecord, ...] | None = None
        if after is not None and after.incarnation == self._incarnation:
            position = after.position
            keys: set[ChangedContextRecord] = set()
            for commit in self._commits:
                if commit.end <= position:
                    continue
                if commit.start != position or commit.end > state.log_position:
                    break
                keys.update(commit.keys)
                position = commit.end
            if position == state.log_position:
                changes = tuple(sorted(keys, key=lambda row: (row.partition, row.key)))
        return ContextReadSnapshot(state=state, cursor=cursor, changes=changes)
