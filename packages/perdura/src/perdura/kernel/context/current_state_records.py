"""Bounded physical records for Context local policy, disablements, reclaim and
workspace grants."""

from __future__ import annotations

from perdura.abi.execution.sandbox_policy import AlwaysAllowEntry
from perdura.abi.execution.source_version import SourceVersion
from perdura.kernel.context.code_run_state import CodeRunId
from perdura.primitive.identities import OperationId, PluginName, SecretName
from pydantic import BaseModel, ConfigDict, Field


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

    Present only while ``ContextState.workspace_grants`` is not empty.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")
    entries: tuple[AlwaysAllowEntry, ...] = Field(min_length=1)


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
