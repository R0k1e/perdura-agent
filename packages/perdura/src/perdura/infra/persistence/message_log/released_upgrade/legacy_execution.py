"""Move retired Run and Step records into the legacy execution partition.

Each kind's records move from the partition revision 5 kept them in: the
record key gains the kind as its first part, the payload stays as it was
stored, and the records of a kind keep their order.
"""

from __future__ import annotations

import sqlite3

from ..retired_partitions import RetiredPartition

_LEGACY = "context.legacy_execution"
# Every kind the partition holds, with the partition its records came from.
_KINDS = {
    "run": RetiredPartition.RUN,
    "step": RetiredPartition.STEP,
    "current_step": RetiredPartition.CURRENT_STEP,
    "step_prompt": RetiredPartition.STEP_PROMPT,
    "prompt_definition": RetiredPartition.PROMPT_DEFINITION,
    "run_name": RetiredPartition.RUN_NAME,
    "conversation": RetiredPartition.CONVERSATION,
    "maintained_history": RetiredPartition.MAINTAINED_HISTORY,
    "goal_result_version": RetiredPartition.GOAL_RESULT_VERSION,
    "goal_result_publication": RetiredPartition.GOAL_RESULT_PUBLICATION,
}


def move_legacy_execution(connection: sqlite3.Connection) -> None:
    """Merge the Run, Step, prompt, name, lineage and summary partitions."""

    root = connection.execute(
        "SELECT scope FROM actor_state_root WHERE singleton = 1"
    ).fetchone()
    if root is None or root[0] != "context":
        return
    connection.execute(
        "INSERT INTO actor_state_partition "
        "(partition, record_count, last_changed_position) VALUES (?, 0, 0)",
        (_LEGACY,),
    )
    moved = 0
    for kind, source in _KINDS.items():
        descriptor = connection.execute(
            "SELECT record_count, last_changed_position FROM actor_state_partition "
            "WHERE partition = ?",
            (source,),
        ).fetchone()
        if descriptor is None:
            # Older stores omit a partition until its first record.
            continue
        count, last_changed = descriptor
        keys = [
            key
            for (key,) in connection.execute(
                "SELECT record_key FROM actor_state_record "
                "WHERE partition = ? ORDER BY ordinal",
                (source,),
            )
        ]
        # Ordinals only order a partition's records; an earlier transform may
        # have removed some, leaving gaps.
        if len(keys) != count:
            raise ValueError(
                "A partition's records differ from its count before the object "
                f"merge; partition={source.value!r}"
            )
        connection.executemany(
            "UPDATE actor_state_record SET partition = ?, record_key = ?, "
            "ordinal = ? WHERE partition = ? AND record_key = ?",
            (
                (_LEGACY, f"{kind}\0{key}", moved + index, source, key)
                for index, key in enumerate(keys)
            ),
        )
        connection.execute(
            "DELETE FROM actor_state_partition WHERE partition = ?", (source,)
        )
        moved += count
        connection.execute(
            "UPDATE actor_state_partition SET record_count = ?, "
            "last_changed_position = max(last_changed_position, ?) "
            "WHERE partition = ?",
            (moved, last_changed, _LEGACY),
        )


__all__ = ["move_legacy_execution"]
