"""Application-owned provider configuration boundary models."""

from __future__ import annotations

from perdura.contracts.config.models import ModelEntryPatch, ModelEntryView
from perdura.primitive.identities import ModelId
from pydantic import BaseModel, ConfigDict


class ProviderSetRequest(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    model_entry: ModelEntryPatch
    auth_file: str | None = None
    make_default: bool | None = None


class ProviderSetResult(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    protocol: str
    model: str
    model_id: str
    default_model_id: str
    message: str


class ProviderConfigurationDescriptor(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str
    auth_mode: str
    default_api_base_url: str | None
    auth_label: str
    auth_copy: str
    requires_api_key: bool
    accepts_auth_file: bool
    account_usage_access_mode: str
    auth_file_path: str | None = None
    login_status: str


class ProviderListResult(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    providers: tuple[ProviderConfigurationDescriptor, ...]
    default_model_id: ModelId
    models: tuple[ModelEntryView, ...]


__all__ = [
    "ProviderConfigurationDescriptor",
    "ProviderListResult",
    "ProviderSetRequest",
    "ProviderSetResult",
]
