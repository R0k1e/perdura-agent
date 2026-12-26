"""A namespace generation's value graph, encoded by reference where it must be.

The value graph is encoded by the one namespace pickler
(``dump_namespace_into``) without copying any value first, so identity,
sharing, cycles, and types survive. The live Task namespace and every nested
Handle the binding walk reports are encoded as markers that
``load_value_graph`` binds to the namespace being restored into and to the
Handles the Host resolved.

The value graph is cut into parts along sharing (the
a-generation-takes-over-what-did-not-change decision). Each top-level name is
encoded on its own; names whose values share an object are encoded again
together by one pickler, so every object two names reach is in one part and
nothing is shared between two parts. The skeleton names the parts. A part of
at least one memory page, and every contiguous buffer of at least one page a
part reaches (the value-graph-hands-its-large-buffers-over-out-of-band
decision), is an out-of-band buffer of its own, so each can be handed over and
stored as an object of its own, and a generation can take over one whose bytes
did not change from the generation before it.

A top-level name the graph cannot hold -- its value reaches a buffer over
the object limit, or cannot be pickled at all -- is omitted by name, so one
such value costs only its own name and never the generation of every other
name.
"""

from __future__ import annotations

import io
import mmap
import pickle
import pickletools
import re
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from hashlib import sha256
from pickle import PickleBuffer
from types import BuiltinFunctionType, FunctionType, MappingProxyType, ModuleType

from perdura.abi.notice.agent_context import (
    AgentDataPlaneBufferOverLimitOmission,
    AgentDataPlaneCheckpointOmission,
    AgentDataPlaneUnserializableOmission,
    CheckpointOmissionKind,
)
from perdura.abi.tool.handle import BaseHandle
from perdura.kernel.execution.namespace_generation import (
    NamespaceMemo,
    NamespacePath,
    NamespaceReduction,
    dump_namespace_into,
    dump_namespace_recording_memo,
    resolve_moved_namespace_global,
)
from perdura.primitive.text import clip_cell

# The first segment of the path a detached Handle is exported and observed
# under: a Handle whose container did not survive a runtime replacement is
# reachable as ``me.detached_handles[<original rendered path>]``.
# It is not a
# Python identifier, so it can never collide with a durable public name.
DETACHED_HANDLES_ROOT = "me.detached_handles"

# The longest pickler error an unserializable omission keeps; it is rendered
# on that name's one [Variables] line.
_UNSERIALIZABLE_ERROR_CHARS = 200

# Objects whose identity no value can observe: equal ones are interchangeable,
# so two names reaching one of them share nothing a restore must keep.
_VALUE_TYPES: frozenset[type] = frozenset({str, bytes, int, float, complex})


@dataclass(frozen=True, slots=True)
class ValueGraphEncoding:
    """What one value-graph dump encodes by reference rather than by value.

    ``current_namespace`` is the live Task namespace object; the kernel only
    compares it by identity and never imports its class. ``nested_handle_paths``
    maps the ``id()`` of every live Handle object the binding walk reported at
    a nested position to every nested path it was reported at.
    """

    current_namespace: object
    nested_handle_paths: Mapping[int, tuple[NamespacePath, ...]]

    def substitute(self, obj: object) -> NamespaceReduction | None:
        """The marker reduction for the namespace or a reported Handle, else None."""

        if obj is self.current_namespace:
            return (_current_task_namespace, ())
        if isinstance(obj, BaseHandle):
            paths = self.nested_handle_paths.get(id(obj))
            if paths is not None:
                return (_restored_nested_handle, (paths,))
        return None


@dataclass(frozen=True, slots=True)
class LoadedValueGraph:
    """A decoded value graph, its placed Handle paths, and any unreadable names."""

    items: dict[str, object]
    placed_paths: frozenset[NamespacePath]
    unreadable: Mapping[str, str] = MappingProxyType({})


