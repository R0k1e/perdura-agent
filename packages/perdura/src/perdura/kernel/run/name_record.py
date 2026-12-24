"""The name recorded for a Run, which the Inference it became keeps."""

from __future__ import annotations

from typing import Self

from perdura.abi.execution.run_name import RUN_NAME_MAX_CHARS, RunNameSource
from perdura.abi.plugin.provider import UsageMetrics
from pydantic import BaseModel, ConfigDict, Field, model_validator


class RunNameRecord(BaseModel):
    """The name recorded for a Run, by whom, and what an automatic one cost.

    Display metadata only: no prompt section or Agent-facing read renders it.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str = Field(min_length=1, max_length=RUN_NAME_MAX_CHARS)
    source: RunNameSource
    # The model and usage of the one naming inference.
    model_id: str
    usage: UsageMetrics

    @model_validator(mode="after")
    def _require_source_facts(self) -> Self:
        if self.name != self.name.strip():
            raise ValueError("A Run name has no surrounding whitespace")
        return self


__all__ = ["RunNameRecord"]
