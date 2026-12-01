"""Structured facts about why one Plugin package failed to load.

The loader records the phase it reached and the bounded exception summary so
every owner surface — kernel activation state and the dashboard binding view
alike — reports the same failure fact instead of restating it.
"""

from __future__ import annotations

from enum import StrEnum, unique

from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from pydantic import BaseModel, ConfigDict, field_validator, model_validator


@unique
class PluginActivationLoadPhase(StrEnum):
    PACKAGE = "package"
    ENTRYPOINT = "entrypoint"
    CONTRIBUTIONS = "contributions"
    CALLBACKS = "callbacks"
    ARTIFACTS = "artifacts"


class PluginActivationDiagnostic(BaseModel):
    """One recorded activation failure (MBX-011).

    ``developer`` is the developer-log sentence, free to carry a phase and an
    exception type. ``agent_sentence`` is the one plain sentence an
    Agent-visible projection reads -- no exception repr, no phase name, no
    internal identifier -- stated by the producer.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    phase: PluginActivationLoadPhase
    exception_type: str
    developer: DeveloperDiagnostic
    agent_sentence: str

    @field_validator("exception_type", "agent_sentence")
    @classmethod
    def _require_non_empty_bounded_text(cls, value: str) -> str:
        return _bounded(value)

    @model_validator(mode="after")
    def _bound_the_developer_text(self) -> PluginActivationDiagnostic:
        _bounded(self.developer.summary)
        return self


def _bounded(value: str) -> str:
    normalized = value.strip()
    if not normalized:
        raise ValueError("Plugin activation diagnostic text must be non-empty")
    if len(normalized) > 1024:
        raise ValueError(
            "Plugin activation diagnostic text must contain at most 1024 characters"
        )
    return normalized


__all__ = [
    "PluginActivationDiagnostic",
    "PluginActivationLoadPhase",
]