_MODULE_PATH_RE = re.compile(r"<module '([^']+)' from '[^']+'>")
_PART_KEY_ROOT = object()
_PART_KEY_MARK = object()
_PART_KEY_OTHER = object()
_PART_STR_OPS = frozenset(
    {
        "SHORT_BINUNICODE",
        "BINUNICODE",
        "BINUNICODE8",
        "UNICODE",
        "STRING",
        "BINSTRING",
        "SHORT_BINSTRING",
    }
)
_PART_PUT_OPS = frozenset({"PUT", "BINPUT", "LONG_BINPUT"})
_PART_GET_OPS = frozenset({"GET", "BINGET", "LONG_BINGET"})


def _unreadable_part_reason(error: Exception) -> str:
    """Short cause text for one part that failed to unpickle, without file paths."""

    raw = _MODULE_PATH_RE.sub(r"module '\1'", str(error)).strip()
    return clip_cell(raw or type(error).__name__, _UNSERIALIZABLE_ERROR_CHARS)


def _part_top_level_names(stream: bytes | bytearray | memoryview) -> tuple[str, ...]:
    """Read top-level dict keys from a pickled part stream without executing code."""

    stack: list[object] = []
    memo: dict[int, object] = {}
    keys: list[str] = []
    root_created = False
    try:
        for op, arg, _pos in pickletools.genops(bytes(stream)):
            name = op.name
            if name == "MARK":
                stack.append(_PART_KEY_MARK)
                continue
            if name == "MEMOIZE":
                if stack:
                    memo[len(memo)] = stack[-1]
                continue
            if name in _PART_PUT_OPS:
                if stack and isinstance(arg, int):
                    memo[arg] = stack[-1]
                continue
            if name in _PART_GET_OPS:
                stack.append(
                    memo.get(arg, _PART_KEY_OTHER)
                    if isinstance(arg, int)
                    else _PART_KEY_OTHER
                )
                continue
            if name == "DUP":
                stack.append(stack[-1] if stack else _PART_KEY_OTHER)
                continue
            if name == "SETITEM":
                if stack:
                    stack.pop()
                key = stack.pop() if stack else _PART_KEY_OTHER
                if stack and stack[-1] is _PART_KEY_ROOT and isinstance(key, str):
                    keys.append(key)
                continue
            if name == "SETITEMS":
                mark_idx = len(stack) - 1
                while mark_idx >= 0 and stack[mark_idx] is not _PART_KEY_MARK:
                    mark_idx -= 1
                if mark_idx < 0:
                    return ()
                entries = stack[mark_idx + 1 :]
                del stack[mark_idx:]
                if stack and stack[-1] is _PART_KEY_ROOT:
                    for key in entries[0::2]:
                        if isinstance(key, str):
                            keys.append(key)
                continue
            if name == "DICT" and not root_created:
                mark_idx = len(stack) - 1
                while mark_idx >= 0 and stack[mark_idx] is not _PART_KEY_MARK:
                    mark_idx -= 1
                if mark_idx < 0:
                    return ()
                entries = stack[mark_idx + 1 :]
                del stack[mark_idx:]
                if not stack:
                    root_created = True
                    for key in entries[0::2]:
                        if isinstance(key, str):
                            keys.append(key)
                    stack.append(_PART_KEY_ROOT)
                    continue
                stack.append(_PART_KEY_OTHER)
                continue
            if name == "EMPTY_DICT" and not root_created and not stack:
                root_created = True
                stack.append(_PART_KEY_ROOT)
                continue
            if name in _PART_STR_OPS:
                stack.append(arg if isinstance(arg, str) else _PART_KEY_OTHER)
                continue
            if pickletools.markobject in op.stack_before:
                mark_idx = len(stack) - 1
                while mark_idx >= 0 and stack[mark_idx] is not _PART_KEY_MARK:
                    mark_idx -= 1
                if mark_idx < 0:
                    return ()
                before_mark = op.stack_before.index(pickletools.markobject)
                del stack[mark_idx:]
                if before_mark and len(op.stack_after) == before_mark:
                    continue
                for _ in range(before_mark):
                    if stack:
                        stack.pop()
                for _ in op.stack_after:
                    stack.append(_PART_KEY_OTHER)
                continue
            for _ in op.stack_before:
                if stack:
                    stack.pop()
            for _ in op.stack_after:
                stack.append(_PART_KEY_OTHER)
    except Exception:
        return ()
    return tuple(dict.fromkeys(keys))


