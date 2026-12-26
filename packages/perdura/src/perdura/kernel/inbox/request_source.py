"""Which request the work of an input goes on from, as the input states it.

The Inference that answers an input has the permissions of that request, so an
input cannot be recorded without it.
"""

from __future__ import annotations

from abc import abstractmethod
from enum import StrEnum
from typing import Self

from pydantic import BaseModel, ConfigDict, Field, model_validator


class RequestSourceKind(StrEnum):
    """What the key of a source names; the last two name nothing."""

    MESSAGE = "message"
    CODE_RUN = "code_run"
    CALL = "call"
    INFERENCE = "inference"
    # A Run of a release that worked in Runs.
    RUN = "run"
    SUBSCRIPTION = "subscription"
    WORK_ITEM = "work_item"
    DELEGATION = "delegation"
    LOST_INPUT = "lost_input"
    # The input starts a request of its own.
    OWN = "own"
    # The input concerns no single request.
    SHARED = "shared"


_WITHOUT_KEY = (RequestSourceKind.OWN, RequestSourceKind.SHARED)


class RequestSource(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: RequestSourceKind
    key: str = Field(default="", exclude_if=lambda value: not value)

    @model_validator(mode="after")
    def _named(self) -> Self:
        if bool(self.key) == (self.kind in _WITHOUT_KEY):
            raise ValueError(
                f"A source names what it is of; kind={self.kind} key={self.key!r}"
            )
        return self


class InputFact(BaseModel):
    """A fact that can be an input of the Agent."""

    @property
    @abstractmethod
    def goes_on_from(self) -> RequestSource:
        """The request whose work this input goes on with."""


__all__ = ["InputFact", "RequestSource", "RequestSourceKind"]
