"""Function registration metadata and incremental namespace provenance."""

from __future__ import annotations

import ast
import inspect
import types
from collections.abc import Mapping
from dataclasses import dataclass, field
from hashlib import blake2b
from typing import TYPE_CHECKING, Any

from perdura.abi.notice.agent_context import AgentDataPlaneFunction
from perdura.primitive.identities import StepId
from pydantic import BaseModel, ConfigDict

if TYPE_CHECKING:
    from perdura.infra.runtime.sandbox.process_state import SandboxProcessContext

_FINGERPRINT_DIGEST_SIZE = 16
_CODE_TAG = b"code"
_TUPLE_TAG = b"tuple"
_FROZENSET_TAG = b"frozenset"
_SCALAR_TAG = b"scalar"
_FIELD_SEPARATOR = b"\x00"
_GROUP_SEPARATOR = b"\x01"
_COUNT_WIDTH = 8


@dataclass
class ToolMaps:
    """Tool bindings and function identities shared by sandbox execution and command dispatch."""

    registered_names: set[str] = field(
        default_factory=set
    )  # names of all registered tools
    signatures: dict[str, str] = field(default_factory=dict)  # name → signature string
    _registered_fns: set[str] = field(default_factory=set)  # user-defined fn names only
    _fn_ids: dict[str, int] = field(
        default_factory=dict
    )  # name → id(fn) for redefinition detection


def _format_annotation(annotation: object) -> str:
    if annotation is inspect.Signature.empty:
        return "unannotated"
    if isinstance(annotation, str):
        return annotation
    return inspect.formatannotation(annotation)


def _format_default_value(value: object) -> str:
    rendered = repr(value)
    if " object at 0x" in rendered:
        return f"<{type(value).__name__}>"
    return rendered


def _format_parameter(parameter: inspect.Parameter) -> str:
    prefix = ""
    if parameter.kind is inspect.Parameter.VAR_POSITIONAL:
        prefix = "*"
    if parameter.kind is inspect.Parameter.VAR_KEYWORD:
        prefix = "**"

    rendered = f"{prefix}{parameter.name}: {_format_annotation(parameter.annotation)}"
    if parameter.default is not inspect.Parameter.empty:
        rendered = f"{rendered} = {_format_default_value(parameter.default)}"
    return rendered


def _format_function_signature(name: str, fn: object) -> str:
    prefix = "async def" if inspect.iscoroutinefunction(fn) else "def"
    if not callable(fn):
        return f"{prefix} {name}(**kwargs: unannotated) -> unannotated"
    try:
        signature = inspect.signature(fn)
    except (ValueError, TypeError):
        return f"{prefix} {name}(**kwargs: unannotated) -> unannotated"

    positional_parts: list[str] = []
    keyword_only_parts: list[str] = []
    has_var_positional = False
    for parameter in signature.parameters.values():
        if parameter.kind is inspect.Parameter.KEYWORD_ONLY:
            keyword_only_parts.append(_format_parameter(parameter))
            continue
        if parameter.kind is inspect.Parameter.VAR_POSITIONAL:
            has_var_positional = True
        positional_parts.append(_format_parameter(parameter))

    parts = list(positional_parts)
    if keyword_only_parts:
        if not has_var_positional:
            parts.append("*")
        parts.extend(keyword_only_parts)
    return_annotation = _format_annotation(signature.return_annotation)
    return f"{prefix} {name}({', '.join(parts)}) -> {return_annotation}"


def _function_doc_summary(fn: object) -> str:
    doc = inspect.getdoc(fn) or ""
    return doc.strip().split("\n", 1)[0].strip()


def _is_user_defined_function(value: object) -> bool:
    if not isinstance(value, types.FunctionType):
        return False
    return getattr(value, "__module__", None) in {None, "__main__"}


