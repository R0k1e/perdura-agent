"""Dependency-free secret references and backend selection values."""

from __future__ import annotations

from enum import StrEnum
from typing import Literal

from perdura.primitive.identities import SecretName
from pydantic import BaseModel, ConfigDict


class SecretBackendKind(StrEnum):
    """Configured persistent backend for the host secret catalog."""

    LOCAL = "local"
    KEYRING = "keyring"


class ConfigSecretReferenceKind(StrEnum):
    ENVIRONMENT = "env_ref"


class EnvRef(BaseModel):
    """Persisted reference to secret material, never its plaintext."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal[ConfigSecretReferenceKind.ENVIRONMENT] = (
        ConfigSecretReferenceKind.ENVIRONMENT
    )
    env_name: SecretName


__all__ = [
    "ConfigSecretReferenceKind",
    "EnvRef",
    "SecretBackendKind",
]