def _current_task_namespace() -> object:
    """Marker the live namespace reduces to; bound only by ``load_value_graph``."""

    raise RuntimeError(
        "location=kernel.task.namespace_value_graph._current_task_namespace; "
        "reason=a value graph names the current Task namespace and is decoded "
        "only by load_value_graph, which binds it to the namespace being "
        "restored into"
    )


def _restored_nested_handle(paths: tuple[NamespacePath, ...]) -> object:
    """Marker a nested Handle reduces to; bound only by ``load_value_graph``."""

    raise RuntimeError(
        "location=kernel.task.namespace_value_graph._restored_nested_handle; "
        "reason=a value graph names a nested Handle and is decoded only by "
        f"load_value_graph, which binds it to the restored Handle; paths={paths!r}"
    )


_EncodedPart = tuple[bytes | bytearray | memoryview, tuple[object, ...]]


def _value_graph_parts(parts: tuple[_EncodedPart, ...]) -> object:
    """Marker a skeleton reduces to; bound only by ``load_value_graph``."""

    raise RuntimeError(
        "location=kernel.execution.namespace_value_graph._value_graph_parts; "
        "reason=a value graph names its parts and is decoded only by "
        f"load_value_graph; parts={len(parts)}"
    )


def _top_level_value(value: object) -> object:
    """What a skeleton written as one stream encodes each top-level value as.

    Such a skeleton is still a current revision-1 value graph and loads as
    the mapping it encodes; a skeleton of parts never names this.
    """

    return value


class _ValueGraphUnpickler(pickle.Unpickler):
    """Decode one value graph, binding its markers to the restoring runtime."""

    def __init__(
        self,
        file: io.BytesIO,
        *,
        buffers: Sequence[object],
        current_namespace: object,
        restored_handles: Mapping[NamespacePath, BaseHandle],
    ) -> None:
        super().__init__(file, buffers=buffers)
        self._current_namespace = current_namespace
        self._restored_handles = restored_handles
        self.placed_paths: set[NamespacePath] = set()
        self.unreadable: dict[str, str] = {}

    def find_class(self, module: str, name: str) -> object:
        if module == __name__ and name == _current_task_namespace.__name__:
            return self._namespace_reference
        if module == __name__ and name == _restored_nested_handle.__name__:
            return self._nested_handle
        if module == __name__ and name == _value_graph_parts.__name__:
            return self._parts
        resolved_module, resolved_name = resolve_moved_namespace_global(module, name)
        return super().find_class(resolved_module, resolved_name)

    def _namespace_reference(self) -> object:
        return self._current_namespace

    def _nested_handle(self, paths: tuple[NamespacePath, ...]) -> BaseHandle | None:
        """The restored Handle for the first resolved path, else ``None``.

        ``None`` is a dropped nested ``LOGICAL_VIEW`` Handle: its
        exact position is kept, so a list keeps its length and indices.
        """

        resolved_paths = [path for path in paths if path in self._restored_handles]
        if not resolved_paths:
            return None
        self.placed_paths.update(resolved_paths)
        return self._restored_handles[resolved_paths[0]]

    def _parts(self, parts: tuple[_EncodedPart, ...]) -> dict[object, object]:
        """Decode every part with the same bindings and join their names.

        One part whose class or state can no longer be decoded (for example a
        type removed in a newer release) is omitted by name rather than failing
        the whole namespace. Corrupt parts whose variable names cannot be read
        still raise so damaged checkpoints are never ignored silently.
        """

        items: dict[object, object] = {}
        for stream, buffers in parts:
            part = _ValueGraphUnpickler(
                io.BytesIO(stream),
                buffers=buffers,
                current_namespace=self._current_namespace,
                restored_handles=self._restored_handles,
            )
            try:
                loaded = part.load()
            except Exception as error:
                names = _part_top_level_names(stream)
                if not names:
                    raise
                reason = _unreadable_part_reason(error)
                for name in names:
                    self.unreadable[name] = reason
                continue
            if not isinstance(loaded, dict):
                raise TypeError(
                    "location=kernel.execution.namespace_value_graph._parts; "
                    "reason=a value graph part decodes to a dict; "
                    f"actual={type(loaded).__name__!r}"
                )
            items.update(loaded)
            self.placed_paths.update(part.placed_paths)
        return items


