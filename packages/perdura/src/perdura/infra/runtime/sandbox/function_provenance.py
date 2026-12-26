"""Function registration metadata and incremental namespace provenance."""

from __future__ import annotations

import types
from collections.abc import Mapping
from hashlib import blake2b
from typing import TYPE_CHECKING

from perdura.abi.notice.data_plane_observation import AgentDataPlaneFunction
from perdura.primitive.identities import StepId
from pydantic import BaseModel, ConfigDict

if TYPE_CHECKING:
    pass

_FINGERPRINT_DIGEST_SIZE = 16
_CODE_TAG = b"code"
_TUPLE_TAG = b"tuple"
_FROZENSET_TAG = b"frozenset"
_SCALAR_TAG = b"scalar"
_FIELD_SEPARATOR = b"\x00"
_GROUP_SEPARATOR = b"\x01"
_COUNT_WIDTH = 8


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
    "function_body_fingerprint",
    "stamp_function_provenance",
]
