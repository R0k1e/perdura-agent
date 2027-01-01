"""Settle the upgraded inputs whose consumer has ended.

`build_inbox` writes every input live, and `convert_retired_work` turns each
released Run into an Inference admission. An input a released Run was given
is claimed by the Inference that Run became, as a native Inference claims its
own. An input whose consumer has ended moves to its settled form, which the
Context opens without:

- a Run that became no Inference has ended;
- an Inference has ended when it succeeded or was cancelled. One that failed
  or paused keeps its inputs for the retry or resume that goes on with them
  until an Inference that goes on with it has ended, and one that goes on
  after the start keeps them while it works.

The released build recorded no other kind of claim, and no native CodeRun
exists before the upgrade. This step reads and writes the stored JSON of the
kinds' own partitions, before they merge, through its own shapes.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Mapping

from perdura.primitive.identities import LogPosition
from pydantic import BaseModel, ConfigDict, JsonValue

from .stored_records import (
    ReleasedRecord,
    add_partition,
    drop_partition,
    record_key,
    released_owner,
    released_partitions,
    released_records,
)

_ENTRY = "context.inbox_entry"
_SETTLED = "context.inbox_settled"
_ADMISSION = "context.inference_admission"
_WAITING_CODE = "context.code_run_pending"
_RUN = "run"
_INFERENCE = "inference"
_PENDING = "pending"
# A failed or paused Inference keeps its inputs; these phases end them.
_ENDING_PHASES = frozenset({"succeeded", "cancelled"})

type _Body = dict[str, JsonValue]


class _Origin(BaseModel):
    model_config = ConfigDict(frozen=True, extra="ignore")
    operation_id: str
    run_id: str | None = None


class _Lifecycle(BaseModel):
    model_config = ConfigDict(frozen=True, extra="ignore")
    phase: str = "queued"


class _Admission(BaseModel):
    """What settling reads of an Inference the upgrade admitted."""

    model_config = ConfigDict(frozen=True, extra="ignore")
    origin: _Origin
    lifecycle: _Lifecycle | None = None
    continued_from: str | None = None


class _Claim(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    kind: str
    consumer_id: str


class _Delivery(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    run_id: str
    phase: str


def settle_inbox(connection: sqlite3.Connection) -> None:
    owner = released_owner(connection)
    if owner is None or owner.scope != "context":
        return
    partitions = released_partitions(connection)
    if _WAITING_CODE in partitions and any(released_records(connection, _WAITING_CODE)):
        raise ValueError("A released store holds no CodeRun waiting to run")
    admissions = {
        item.origin.operation_id: item
        for item in (
            _Admission.model_validate_json(record.body)
            for record in _records(connection, partitions, _ADMISSION)
        )
    }
    inference_of = {
        item.origin.run_id: item.origin.operation_id
        for item in admissions.values()
        if item.origin.run_id is not None
    }
    settled: list[tuple[str, _Body, int]] = []
    live: list[tuple[str, _Body, int]] = []
    changed = False
    for partition in (_SETTLED, _ENTRY):
        for record in _records(connection, partitions, partition):
            entry = record.fields
            claimed = _claimed(entry, inference_of)
            changed = changed or claimed != entry
            if partition == _SETTLED:
                settled.append((record.key, claimed, int(record.changed)))
            elif _ended(claimed, admissions, inference_of):
                settled.append((_settled_key(claimed), claimed, int(record.changed)))
                changed = True
            else:
                live.append((record.key, claimed, int(record.changed)))
    if changed:
        _write(connection, _SETTLED, settled)
        _write(connection, _ENTRY, live)


def _records(
    connection: sqlite3.Connection, partitions: frozenset[str], partition: str
) -> tuple[ReleasedRecord, ...]:
    if partition not in partitions:
        return ()
    return tuple(released_records(connection, partition))


def _claimed(entry: _Body, inference_of: Mapping[str, str]) -> _Body:
    """The entry claimed by the Inference its released Run became.

    A Run that read an input, or held it for its next prompt, claimed it; one
    it was only owed stays unclaimed, for the next Inference to read.
    """

    stored = entry.get("run_deliveries", [])
    if not isinstance(stored, list):
        raise ValueError("An upgraded input lists the Runs it was given to")
    deliveries = [_Delivery.model_validate(item) for item in stored]
    claim = (
        None
        if entry.get("claimed_by") is None
        else _Claim.model_validate(entry["claimed_by"])
    )
    if claim is not None and claim.kind == _RUN:
        if claim.consumer_id in inference_of:
            claim = _Claim(kind=_INFERENCE, consumer_id=inference_of[claim.consumer_id])
    elif claim is None:
        given = next(
            (
                item
                for item in deliveries
                if item.run_id in inference_of and item.phase != _PENDING
            ),
            None,
        )
        if given is not None:
            claim = _Claim(kind=_INFERENCE, consumer_id=inference_of[given.run_id])
    kept = [item.model_dump() for item in deliveries if item.run_id not in inference_of]
    result: _Body = {
        key: value
        for key, value in entry.items()
        if key not in {"claimed_by", "run_deliveries"}
    }
    if claim is not None:
        result["claimed_by"] = claim.model_dump()
    if kept:
        result["run_deliveries"] = kept
    return result


def _ended(
    entry: _Body,
    admissions: Mapping[str, _Admission],
    inference_of: Mapping[str, str],
) -> bool:
    if entry.get("claimed_by") is None:
        return False
    claim = _Claim.model_validate(entry["claimed_by"])
    if claim.kind == _RUN:
        # Its Run became no Inference: it has ended.
        return claim.consumer_id not in inference_of
    if claim.kind == _INFERENCE:
        return _inference_ended(claim.consumer_id, admissions)
    raise ValueError(f"A released build recorded no input claim of kind {claim.kind!r}")


def _inference_ended(inference_id: str, admissions: Mapping[str, _Admission]) -> bool:
    admission = admissions.get(inference_id)
    if admission is None or admission.lifecycle is None:
        return False
    phase = admission.lifecycle.phase
    if phase in _ENDING_PHASES:
        return True
    if phase == "queued":
        return False
    # Failed or paused: it ends once the Inferences that go on with it have.
    continued = [
        item.origin.operation_id
        for item in admissions.values()
        if item.continued_from == inference_id
    ]
    return bool(continued) and all(
        _inference_ended(item, admissions) for item in continued
    )


def _settled_key(entry: _Body) -> str:
    """A settled input's key also names its source and its fact."""

    frame = entry["frame"]
    meta = frame.get("meta") if isinstance(frame, dict) else None
    if not isinstance(meta, dict):
        raise ValueError("An upgraded input holds its frame and the frame's meta")
    return record_key(
        str(entry["message_id"]),
        str(entry["source_context_id"]),
        str(entry["source_message_id"]),
        str(meta["name"]),
    )


def _write(
    connection: sqlite3.Connection,
    partition: str,
    records: list[tuple[str, _Body, int]],
) -> None:
    """Replace a kind's records, each keeping when it last changed."""

    drop_partition(connection, partition)
    if not records:
        return
    add_partition(
        connection,
        partition,
        [(key, body) for key, body, _ in records],
        changed=LogPosition(max(changed for _, _, changed in records)),
    )
    connection.executemany(
        "UPDATE actor_state_record SET last_changed_position = ? "
        "WHERE partition = ? AND record_key = ?",
        [(changed, partition, key) for key, _, changed in records],
    )


__all__ = ["settle_inbox"]