@dataclass(frozen=True, slots=True)
class OutOfBandBuffer:
    """One buffer the skeleton names, and the top-level name it was reached under."""

    public_path: str
    view: memoryview


@dataclass(frozen=True, slots=True)
class ValueGraphDump:
    """A value graph's skeleton, its out-of-band buffers and what it left out.

    ``omitted`` maps every top-level name the skeleton does not hold to why:
    its value reaches a buffer over the object limit, or cannot be pickled.
    ``in_band_shares`` is each in-band part's size in bytes, under the first
    name it holds; a part apart from the skeleton has no share of it.
    """

    skeleton: bytes
    buffers: tuple[OutOfBandBuffer, ...]
    omitted: Mapping[str, AgentDataPlaneCheckpointOmission]
    in_band_shares: Mapping[str, int]


class ValueGraphSerializationFailed(Exception):
    """The graph failed to encode outside every top-level name.

    A failure inside a top-level name's value omits that name instead, so
    this is only the skeleton naming the parts failing to encode.
    """

    def __init__(self, error: Exception) -> None:
        self.error = error
        super().__init__(
            "the value graph could not be pickled outside every top-level "
            f"name: {type(error).__name__}: {error}"
        )


class _OversizedBuffer(Exception):
    def __init__(self, size_bytes: int) -> None:
        self.size_bytes = size_bytes
        super().__init__(f"buffer of {size_bytes} bytes")


class _ReachesHandle(Exception):
    """A first encoding met an object the Handle binding walk must enter."""


@dataclass(frozen=True, slots=True)
class EncodedName:
    """One top-level name's own encoding, or several names' shared one.

    ``stream`` pickles the mapping of those names to their values; ``buffers``
    are the out-of-band buffers it names, in order. ``digest`` covers both, so
    two encodings with one digest decode to equal values. ``memo`` is what the
    pickler memoized, kept only to find the objects two names share.
    """

    public_paths: tuple[str, ...]
    stream: bytes
    buffers: tuple[memoryview, ...]
    digest: str
    memo: NamespaceMemo | None


@dataclass(frozen=True, slots=True)
class NameEncodings:
    """Every top-level name's first encoding, and the names it could not finish.

    ``reaching_handles`` names each value whose encoding met a Handle, or a
    mapping outside ``dict`` whose items the walk enters by itself; only those
    need the Handle binding walk, and they are encoded again with its paths.
    """

    encoded: Mapping[str, EncodedName]
    reaching_handles: frozenset[str]
    omitted: Mapping[str, AgentDataPlaneCheckpointOmission]

    def digests(self) -> dict[str, str]:
        """Each encoded name's content digest."""

        return {name: encoded.digest for name, encoded in self.encoded.items()}


