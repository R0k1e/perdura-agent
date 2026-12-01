"""Dashboard invalidations are query-family signals, never domain history."""

from enum import StrEnum

from perdura.contracts.messaging.cursor import MessageLogCursor
from perdura.primitive.identities import ContextId, RunId, StepId
from pydantic import BaseModel, ConfigDict, Field


class DashboardQueryFamily(StrEnum):
    CONTEXTS = "contexts"
    CONTEXT_DETAIL = "context_detail"
    RUNS = "runs"
    RUN_DETAIL = "run_detail"
    STEPS = "steps"
    CONVERSATION = "conversation"
    ATTENTION = "attention"
    RESULTS = "results"
    PROGRESS = "progress"
    APPLICATIONS = "applications"
    FILES = "files"
    SETTINGS = "settings"
    PLUGINS = "plugins"
    MEMORY = "memory"
    BACKEND = "backend"


class DashboardProjectionEventKind(StrEnum):
    FULL_REFRESH = "full_refresh"
    CHANGED = "changed"
    KEEPALIVE = "keepalive"


class DashboardProjectionEvent(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    kind: DashboardProjectionEventKind
    context_id: ContextId | None = Field(
        default=None,
        description=(
            "The Context this change belongs to. A change without it concerns "
            "no single Context: Host administration, or every Context-owned read."
        ),
    )
    run_id: RunId | None = None
    step_id: StepId | None = None
    families: tuple[DashboardQueryFamily, ...] = Field(
        description="The query families this event can change."
    )
    cursor: MessageLogCursor | None = None