def sync_fn_registrations(
    ns: dict[
        str, Any
    ],  # Type-boundary rationale: ZMQ IPC message; schema defined by sandbox subprocess protocol
    ctx: SandboxProcessContext,
    tool_maps: ToolMaps,
) -> list[
    dict[str, Any]
]:  # Type-boundary rationale: ZMQ IPC message; schema defined by sandbox subprocess protocol
    """Diff user-defined functions in ns against their previous registration.

    For each newly defined plain function: register its signature metadata for the
    "Functions:" display only.

    Local invariant — registration must not rebind ns[name]. Agent code calls its
    own functions directly and without await (``result = f(x)``), so ns[name] must
    stay the original callable. The signature string is derived from the callable
    by _format_function_signature; the kernel never dispatches user-defined
    functions through ns, module tools go through the ZMQ syscall mechanism.

    For each previously registered function that is no longer in ns: unregister it.
    Returns a list of change dicts:
      {"name": ..., "sig": ..., "type": ...} — function added/redefined
      {"name": ..., "removed": True}         — function removed
    """
    # Names that were registered as user fns and still exist in ns.
    still_present = {
        name
        for name in tool_maps._registered_fns & set(ns.keys())
        if _is_user_defined_function(ns[name])
    }
    # New plain FunctionType values not yet in the tool registry at all.
    new_fn_names = {
        name
        for name, val in ns.items()
        if _is_user_defined_function(val)
        and not name.startswith("_")
        and name not in tool_maps.registered_names
    }
    # Redefined functions: already registered, still in ns, but identity changed.
    redefined_fn_names = {
        name
        for name in tool_maps._registered_fns
        if name in ns
        and _is_user_defined_function(ns[name])
        and id(ns[name]) != tool_maps._fn_ids.get(name)
    }

    removed = tool_maps._registered_fns - still_present
    changes: list[
        dict[str, Any]
    ] = []  # Type-boundary rationale: ZMQ IPC message; schema defined by sandbox subprocess protocol
    current_source_code = getattr(ctx, "_current_source_code", None)
    for name in removed:
        tool_maps.registered_names.discard(name)
        tool_maps.signatures.pop(name, None)
        tool_maps._registered_fns.discard(name)
        tool_maps._fn_ids.pop(name, None)
        changes.append({"name": name, "removed": True})
    for name in new_fn_names | redefined_fn_names:
        fn = ns[name]
        # Keep the original callable in ns; the wrapper belongs only to dispatch.
        # See docstring above for the full rationale.
        sig = _format_function_signature(name, fn)
        doc = _function_doc_summary(fn)
        extracted_source = _extract_top_level_function_source(current_source_code, name)
        if extracted_source is not None:
            fn.__perdura_source__ = extracted_source
        tool_maps.registered_names.add(name)
        tool_maps._registered_fns.add(name)
        tool_maps._fn_ids[name] = id(fn)
        tool_maps.signatures[name] = sig
        fn_type = "async function" if inspect.iscoroutinefunction(fn) else "function"
        change: dict[str, Any] = {"name": name, "sig": sig, "type": fn_type}
        if doc:
            change["doc"] = doc
        changes.append(change)
    return changes


def _extract_top_level_function_source(
    source_code: object,
    function_name: str,
) -> str | None:
    if not isinstance(source_code, str) or not source_code.strip():
        return None
    try:
        module = ast.parse(source_code)
    except SyntaxError:
        return None
    for node in module.body:
        if not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            continue
        if node.name != function_name:
            continue
        segment = ast.get_source_segment(source_code, node)
        if isinstance(segment, str):
            normalized = segment.strip()
            if normalized:
                return normalized
    return None


def _constant_digest(value: object) -> bytes:
    """Digest one entry of ``co_consts``, whatever kind of value it is.

    A nested code object is digested by the same semantic rule rather than by
    its representation: a comprehension's or an inner function's code carries
    its own filename and first line, and hashing those would make an unedited
    function look modified as soon as it moved down the file.

    A ``frozenset`` is digested from its members' sorted digests, so the set's
    iteration order -- which is a property of the hash table, not of the source
    -- cannot reach the fingerprint.
    """

    if isinstance(value, types.CodeType):
        return blake2b(
            _CODE_TAG + _code_digest(value), digest_size=_FINGERPRINT_DIGEST_SIZE
        ).digest()
    if isinstance(value, tuple):
        members = b"".join(_constant_digest(item) for item in value)
        return blake2b(
            _TUPLE_TAG + members, digest_size=_FINGERPRINT_DIGEST_SIZE
        ).digest()
    if isinstance(value, frozenset):
        ordered = b"".join(sorted(_constant_digest(item) for item in value))
        return blake2b(
            _FROZENSET_TAG + ordered, digest_size=_FINGERPRINT_DIGEST_SIZE
        ).digest()
    return blake2b(
        _SCALAR_TAG
        + type(value).__name__.encode("utf-8")
        + _FIELD_SEPARATOR
        + repr(value).encode("utf-8"),
        digest_size=_FINGERPRINT_DIGEST_SIZE,
    ).digest()


