"""Which namespace generations a Context still reaches, asked of its rows."""

from __future__ import annotations

from perdura.kernel.context.rows import (
    CODE_RUN_RECORD,
    CODE_RUN_SETTLEMENT,
    NAMESPACE,
)
from perdura.kernel.execution.namespace_generation import (
    NamespaceGenerationCommit,
    NamespaceLineageEntry,
)
from perdura.kernel.messaging.rows import RowReader


def namespace_lineage(rows: RowReader, keep: int) -> tuple[NamespaceLineageEntry, ...]:
    """The head and the generations it replaced, newest first, at most `keep`.

    Every link is the head a CodeRun's commit replaced, so the order is the
    order in which the Context's code committed. It reads one settlement for
    each link and nothing of the rest.
    """

    if keep < 1:
        raise ValueError("Namespace generation retention must keep at least one")
    current = rows.get(NAMESPACE, "singleton")
    lineage: list[NamespaceLineageEntry] = []
    while current is not None:
        lineage.append(current)
        if len(lineage) == keep:
            break
        committed = _commit_of(rows, current)
        if committed is None or committed.generation != current.generation:
            raise ValueError("CodeRun namespace lineage has no matching settlement")
        current = committed.predecessor
    return tuple(lineage)


def _commit_of(
    rows: RowReader, entry: NamespaceLineageEntry
) -> NamespaceGenerationCommit | None:
    for record in rows.where(CODE_RUN_RECORD, "claim", str(entry.code_run_claim_id)):
        settlement = rows.get(CODE_RUN_SETTLEMENT, str(record.code_run_id))
        if settlement is not None:
            return settlement.namespace_commit
    return None


__all__ = ["namespace_lineage"]
