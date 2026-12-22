"""Pure text-size and namespace delta primitives.

Shared by the native namespace writer projection, observability plugin
(``perdura.infra.diagnostics``), Dashboard Step projection and committing
executor, so none computes this comparison independently. What a Step lists
and counts as changed and the values a native namespace writer changed are
read from here.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from enum import StrEnum, unique
from typing import NamedTuple

from perdura.abi.notice.agent_context import (
    AgentDataPlaneFunction,
    AgentDataPlaneHandleObservation,
    AgentDataPlaneNamespaceObservation,
    AgentDataPlaneVariable,
)
from perdura.kernel.execution.namespace_observation import StepNamespaceChangeCounts


class TextSizeMeasurement(NamedTuple):
    characters: int
    utf8_bytes: int


class TextSizeDelta(NamedTuple):
    current: TextSizeMeasurement
    character_delta: int
    utf8_byte_delta: int


def text_size(value: str) -> TextSizeMeasurement:
    return TextSizeMeasurement(
        characters=len(value),
        utf8_bytes=len(value.encode("utf-8")),
    )


def text_size_delta(current: str, previous: str) -> TextSizeDelta:
    current_size = text_size(current)
    previous_size = text_size(previous)
    return TextSizeDelta(
        current=current_size,
        character_delta=current_size.characters - previous_size.characters,
        utf8_byte_delta=current_size.utf8_bytes - previous_size.utf8_bytes,
    )


@unique
class NamespaceDiffKind(StrEnum):
    ADDED = "added"
    REMOVED = "removed"
    CHANGED = "changed"


class NamespaceItemDelta(NamedTuple):
    public_path: str
    kind: NamespaceDiffKind
    type_label: str
    current_excerpt: str | None
    previous_excerpt: str | None


def namespace_category_diff[T](
    current_items: Sequence[T],
    previous_items: Sequence[T],
    *,
    key: Callable[[T], str],
    type_label: Callable[[T], str],
    excerpt: Callable[[T], str],
    fingerprint: Callable[[T], str | None],
) -> tuple[NamespaceItemDelta, ...]:
    """Diff two namespace item collections keyed by ``key``.

    One row per added, removed, or changed item. An item present in both
    collections with an unchanged type_label and value produces no row: two
    fingerprints decide the value, and an excerpt decides it only for an item
    with a side that recorded none, since an excerpt is bounded. Item order in
    the result is deterministic (sorted by key) regardless of input order.
    """
    current_by_key = {key(item): item for item in current_items}
    previous_by_key = {key(item): item for item in previous_items}
    deltas: list[NamespaceItemDelta] = []
    for public_path in sorted(current_by_key.keys() | previous_by_key.keys()):
        current_item = current_by_key.get(public_path)
        previous_item = previous_by_key.get(public_path)
        if current_item is not None and previous_item is None:
            deltas.append(
                NamespaceItemDelta(
                    public_path=public_path,
                    kind=NamespaceDiffKind.ADDED,
                    type_label=type_label(current_item),
                    current_excerpt=excerpt(current_item),
                    previous_excerpt=None,
                )
            )
            continue
        if current_item is None and previous_item is not None:
            deltas.append(
                NamespaceItemDelta(
                    public_path=public_path,
                    kind=NamespaceDiffKind.REMOVED,
                    type_label=type_label(previous_item),
                    current_excerpt=None,
                    previous_excerpt=excerpt(previous_item),
                )
            )
            continue
        if current_item is None or previous_item is None:
            raise ValueError(
                "namespace_category_diff: public_path present in neither "
                f"collection during merge; public_path={public_path!r}"
            )
        current_excerpt = excerpt(current_item)
        previous_excerpt = excerpt(previous_item)
        current_type = type_label(current_item)
        previous_type = type_label(previous_item)
        current_fingerprint = fingerprint(current_item)
        previous_fingerprint = fingerprint(previous_item)
        same_value = (
            current_excerpt == previous_excerpt
            if current_fingerprint is None or previous_fingerprint is None
            else current_fingerprint == previous_fingerprint
        )
        if same_value and current_type == previous_type:
            continue
        deltas.append(
            NamespaceItemDelta(
                public_path=public_path,
                kind=NamespaceDiffKind.CHANGED,
                type_label=current_type,
                current_excerpt=current_excerpt,
                previous_excerpt=previous_excerpt,
            )
        )
    return tuple(deltas)


class HandleDelta(NamedTuple):
    public_path: str
    kind: NamespaceDiffKind
    current: AgentDataPlaneHandleObservation | None
    previous: AgentDataPlaneHandleObservation | None


def variable_deltas_between(
    current: AgentDataPlaneNamespaceObservation | None,
    previous: AgentDataPlaneNamespaceObservation | None,
) -> tuple[NamespaceItemDelta, ...]:
    """The Variables that differ between two observations."""

    current_variables: tuple[AgentDataPlaneVariable, ...] = (
        () if current is None else current.variables
    )
    previous_variables: tuple[AgentDataPlaneVariable, ...] = (
        () if previous is None else previous.variables
    )
    return namespace_category_diff(
        current_variables,
        previous_variables,
        key=lambda variable: variable.public_path,
        type_label=lambda variable: variable.value_type,
        excerpt=lambda variable: variable.bounded_value_excerpt,
        fingerprint=lambda variable: variable.value_fingerprint,
    )


def handle_deltas_between(
    current: AgentDataPlaneNamespaceObservation | None,
    previous: AgentDataPlaneNamespaceObservation | None,
) -> tuple[HandleDelta, ...]:
    """The Handles that differ between two observations.

    What a Step's code changed is read from what the sandbox observed on both
    sides. The Operation facts the Host adds to the prompt observation are not
    on the post-execution one, so comparing them would report every such Handle
    changed.
    """

    current_by_path = (
        {}
        if current is None
        else {handle.public_path: handle for handle in current.handles}
    )
    previous_by_path = (
        {}
        if previous is None
        else {handle.public_path: handle for handle in previous.handles}
    )
    deltas: list[HandleDelta] = []
    for public_path in sorted(current_by_path.keys() | previous_by_path.keys()):
        current_handle = current_by_path.get(public_path)
        previous_handle = previous_by_path.get(public_path)
        if current_handle is None:
            kind = NamespaceDiffKind.REMOVED
        elif previous_handle is None:
            kind = NamespaceDiffKind.ADDED
        elif (
            current_handle.handle_type == previous_handle.handle_type
            and current_handle.lifecycle_kind == previous_handle.lifecycle_kind
            and current_handle.state == previous_handle.state
        ):
            continue
        else:
            kind = NamespaceDiffKind.CHANGED
        deltas.append(HandleDelta(public_path, kind, current_handle, previous_handle))
    return tuple(deltas)


def _functions_differ(
    current: AgentDataPlaneFunction, previous: AgentDataPlaneFunction
) -> bool:
    return (
        current.signature != previous.signature
        or current.documentation_summary != previous.documentation_summary
        or current.is_coroutine != previous.is_coroutine
        or current.last_modified_step_id != previous.last_modified_step_id
    )


def step_namespace_change_counts(
    published: AgentDataPlaneNamespaceObservation,
    shown: AgentDataPlaneNamespaceObservation | None,
) -> StepNamespaceChangeCounts:
    """How many Variables, Functions and Handles differ, per class.

    Counts the rows the same two observations list. A Step that was shown
    nothing counts against an empty predecessor.
    """

    previous_functions = (
        {}
        if shown is None
        else {function.public_path: function for function in shown.functions}
    )
    current_functions = {
        function.public_path: function for function in published.functions
    }
    return StepNamespaceChangeCounts(
        variables=len(variable_deltas_between(published, shown)),
        functions=sum(
            public_path not in current_functions
            or public_path not in previous_functions
            or _functions_differ(
                current_functions[public_path], previous_functions[public_path]
            )
            for public_path in current_functions.keys() | previous_functions.keys()
        ),
        handles=len(handle_deltas_between(published, shown)),
    )


__all__ = [
    "HandleDelta",
    "NamespaceDiffKind",
    "NamespaceItemDelta",
    "TextSizeDelta",
    "TextSizeMeasurement",
    "handle_deltas_between",
    "namespace_category_diff",
    "step_namespace_change_counts",
    "text_size",
    "text_size_delta",
    "variable_deltas_between",
]
