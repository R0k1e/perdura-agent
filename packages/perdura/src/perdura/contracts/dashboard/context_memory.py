"""Live memory belongs to the explicitly selected Context."""

from __future__ import annotations

from datetime import datetime

from perdura.abi.notice.agent_context import AgentDataPlaneSection
from perdura.abi.plugin.memory_records import MemoryRecord
from perdura.primitive.identities import ContextId
from pydantic import BaseModel, ConfigDict, model_validator


class DashboardContextMemoryView(BaseModel):
    """One explicitly selected Context store, read live with its Files root."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    context_id: ContextId
    memory_root: str | None
    available: bool
    section: AgentDataPlaneSection | None

    @model_validator(mode="after")
    def _validate_availability(self) -> DashboardContextMemoryView:
        if self.available and self.memory_root is None:
            raise ValueError("Available Context memory requires its Files root")
        if not self.available and (
            self.section is not None or self.memory_root is not None
        ):
            raise ValueError(
                "Unavailable Context memory carries no section or Files root"
            )
        return self


class DashboardContextMemoryConceptView(BaseModel):
    """One Context concept, as its document states it, and who last wrote it."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    context_id: ContextId
    path: str
    title: str
    description: str
    content: str
    tags: tuple[str, ...]
    markers: tuple[str, ...]
    generated_by: str | None
    generated_at: datetime | None

    @classmethod
    def from_record(
        cls, record: MemoryRecord, *, context_id: ContextId, markers: tuple[str, ...]
    ) -> DashboardContextMemoryConceptView:
        generated = record.generated
        return cls(
            context_id=context_id,
            path=record.path,
            title=record.title,
            description=record.description,
            content=record.content,
            tags=record.tags,
            markers=markers,
            generated_by=None if generated is None else generated.by,
            generated_at=None if generated is None else generated.at,
        )


__all__ = [
    "DashboardContextMemoryConceptView",
    "DashboardContextMemoryView",
]
