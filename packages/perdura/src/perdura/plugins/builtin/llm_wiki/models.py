"""Ranking configuration and the search-hit shape of the LLM-Wiki memory surface."""

from __future__ import annotations

from perdura.primitive.identities import ContextId
from pydantic import BaseModel, ConfigDict, Field


class WikiFieldWeights(BaseModel):
    """How much a term matched in each record field contributes to relevance.

    Every weight stays within `[0.0, 1.0]` so that a record matching every
    query term in its highest-weighted field scores exactly `1.0` and no
    record can score outside the relevance scale the memory contract defines.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    title: float = Field(default=1.0, ge=0.0, le=1.0)
    tags: float = Field(default=0.8, ge=0.0, le=1.0)
    path: float = Field(default=0.7, ge=0.0, le=1.0)
    description: float = Field(default=0.7, ge=0.0, le=1.0)
    body: float = Field(default=0.5, ge=0.0, le=1.0)
    type: float = Field(default=0.2, ge=0.0, le=1.0)
    resource: float = Field(default=0.2, ge=0.0, le=1.0)


READ_CORE_MEMBERS = ("path", "type", "title", "description", "content")
"""The members every `wiki.read` value states, whatever the document sets."""


class WikiSearchHit(BaseModel):
    """One `wiki.search` hit as it crosses from the kernel to the sandbox.

    `path` is the document's name inside its store, ending in `.md`.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    path: str = Field(min_length=1)
    context_id: ContextId
    title: str
    excerpt: str


__all__ = ["READ_CORE_MEMBERS", "WikiFieldWeights", "WikiSearchHit"]
