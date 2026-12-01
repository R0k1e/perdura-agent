"""Shared immutable contracts for ephemeral external Plugin discovery."""

from __future__ import annotations

from enum import StrEnum
from typing import NewType

from perdura.primitive.identities import PluginName, PluginVersion
from pydantic import BaseModel, ConfigDict, Field

PluginExternalCandidateId = NewType("PluginExternalCandidateId", str)


class PluginExternalSource(StrEnum):
    CLAUDE_CODE = "claude_code"
    CODEX = "codex"


class PluginExternalCandidateKind(StrEnum):
    """How a candidate was found, independent of `PluginExternalCandidateStatus`.

    Each configured source adapter owns exactly one meaning of this field for
    every candidate it emits, so the value is set once at the adapter that
    already knows the answer rather than inferred later from `source`:
    `InstalledCliCatalogSource` reports `INSTALLED` for every entry a real
    `claude`/`codex plugin list` reported; `GithubMarketplaceCatalogSource`
    reports `MARKETPLACE_PACKAGE` for every entry it fetched from a configured
    official marketplace, whether or not that entry ended up `READY` or
    `CHECKED_AT_IMPORT` or `UNSUPPORTED`.
    """

    INSTALLED = "installed"
    MARKETPLACE_PACKAGE = "marketplace_package"


class PluginExternalCandidateStatus(StrEnum):
    READY = "ready"
    DISABLED = "disabled"
    UNAVAILABLE = "unavailable"
    ALREADY_IMPORTED = "already_imported"
    # A source validated the entry's identity (name, and description when
    # present) but its declared origin does not resolve to a repository-local
    # downloadable path under a configured pinned repository root -- for
    # example a marketplace entry sourced from git/npm/an arbitrary URL, or one
    # whose declared path would escape its repository root. It is shown, never
    # silently dropped, and every import path refuses a non-READY candidate
    # before any fetch or mutation.
    UNSUPPORTED = "unsupported"
    # A marketplace entry names a repository-local package, but its package
    # bytes are read only at import: its version, content digest and whether
    # it builds are established then, and import admits it only once that
    # materialized candidate is READY.
    CHECKED_AT_IMPORT = "checked_at_import"


class PluginExternalCandidateReason(StrEnum):
    """Why a candidate is not importable, stated once at the adapter that knows.

    Carried beside `PluginExternalCandidateStatus` for the candidates the
    operator cannot select; a candidate that can be imported carries none.
    """

    # The entry's source kind (for example npm) is not one this Host reads.
    UNSUPPORTED_SOURCE_KIND = "unsupported_source_kind"
    # The entry names a Git or URL source outside credential-free GitHub HTTPS.
    UNSUPPORTED_SOURCE_HOST = "unsupported_source_host"
    # The entry's path would leave its repository.
    UNSAFE_SOURCE_PATH = "unsafe_source_path"
    # The entry's source is incomplete or cannot be read as a repository.
    INVALID_SOURCE = "invalid_source"
    # The vendor CLI lists the installed plugin as disabled.
    DISABLED_IN_VENDOR = "disabled_in_vendor"


class PluginExternalComponentKind(StrEnum):
    """A component a Perdura package keeps from an external plugin."""

    SKILL = "skill"
    COMMAND = "command"
    MCP_SERVER = "mcp_server"


class PluginExternalDroppedKind(StrEnum):
    """A foreign component the import does not keep."""

    AGENTS = "agents"
    HOOKS = "hooks"
    LSP = "lsp"
    MONITORS = "monitors"
    BIN = "bin"
    WORKFLOWS = "workflows"
    OUTPUT_STYLES = "output_styles"
    THEMES = "themes"
    SETTINGS = "settings"
    CHANNELS = "channels"
    APPS = "apps"
    MCP_SERVER = "mcp_server"
    OTHER = "other"


class PluginExternalKeptComponent(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: PluginExternalComponentKind
    name: str


class PluginExternalDroppedComponent(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: PluginExternalDroppedKind
    location: str


class PluginExternalContentsView(BaseModel):
    """What importing a candidate would keep and drop, read without importing."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    version: PluginVersion
    kept: tuple[PluginExternalKeptComponent, ...]
    dropped: tuple[PluginExternalDroppedComponent, ...]


class PluginExternalSourceStatusView(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    source: PluginExternalSource
    available: bool
    installed_count: int = Field(ge=0)
    message: str | None = None
    # True while a contributing adapter has not finished within a partial
    # scan's budget; a complete scan never reports a pending source.
    pending: bool = False


class PluginExternalCandidateView(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    candidate_id: PluginExternalCandidateId
    source: PluginExternalSource
    kind: PluginExternalCandidateKind
    name: PluginName
    # None when the source declares no version and the package is read only
    # at import.
    version: PluginVersion | None
    description: str
    enabled: bool
    status: PluginExternalCandidateStatus
    reason: PluginExternalCandidateReason | None = None
    display_name: str | None = None
    author: str | None = None
    # http(s) links only; the Dashboard opens them in a new browsing context.
    homepage: str | None = None
    repository: str | None = None
    # The package directory inside `repository`, when it is not the root.
    source_path: str | None = None
    category: str | None = None


class PluginExternalCandidatesView(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    sources: tuple[PluginExternalSourceStatusView, ...]
    candidates: tuple[PluginExternalCandidateView, ...]


__all__ = [
    "PluginExternalCandidateId",
    "PluginExternalCandidateKind",
    "PluginExternalCandidateReason",
    "PluginExternalCandidateStatus",
    "PluginExternalCandidateView",
    "PluginExternalCandidatesView",
    "PluginExternalComponentKind",
    "PluginExternalContentsView",
    "PluginExternalDroppedComponent",
    "PluginExternalDroppedKind",
    "PluginExternalKeptComponent",
    "PluginExternalSource",
    "PluginExternalSourceStatusView",
]
