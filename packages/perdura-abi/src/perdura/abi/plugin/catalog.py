"""Shared Plugin catalog and owner-binding projections."""

from __future__ import annotations

from enum import StrEnum, unique

from perdura.abi.plugin.activation_diagnostics import PluginActivationDiagnostic
from perdura.abi.plugin.configuration import PluginConfigState
from perdura.abi.plugin.ownership import OwnerScopeKind
from perdura.abi.plugin.surfaces import PluginSurface
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    PluginContentDigest,
    PluginName,
    PluginVersion,
)
from pydantic import BaseModel, ConfigDict


@unique
class PluginBindingLoadState(StrEnum):
    LOADED = "loaded"
    FAILED = "failed"
    NOT_LOADED = "not_loaded"


@unique
class PluginArtifactLocation(StrEnum):
    BUILTIN = "builtin"
    CATALOG = "catalog"


@unique
class PluginComponent(StrEnum):
    """Portable package components discovered from canonical package members."""

    SKILLS = "skills"
    MCP = "mcp"


@unique
class PluginAdmissionStatus(StrEnum):
    """Every outcome a Catalog admission can report, from any entry point."""

    INSTALLED = "installed"
    ALREADY_INSTALLED = "already_installed"


@unique
class PluginMutationState(StrEnum):
    ACTIVE = "active"
    INACTIVE = "inactive"
    REMOVED = "removed"


class PluginCatalogVersionView(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    version: PluginVersion
    description: str
    artifact_location: PluginArtifactLocation
    content_digest: PluginContentDigest
    components: tuple[PluginComponent, ...] = ()
    surfaces: tuple[PluginSurface, ...]
    removable: bool
    # A core Builtin cannot be disabled or deactivated.
    core: bool = False
    # Why the running build rejects this stored package; it is then never
    # loaded, bound or offered and can only be removed.
    refusal: str | None = None


class PluginCatalogFamilyView(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    name: PluginName
    latest_version: PluginVersion
    versions: tuple[PluginCatalogVersionView, ...]


class PluginBindingView(BaseModel):
    """One held binding with the load state and, when it failed, why.

    `load_diagnostic` is the recorded loader failure fact and is null for every
    state other than `failed`. `config_refusal` is why the shipped Plugin does
    not accept the configuration saved for it; it then needs configuration.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: PluginName
    version: PluginVersion
    content_digest: PluginContentDigest
    load_state: PluginBindingLoadState
    load_diagnostic: PluginActivationDiagnostic | None = None
    config_state: PluginConfigState
    config_refusal: str | None = None
    enabled_surfaces: tuple[PluginSurface, ...]


class PluginBindingsView(BaseModel):
    """Instance administrative bindings; Context capabilities resolve separately."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    instance: tuple[PluginBindingView, ...] = ()


class PluginCatalogView(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    packages: tuple[PluginCatalogFamilyView, ...]
    bindings: PluginBindingsView


class PluginLibraryView(BaseModel):
    """The shared immutable package library, independent of execution scope."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    packages: tuple[PluginCatalogFamilyView, ...]


class PluginActivationResult(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    name: PluginName
    version: PluginVersion
    scope: OwnerScopeKind
    status: PluginMutationState
    activation_message_id: MessageId


class PluginDeactivationResult(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    name: PluginName
    scope: OwnerScopeKind
    status: PluginMutationState


class PluginInstallFacts(BaseModel):
    """What a package asks for, read from its manifest before it is installed.

    The person deciding an install sees these, and the Host refuses an install
    whose reread package states other facts than the ones approved.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    description: str
    ui: bool
    ui_ports: tuple[str, ...] = ()
    required_config: tuple[str, ...] = ()
    plugin_dependencies: tuple[str, ...] = ()
    python_dependencies: tuple[str, ...] = ()


class PluginOwnerReference(BaseModel):
    """One owner that holds a binding, addressed in the OwnerScopeKind vocabulary."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    scope: OwnerScopeKind
    context_id: ContextId | None = None


__all__ = [
    "PluginActivationResult",
    "PluginAdmissionStatus",
    "PluginArtifactLocation",
    "PluginBindingLoadState",
    "PluginBindingView",
    "PluginBindingsView",
    "PluginCatalogFamilyView",
    "PluginCatalogVersionView",
    "PluginCatalogView",
    "PluginComponent",
    "PluginDeactivationResult",
    "PluginInstallFacts",
    "PluginLibraryView",
    "PluginMutationState",
    "PluginOwnerReference",
]
