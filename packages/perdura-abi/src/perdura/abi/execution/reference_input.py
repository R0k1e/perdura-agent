"""Exact export evidence delivered to one Step through existing file inputs."""

from enum import StrEnum, unique
from pathlib import PurePosixPath
from typing import Annotated, Literal

from perdura.primitive.identities import ContextId, ExportId, MessageId, ResourceId
from pydantic import BaseModel, ConfigDict, Field, field_validator

REFERENCE_INPUTS_DIRECTORY = "reference-inputs"


@unique
class ReferenceInputKind(StrEnum):
    AVAILABLE = "available"
    ACCESS_DENIED = "access_denied"
    UNAVAILABLE = "unavailable"


class StepReferenceAvailable(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    kind: Literal[ReferenceInputKind.AVAILABLE] = ReferenceInputKind.AVAILABLE
    reference_id: MessageId
    source_context_id: ContextId
    export_id: ExportId
    version: MessageId
    resource_id: ResourceId
    content_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    label: str = Field(min_length=1)
    relative_path: str = Field(min_length=1)

    @field_validator("relative_path")
    @classmethod
    def _confined_relative_path(cls, value: str) -> str:
        path = PurePosixPath(value)
        if (
            path.is_absolute()
            or "\\" in value
            or any(part in {".", ".."} for part in path.parts)
        ):
            raise ValueError("Step reference input requires a confined relative path")
        if not path.parts or path.parts[0] != REFERENCE_INPUTS_DIRECTORY:
            raise ValueError("Step reference input belongs to its reserved input root")
        return value


class StepReferenceUnavailable(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    kind: Literal[ReferenceInputKind.ACCESS_DENIED, ReferenceInputKind.UNAVAILABLE]
    reference_id: MessageId
    source_context_id: ContextId
    export_id: ExportId
    label: str = Field(min_length=1)


StepReferenceInput = Annotated[
    StepReferenceAvailable | StepReferenceUnavailable, Field(discriminator="kind")
]
