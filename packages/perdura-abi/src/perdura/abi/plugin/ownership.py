"""Owner-scoped plugin runtime contracts.

This is the standard path for plugin configuration below the instance level.
Context-owned plugin configuration flows through this contract.
"""

from __future__ import annotations

from enum import StrEnum

from perdura.primitive.identities import (
    ContextId,
    MessageId,
    PluginContentDigest,
    PluginName,
    PluginVersion,
)
from pydantic import BaseModel, ConfigDict, field_validator, model_validator


class OwnerScopeKind(StrEnum):
    CONTEXT = "context"
    INSTANCE = "instance"


ALL_IM_OWNER_SCOPES = frozenset({OwnerScopeKind.INSTANCE, OwnerScopeKind.CONTEXT})


def rendered_scope_literal(*scopes: OwnerScopeKind) -> str:
    """The type a signature shows for the scopes one operation exists at."""

    return "Literal[" + ", ".join(f"'{scope.value}'" for scope in scopes) + "]"


RENDERED_OWNER_SCOPES = rendered_scope_literal(*OwnerScopeKind)


def parse_owner_scope(raw: object, *, location: str) -> OwnerScopeKind:
    """Parse the owner scope at a protocol boundary without a default."""

    if not isinstance(raw, str) or not raw:
        raise ValueError(
            f"{location}: scope must be a non-empty string; actual={raw!r}"
        )
    try:
        return OwnerScopeKind(raw)
    except ValueError as error:
        allowed = ", ".join(scope.value for scope in OwnerScopeKind)
        raise ValueError(
            f"{location}: scope must be one of {allowed}; actual={raw!r}"
        ) from error


INSTANCE_OWNER_ID = "instance"

type PluginContributionOwner = tuple[OwnerScopeKind, str]

INSTANCE_CONTRIBUTION_OWNER: PluginContributionOwner = (
    OwnerScopeKind.INSTANCE,
    INSTANCE_OWNER_ID,
)


type ContributionOwnerChain = tuple[PluginContributionOwner, ...]

INSTANCE_CONFIGURATION_CHAIN: ContributionOwnerChain = (INSTANCE_CONTRIBUTION_OWNER,)
"""The chain an Instance configuration surface resolves against.

Instance is the whole answer here, not a placeholder for one: the Catalog, the
options catalog, setup and diagnostics describe the Instance itself, so a Job or
Task binding is not in scope for them and must not be.
"""


def contribution_owner_chain(
    *,
    context_lineage: tuple[ContextId, ...],
) -> ContributionOwnerChain:
    """Project an admitted root-to-leaf lineage into nearest-first plugin owners."""
    if not context_lineage or len(context_lineage) != len(frozenset(context_lineage)):
        raise ValueError(
            "Contribution ownership requires a nonempty unique Context lineage"
        )
    if any(not identity for identity in context_lineage):
        raise ValueError("Contribution ownership requires nonempty Context identities")
    return tuple(
        (OwnerScopeKind.CONTEXT, identity) for identity in reversed(context_lineage)
    )


def format_contribution_owner(owner: PluginContributionOwner) -> str:
    """Render one owner scope identity for diagnostics."""

    owner_kind, owner_id = owner
    return f"{owner_kind.value}:{owner_id}"


def format_contribution_owner_chain(chain: ContributionOwnerChain) -> str:
    """Render a resolution chain for diagnostics."""

    return ", ".join(format_contribution_owner(owner) for owner in chain)


class PluginBinding(BaseModel):
    """One owner pin to exact immutable Catalog bytes."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: PluginName
    version: PluginVersion
    content_digest: PluginContentDigest
    binding_message_id: MessageId


class PluginInstanceKey(BaseModel):
    """Immutable identity of one loaded plugin instance."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    owner_kind: OwnerScopeKind
    owner_id: str
    name: str
    plugin_version: str

    @field_validator("name", "plugin_version")
    @classmethod
    def _validate_required_text(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized:
            raise ValueError("PluginInstanceKey text fields must be non-empty")
        return normalized

    @field_validator("owner_id")
    @classmethod
    def _validate_owner_identity(cls, value: str) -> str:
        if not value:
            raise ValueError("Plugin owner identity must be nonempty")
        return value

    @property
    def scope_key(self) -> str:
        """The one binding slot this Plugin name holds at this owner scope.

        A scope holds at most one binding per Plugin name, so every registration
        key of this Plugin at this scope shares this prefix regardless of version.
        """
        return ":".join((self.owner_kind.value, self.owner_id, self.name))

    @property
    def registry_key(self) -> str:
        """Stable derived key used only inside the live registry projection."""
        return f"{self.scope_key}:{self.plugin_version}"

    @property
    def contribution_owner(self) -> PluginContributionOwner:
        """The owner scope every contribution of this instance is stored against."""
        return (self.owner_kind, self.owner_id)


class IMProfileOwner(BaseModel):
    """The actual Instance administration or Context execution owner of an IM profile."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    scope: OwnerScopeKind
    owner_id: str

    @model_validator(mode="after")
    def _validate_scope_identity(self) -> IMProfileOwner:
        if not self.owner_id:
            raise ValueError("IM profile owner identity cannot be empty")
        if self.scope is OwnerScopeKind.INSTANCE:
            if self.owner_id != INSTANCE_OWNER_ID:
                raise ValueError(
                    "Instance IM profile requires the canonical Instance owner"
                )
        elif self.scope is not OwnerScopeKind.CONTEXT:
            raise ValueError("IM profiles are owned by an Instance or Context")
        return self

    @property
    def contribution_owner(self) -> PluginContributionOwner:
        return (self.scope, self.owner_id)

    @classmethod
    def instance(cls) -> IMProfileOwner:
        return cls(scope=OwnerScopeKind.INSTANCE, owner_id=INSTANCE_OWNER_ID)

    @classmethod
    def context(cls, context_id: ContextId) -> IMProfileOwner:
        return cls(scope=OwnerScopeKind.CONTEXT, owner_id=context_id)


__all__ = [
    "ALL_IM_OWNER_SCOPES",
    "INSTANCE_CONFIGURATION_CHAIN",
    "INSTANCE_CONTRIBUTION_OWNER",
    "INSTANCE_OWNER_ID",
    "ContributionOwnerChain",
    "IMProfileOwner",
    "OwnerScopeKind",
    "PluginBinding",
    "PluginContributionOwner",
    "PluginInstanceKey",
    "contribution_owner_chain",
    "format_contribution_owner",
    "format_contribution_owner_chain",
    "parse_owner_scope",
]
