"""Operator creation declarations retained by recoverable Context provisioning."""

from __future__ import annotations

from enum import StrEnum
from pathlib import Path

from perdura.abi.execution.interaction_mode import RunInteractionMode
from perdura.abi.execution.process_boundary import SandboxMode
from perdura.abi.execution.python_value import PythonValueRef
from perdura.abi.execution.sandbox_policy import ApprovalPolicy
from perdura.abi.json import JsonObject
from perdura.abi.plugin.runtime_settings import MCPServerConfig
from perdura.abi.tool.availability import AgentRole
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import (
    CapabilityToken,
    ModelId,
    OccurredAt,
    PrincipalId,
    SecretRevision,
)
from pydantic import BaseModel, ConfigDict, Field, field_validator


class InitialMessageRole(StrEnum):
    USER = "user"


class InitialChannelHistoryRole(StrEnum):
    USER = "user"
    ASSISTANT = "assistant"


class InitialChannelHistoryMessage(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    role: InitialChannelHistoryRole
    content: str = Field(min_length=1)


class InitialUserMessage(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    role: InitialMessageRole = InitialMessageRole.USER
    content: str


class ContextCreationDeclarations(BaseModel):
    """Declarations installed before an operator Context becomes actionable.

    ``sandbox`` and ``approval`` apply only to this run. Absent, the instance
    setting stands. They are not a workspace override, and a permission-rule
    draft is not a creation declaration.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")
    layer: AgentRole = Field(
        default=AgentRole.WORKSPACE, exclude_if=lambda role: role is AgentRole.WORKSPACE
    )
    name: str | None = None
    sandbox: SandboxMode | None = None
    approval: ApprovalPolicy | None = None
    interaction_mode: RunInteractionMode = RunInteractionMode.INTERACTIVE
    model_id: ModelId
    mcp_servers: tuple[MCPServerConfig, ...]
    user_timezone: str | None = None
    initial_messages: tuple[InitialUserMessage, ...] = ()
    initial_channel_history: tuple[InitialChannelHistoryMessage, ...] = ()
    plugins: tuple[Path, ...] = ()
    mcp_eager_activation: bool = False
    skill_eager_activation: tuple[str, ...] = ()

    @field_validator("layer")
    @classmethod
    def _operator_layer(cls, value: AgentRole) -> AgentRole:
        if value is AgentRole.PERSONAL:
            raise ValueError("Personal already belongs to the Instance")
        return value

    @field_validator("model_id")
    @classmethod
    def _require_model_id(cls, value: ModelId) -> ModelId:
        normalized = value.strip()
        if not normalized:
            raise ValueError("Context creation model_id must be non-blank")
        return ModelId(normalized)

    @field_validator("name", "user_timezone")
    @classmethod
    def _normalize_optional_text(cls, value: str | None) -> str | None:
        if value is None:
            return None
        normalized = value.strip()
        if not normalized:
            raise ValueError("Context creation optional text fields must be non-blank")
        return normalized

    @field_validator("plugins")
    @classmethod
    def _require_absolute_plugin_sources(
        cls, value: tuple[Path, ...]
    ) -> tuple[Path, ...]:
        for source in value:
            if not source.is_absolute():
                raise ValueError(
                    "Context creation plugins require an absolute host source path"
                )
        return value


class ContextCreationIMProfile(BaseModel):
    """Provider-neutral profile configuration supplied when a Context is created."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    platform: str
    name: str = "main"
    fields: JsonObject

    @field_validator("platform", "name")
    @classmethod
    def _require_non_blank(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized:
            raise ValueError("Context profile identity fields must be non-blank")
        return normalized


class ContextCreationInput(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    declarations: ContextCreationDeclarations


class ContextCreationProfileReference(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    secret_name: str = Field(min_length=1)
    revision: SecretRevision


class ContextCreationPreparation(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    input: PythonValueRef
    profile: ContextCreationProfileReference | None = None
    principal_id: PrincipalId
    capabilities: tuple[CapabilityToken, ...]
    source_plane: str = Field(min_length=1)
    idempotency_key: IdempotencyKey
    created_at: OccurredAt
