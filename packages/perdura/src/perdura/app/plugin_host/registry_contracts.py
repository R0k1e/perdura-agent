"""Registry contracts for owner-scoped Plugin registrations."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from typing import Protocol, runtime_checkable

from perdura.abi.notice.message_definition_schema import MessageDefinitionSchema
from perdura.abi.plugin.declaration_document import PluginDeclarationDocument
from perdura.abi.plugin.manifest import PluginManifest
from perdura.abi.plugin.surfaces import PluginSurfaceSet
from perdura.app.plugin_host.activation import (
    PluginActivationCallback,
)
from perdura.app.plugin_host.status import (
    PluginDiagnostic,
)
from perdura.app.plugin_host.validation.model import Violation
from perdura.kernel.context.resolution import ResolvedContext
from perdura.primitive.identities import PluginContentDigest

type PluginShutdownCallback = Callable[[], object]


type PluginActivationCallbackFn = PluginActivationCallback


@dataclass
class PluginRegistrationSnapshot:
    """Observed plugin registration counts at one point in time."""

    tool_specs: int
    handle_specs: int
    gateway_providers: int
    hooks: int
    provider_specs: int
    memory_providers: int
    ui_contributions: int
    module_handle_factories: int
    ports: int
    port_providers: int
    data_plane_specs: int
    message_guide_contributions: int


class PluginNotFoundError(LookupError, ValueError):
    """The referenced Plugin package is absent from the registry or catalog.

    Kept as a ``ValueError`` too: existing ``except ValueError`` guards around
    gateway-request plugin resolution (``app/plugin/gateway.py``) must keep
    catching it unchanged.
    """


@dataclass(frozen=True)
class PluginPackageRegistration:
    """One immutable package catalog registration without runtime load state."""

    manifest: PluginManifest
    root: Path
    content: bytes
    content_digest: PluginContentDigest
    provided_surfaces: PluginSurfaceSet
    # The payload shape of each Message the package declares, extracted once at
    # load time. A `MessageDefinition` holds a payload type and a reducer, so it
    # cannot cross a contract boundary; its projected schema is package content
    # of the same kind as the manifest beside it.
    message_definitions: tuple[MessageDefinitionSchema, ...] = ()
    validation_diagnostics: tuple[PluginDiagnostic, ...] = ()
    admission_warnings: tuple[Violation, ...] = ()
    declarations: PluginDeclarationDocument | None = None

    def __post_init__(self) -> None:
        actual_digest = PluginContentDigest(sha256(self.content).hexdigest())
        if actual_digest != self.content_digest:
            raise ValueError(
                "PluginPackageRegistration content digest mismatch; "
                f"name={self.manifest.name!r} version={self.manifest.version!r} "
                f"expected={self.content_digest!r} actual={actual_digest!r}"
            )
        if (
            self.declarations is not None
            and self.declarations.content_digest != actual_digest
        ):
            raise ValueError(
                "Plugin package registration has declarations for another digest"
            )

    def identity(self) -> tuple[PluginManifest, Path, PluginContentDigest]:
        return (self.manifest, self.root, self.content_digest)


@runtime_checkable
class MessageGuideOwnerExclusion(Protocol):
    """The one rule a run applies to which guide owners contribute nothing.

    The composition root selects the rule once for a Run. It supplies the
    existing pipeline exclusion input without changing contributors or records.
    """

    def __call__(
        self,
        *,
        configuration: ResolvedContext,
    ) -> frozenset[str]: ...
