"""Bounded physical records for Context local policy and disablements."""

from __future__ import annotations

from perdura.primitive.identities import PluginName, SecretName
from pydantic import BaseModel, ConfigDict


class ContextPluginDisabled(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    name: PluginName


class ContextSecretDisabled(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    name: SecretName
