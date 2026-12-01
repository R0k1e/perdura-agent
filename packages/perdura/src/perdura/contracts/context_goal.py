"""Plane-independent observations of one Context function outcome."""

from enum import StrEnum

from perdura.abi.context import ContextGoalStatus
from perdura.abi.json import JsonValue
from perdura.abi.plugin.provider_usage import UsageMetrics
from perdura.primitive.identities import ContextId
from pydantic import BaseModel, ConfigDict


class ContextGoalErrorCode(StrEnum):
    RUN_FAILURE = "run_failure"
    INFRA_FAILURE = "infra_failure"
    LIMIT_KILLED = "limit_killed"


class ContextGoalError(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    code: ContextGoalErrorCode
    message: str
    provider_category: str | None = None
    provider_code: str | None = None
    cause_type: str | None = None


class ContextGoalResultView(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    context_id: ContextId
    status: ContextGoalStatus
    output: JsonValue = None
    error: ContextGoalError | None = None
    usage: UsageMetrics
