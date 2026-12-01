"""What each Run's recorded operations add up to, carried through each change.

Readers on a Step boundary ask which files a Run read, showed or wrote.
That answer is one index held beside the operation state value
(`DerivedIndex`) and carried to the value a command installs from the one
span of operations the command changed (`identity_span`), so the answer costs
what the change added. Nothing here is persisted. Historical `runtime.install`
rows stay in the operation log and are not folded.
"""

from __future__ import annotations

from dataclasses import dataclass

from perdura.abi.execution.file_read_capture import CAPTURED_FILE_READ_OPS
from perdura.abi.execution.syscall import (
    OperationRecord,
    OperationState,
)
from perdura.kernel.vfs.policy.access_policy import (
    FileOperationDirection,
    file_operation_direction,
    recorded_file_path,
)
from perdura.primitive.carried_index import remember_carried
from perdura.primitive.derived_index import DerivedIndex
from perdura.primitive.identities import RunId
from perdura.primitive.identity_span import identity_span
from rpds import HashTrieMap

type RunFile = tuple[RunId, str]


@dataclass(frozen=True, slots=True)
class RunOperationFacts:
    """Count the exact recorded file operations, with shared immutable indexes."""

    shown: HashTrieMap[RunFile, int]
    written: HashTrieMap[RunFile, int]
    read: HashTrieMap[RunFile, int]


def run_operation_facts(operations: OperationState) -> RunOperationFacts:
    """The per-Run facts of this operation state, built once and carried."""

    return _FACTS.of(operations, lambda: _built(operations))


def carry_run_operation_facts(
    previous: OperationState,
    admitted: OperationState,
) -> None:
    """Hold for `admitted` the facts of `previous` moved over what changed."""

    if admitted is previous:
        return
    facts = run_operation_facts(previous)
    span = identity_span(previous.operations, admitted.operations)
    if span is not None:
        builder = _Builder(facts)
        for position in range(span.start, span.previous_stop):
            builder.apply(previous.operations[position], -1)
        for position in range(span.start, span.resulting_stop):
            builder.apply(admitted.operations[position], 1)
        facts = builder.built()
    remember_carried(
        _FACTS,
        admitted,
        facts,
        rebuilt=lambda: _built(admitted),
        name="RunOperationFacts",
    )


class _Builder:
    """Apply changed operations while sharing unchanged paths with prior state."""

    def __init__(self, facts: RunOperationFacts) -> None:
        self._shown = facts.shown
        self._written = facts.written
        self._read = facts.read

    def apply(self, operation: OperationRecord, delta: int) -> None:
        run_id = operation.run_id
        path = recorded_file_path(operation.request)
        if run_id is None or path is None:
            return
        key = (run_id, path)
        name = str(operation.request.name)
        if name == "file.show":
            self._shown = _count(self._shown, key, delta)
        if file_operation_direction(name) is FileOperationDirection.WRITE:
            self._written = _count(self._written, key, delta)
        if name in CAPTURED_FILE_READ_OPS:
            self._read = _count(self._read, key, delta)

    def built(self) -> RunOperationFacts:
        return RunOperationFacts(
            shown=self._shown, written=self._written, read=self._read
        )


def _count(
    held: HashTrieMap[RunFile, int], key: RunFile, delta: int
) -> HashTrieMap[RunFile, int]:
    count = held.get(key, 0) + delta
    return held.insert(key, count) if count > 0 else held.discard(key)


_EMPTY = RunOperationFacts(
    shown=HashTrieMap(), written=HashTrieMap(), read=HashTrieMap()
)


def _built(operations: OperationState) -> RunOperationFacts:
    builder = _Builder(_EMPTY)
    for operation in operations.operations:
        builder.apply(operation, 1)
    return builder.built()


_FACTS: DerivedIndex[OperationState, RunOperationFacts] = DerivedIndex()


__all__ = [
    "RunOperationFacts",
    "carry_run_operation_facts",
    "run_operation_facts",
]
