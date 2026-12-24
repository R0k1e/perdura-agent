from __future__ import annotations

import pprint
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Protocol, runtime_checkable

from perdura.abi.plugin.security import OpaqueSecretRef, agent_json_of_secret_ref
from perdura.kernel.execution.handle_introspection import is_handle_value
from perdura.primitive.text import Keep, clip_cell, clip_list, fold_text, next_call

VALUE_EXCERPT_CHARS = 400
# What a CodeRun's last expression shows the Agent: the stdout budget, so a
# value is read as fully as printed output is.
RESULT_TEXT_CHARS = 4_000
# A repr up to this long stays on one line.
_ONE_LINE_CHARS = 160
VARIABLES_TABLE_COLUMN_LIMIT = 8


class _ObjectIntrospectionFailed(Exception):
    """An Agent-owned object refused one observation protocol call."""


@runtime_checkable
class _ArrayBoundMethod(Protocol):
    def __call__(self) -> object: ...


@dataclass(frozen=True)
class _SecretRefContainer:
    children: tuple[object, ...]
    keys: tuple[object, ...] | None = None


# Only the exact `agent_code:<n>` form names an Agent code line. A kernel
# refusal location such as `store.py:LLMWikiStore._require_bundle` or
# `commands.py:{location}` can itself embed digits after a colon -- matching
# those would misread a kernel-internal identifier as an Agent code line
# number and state an executed-line boundary that does not exist. Anchored so
# no prefix or suffix text can smuggle a false match through either end.
_FAILED_LINE_PATTERN = re.compile(r"^agent_code:(\d+)$")


def executed_line_count(*, failure_location: str) -> int | None:
    """How many lines of Agent code ran before a failed Step's raise.

    Returns ``None`` when ``failure_location`` names no Agent code line --
    the failure is a kernel refusal, not a raise inside Agent code -- so no
    executed-line boundary is known to draw. This is the sole authority Code
    History and the failed-Step guide both read to agree on where a Step
    stopped; neither computes its own version of this count.
    """

    match = _FAILED_LINE_PATTERN.match(failure_location)
    if match is None:
        return None
    failed_line = int(match.group(1))
    return max(0, failed_line - 1)


def failure_boundary_statement(*, failure_location: str) -> str:
    """State a failure location without inventing a dynamic execution frontier.

    An ``agent_code:<n>`` location identifies the source line that raised, but
    loops, branches, comprehensions and ``finally`` blocks mean the source
    line is not a complete execution trace. Effects already recorded by the
    runtime remain known; unrecorded effects are unknown and no rollback is
    implied. Kernel refusals retain their location without pretending that an
    Agent-code line ran.
    """

    count = executed_line_count(failure_location=failure_location)
    if count is None:
        return (
            f"This code was refused at {failure_location!r}, not by a raise "
            "inside Agent code, so no executed-line boundary applies."
        )
    reached = count + 1
    return (
        f"line {reached} of this Agent code raised. The source location "
        "is not a complete execution trace: recorded effects remain known, "
        "unrecorded effects are unknown, and no rollback is implied."
    )


# Every character `str.splitlines` treats as a line boundary, mapped to its
# repr escape. Derived from `splitlines` itself rather than transcribed, so the
# set cannot fall behind the function whose behaviour it is defined against;
# the scan bound covers the whole range in which such a character exists.
_LINE_BOUNDARY_ESCAPES = {
    character: character.encode("unicode_escape").decode("ascii")
    for character in map(chr, range(0x2030))
    if len(f"a{character}b".splitlines()) > 1
}


def _shape_attr(value: object) -> object | None:
    return _object_attribute(value, "shape")


def _dtype_attr(value: object) -> object | None:
    return _object_attribute(value, "dtype")


def _object_attribute(value: object, name: str) -> object | None:
    # Agent-defined descriptors are an introspection boundary.
    try:
        return getattr(value, name, None)
    except Exception:
        return None


def _array_min_max_context(value: object) -> str | None:
    shape = _shape_attr(value)
    dtype = _dtype_attr(value)
    if shape is None or dtype is None or _object_attribute(value, "iloc") is not None:
        return None
    min_fn = _object_attribute(value, "min")
    max_fn = _object_attribute(value, "max")
    try:
        description = f"shape={shape} dtype={dtype}"
    except Exception:
        return None
    if not isinstance(min_fn, _ArrayBoundMethod) or not isinstance(
        max_fn, _ArrayBoundMethod
    ):
        return _excerpt(description)
    try:
        bounds = f"min={min_fn():.4g} max={max_fn():.4g}"
    except Exception:
        return _excerpt(description)
    return _excerpt(f"{description} {bounds}")


