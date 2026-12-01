"""The developer text an error carries beside the sentence its Agent reads.

Every Agent-visible error states two things for two readers. The Agent reads
the error's ``agent_sentence``, written in the Agent's own terms where the
error is built. Logs, the Dashboard and operators read this diagnostic: the
summary that locates the failure in the runtime, which may name a module, a
model, an identifier or an exception's own text.

The two are separate types so that "the Agent never reads developer text" is
checkable: the prompt-assembly modules import nothing from here and read no
``.developer`` attribute (the ``agent-text-reads-no-developer-diagnostic``
architecture rule).
"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field, field_validator


class DeveloperDiagnostic(BaseModel):
    """What a failure states to developers and operators, never to its Agent."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    summary: str = Field(min_length=1)

    @field_validator("summary")
    @classmethod
    def _normalize_summary(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized:
            raise ValueError("DeveloperDiagnostic.summary: expected non-empty text")
        return normalized


__all__ = ["DeveloperDiagnostic"]
