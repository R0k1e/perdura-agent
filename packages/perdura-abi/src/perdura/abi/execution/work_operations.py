"""Closed requests for Context-owned Work operations."""

from perdura.abi.execution.run_owned_operations import (
    WorkCancellationOutcome,
    WorkOperation,
)
from perdura.abi.json import JsonObject
from perdura.primitive.identities import ContextId, MessageId, WorkItemId
from pydantic import BaseModel, ConfigDict, Field


class WorkRequest(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    context_id: ContextId | None = None


class WorkCreateRequest(WorkRequest):
    goal: str = Field(min_length=1)
    done_when: tuple[str, ...] | None = None
    initial_refs: tuple[MessageId, ...]


class WorkListRequest(WorkRequest):
    phase: str = ""
    include_terminal: bool = False


class WorkItemRequest(WorkRequest):
    work_item_id: WorkItemId


class WorkUpdateRequest(WorkItemRequest):
    goal: str | None = None
    done_when: tuple[str, ...] | None = None
    # Only code declares a wait or a progress line.
    waiting_for: str | None = Field(default=None, min_length=1)
    progress: str | None = Field(default=None, max_length=400)


class WorkCompleteRequest(WorkItemRequest):
    files: tuple[str, ...] = ()
    title: str | None = None
    # Only code returns a value: {"value": ...}.
    result: JsonObject | None = None


class WorkCancelRequest(WorkItemRequest):
    result: WorkCancellationOutcome = WorkCancellationOutcome.ABANDONED
    note: str | None = None


type WorkOperationRequest = (
    WorkCreateRequest
    | WorkListRequest
    | WorkItemRequest
    | WorkUpdateRequest
    | WorkCompleteRequest
    | WorkCancelRequest
)

_REQUEST_TYPES: dict[WorkOperation, type[WorkRequest]] = {
    WorkOperation.CREATE: WorkCreateRequest,
    WorkOperation.LIST: WorkListRequest,
    WorkOperation.START: WorkItemRequest,
    WorkOperation.UPDATE: WorkUpdateRequest,
    WorkOperation.COMPLETE: WorkCompleteRequest,
    WorkOperation.CANCEL: WorkCancelRequest,
    WorkOperation.VIEW: WorkItemRequest,
}


def parse_work_request(operation: WorkOperation, arguments: JsonObject) -> WorkRequest:
    return _REQUEST_TYPES[operation].model_validate(arguments)


def require_work_request(operation: WorkOperation, request: WorkRequest) -> None:
    if type(request) is not _REQUEST_TYPES[operation]:
        raise ValueError("Work operation does not match its typed request")
