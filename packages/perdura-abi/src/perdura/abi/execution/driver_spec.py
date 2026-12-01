"""The sole LLM execution policy persisted with a Task."""

from __future__ import annotations

from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, ConfigDict


class DriverKind(StrEnum):
    LLM = "llm"


class LlmDriverSpec(BaseModel):
    """Drive the task with the normal LLM loop (the default)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal[DriverKind.LLM] = DriverKind.LLM
    model_id: str | None = None
    description: str


__all__ = [
    "DriverKind",
    "LlmDriverSpec",
]
