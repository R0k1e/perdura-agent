"""Disposable Work receipt metadata stored in the owning Context database."""

import json
import sqlite3
from dataclasses import dataclass

from perdura.abi.execution.syscall import OperationRecord
from perdura.app.receipt_buckets import (
    BUCKET_SECONDS,
    ReceiptBucket,
    ReceiptBuckets,
)
from perdura.app.receipt_code_run_facts import ReceiptCodeRunFact
from perdura.app.receipt_work_history import ReceiptWorkHistory
from perdura.kernel.context.partitions.code_run import CONTEXT_CODE_RUN_RECORD
from perdura.kernel.context.partitions.inference import CONTEXT_INFERENCE_TURN
from perdura.kernel.context.partitions.legacy_execution import CONTEXT_STEP
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.step_decision import MODEL_INFER_SYSCALL
from perdura.kernel.messaging.actor_current_state import (
    ActorStateCommitPlan,
    position_in_kind,
)
from perdura.kernel.messaging.actor_state_partitions import ActorStatePartition
from perdura.kernel.messaging.payload_digest import structure_digest
from perdura.primitive.identities import LogPosition

RECEIPT_WORK_TABLE = "receipt_work"
RECEIPT_WORK_TABLE_SQL = """
CREATE TABLE receipt_work (
    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
    position INTEGER NOT NULL CHECK (position >= 0),
    structure_digest TEXT NOT NULL,
    payload_json TEXT NOT NULL
)
"""

_STRUCTURE_DIGEST = structure_digest(ReceiptWorkHistory)


def read_receipt_work_on(
    connection: sqlite3.Connection,
) -> tuple[LogPosition, ReceiptWorkHistory] | None:
    row = connection.execute(
        "SELECT position, structure_digest, payload_json FROM receipt_work WHERE singleton = 1"
    ).fetchone()
    if row is None or row[1] != receipt_structure_digest():
        return None
    return LogPosition(row[0]), ReceiptWorkHistory.model_validate_json(row[2])


def write_receipt_work_on(
    connection: sqlite3.Connection, position: LogPosition, history: ReceiptWorkHistory
) -> None:
    connection.execute(
        """
        INSERT INTO receipt_work (singleton, position, structure_digest, payload_json)
        VALUES (1, ?, ?, ?)
        ON CONFLICT (singleton) DO UPDATE SET
            position = excluded.position,
            structure_digest = excluded.structure_digest,
            payload_json = excluded.payload_json
        """,
        (position, receipt_structure_digest(), history.model_dump_json()),
    )


RECEIPT_BUCKET_TABLE = "receipt_bucket"
RECEIPT_BUCKET_TABLE_SQL = """
CREATE TABLE receipt_bucket (
    start INTEGER PRIMARY KEY,
    position INTEGER NOT NULL CHECK (position >= 0),
    payload_json TEXT NOT NULL
)
"""
_BUCKET_DIGEST = structure_digest(ReceiptBucket)
# Advanced when the meaning of kept totals changes without a change of shape,
# so a store kept under the earlier rule rebuilds them from history.
# 2: a Step that served several Work items counts toward each of them.
# 3: CodeRuns and the model calls behind them count beside Steps.
# 4: the failed calls among them are also summed apart, by reason.
_COUNTING_REVISION = 4


@dataclass(frozen=True)
class ReceiptBucketUpdate:
    rows: tuple[tuple[int, ReceiptBucket], ...] = ()
    replace: bool = False

    def applied_to(self, kept: ReceiptBuckets) -> ReceiptBuckets:
        return (
            ReceiptBuckets.from_rows(self.rows)
            if self.replace
            else kept.with_rows(self.rows)
        )


def rebuild_receipt_buckets(state: ContextState) -> ReceiptBucketUpdate:
    return ReceiptBucketUpdate(ReceiptBuckets.from_state(state).rows, replace=True)


_NO_BUCKET_CHANGES = ReceiptBucketUpdate()


