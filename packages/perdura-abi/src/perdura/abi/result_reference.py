"""An exact file-result version in its delivering Context."""

from perdura.abi.resource_attachment import SubmittedResource
from perdura.primitive.identities import ContextId, MessageId
from pydantic import BaseModel, ConfigDict, Field


class ResultVersionRef(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    context_id: ContextId
    result_id: MessageId
    version_id: MessageId
    version: int = Field(ge=1)
    name: str


class PublicationFile(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    path: str
    resource: SubmittedResource