def _table_context(value: object, max_len: int) -> str | None:
    if (
        _object_attribute(value, "iloc") is None
        or _object_attribute(value, "dtypes") is None
    ):
        return None
    shape = _shape_attr(value)
    columns = _object_attribute(value, "columns")
    if shape is None or columns is None:
        return None
    if not isinstance(columns, Iterable):
        return None
    try:
        column_values = list(columns)
    except Exception:
        return None
    column_labels: list[str] = []
    for column in column_values:
        try:
            label = str(column)
        except Exception:
            return None
        column_labels.append(label)
    column_excerpt = clip_list(column_labels, VARIABLES_TABLE_COLUMN_LIMIT)
    try:
        shape_text = str(shape)
    except Exception:
        return None
    raw = f"shape={shape_text} cols=[{column_excerpt}]"
    if len(raw) > max_len:
        raw = clip_cell(raw, max_len)
    return _excerpt(raw)


def _excerpt(text: str) -> str:
    """Mark a rendered right side as a bounded excerpt, not a literal value.

    A rendered ``name = value`` line's right side either is the value the
    named path evaluates to, or is wrapped in this one grammar. Angle
    brackets are not a valid Python value, so a reader tells an excerpt from
    a real repr by its own syntax, and no real repr can collide with it: no
    Python object's default ``repr()`` starts with ``<`` *and* ends with
    ``>`` around exactly its own excerpt content, because this wrapper is
    applied after the value's text is already computed.
    """

    return f"<{text}>"


def trunc_repr(text: str, max_len: int) -> str:
    """Keep at most ``max_len`` characters of ``text``, and mark a cut.

    ``max_len`` bounds the returned string, including the cell mark. When
    truncation happens the whole result is wrapped by `_excerpt`, so a
    truncated repr reads as an excerpt rather than as the value's own text;
    an untruncated result is returned as the literal value, unwrapped.
    """

    if len(text) <= max_len:
        return text
    if max_len < 3:
        return clip_cell(text, max_len)
    return _excerpt(clip_cell(text, max_len - 2))


def _string_value_excerpt(value: str, max_len: int) -> str:
    return trunc_repr(repr(value), max_len)


def _handle_type(value: object) -> str:
    if is_handle_value(value):
        return type(value).__name__
    if isinstance(value, Mapping):
        value_map = {str(key): item for key, item in value.items()}
        if value_map.get("_is_handle") is not True:
            return ""
        raw_type = value_map.get("handle_type") or value_map.get("type")
        return str(raw_type or "handle")
    return ""


def _iter_handle_values(value: object) -> list[object]:
    if is_handle_value(value):
        return [value]
    if isinstance(value, Mapping):
        value_map = {str(key): item for key, item in value.items()}
        if value_map.get("_is_handle") is True:
            return [value]
        handles: list[object] = []
        for child in value.values():
            handles.extend(_iter_handle_values(child))
        return handles
    if isinstance(value, Sequence) and not isinstance(value, str | bytes | bytearray):
        handles = []
        for child in value:
            handles.extend(_iter_handle_values(child))
        return handles
    return []


def _is_flat_handle_container(value: object) -> bool:
    """Whether every direct element/value of ``value`` is itself a Handle.

    This is a structural, type-level question -- never whether a Handle found
    inside is concluded, which is a lifecycle question specific to that one
    instance and unrelated to whether the container's own shape is flat.
    Mixing the two would let a lifecycle fact silently change what counts as
    "flat".
    """

    if isinstance(value, Mapping):
        return all(is_handle_value(item) for item in value.values())
    if isinstance(value, Sequence) and not isinstance(value, str | bytes | bytearray):
        return all(is_handle_value(item) for item in value)
    return False


def _handle_collection_summary(value: object, max_len: int) -> str | None:
    """Summarize a flat handle container by count and type, never by state.

    Type is one constant fact about a homogeneous container and is worth
    stating once here. Per-instance state changes over time and is already
    listed for every handle in ``[Handles]``, so repeating it as an aggregate
    count here would be a second, staler account of the same fact.
    """

    if not _is_flat_handle_container(value):
        return None
    handles = _iter_handle_values(value)
    if not handles:
        return None
    type_counts: dict[str, int] = {}
    for handle in handles:
        handle_type = _handle_type(handle)
        type_counts[handle_type] = type_counts.get(handle_type, 0) + 1
    type_text = ", ".join(
        f"{key}:{count}" for key, count in sorted(type_counts.items())
    )
    prefix = "handles"
    if isinstance(value, list | tuple):
        prefix = f"len={len(value)} handles"
    if isinstance(value, Mapping):
        prefix = f"len={len(value)} handle_values"
    raw = f"{prefix} types={{{type_text}}}"
    if len(raw) > max_len:
        raw = clip_cell(raw, max_len)
    return _excerpt(raw)


def to_single_line(text: str) -> str:
    """Escape every line boundary so display text occupies exactly one line.

    Display text is read on line-structured surfaces — one variable per line in
    the Data Plane, one comment line per recorded failure, one row in the
    Dashboard — so a value that carries a line boundary does not merely wrap:
    it forges a further line on a surface whose lines are its units of meaning.
    A value's own text can carry one whenever it comes from an Agent-authored
    ``__repr__`` or an Agent-raised exception message, neither of which the
    Host controls.

    The escape is the repr convention, so the character stays legible and the
    text stays inspectable. The postcondition is that `splitlines()` on the
    result yields at most one part.
    """

    return "".join(
        _LINE_BOUNDARY_ESCAPES.get(character, character) for character in text
    )


