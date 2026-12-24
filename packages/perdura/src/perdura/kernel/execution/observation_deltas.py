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
    AgentDataPlaneNamespaceObservation,
    AgentDataPlaneVariable,
)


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


__all__ = [
    "NamespaceDiffKind",
    "NamespaceItemDelta",
    "TextSizeDelta",
    "TextSizeMeasurement",
    "namespace_category_diff",
    "text_size",
    "text_size_delta",
    "variable_deltas_between",
]
