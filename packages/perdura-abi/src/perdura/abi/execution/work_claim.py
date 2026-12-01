"""What a WorkItem's ``done_when`` clauses are, and what makes them acceptable.

A WorkItem's completion criterion is a list of natural-language Claims the
Agent states and never executes. Completing a WorkItem is a plain state
transition that runs no model judgement and means every clause
is now true. Nothing evaluates the strings. This module owns the whole live
contract -- what the list is, what makes one acceptable at the declaration
sites ``DoneWhenDeclaration`` names, and how a historically stored string or
retired mapping decodes.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from perdura.abi.execution.done_when import DoneWhenDeclaration

# A clause is prose, not a program, but a full paragraph of natural language
# earns the same headroom the retired check script had
# (MAX_CONDITION_UTF8_BYTES in done_when.py bounds a different thing, a CEL
# wait condition, and is deliberately smaller).
MAX_CLAIM_UTF8_BYTES = 16384

# Related results share one WorkItem. Sixteen independent clauses is already
# a split that should have been more WorkItems; keep the bound next to the
# per-string ceiling rather than invent a second policy surface.
MAX_CLAIM_CLAUSES = 1


class ClaimValidationError(ValueError):
    """A declared ``done_when`` list is not acceptable prose.

    Replaces ``DoneWhenValidationError`` (perdura.abi.execution.done_when),
    which validated a check script's Python syntax; a claim has no syntax to
    validate, only shape (a list of non-blank, size-bounded strings).
    """

    def __init__(
        self,
        *,
        detail: str,
        claim: str,
        declared_by: DoneWhenDeclaration | None = None,
    ) -> None:
        self.detail = detail
        self.claim = claim
        self.declared_by = declared_by
        prefix = (
            "done_when claim rejected"
            if declared_by is None
            else (f"{declared_by.value} rejected this done_when claim")
        )
        super().__init__(f"{prefix}: {detail}; claim={claim!r}")

    @property
    def agent_sentence(self) -> str:
        return f"ValueError: {self.detail}."


def require_declared_claim(
    value: object,
    *,
    declared_by: DoneWhenDeclaration,
) -> tuple[str, ...]:
    """Validate a live create/revise ``done_when`` list. Never returns absent."""

    return _require_declared_list(value, declared_by=declared_by)


def validate_claim(
    value: object,
    *,
    declared_by: DoneWhenDeclaration | None = None,
) -> tuple[str, ...] | None:
    """Normalize current natural-language ``done_when`` clauses.

    A live declaration (``declared_by`` is ``WORK_CREATE`` or ``WORK_UPDATE``)
    is one natural-language sentence, or a list whose only element is that
    sentence. The sentence is prose the agent writes fresh, never Python
    source and never executed: the only per-clause validation is non-blank
    after stripping and a UTF-8 byte-size ceiling. A list is still bounded
    by ``MAX_CLAIM_CLAUSES``. Omitted, ``None``, an empty list, an empty
    string, and a mapping are refused.

    Persisted claims accept the same natural-language string/list values and
    an absent optional claim. Objects are refused without interpreting old
    expression or script encodings.

    ``declared_by`` names the agent-visible operation that produced this
    value, for the raised error's message alone -- ``work.create`` and
    ``WorkItemHandle.revise`` pass it; a decode-time field validator
    reading arbitrary persisted state passes nothing.
    """

    if declared_by is not None:
        return _require_declared_list(value, declared_by=declared_by)
    return _decode_claim_list(value, declared_by=None)


def claim_clauses(value: object) -> tuple[str, ...]:
    """Decode a view or handle payload into clauses, using empty for absent."""

    decoded = validate_claim(value)
    return decoded if decoded is not None else ()


def _require_declared_list(
    value: object,
    *,
    declared_by: DoneWhenDeclaration,
) -> tuple[str, ...]:
    if isinstance(value, Mapping):
        raise ClaimValidationError(
            detail=(
                "done_when is one sentence (str) or a list holding one sentence; got a dict"
            ),
            claim=str(dict(value)),
            declared_by=declared_by,
        )
    if value is None:
        raise ClaimValidationError(
            detail="done_when is required and must be a non-empty sentence",
            claim="",
            declared_by=declared_by,
        )
    if isinstance(value, str):
        claim = value.strip()
        if not claim:
            raise ClaimValidationError(
                detail="done_when is required and must be a non-empty sentence",
                claim=value,
                declared_by=declared_by,
            )
        return (_bounded_clause(claim, declared_by=declared_by),)
    if not isinstance(value, list | tuple):
        raise ClaimValidationError(
            detail="done_when must be a list of natural-language strings",
            claim=str(value),
            declared_by=declared_by,
        )
    return _clauses_from_sequence(
        value,
        declared_by=declared_by,
        allow_empty=False,
    )


def _decode_claim_list(
    value: object,
    *,
    declared_by: DoneWhenDeclaration | None,
) -> tuple[str, ...] | None:
    if isinstance(value, Mapping):
        raise ClaimValidationError(
            detail="done_when must be natural-language clauses, not an object",
            claim=str(dict(value)),
            declared_by=declared_by,
        )
    if value is None:
        return None
    if isinstance(value, str):
        claim = value.strip()
        if not claim:
            return None
        return (_bounded_clause(claim, declared_by=declared_by),)
    if isinstance(value, list | tuple):
        if not value:
            return None
        return _clauses_from_sequence(
            value,
            declared_by=declared_by,
            allow_empty=True,
        )
    raise ClaimValidationError(
        detail="done_when must be a list of natural-language strings",
        claim=str(value),
        declared_by=declared_by,
    )


def _clauses_from_sequence(
    value: Sequence[object],
    *,
    declared_by: DoneWhenDeclaration | None,
    allow_empty: bool,
) -> tuple[str, ...]:
    if len(value) > MAX_CLAIM_CLAUSES:
        raise ClaimValidationError(
            detail=(
                f"done_when exceeds the maximum number of clauses; "
                f"count={len(value)} maximum={MAX_CLAIM_CLAUSES}"
            ),
            claim=str(list(value)),
            declared_by=declared_by,
        )
    clauses: list[str] = []
    for item in value:
        if not isinstance(item, str):
            raise ClaimValidationError(
                detail="each done_when clause must be a natural-language string",
                claim=str(item),
                declared_by=declared_by,
            )
        claim = item.strip()
        if not claim:
            raise ClaimValidationError(
                detail="each done_when clause must be a non-blank string",
                claim=item,
                declared_by=declared_by,
            )
        clauses.append(_bounded_clause(claim, declared_by=declared_by))
    if not clauses:
        if allow_empty:
            return ()
        raise ClaimValidationError(
            detail="done_when must contain at least one non-blank string",
            claim="[]",
            declared_by=declared_by,
        )
    return tuple(clauses)


def _bounded_clause(
    claim: str,
    *,
    declared_by: DoneWhenDeclaration | None,
) -> str:
    byte_count = len(claim.encode("utf-8"))
    if byte_count > MAX_CLAIM_UTF8_BYTES:
        raise ClaimValidationError(
            detail=(
                f"claim exceeds the maximum size; utf8_bytes={byte_count} "
                f"maximum={MAX_CLAIM_UTF8_BYTES}"
            ),
            claim=claim,
            declared_by=declared_by,
        )
    return claim


__all__ = [
    "MAX_CLAIM_CLAUSES",
    "MAX_CLAIM_UTF8_BYTES",
    "ClaimValidationError",
    "claim_clauses",
    "require_declared_claim",
    "validate_claim",
]
