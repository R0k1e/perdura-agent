"""Effective capabilities of one exact Context configuration."""

from perdura.abi.context import ContextRevision
from perdura.abi.tool.documentation_snapshot import ToolDocsSnapshot
from perdura.primitive.identities import (
    ContextId,
    PluginContentDigest,
    PluginName,
    PluginVersion,
)
from pydantic import BaseModel, ConfigDict, JsonValue


class ContextPluginConfigValue(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    field_name: str
    entry_key: str | None
    # The Context revision that states this value; None for an Instance default.
    origin: ContextRevision | None
    value: JsonValue | None
    withheld: bool
    withheld_members: tuple[str, ...]


class ContextPluginUiLocation(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    # The Host-issued Dashboard link that opens this app's page for the person.
    app_link: str
    ports: tuple[str, ...]


class ContextPluginCapability(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    name: PluginName
    version: PluginVersion
    content_digest: PluginContentDigest
    origin: ContextRevision
    configuration: tuple[ContextPluginConfigValue, ...]
    ui: ContextPluginUiLocation | None


class ContextDisabledPlugin(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    name: PluginName
    origin: ContextRevision


class ContextCapabilitiesView(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    context_id: ContextId
    lineage: tuple[ContextRevision, ...]
    plugins: tuple[ContextPluginCapability, ...]
    disabled_plugins: tuple[ContextDisabledPlugin, ...]
    tools: ToolDocsSnapshot


__all__ = [
    "ContextCapabilitiesView",
    "ContextDisabledPlugin",
    "ContextPluginCapability",
    "ContextPluginConfigValue",
    "ContextPluginUiLocation",
]
