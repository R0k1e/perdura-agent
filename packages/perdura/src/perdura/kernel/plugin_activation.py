"""Canonical Plugin activation value objects shared by owner aggregates."""

from __future__ import annotations

from enum import StrEnum, unique

from perdura.abi.plugin.activation_diagnostics import PluginActivationDiagnostic
from perdura.primitive.identities import MessageId
from pydantic import BaseModel, ConfigDict, field_validator


class PluginActivationTarget(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    binding_message_id: MessageId
    configuration_message_ids: tuple[MessageId, ...] = ()

    @field_validator("configuration_message_ids")
    @classmethod
    def _require_unique_configuration_messages(
        cls, value: tuple[MessageId, ...]
    ) -> tuple[MessageId, ...]:
        if len(value) != len(frozenset(value)):
            raise ValueError(
                "PluginActivationTarget.configuration_message_ids must be unique"
            )
        return value


@unique
class PluginActivationPhase(StrEnum):
    ACTIVE = "active"
    FAILED = "failed"


class PluginActivationRecord(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    target: PluginActivationTarget
    phase: PluginActivationPhase
    outcome_message_id: MessageId
    diagnostic: PluginActivationDiagnostic | None = None


__all__ = [
    "PluginActivationPhase",
    "PluginActivationRecord",
    "PluginActivationTarget",
]
