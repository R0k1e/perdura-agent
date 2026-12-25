"""Bounded physical records for Context local policy, disablements, reclaim and
workspace grants."""

from __future__ import annotations

from perdura.abi.execution.sandbox_policy import AlwaysAllowEntry
from perdura.abi.execution.source_version import SourceVersion
from perdura.kernel.context.code_run_state import CodeRunId
from perdura.primitive.identities import (
    OccurredAt,
    OperationId,
    PluginName,
    SecretName,
)
from pydantic import BaseModel, ConfigDict, Field, model_validator


class ContextPluginDisabled(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    name: PluginName


class ContextSecretDisabled(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    name: SecretName


class ContextReclaimArchive(BaseModel):
    """The automatic reclaim of this close cascade has archived its Context.

    Present only while ``ContextState.reclaimed_close_archived`` is true.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")


class ContextWorkspaceGrants(BaseModel):
    """The sandbox leavings a person granted this Context for the workspace.

    Present only while the Context holds at least one workspace grant.
    ``granted_at`` holds when each corresponding entry was given, or is empty
    when that time was not recorded.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")
    entries: tuple[AlwaysAllowEntry, ...] = Field(min_length=1)
    granted_at: tuple[OccurredAt | None, ...] = ()

    @model_validator(mode="after")
    def _align_granted_at(self) -> ContextWorkspaceGrants:
        if self.granted_at and len(self.granted_at) != len(self.entries):
            raise ValueError("Workspace grant timestamps must align with entries")
        return self

    def items(self) -> tuple[tuple[AlwaysAllowEntry, OccurredAt | None], ...]:
        if not self.granted_at:
            return tuple((entry, None) for entry in self.entries)
        return tuple(zip(self.entries, self.granted_at, strict=True))


class SourceReaders(BaseModel):
    """The Operations whose recorded reads of one external source count now."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    source: str = Field(min_length=1)
    read_by: OperationId
    # The last download that wrote or fetched it, which names where it came from.
    downloaded_by: OperationId | None = None


class SourceVersionReader(BaseModel):
    """The CodeRun that settled last of those that read one version of a source."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    source: str = Field(min_length=1)
    version: SourceVersion
    code_run_id: CodeRunId
