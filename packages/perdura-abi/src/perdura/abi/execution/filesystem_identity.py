"""Stable identity of an actual Host path or a Task-private logical path."""

from enum import StrEnum
from pathlib import PurePosixPath
from typing import Self

from perdura.primitive.identities import ContextId, InstanceId
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class FilesystemNamespace(StrEnum):
    HOST = "host"
    TASK = "task"


class FilesystemIdentity(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    instance_id: InstanceId
    namespace: FilesystemNamespace
    owner_context_id: ContextId | None
    path: str = Field(min_length=1)

    @field_validator("path")
    @classmethod
    def _absolute_path(cls, value: str) -> str:
        path = PurePosixPath(value)
        if not path.is_absolute():
            raise ValueError("Filesystem identity requires an absolute logical path")
        if (
            "\x00" in value
            or ".." in path.parts
            or value.startswith("//")
            or str(path) != value
        ):
            raise ValueError(
                "Filesystem identity requires a canonical logical spelling"
            )
        return value

    @model_validator(mode="after")
    def _namespace_owner(self) -> Self:
        if (self.namespace is FilesystemNamespace.TASK) != (
            self.owner_context_id is not None
        ):
            raise ValueError(
                "Only a Task filesystem identity has its actual Context owner"
            )
        return self