class _Encoder:
    """One pickler pass over one mapping of top-level names."""

    def __init__(
        self,
        *,
        current_namespace: object,
        encoding: ValueGraphEncoding | None,
        object_limit_bytes: int | None,
    ) -> None:
        self._current_namespace = current_namespace
        self._encoding = encoding
        self._object_limit_bytes = object_limit_bytes
        self.buffers: list[memoryview] = []

    def substitute(self, obj: object) -> NamespaceReduction | None:
        if self._encoding is not None:
            return self._encoding.substitute(obj)
        if obj is self._current_namespace:
            return (_current_task_namespace, ())
        if isinstance(obj, BaseHandle) or (
            isinstance(obj, Mapping) and not isinstance(obj, dict)
        ):
            raise _ReachesHandle
        return None

    def offer(self, buffer: PickleBuffer) -> bool:
        """Keep a buffer of at least one page out of band; refuse one over the limit."""

        try:
            view = buffer.raw()
        except BufferError:
            return True
        if view.nbytes < mmap.PAGESIZE:
            return True
        if (
            self._object_limit_bytes is not None
            and view.nbytes > self._object_limit_bytes
        ):
            raise _OversizedBuffer(view.nbytes)
        self.buffers.append(view)
        return False


def _content_digest(stream: bytes, buffers: Sequence[memoryview]) -> str:
    hasher = sha256(len(stream).to_bytes(8, "big"))
    hasher.update(stream)
    for buffer in buffers:
        hasher.update(buffer.nbytes.to_bytes(8, "big"))
        hasher.update(buffer)
    return hasher.hexdigest()


def _encode(
    items: Mapping[str, object],
    *,
    current_namespace: object,
    encoding: ValueGraphEncoding | None,
    object_limit_bytes: int | None,
    record_memo: bool,
) -> EncodedName:
    encoder = _Encoder(
        current_namespace=current_namespace,
        encoding=encoding,
        object_limit_bytes=object_limit_bytes,
    )
    stream = io.BytesIO()
    value = dict(items)
    if record_memo:
        memo: NamespaceMemo | None = dump_namespace_recording_memo(
            stream,
            value,
            substitute=encoder.substitute,
            buffer_callback=encoder.offer,
        )
    else:
        memo = None
        dump_namespace_into(
            stream, value, substitute=encoder.substitute, buffer_callback=encoder.offer
        )
    data = stream.getvalue()
    buffers = tuple(encoder.buffers)
    return EncodedName(
        public_paths=tuple(items),
        stream=data,
        buffers=buffers,
        digest=_content_digest(data, buffers),
        memo=memo,
    )


def _omission(
    error: Exception, object_limit_bytes: int | None
) -> AgentDataPlaneCheckpointOmission:
    if isinstance(error, _OversizedBuffer):
        if object_limit_bytes is None:
            raise RuntimeError(
                "location=kernel.execution.namespace_value_graph._omission; "
                "reason=a buffer was refused without an object limit"
            ) from error
        return AgentDataPlaneBufferOverLimitOmission(
            kind=CheckpointOmissionKind.BUFFER_OVER_OBJECT_LIMIT,
            buffer_bytes=error.size_bytes,
            limit_bytes=object_limit_bytes,
        )
    return AgentDataPlaneUnserializableOmission(
        kind=CheckpointOmissionKind.UNSERIALIZABLE,
        error=clip_cell(
            f"{type(error).__name__}: {error}", _UNSERIALIZABLE_ERROR_CHARS
        ),
    )


def encode_names(
    items: Mapping[str, object],
    *,
    current_namespace: object,
    object_limit_bytes: int | None,
    record_sharing: bool,
) -> NameEncodings:
    """Encode every top-level name on its own, stopping where a Handle may be.

    A name is omitted exactly when its value reaches a buffer larger than
    ``object_limit_bytes`` or the pickler raises while encoding it, so every
    name kept is whole and one such value never costs another name. The
    pickler enters every value, so a value it never meets a Handle in needs
    no Handle binding walk. ``record_sharing`` keeps what each pickler
    memoized, which ``complete_value_graph`` needs and a digest does not.
    """

    encoded: dict[str, EncodedName] = {}
    reaching_handles: set[str] = set()
    omitted: dict[str, AgentDataPlaneCheckpointOmission] = {}
    for name, value in items.items():
        try:
            encoded[name] = _encode(
                {name: value},
                current_namespace=current_namespace,
                encoding=None,
                object_limit_bytes=object_limit_bytes,
                record_memo=record_sharing,
            )
        except _ReachesHandle:
            reaching_handles.add(name)
        except Exception as error:
            omitted[name] = _omission(error, object_limit_bytes)
    return NameEncodings(
        encoded=encoded,
        reaching_handles=frozenset(reaching_handles),
        omitted=omitted,
    )