def changed_receipt_buckets(
    state: ContextState, plan: ActorStateCommitPlan, kept: ReceiptBuckets
) -> ReceiptBucketUpdate:
    """The bucket rows one commit changes.

    A CodeRun or a model call outside one adds its own fact. A retired Step
    changes only when recovery settles what an earlier Host left open; the
    buckets are then rebuilt once from the whole state, which reads Steps
    through `perdura.kernel.legacy`.
    """

    recorded: list[ReceiptCodeRunFact] = []
    code_runs = state.code_runs
    for delta in plan.partition_deltas:
        if delta.partition is CONTEXT_STEP.partition and any(
            CONTEXT_STEP.owns_key(record.record_key) for record in delta.upserts
        ):
            return rebuild_receipt_buckets(state)
        if delta.partition is CONTEXT_CODE_RUN_RECORD.partition:
            recorded.extend(
                ReceiptCodeRunFact.from_record(state, code_run)
                for record in delta.upserts
                if CONTEXT_CODE_RUN_RECORD.owns_key(record.record_key)
                and (
                    code_run := code_runs.records[
                        position_in_kind(
                            delta.partition, record.record_key, record.ordinal
                        )
                    ]
                ).settled_at
                is not None
            )
        elif delta.partition is CONTEXT_INFERENCE_TURN.partition:
            recorded.extend(
                ReceiptCodeRunFact.from_turn(turn)
                for record in delta.upserts
                if CONTEXT_INFERENCE_TURN.owns_key(record.record_key)
                and (
                    turn := code_runs.turns[
                        position_in_kind(
                            delta.partition, record.record_key, record.ordinal
                        )
                    ]
                ).code_run_id
                is None
            )
        elif delta.partition is ActorStatePartition.CONTEXT_OPERATION_HISTORY and any(
            _settles_step_model_call(
                state,
                state.operations.operations[
                    position_in_kind(delta.partition, record.record_key, record.ordinal)
                ],
            )
            for record in delta.upserts
        ):
            # A model call a retired Step made changes that Step's charges.
            return rebuild_receipt_buckets(state)
    if not recorded:
        return _NO_BUCKET_CHANGES
    return ReceiptBucketUpdate(kept.adding(tuple(recorded)))


def _settles_step_model_call(state: ContextState, operation: OperationRecord) -> bool:
    return (
        operation.request.name == MODEL_INFER_SYSCALL
        and operation.outcome is not None
        and state.operations.origin_step_id(operation) is not None
    )


def read_receipt_buckets_on(
    connection: sqlite3.Connection,
) -> tuple[LogPosition, ReceiptBuckets]:
    rows = connection.execute(
        "SELECT start, position, payload_json FROM receipt_bucket ORDER BY start"
    ).fetchall()
    through = LogPosition(max((row[1] for row in rows), default=0))
    return through, ReceiptBuckets.from_rows(
        (row[0], ReceiptBucket.model_validate_json(row[2])) for row in rows
    )


def write_receipt_buckets_on(
    connection: sqlite3.Connection, position: LogPosition, update: ReceiptBucketUpdate
) -> None:
    if update.replace:
        connection.execute("DELETE FROM receipt_bucket")
    if not update.rows:
        return
    rows = tuple(
        (start, bucket.model_dump_json(exclude_defaults=True))
        for start, bucket in update.rows
    )
    if len(rows) == 1:
        start, payload = rows[0]
        connection.execute(
            """
            INSERT INTO receipt_bucket (start, position, payload_json) VALUES (?, ?, ?)
            ON CONFLICT (start) DO UPDATE SET
                position = excluded.position, payload_json = excluded.payload_json
            """,
            (start, position, payload),
        )
    else:
        connection.execute(
            """
            INSERT INTO receipt_bucket (start, position, payload_json)
            SELECT value ->> 0, ?, value ->> 1 FROM json_each(?) WHERE 1
            ON CONFLICT (start) DO UPDATE SET
                position = excluded.position, payload_json = excluded.payload_json
            """,
            (position, json.dumps(rows, separators=(",", ":"))),
        )


def receipt_structure_digest() -> str:
    return f"{_STRUCTURE_DIGEST}:{BUCKET_SECONDS}:{_BUCKET_DIGEST}:{_COUNTING_REVISION}"
