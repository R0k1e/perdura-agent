"""Bounded physical records for Context local policy, disablements and reclaim."""

from __future__ import annotations

from perdura.primitive.identities import PluginName, SecretName
from pydantic import BaseModel, ConfigDict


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
