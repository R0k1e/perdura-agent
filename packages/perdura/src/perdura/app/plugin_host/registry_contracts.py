"""Registry contracts for owner-scoped Plugin registrations."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from perdura.abi.notice.message_definition_schema import MessageDefinitionSchema
from perdura.abi.plugin.declaration_document import PluginDeclarationDocument
from perdura.abi.plugin.manifest import PluginManifest
from perdura.abi.plugin.module_reference import PluginModulePackage
from perdura.abi.plugin.surfaces import PluginSurfaceSet
from perdura.app.plugin_host.activation import (
    PluginActivationCallback,
)
from perdura.app.plugin_host.status import (
    PluginDiagnostic,
)
from perdura.app.plugin_host.validation.model import Violation
from perdura.primitive.identities import PluginContentDigest

type PluginShutdownCallback = Callable[[], object]


type PluginActivationCallbackFn = PluginActivationCallback


class PluginNotFoundError(LookupError, ValueError):
    """The referenced Plugin package is absent from the registry or catalog.

    Kept as a ``ValueError`` too: existing ``except ValueError`` guards around
    gateway-request plugin resolution (``app/plugin/gateway.py``) must keep
    catching it unchanged.
    """


@dataclass(frozen=True, kw_only=True)
class PluginPackage:
    """One package digest as the Host runs it: its bytes, its root, its document."""

    manifest: PluginManifest
    root: Path
    content: bytes
    content_digest: PluginContentDigest
    declarations: PluginDeclarationDocument | None = None
    lease_lock: Path | None = None
    admission_warnings: tuple[Violation, ...] = ()

    @property
    def module(self) -> PluginModulePackage:
        """The identity executable code of this package is loaded under."""

        return PluginModulePackage(
            name=self.manifest.name,
            content_digest=self.content_digest,
            root=self.root,
            lease_lock=self.lease_lock,
        )


@dataclass(frozen=True, kw_only=True)
class PluginPackageRegistration(PluginPackage):
    """A loaded package with what its load found."""

    provided_surfaces: PluginSurfaceSet
    # The payload shape of each Message the package declares, extracted once at
    # load time. A `MessageDefinition` holds a payload type and a reducer, so it
    # cannot cross a contract boundary; its projected schema is package content
    # of the same kind as the manifest beside it.
    message_definitions: tuple[MessageDefinitionSchema, ...] = ()
    validation_diagnostics: tuple[PluginDiagnostic, ...] = ()

    def identity(self) -> tuple[PluginManifest, Path, PluginContentDigest]:
        return (self.manifest, self.root, self.content_digest)
