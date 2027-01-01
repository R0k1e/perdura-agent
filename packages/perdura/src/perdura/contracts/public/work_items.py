"""Public delegation of one task to a Context, and the read of its result.

JSON fields use Pydantic's ``JsonValue`` so that request and response share
the one ``JsonValue`` schema component the generated clients map.
"""

from perdura.primitive.identities import ContextId, WorkItemId
from pydantic import BaseModel, ConfigDict, Field, JsonValue


class WorkItemDelegateRequest(BaseModel):
    """One task for a Context: the message it receives and the WorkItem it owns.

    ``returns`` is a JSON Schema the result must match when the Context
    completes the WorkItem; ``inputs`` is a JSON object handed over with it.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    task: str = Field(min_length=1, max_length=4000)
    done_when: tuple[str, ...] | None = None
    returns: dict[str, JsonValue] | None = None
    inputs: dict[str, JsonValue] | None = None


class WorkItemDelegated(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    context_id: ContextId
    work_item_id: WorkItemId


class WorkItemResultView(BaseModel):
    """Where one delegated WorkItem stands, and how it ended once it has.

    ``outcome`` is ``completed``, ``failed`` or ``abandoned`` once the WorkItem
    ended, and absent while it is open. ``result`` is the value the Context
    returned; ``note`` is its account of a failed or abandoned item; ``files``
    names the files it delivered.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    context_id: ContextId
    work_item_id: WorkItemId
    task: str
    phase: str
    outcome: str | None = None
    result: JsonValue = None
    note: str | None = None
    progress: str | None = None
    files: tuple[str, ...] = ()


__all__ = ["WorkItemDelegateRequest", "WorkItemDelegated", "WorkItemResultView"]