def _resolves_by_name(obj: object) -> bool:
    """Whether the pickler names ``obj`` and a load finds that same object."""

    if isinstance(obj, ModuleType):
        return sys.modules.get(obj.__name__) is obj
    module = sys.modules.get(str(getattr(obj, "__module__", "")))
    qualname = getattr(obj, "__qualname__", None)
    if module is None or not isinstance(qualname, str):
        return False
    target: object = module
    for attribute in qualname.split("."):
        target = getattr(target, attribute, None)
        if target is None:
            return False
    return target is obj


def _carries_identity(obj: object) -> bool:
    """Whether a restore must give two names reaching ``obj`` one object."""

    if type(obj) in _VALUE_TYPES:
        return False
    if isinstance(obj, type | FunctionType | BuiltinFunctionType | ModuleType):
        return not _resolves_by_name(obj)
    return True


def _sharing_groups(
    encoded: Mapping[str, EncodedName], *, current_namespace: object
) -> list[tuple[str, ...]]:
    """The names, joined wherever two of them reach one object.

    Every encoding's memo is alive here, so an id names one object across
    them all. Only the ids two memos have in common are inspected.
    """

    parent = {name: name for name in encoded}

    def root(name: str) -> str:
        while parent[name] != name:
            parent[name] = parent[parent[name]]
            name = parent[name]
        return name

    owner: dict[int, str] = {}
    namespace_id = id(current_namespace)
    for name in sorted(encoded):
        memo = encoded[name].memo
        if memo is None:
            raise ValueError(
                "location=kernel.execution.namespace_value_graph._sharing_groups; "
                f"reason=an encoding kept no memo; public_path={name!r}"
            )
        for object_id in memo.keys() & owner.keys():
            if object_id != namespace_id and _carries_identity(memo[object_id][1]):
                parent[root(name)] = root(owner[object_id])
        owner.update(dict.fromkeys(memo, name))
    groups: dict[str, list[str]] = {}
    for name in sorted(encoded):
        groups.setdefault(root(name), []).append(name)
    return sorted((tuple(names) for names in groups.values()), key=lambda g: g[0])


class _Skeleton:
    """The value graph's parts, each reduced to its stream and its buffers."""

    def __init__(self, parts: tuple[EncodedName, ...]) -> None:
        self._parts = parts

    def __reduce__(self) -> tuple[object, tuple[object, ...]]:
        return (
            _value_graph_parts,
            (
                tuple(
                    (
                        PickleBuffer(part.stream),
                        tuple(PickleBuffer(buffer) for buffer in part.buffers),
                    )
                    for part in self._parts
                ),
            ),
        )


def _keep_in_band(buffer: PickleBuffer) -> bool:
    return buffer.raw().nbytes < mmap.PAGESIZE