def build_value_excerpt(value: object, max_len: int) -> str:
    """Bound one live value into single-line display text.

    ``max_len`` bounds the rendered text, including the cell mark when a cut
    happens. Escaping precedes it, so the budget is spent on the text that is
    actually rendered rather than on its pre-escape form.
    """

    return trunc_repr(to_single_line(_bounded_value_text(value, max_len)), max_len)


def build_result_text(value: object, max_len: int = RESULT_TEXT_CHARS) -> str:
    """The value a CodeRun's last expression returned, as the Agent reads it.

    A value whose repr fits one line reads as that repr. A longer text is
    shown as itself and a longer list, tuple or dict as its repr laid out one
    item per line; anything else is its bounded value text. A value past the
    budget keeps its start and one omission line.
    """

    try:
        projected = _agent_json_secret_refs(value)
        full = repr(projected)
    except Exception:
        return f"<{type(value).__name__}>"
    if len(full) <= _ONE_LINE_CHARS:
        text = _bounded_value_text(value, max_len)
    elif isinstance(projected, str):
        text = projected
    elif isinstance(projected, dict | list | tuple) and not (
        _is_flat_handle_container(projected) and _iter_handle_values(projected)
    ):
        text = pprint.pformat(projected, width=_ONE_LINE_CHARS, sort_dicts=False)
    else:
        text = _bounded_value_text(value, max_len)
    return fold_text(
        text,
        limit=max_len,
        keep=Keep.START,
        where=next_call("show() on a name bound to the value"),
    ).text


def _agent_json_secret_refs(value: object) -> object:
    """Replace each OpaqueSecretRef with the placeholder the Agent reads.

    Applied before ``repr``, so a nested ref cannot fall through to
    ``OpaqueSecretRef(name=...)``. The syscall kind+name model is unchanged.
    """

    # Retain each source beside its projection so object ids cannot be reused
    # when a custom Mapping supplies temporary children during traversal.
    projected: dict[int, tuple[object, object]] = {}
    containers_on_path: set[int] = set()
    pending: list[tuple[object, _SecretRefContainer | None]] = [(value, None)]
    while pending:
        current, container = pending.pop()
        identity = id(current)
        if container is not None:
            children = [projected[id(child)][1] for child in container.children]
            if container.keys is not None:
                mapping: dict[object, object] = {}
                for key, child in zip(container.keys, children, strict=True):
                    # Inserting an Agent-owned key invokes its hash/equality hooks.
                    try:
                        mapping[key] = child
                    except Exception as error:
                        raise _ObjectIntrospectionFailed from error
                projected[identity] = (current, mapping)
            elif isinstance(current, list):
                projected[identity] = (current, children)
            else:
                projected[identity] = (current, tuple(children))
            containers_on_path.remove(identity)
            continue
        if identity in projected:
            continue
        if isinstance(current, OpaqueSecretRef):
            projected[identity] = (current, agent_json_of_secret_ref(current))
            continue
        if not isinstance(current, Mapping | list | tuple):
            projected[identity] = (current, current)
            continue
        # A back-edge cannot be rendered as a fresh tree. Keep the existing
        # opaque value excerpt rather than entering the same container again.
        if identity in containers_on_path:
            raise _ObjectIntrospectionFailed
        if isinstance(current, Mapping):
            try:
                items = tuple((key, item) for key, item in current.items())
            except Exception as error:
                raise _ObjectIntrospectionFailed from error
            frame = _SecretRefContainer(
                children=tuple(item for _key, item in items),
                keys=tuple(key for key, _item in items),
            )
        else:
            try:
                members = tuple(current)
            except Exception as error:
                raise _ObjectIntrospectionFailed from error
            frame = _SecretRefContainer(children=members)
        containers_on_path.add(identity)
        pending.append((current, frame))
        pending.extend((child, None) for child in reversed(frame.children))
    return projected[id(value)][1]


def _bounded_value_text(value: object, max_len: int) -> str:
    # Traversing an Agent-owned Mapping can execute its iteration methods.
    try:
        projected = _agent_json_secret_refs(value)
    except _ObjectIntrospectionFailed:
        return f"<{type(value).__name__}>"
    array_context = _array_min_max_context(projected)
    if array_context is not None:
        return array_context
    table_context = _table_context(projected, max_len)
    if table_context is not None:
        return table_context

    if isinstance(projected, list | tuple | dict):
        handle_summary = _handle_collection_summary(projected, max_len)
        if handle_summary is not None:
            return handle_summary

    try:
        full = repr(projected)
    except Exception:
        return f"<{type(value).__name__}>"
    if len(full) <= max_len:
        return full
    if isinstance(projected, str):
        return _string_value_excerpt(projected, max_len)
    return trunc_repr(full, max_len)


def build_var_context(value: object, max_len: int) -> str:
    return build_value_excerpt(value, max_len)


__all__ = [
    "RESULT_TEXT_CHARS",
    "build_result_text",
    "build_value_excerpt",
    "build_var_context",
    "executed_line_count",
    "failure_boundary_statement",
    "to_single_line",
    "trunc_repr",
]
