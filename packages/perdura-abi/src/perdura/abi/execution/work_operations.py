"""Closed requests for Context-owned Work operations."""

from typing import Literal

from perdura.abi.execution.done_when import CelCondition
from perdura.abi.execution.run_owned_operations import (
    WorkCancellationOutcome,
    WorkOperation,
    WorkWaitKind,
)
from perdura.abi.json import JsonObject
from perdura.abi.plugin.events import SubscriptionId
from perdura.primitive.identities import ContextId, MessageId, OperationId, WorkItemId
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


class WorkCompleteRequest(WorkItemRequest):
    files: tuple[str, ...] = ()
    title: str | None = None


class WorkCancelRequest(WorkItemRequest):
    result: WorkCancellationOutcome = WorkCancellationOutcome.ABANDONED
    note: str | None = None


class WorkMessageMatchRequest(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    reply_to: MessageId | None = None
    cel_condition: CelCondition | None = None


class WorkMessageWaitRequest(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal[WorkWaitKind.MESSAGE] = WorkWaitKind.MESSAGE
    matches: tuple[WorkMessageMatchRequest, ...] = Field(min_length=1)


class WorkRegisterWaitRequest(WorkItemRequest):
    wait: WorkMessageWaitRequest | None = None
    awaited_operation_ids: tuple[OperationId, ...] | None = None
    awaited_subscription_ids: tuple[SubscriptionId, ...] | None = None
    deadline_at: float | None = None
    timeout_seconds: float | None = None


type WorkOperationRequest = (
    WorkCreateRequest
    | WorkListRequest
    | WorkItemRequest
    | WorkUpdateRequest
    | WorkCompleteRequest
    | WorkCancelRequest
    | WorkRegisterWaitRequest
)

_REQUEST_TYPES: dict[WorkOperation, type[WorkRequest]] = {
    WorkOperation.CREATE: WorkCreateRequest,
    WorkOperation.LIST: WorkListRequest,
    WorkOperation.START: WorkItemRequest,
    WorkOperation.UPDATE: WorkUpdateRequest,
    WorkOperation.COMPLETE: WorkCompleteRequest,
    WorkOperation.CANCEL: WorkCancelRequest,
    WorkOperation.REGISTER_WAIT: WorkRegisterWaitRequest,
    WorkOperation.WITHDRAW_WAIT: WorkItemRequest,
    WorkOperation.VIEW: WorkItemRequest,
}


def parse_work_request(operation: WorkOperation, arguments: JsonObject) -> WorkRequest:
    return _REQUEST_TYPES[operation].model_validate(arguments)


def require_work_request(operation: WorkOperation, request: WorkRequest) -> None:
    if type(request) is not _REQUEST_TYPES[operation]:
        raise ValueError("Work operation does not match its typed request")
