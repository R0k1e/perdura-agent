"""Opaque Agent-visible secret declaration provenance."""

from perdura.abi.context import ContextRevision
from perdura.abi.plugin.security import OpaqueSecretRef
from perdura.primitive.identities import SecretName
from pydantic import BaseModel, ConfigDict


class ContextSecretBindingView(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    name: SecretName
    reference: OpaqueSecretRef | None
    origin: ContextRevision
