"""Pure data-plane paths and acquired Host runtime bindings.

Admission stores package-relative paths or provider references. Host resolution
binds those declarations to a runtime provider scoped to its owning Context.
"""

from __future__ import annotations

from enum import StrEnum
from pathlib import PurePosixPath
from typing import Literal, Protocol

from perdura.primitive.identities import ContextId, RunId
from pydantic import BaseModel, ConfigDict, Field, field_validator

HOST_DATA_PLANE_OWNER = "perdura.host"
"""The owner a host-declared contribution is attributed to.

AGENTS.md and the Memory index are declared by the host under this owner and
render through the same loop, in the same order, as a third-party declaration.
"""


class DataPlaneContentRoot(StrEnum):
    """The roots a declared path may be resolved against.

    Both are inside the Job. A declaration names a root rather than an absolute
    location so a path can never address anything the Job does not own.
    """

    CONTEXT_SHARED = "context_shared"
    RUN_WORKDIR = "run_workdir"


class DataPlaneContentPath(BaseModel):
    """One declared location, a file or a directory, inside one root."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    root: DataPlaneContentRoot
    relative_path: str = Field(min_length=1)

    @field_validator("relative_path")
    @classmethod
    def _require_contained(cls, value: str) -> str:
        candidate = PurePosixPath(value)
        if candidate.is_absolute():
            raise ValueError(
                "DataPlaneContentPath.relative_path must stay inside its root; "
                f"relative_path={value!r} is absolute"
            )
        if ".." in candidate.parts:
            raise ValueError(
                "DataPlaneContentPath.relative_path must stay inside its root; "
                f"relative_path={value!r} escapes it through '..'"
            )
        return value


class DataPlaneResidentContentRequest(BaseModel):
    """The Job and Task one resident-content provider is asked to answer for."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    context_id: ContextId
    run_id: RunId


class DataPlaneResidentContentProvider(Protocol):
    """Produce one declaration's resident text for one Step assembly.

    Returning ``None`` renders no section, which is what an undeclared surface
    already does.
    """

    async def __call__(
        self, request: DataPlaneResidentContentRequest
    ) -> str | None: ...


class DataPlaneSourceKind(StrEnum):
    """How one declaration's resident content is obtained at assembly time."""

    PATHS = "paths"
    PROVIDER = "provider"


class DataPlanePathsSource(BaseModel):
    """Locations the host reads at assembly time, in declared order."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal[DataPlaneSourceKind.PATHS] = DataPlaneSourceKind.PATHS
    paths: tuple[DataPlaneContentPath, ...] = Field(min_length=1)


__all__ = [
    "HOST_DATA_PLANE_OWNER",
    "DataPlaneContentPath",
    "DataPlaneContentRoot",
    "DataPlanePathsSource",
    "DataPlaneResidentContentProvider",
    "DataPlaneResidentContentRequest",
    "DataPlaneSourceKind",
]
