"""Canonical Public HTTP application problem contract."""

from enum import StrEnum, unique
from typing import Annotated, Literal

from perdura.primitive.identities import RequestId
from pydantic import BaseModel, ConfigDict, Field, model_serializer, model_validator


@unique
class RemoteProblemKind(StrEnum):
    VALIDATION = "validation"
    UNAUTHENTICATED = "unauthenticated"
    FORBIDDEN = "forbidden"
    NOT_FOUND = "not_found"
    CONTEXT_DELETED = "context_deleted"
    CONFLICT = "conflict"
    IDEMPOTENCY_CONFLICT = "idempotency_conflict"
    RATE_LIMITED = "rate_limited"
    UNAVAILABLE = "unavailable"
    TIMEOUT = "timeout"
    INTERNAL = "internal"


@unique
class RemoteProblemRefusal(StrEnum):
    APPLICATION = "application"
    APPLICATION_TEXT = "application_text"
    PLANE_SATURATION = "plane_saturation"
    REQUEST_VALIDATION = "request_validation"


@unique
class RemoteProblemBudget(StrEnum):
    WORK = "work"
    STREAM = "stream"


class PlaneSaturationDetail(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    refusal: Literal[RemoteProblemRefusal.PLANE_SATURATION]
    plane: str = Field(min_length=1)
    budget: RemoteProblemBudget
    limit: int = Field(ge=1)


class RequestValidationIssue(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    location: tuple[str | int, ...]
    category: str = Field(min_length=1)


class RequestValidationDetail(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    refusal: Literal[RemoteProblemRefusal.REQUEST_VALIDATION] = (
        RemoteProblemRefusal.REQUEST_VALIDATION
    )
    issues: tuple[RequestValidationIssue, ...]


# Application failures have historically carried either a short text detail or
# a small object whose keys belong to the application error that emitted it.
# The refusal discriminator is internal to the validated model; serializers
# remove it so existing application detail payloads do not gain a second
# envelope or a new wire key.
class ApplicationProblemDetail(BaseModel):
    model_config = ConfigDict(frozen=True, extra="allow")

    refusal: Literal[RemoteProblemRefusal.APPLICATION] = (
        RemoteProblemRefusal.APPLICATION
    )

    @model_serializer(mode="plain")
    def _serialize_wire_detail(self) -> dict[str, object]:
        return dict(self.__pydantic_extra__ or {})


class ApplicationProblemTextDetail(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    refusal: Literal[RemoteProblemRefusal.APPLICATION_TEXT] = (
        RemoteProblemRefusal.APPLICATION_TEXT
    )
    value: str

    @model_serializer(mode="plain")
    def _serialize_wire_detail(self) -> str:
        return self.value


RemoteProblemDetail = Annotated[
    PlaneSaturationDetail
    | RequestValidationDetail
    | ApplicationProblemDetail
    | ApplicationProblemTextDetail
    | None,
    Field(
        description="A discriminated transport refusal or application-owned detail.",
        discriminator="refusal",
    ),
]


class RemoteProblem(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    code: RemoteProblemKind
    message: str = Field(min_length=1)
    detail: RemoteProblemDetail = None
    request_id: RequestId

    @model_validator(mode="before")
    @classmethod
    def _tag_application_detail(cls, value: object) -> object:
        if not isinstance(value, dict):
            return value
        payload = dict(value)
        detail = payload.get("detail")
        if isinstance(detail, str):
            payload["detail"] = {
                "refusal": RemoteProblemRefusal.APPLICATION_TEXT,
                "value": detail,
            }
        elif isinstance(detail, dict) and "refusal" not in detail:
            payload["detail"] = {
                "refusal": RemoteProblemRefusal.APPLICATION,
                **detail,
            }
        return payload


class RemoteProblemEnvelope(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    detail: RemoteProblem


__all__ = [
    "ApplicationProblemDetail",
    "ApplicationProblemTextDetail",
    "PlaneSaturationDetail",
    "RemoteProblem",
    "RemoteProblemBudget",
    "RemoteProblemDetail",
    "RemoteProblemEnvelope",
    "RemoteProblemKind",
    "RemoteProblemRefusal",
    "RequestValidationDetail",
    "RequestValidationIssue",
]
