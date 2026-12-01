"""Agent-facing text that teaches another tool module than the one it documents.

A module's own docs are withdrawn with it. A passage elsewhere -- in another
module's docs, a Handle method, a Shape field, or the static definition --
that teaches a module names that module here, so wherever the module is
withdrawn the passage is dropped whole -- or replaced by the passage's stated
replacement, when the text would otherwise teach the opposite by silence --
and the text around it is left as it was written.
"""

from __future__ import annotations

from collections.abc import Iterable

from perdura.abi.tool.availability import AVAILABLE, AgentRole, CallableAvailability
from pydantic import BaseModel, ConfigDict, Field


class TaughtPassage(BaseModel):
    """One exact passage of Agent-facing text and the tool module it teaches.

    ``replacement`` is what stands in the passage's place where the module is
    withdrawn; empty drops the passage.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    module: str = Field(min_length=1)
    passage: str = Field(min_length=1)
    replacement: str = ""
    availability: CallableAvailability = AVAILABLE


class SkillTaughtPassages(BaseModel):
    """The passages of one declaring Plugin's Skill body that teach a module."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    skill: str = Field(min_length=1)
    passages: tuple[TaughtPassage, ...] = Field(min_length=1)


def without_withdrawn_passages(
    text: str,
    passages: Iterable[TaughtPassage],
    *,
    withdrawn_modules: frozenset[str],
    role: AgentRole | None = None,
) -> str:
    """``text`` without every passage whose module is withdrawn.

    A withdrawn passage that states a replacement is replaced by it.
    """

    kept = text
    for passage in passages:
        if passage.module in withdrawn_modules or (
            role is not None and not passage.availability.allows(role)
        ):
            kept = kept.replace(passage.passage, passage.replacement)
    return kept


def require_passages_occur(
    passages: Iterable[TaughtPassage],
    texts: Iterable[str],
    *,
    owner: str,
) -> None:
    """Refuse a declared passage that none of the owner's texts contains.

    A passage that no longer matches its text would silently stop being
    withdrawn, so a rewrite of the text must rewrite its declaration too.
    """

    corpus = tuple(texts)
    stale = [
        passage.passage
        for passage in passages
        if not any(passage.passage in text for text in corpus)
    ]
    if stale:
        raise ValueError(
            f"{owner}: a taught passage occurs in none of its texts; passages={stale!r}"
        )


__all__ = [
    "SkillTaughtPassages",
    "TaughtPassage",
    "require_passages_occur",
    "without_withdrawn_passages",
]