def _code_digest(code: types.CodeType) -> bytes:
    """Digest what one code object does, excluding where it was written.

    Position -- ``co_filename``, ``co_firstlineno``, the line table -- is left
    out, and that omission is the whole reason a comment or a blank line does
    not advance a function's provenance.
    """

    hasher = blake2b(digest_size=_FINGERPRINT_DIGEST_SIZE)
    hasher.update(len(code.co_code).to_bytes(_COUNT_WIDTH, "big"))
    hasher.update(code.co_code)
    for count in (
        code.co_argcount,
        code.co_posonlyargcount,
        code.co_kwonlyargcount,
        code.co_flags,
    ):
        hasher.update(count.to_bytes(_COUNT_WIDTH, "big", signed=True))
    for names in (
        code.co_names,
        code.co_varnames,
        code.co_freevars,
        code.co_cellvars,
    ):
        for name in names:
            hasher.update(name.encode("utf-8"))
            hasher.update(_FIELD_SEPARATOR)
        hasher.update(_GROUP_SEPARATOR)
    for constant in code.co_consts:
        hasher.update(_constant_digest(constant))
    return hasher.digest()


def function_body_fingerprint(function: types.FunctionType) -> str:
    """Fingerprint one function's body.

    The code object is the body: its bytecode, its constants, the names it
    reads and binds, and its parameter structure. Values captured at definition
    time live on the function object -- ``__defaults__``, ``__closure__`` --
    and are data the body reads, so two bindings differing only in those are
    one function here.
    """

    return _code_digest(function.__code__).hex()


class ObservedFunction(BaseModel):
    """One public function as the live namespace shows it this Step."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    public_path: str
    signature: str
    documentation_summary: str
    body_fingerprint: str
    is_coroutine: bool


class StampedFunction(ObservedFunction):
    """One observed function with the Steps that created and last changed it.

    ``body_fingerprint`` is the comparison this stamping runs on and is never
    published: ``AgentDataPlaneFunction`` is what the Agent's ``[Functions]``
    section and the Dashboard read, and neither renders a hash.
    """

    created_step_id: StepId
    last_modified_step_id: StepId

    @classmethod
    def of(
        cls,
        observed: ObservedFunction,
        *,
        created_step_id: StepId,
        last_modified_step_id: StepId,
    ) -> StampedFunction:
        return cls(
            public_path=observed.public_path,
            signature=observed.signature,
            documentation_summary=observed.documentation_summary,
            body_fingerprint=observed.body_fingerprint,
            is_coroutine=observed.is_coroutine,
            created_step_id=created_step_id,
            last_modified_step_id=last_modified_step_id,
        )

    def agent_function(self) -> AgentDataPlaneFunction:
        return AgentDataPlaneFunction(
            public_path=self.public_path,
            signature=self.signature,
            documentation_summary=self.documentation_summary,
            is_coroutine=self.is_coroutine,
            created_step_id=self.created_step_id,
            last_modified_step_id=self.last_modified_step_id,
        )


def stamp_function_provenance(
    *,
    previous: tuple[StampedFunction, ...],
    observed: tuple[ObservedFunction, ...],
    step_id: StepId | None,
    writers: Mapping[str, StepId] | None = None,
) -> tuple[StampedFunction, ...]:
    """Stamp created/last-modified Step onto each observed function.

    ``observed`` is the current namespace snapshot. ``previous`` is the
    immediately preceding observation -- comparison is against that single prior
    snapshot only, not accumulated history: a function absent from ``previous``
    is stamped as newly introduced even if a same-named function existed several
    Steps ago and was removed in between.

    ``last_modified_step_id`` advances when the body fingerprint differs, so a
    rewritten body advances it under an unchanged signature, while an edit that
    changes only where the body sits -- a comment, a blank line -- does not.

    A recorded name writer is the execution that assigned the function. A
    native CodeRun may still be running when a sibling's settlement observes
    that assignment, so the observer's identity cannot replace its writer.
    """

    previous_by_path = {function.public_path: function for function in previous}
    stamped: list[StampedFunction] = []
    for function in observed:
        prior = previous_by_path.get(function.public_path)
        if prior is not None and prior.body_fingerprint == function.body_fingerprint:
            stamped.append(
                StampedFunction.of(
                    function,
                    created_step_id=prior.created_step_id,
                    last_modified_step_id=prior.last_modified_step_id,
                )
            )
            continue
        writer = (
            step_id if writers is None else writers.get(function.public_path, step_id)
        )
        if writer is None:
            raise ValueError(
                "stamp_function_provenance: a new or changed function "
                f"requires an active step_id; public_path={function.public_path!r}"
            )
        stamped.append(
            StampedFunction.of(
                function,
                created_step_id=(
                    prior.created_step_id if prior is not None else writer
                ),
                last_modified_step_id=writer,
            )
        )
    return tuple(stamped)


__all__ = [
    "ObservedFunction",
    "StampedFunction",
    "ToolMaps",
    "function_body_fingerprint",
    "stamp_function_provenance",
    "sync_fn_registrations",
]
