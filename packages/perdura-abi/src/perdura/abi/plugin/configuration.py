"""Terminal plugin config contracts.

This module defines persistent plugin-owned config shapes and provider seams.
Config surface ownership is declared in plugin manifest truth and resolved
through provider contracts rather than plugin-name special cases.
"""

from __future__ import annotations

from collections.abc import Mapping
from enum import StrEnum
from typing import TYPE_CHECKING, Protocol, runtime_checkable

from perdura.abi.json import JsonObject
from perdura.abi.plugin.configuration_port import PluginConfigService
from perdura.abi.plugin.configuration_value_source import PluginConfigValueSource
from perdura.abi.plugin.manifest import PluginConfigSpec
from pydantic import BaseModel, ConfigDict, Field

if TYPE_CHECKING:
    from perdura.abi.plugin.manifest import PluginManifest


class PluginConfigState(StrEnum):
    NOT_REQUIRED = "not_required"
    READY = "ready"
    REQUIRED = "required"


class PluginConfigEditorKind(StrEnum):
    GENERIC = "generic"
    BROWSER = "browser"
    IM = "im"
    MCP = "mcp"
    WEB_SEARCH = "web_search"


class PluginConfigSnapshot(BaseModel):
    """Persistent plugin-owned config plus status metadata."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    plugin_name: str
    values: dict[str, object]
    runtime_view: dict[str, object] | None = None
    config_schema: PluginConfigSpec
    config_state: PluginConfigState


class PluginConfigCredential(BaseModel):
    """One credential a submission supplied as a value rather than a reference.

    Accepting plaintext is the contract every secret-capable consumer honours;
    persisting it is not. A provider reports what it found and where it belongs,
    and the caller that owns a secret store writes it and substitutes the
    reference before anything is committed.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    field_name: str
    entry_name: str = ""
    plaintext: str


class PluginConfigCredentialReference(BaseModel):
    """Where one persisted credential now lives, so the payload can name it."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    field_name: str
    entry_name: str = ""
    secret_name: str


class PluginConfigNormalization(BaseModel):
    """Pure provider output: the persisted payload and any credential it lifted.

    ``payload`` never carries a credential value. ``credentials`` is empty
    unless the submission supplied one inline, in which case the caller
    persists each one and replaces it with a reference.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    payload: JsonObject = Field(default_factory=dict)
    credentials: tuple[PluginConfigCredential, ...] = ()


class PluginConfigInheritanceUnit(BaseModel):
    """How one structured configuration field merges across owner scopes.

    A flat field is replaced wholesale by the scope that sets it. A field whose
    value is a list of addressable entries is not: a Task naming one connection
    must not hide the other connections an operator configured. The editor that
    owns the shape names the field and the key that identifies an entry.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    field_name: str
    identity_key: str


class PluginConfigOperatorOwnedField(BaseModel):
    """One configuration field an Agent-plane write may not carry.

    Some configuration decides what a later permission decision resolves to
    rather than describing a preference. An MCP server entry's launch command is
    the standing example: a Tool permission over `mcp.connect` authorises a
    connect id, so an Agent able to rewrite what that id launches would keep an
    approval it was never granted.

    The editor that owns the shape names those fields, because it is the only
    place that knows which of them carry authority. `entry_field` is set when
    the authority lives on a member of an addressable entry rather than on the
    top-level field, and it names that member.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    field_name: str
    entry_field: str | None = None

    def carried_by(self, value: object) -> bool:
        """Whether one submitted value for `field_name` reaches this field."""

        if self.entry_field is None:
            return True
        if not isinstance(value, list):
            return False
        return any(
            isinstance(entry, dict) and self.entry_field in entry for entry in value
        )


class PluginConfigCredentialField(BaseModel):
    """One configuration value that bears a credential and is never read back.

    A read of a Plugin's configuration gives every value it can. What it cannot
    give is a credential, or the command a server is launched with, and only
    the editor that owns the shape knows which of its fields those are, so a
    Plugin author marks them here. `member` is the dotted path of the bearing
    member inside the field's value -- inside each entry, for a field declared
    as an inheritance unit -- and is absent when the whole field bears it. A
    value stored as a secret reference needs no declaration: a reference is
    withheld wherever it appears.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    field_name: str = Field(min_length=1)
    member: str | None = Field(default=None, min_length=1)


class PluginConfigEntryRemoval(BaseModel):
    """One inherited entry a scope states does not apply to it.

    Merging can add an entry and replace one; without this it can never drop
    one, because an absent value means inherited. The removal names the field
    its editor declared as an inheritance unit and the entry's identity under
    that unit's key, so removing one entry leaves its siblings inherited.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    field_name: str = Field(min_length=1)
    entry_key: str = Field(min_length=1)


@runtime_checkable
class RegisteredPluginConfigProvider(Protocol):
    """Registered plugin-owned config adapter."""

    @property
    def editor_kind(self) -> PluginConfigEditorKind: ...

    def inheritance_units(self) -> tuple[PluginConfigInheritanceUnit, ...]: ...

    def operator_owned_fields(
        self,
    ) -> tuple[PluginConfigOperatorOwnedField, ...]: ...

    def credential_fields(self) -> tuple[PluginConfigCredentialField, ...]: ...

    def apply_credential_references(
        self,
        *,
        payload: JsonObject,
        references: tuple[PluginConfigCredentialReference, ...],
    ) -> JsonObject: ...

    def snapshot(
        self,
        *,
        manifest: PluginManifest,
        service: PluginConfigService,
        gateway_connections: tuple[dict[str, object], ...] = (),
    ) -> PluginConfigSnapshot: ...

    def normalize(
        self,
        *,
        manifest: PluginManifest,
        values: Mapping[str, object],
    ) -> PluginConfigNormalization: ...


__all__ = [
    "PluginConfigCredential",
    "PluginConfigCredentialField",
    "PluginConfigCredentialReference",
    "PluginConfigEditorKind",
    "PluginConfigEntryRemoval",
    "PluginConfigInheritanceUnit",
    "PluginConfigNormalization",
    "PluginConfigOperatorOwnedField",
    "PluginConfigSnapshot",
    "PluginConfigState",
    "PluginConfigValueSource",
    "RegisteredPluginConfigProvider",
]