def complete_value_graph(
    items: Mapping[str, object],
    encodings: NameEncodings,
    encoding: ValueGraphEncoding,
    *,
    object_limit_bytes: int | None = None,
) -> ValueGraphDump:
    """Encode one generation's ordinary values and functions from their names.

    Each name ``encodings`` stopped at a Handle is encoded again with the
    Handle paths ``encoding`` names. Names that share an object are encoded
    again together, so a part holds every name reaching any object it holds.
    A part larger than ``object_limit_bytes`` omits every name it holds, as a
    buffer over the limit does. Raises ``ValueGraphSerializationFailed`` only
    for the skeleton itself failing to encode.
    """

    encoded = dict(encodings.encoded)
    omitted = dict(encodings.omitted)
    for name in sorted(encodings.reaching_handles):
        try:
            encoded[name] = _encode(
                {name: items[name]},
                current_namespace=encoding.current_namespace,
                encoding=encoding,
                object_limit_bytes=object_limit_bytes,
                record_memo=True,
            )
        except Exception as error:
            omitted[name] = _omission(error, object_limit_bytes)
    parts: list[EncodedName] = []
    for group in _sharing_groups(encoded, current_namespace=encoding.current_namespace):
        try:
            part = (
                encoded[group[0]]
                if len(group) == 1
                else _encode(
                    {name: items[name] for name in group},
                    current_namespace=encoding.current_namespace,
                    encoding=encoding,
                    object_limit_bytes=object_limit_bytes,
                    record_memo=False,
                )
            )
        except Exception as error:
            omission = _omission(error, object_limit_bytes)
            omitted.update(dict.fromkeys(group, omission))
            continue
        if object_limit_bytes is not None and len(part.stream) > object_limit_bytes:
            omitted.update(
                dict.fromkeys(
                    group,
                    AgentDataPlaneBufferOverLimitOmission(
                        kind=CheckpointOmissionKind.BUFFER_OVER_OBJECT_LIMIT,
                        buffer_bytes=len(part.stream),
                        limit_bytes=object_limit_bytes,
                    ),
                )
            )
            continue
        parts.append(part)
    stream = io.BytesIO()
    try:
        pickle.Pickler(stream, protocol=5, buffer_callback=_keep_in_band).dump(
            _Skeleton(tuple(parts))
        )
    except Exception as error:
        raise ValueGraphSerializationFailed(error) from error
    buffers: list[OutOfBandBuffer] = []
    in_band_shares: dict[str, int] = {}
    for part in parts:
        first = part.public_paths[0]
        if len(part.stream) >= mmap.PAGESIZE:
            buffers.append(OutOfBandBuffer(first, memoryview(part.stream)))
        else:
            in_band_shares[first] = len(part.stream)
        buffers.extend(OutOfBandBuffer(first, buffer) for buffer in part.buffers)
    return ValueGraphDump(
        skeleton=stream.getvalue(),
        buffers=tuple(buffers),
        omitted=omitted,
        in_band_shares=in_band_shares,
    )


def load_value_graph(
    data: bytes,
    *,
    buffers: Sequence[bytes | bytearray | memoryview] = (),
    current_namespace: object,
    restored_handles: Mapping[NamespacePath, BaseHandle],
) -> LoadedValueGraph:
    """Decode a value graph into the namespace being restored into.

    ``buffers`` are the skeleton's out-of-band buffers in stream order. Every
    nested Handle placeholder becomes the restored Handle its paths resolve
    to; ``placed_paths`` names each such path, so the caller knows which
    resolved nested Handles still need a home.
    """

    unpickler = _ValueGraphUnpickler(
        io.BytesIO(data),
        buffers=buffers,
        current_namespace=current_namespace,
        restored_handles=restored_handles,
    )
    loaded = unpickler.load()
    if not isinstance(loaded, dict):
        raise TypeError(
            "location=kernel.task.namespace_value_graph.load_value_graph; "
            f"reason=a value graph decodes to a dict; actual={type(loaded).__name__!r}"
        )
    return LoadedValueGraph(
        items={str(name): loaded[name] for name in sorted(loaded, key=str)},
        placed_paths=frozenset(unpickler.placed_paths),
        unreadable=MappingProxyType(dict(unpickler.unreadable)),
    )


__all__ = [
    "DETACHED_HANDLES_ROOT",
    "EncodedName",
    "LoadedValueGraph",
    "NameEncodings",
    "OutOfBandBuffer",
    "ValueGraphDump",
    "ValueGraphEncoding",
    "ValueGraphSerializationFailed",
    "complete_value_graph",
    "encode_names",
    "load_value_graph",
]
