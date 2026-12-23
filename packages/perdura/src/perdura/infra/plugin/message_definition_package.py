"""Verified pinned Plugin package loading for committed Message definitions."""

from __future__ import annotations

import inspect
from collections.abc import Callable
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from typing import Protocol, runtime_checkable

from anyio import to_thread
from loguru import logger
from perdura.abi import __abi__ as ABI_VERSION
from perdura.abi.context import ContextLifecycle
from perdura.abi.notice.message import (
    Message,
    require_closed_frozen_model_instance,
    revalidate_closed_frozen_model,
)
from perdura.abi.notice.message_declaration import (
    StoredMessageDefinition,
    StoredMessagePresentation,
)
from perdura.abi.notice.message_definition import MessageDefinition, MessageScope
from perdura.abi.notice.message_transform import MessagePresentationRegistration
from perdura.abi.plugin.declaration_document import PluginDeclarationDocument
from perdura.abi.plugin.manifest import PluginManifest, PluginMessageDefinitionRef
from perdura.abi.plugin.module_reference import PluginModulePackage
from perdura.infra.plugin.message_declarations import (
    bind_message_definition,
    bind_message_presentation,
    capture_message_declarations,
)
from perdura.infra.plugin.package_archive import (
    CanonicalPluginPackage,
    app_profile_declarations,
    read_plugin_package_contents,
)
from perdura.infra.resource.store import ContentAddressedResourceStore
from perdura.kernel.actor.state import InstanceState
from perdura.kernel.context.inference_admission import InferenceAdmitted
from perdura.kernel.context.inference_reading import active_execution_configurations
from perdura.kernel.context.messages import RunAdmitted
from perdura.kernel.context.plugin_commands import ContextPluginBound
from perdura.kernel.context.state import ContextState
from perdura.kernel.instance.plugin_messages import InstancePluginBound
from perdura.kernel.messaging.definition_installation import (
    ValidatedMessageDefinitionPublication,
)
from perdura.kernel.messaging.definition_publication import (
    CurrentMessageDefinitionArtifacts,
)
from perdura.kernel.messaging.definition_publication_names import (
    CONTEXT_PLUGIN_BOUND,
    INFERENCE_ADMITTED,
    RUN_ADMITTED,
)
from perdura.kernel.resource.definitions import ResourceStateSelector
from perdura.kernel.resource.errors import ResourceCorrupt
from perdura.kernel.resource.models import ResourceScope
from perdura.kernel.run.configuration_storage import configuration_ref
from perdura.primitive.identities import (
    PluginContentDigest,
    PluginName,
    PluginVersion,
    ResourceId,
    SchemaVersion,
)
from pydantic import BaseModel, ConfigDict, field_validator

type BuiltinPluginPackageIdentity = tuple[
    PluginName,
    PluginVersion,
    PluginContentDigest,
]


class PluginDefinitionPackageError(ValueError):
    """A pinned Plugin package cannot become definition authority."""


class ContextDefinitionPinUnavailable(PluginDefinitionPackageError):
    """A Context pins Catalog packages the Instance Catalog does not hold."""

    def __init__(self, pins: tuple[tuple[PluginName, PluginVersion], ...]) -> None:
        self.pins = pins
        named = ", ".join(f"{name}@{version}" for name, version in pins)
        super().__init__(
            f"Context definition pin is absent or changed in the Catalog: {named}"
        )


class VerifiedPluginPackage(BaseModel):
    """Bytes returned by a same-scope Resource reader after access validation."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    resource_id: ResourceId
    content: bytes
    content_digest: str

    @field_validator("content_digest")
    @classmethod
    def _validate_digest(cls, value: str) -> str:
        normalized = value.strip().lower()
        if len(normalized) != 64 or any(
            character not in "0123456789abcdef" for character in normalized
        ):
            raise ValueError("VerifiedPluginPackage.content_digest must be sha256")
        return normalized


class PluginMessageDeclarationReader(Protocol):
    def __call__(
        self, package: VerifiedPluginPackage
    ) -> tuple[PluginDeclarationDocument, PluginModulePackage]: ...


class PluginMessageDeclarationStore(Protocol):
    def declaration_document(
        self, package: CanonicalPluginPackage
    ) -> tuple[PluginDeclarationDocument, PluginModulePackage]: ...

    def hold_for_lifetime(self, package: CanonicalPluginPackage) -> Path: ...


@dataclass(frozen=True)
class StoredPluginMessageDeclarationReader:
    """Read declarations and retain the source their lazy Message behaviors need."""

    store: PluginMessageDeclarationStore

    def __call__(
        self, package: VerifiedPluginPackage
    ) -> tuple[PluginDeclarationDocument, PluginModulePackage]:
        digest = PluginContentDigest(package.content_digest)
        contents = read_plugin_package_contents(package.content, expected_digest=digest)
        canonical = CanonicalPluginPackage(
            manifest=contents.canonical_manifest(),
            content=package.content,
            content_digest=digest,
        )
        declarations = self.store.declaration_document(canonical)
        # Historical Message definitions can outlive their current binding.
        # This registry owner retains unexecuted source until its cache closes;
        # the shared loader takes its own process lease at first execution.
        self.store.hold_for_lifetime(canonical)
        return declarations


@runtime_checkable
class ScopedPluginPackageReader(Protocol):
    """Resolve and read one Resource from the supplied resource owner state."""

    def read_verified(
        self,
        resource_id: ResourceId,
        state: BaseModel,
    ) -> VerifiedPluginPackage: ...


@dataclass(frozen=True)
class ResourcePluginPackageReader:
    """Resolve Resource identity from Actor state, then read exact CAS bytes."""

    state_selector: ResourceStateSelector
    store: ContentAddressedResourceStore
    scope: ResourceScope

    def __post_init__(self) -> None:
        if not callable(self.state_selector):
            raise TypeError(
                "ResourcePluginPackageReader requires a ResourceState selector"
            )
        if not isinstance(self.store, ContentAddressedResourceStore):
            raise TypeError(
                "ResourcePluginPackageReader requires a content-addressed store"
            )

    def read_verified(
        self,
        resource_id: ResourceId,
        state: BaseModel,
    ) -> VerifiedPluginPackage:
        resource_state = self.state_selector(state, self.scope)
        record = resource_state.require(resource_id)
        content = self.store.read(record)
        return VerifiedPluginPackage(
            resource_id=resource_id,
            content=content,
            content_digest=str(record.digest),
        )


@dataclass(frozen=True)
class LoadedMessageDefinitionPublication:
    """Verified package result accepted by the committed installer."""

    message: Message
    definitions: tuple[MessageDefinition, ...]
    presentations: tuple[MessagePresentationRegistration, ...]


@dataclass(frozen=True)
class LoadedPluginMessageArtifacts:
    definitions: tuple[MessageDefinition, ...]
    presentations: tuple[MessagePresentationRegistration, ...]


@dataclass(frozen=True)
class _PublicationPin:
    name: PluginName
    package_id: ResourceId
    content_digest: str
    manifest: PluginManifest
    definition_refs: tuple[PluginMessageDefinitionRef, ...]
    scope: MessageScope
    workspace_authored: bool


class PinnedPluginMessageDefinitionPublicationLoader:
    """The sole Resource-backed loader for dynamic Message definitions."""

    def __init__(
        self,
        reader: ScopedPluginPackageReader,
        builtin_package_identities: frozenset[BuiltinPluginPackageIdentity],
        *,
        instance_catalog: Callable[[], InstanceState] | None = None,
        declarations: PluginMessageDeclarationReader | None = None,
    ) -> None:
        if not isinstance(reader, ScopedPluginPackageReader):
            raise TypeError(
                "PinnedPluginMessageDefinitionPublicationLoader requires a "
                "ScopedPluginPackageReader"
            )
        self._reader = reader
        self._declarations = declarations
        # A Builtin name is reserved from the Catalog and always names the
        # Builtin this Host ships, whatever version or digest a pin recorded.
        self._builtin_names = builtin_names(builtin_package_identities)
        self._instance_catalog = instance_catalog
        self._cache: dict[
            tuple[ResourceId, str, MessageScope],
            tuple[
                tuple[MessageDefinition, ...],
                tuple[MessagePresentationRegistration, ...],
            ],
        ] = {}

    async def load(
        self,
        message: Message,
        state: BaseModel,
    ) -> ValidatedMessageDefinitionPublication:
        if isinstance(message.data, RunAdmitted | InferenceAdmitted):
            context = require_closed_frozen_model_instance(
                state,
                model_type=ContextState,
                location="message_definition_package.execution_context",
            )
            if isinstance(message.data, InferenceAdmitted):
                admitted = revalidate_closed_frozen_model(
                    message.data,
                    model_type=InferenceAdmitted,
                    location="message_definition_package.inference_publication",
                )
                configuration = admitted.configuration
                if (
                    configuration is None
                    or configuration_ref(configuration)
                    != admitted.admission.configuration_ref
                    or message.meta.id != admitted.admission.admission_message_id
                ):
                    raise PluginDefinitionPackageError(
                        "Inference definition publication requires its exact admitted configuration"
                    )
                target = admitted.admission.context_id
                expected_name = INFERENCE_ADMITTED
            else:
                payload = revalidate_closed_frozen_model(
                    message.data,
                    model_type=RunAdmitted,
                    location="message_definition_package.run_publication",
                )
                configuration = payload.run.configuration
                target = payload.run.invocation.context_id
                expected_name = RUN_ADMITTED
            leaf = configuration.lineage[-1]
            if (
                message.meta.name != expected_name
                or target != context.record.context_id
                or leaf.context_id != context.record.context_id
                or leaf.revision != context.record.revision
            ):
                raise PluginDefinitionPackageError(
                    "Execution definition publication owner or revision mismatch"
                )
            bindings = tuple(
                item.binding
                for item in configuration.plugins
                if item.binding is not None
            )
            catalog = self._catalog_for(context) if bindings else None
            pins = tuple(
                _context_catalog_pin(
                    binding.name,
                    binding.version,
                    binding.content_digest,
                    catalog,
                )
                for binding in bindings
                if binding.name not in self._builtin_names
                and not _resolves_to_no_package(
                    binding.name, binding.version, self._builtin_names, catalog
                )
            )
        else:
            catalog = self._catalog_for(state)
            pin = _publication_pin(
                message,
                state,
                self._builtin_names,
                instance_catalog=catalog,
            )
            pins = () if pin is None else (pin,)
        artifacts = await self._publication_artifacts(
            pins, state if catalog is None else catalog
        )
        return LoadedMessageDefinitionPublication(
            message=message,
            definitions=artifacts.definitions,
            presentations=artifacts.presentations,
        )

    async def load_current(
        self,
        state: BaseModel,
    ) -> CurrentMessageDefinitionArtifacts:
        """Load packages required by current bindings and nonterminal Runs."""

        catalog = self._catalog_for(state)
        pins = _current_definition_pins(
            state, self._builtin_names, instance_catalog=catalog
        )
        artifacts = await self._publication_artifacts(
            pins,
            state if catalog is None else catalog,
            recovered_context=state if isinstance(state, ContextState) else None,
        )
        return CurrentMessageDefinitionArtifacts(
            definitions=artifacts.definitions,
            presentations=artifacts.presentations,
        )

    async def _publication_artifacts(
        self,
        pins: tuple[_PublicationPin, ...],
        state: BaseModel,
        *,
        recovered_context: ContextState | None = None,
    ) -> LoadedPluginMessageArtifacts:
        if not pins:
            return LoadedPluginMessageArtifacts(definitions=(), presentations=())
        # One worker owns the publication's existing CAS I/O and any cold
        # declaration admission. Cancellation waits for that work to finish.
        return await to_thread.run_sync(
            self._batch_artifacts, pins, state, recovered_context
        )

    def _batch_artifacts(
        self,
        pins: tuple[_PublicationPin, ...],
        state: BaseModel,
        recovered_context: ContextState | None,
    ) -> LoadedPluginMessageArtifacts:
        if recovered_context is not None:
            # The owner validated this state when it read it. An opening Context
            # is its current view, which holds only its current Steps and which
            # the complete-state check refuses.
            require_closed_frozen_model_instance(
                recovered_context,
                model_type=type(recovered_context),
                location="message_definition_package.recovered_context",
            )
        definitions: list[MessageDefinition] = []
        presentations: list[MessagePresentationRegistration] = []
        for pin in pins:
            loaded_definitions, loaded_presentations = self._package_artifacts(
                pin, state
            )
            definitions.extend(loaded_definitions)
            presentations.extend(loaded_presentations)
        return LoadedPluginMessageArtifacts(
            definitions=tuple(definitions), presentations=tuple(presentations)
        )

    def _catalog_for(self, state: BaseModel) -> InstanceState | None:
        if not isinstance(state, ContextState):
            return None
        if self._instance_catalog is None:
            raise PluginDefinitionPackageError(
                "Context definition loading requires the Instance Catalog capability"
            )
        return self._instance_catalog()

    def _package_artifacts(
        self,
        pin: _PublicationPin,
        state: BaseModel,
    ) -> tuple[
        tuple[MessageDefinition, ...],
        tuple[MessagePresentationRegistration, ...],
    ]:
        """Verify exact bytes before binding the stored Message declarations.

        A package whose stored content is gone installs no definitions: only
        that Plugin is unavailable, and its history rows stay readable through
        the raw-history contract.
        """

        try:
            package = self._reader.read_verified(pin.package_id, state)
        except ResourceCorrupt as error:
            logger.warning(
                "[plugin-content] A pinned Plugin package cannot be read; it "
                "installs no Message definitions; name={!r} cause={!r}",
                pin.name,
                str(error),
            )
            return (), ()
        _verify_package(package, pin=pin)
        cache_key = (pin.package_id, pin.content_digest, pin.scope)
        artifacts = self._cache.get(cache_key)
        if artifacts is None:
            if not pin.definition_refs:
                return (), ()
            if self._declarations is None:
                raise PluginDefinitionPackageError(
                    "Message definitions require stored declaration authority"
                )
            try:
                contents = read_plugin_package_contents(
                    package.content,
                    expected_digest=PluginContentDigest(pin.content_digest),
                )
                _validate_manifest(contents.canonical_manifest(), pin=pin)
                app_profile_declarations(
                    contents, workspace_authored=pin.workspace_authored
                )
            except ValueError as error:
                raise PluginDefinitionPackageError(str(error)) from error
            document, module_package = self._declarations(package)
            if (
                str(document.content_digest) != pin.content_digest
                or str(module_package.content_digest) != pin.content_digest
            ):
                raise PluginDefinitionPackageError(
                    "Stored Message declaration digest mismatch"
                )
            loaded = materialize_message_declarations(
                document.message_definitions,
                document.message_presentations,
                package=module_package,
                scope=pin.scope,
            )
            _validate_definitions(loaded.definitions, pin=pin)
            _validate_presentations(loaded, pin=pin)
            artifacts = (loaded.definitions, loaded.presentations)
            self._cache[cache_key] = artifacts
        return artifacts


def materialize_message_declarations(
    definitions: tuple[StoredMessageDefinition, ...],
    presentations: tuple[StoredMessagePresentation, ...],
    *,
    package: PluginModulePackage,
    scope: MessageScope,
) -> LoadedPluginMessageArtifacts:
    """Bind stored data without executing any package module."""

    return LoadedPluginMessageArtifacts(
        definitions=tuple(
            bind_message_definition(item, package=package, scope=scope)
            for item in definitions
        ),
        presentations=tuple(
            bind_message_presentation(item, package=package) for item in presentations
        ),
    )


def builtin_names(
    identities: frozenset[BuiltinPluginPackageIdentity],
) -> frozenset[PluginName]:
    return frozenset(name for name, _version, _digest in identities)


def _publication_pin(
    message: Message,
    state: BaseModel,
    builtin_names: frozenset[PluginName],
    *,
    instance_catalog: InstanceState | None = None,
) -> _PublicationPin | None:
    if isinstance(message.data, ContextPluginBound):
        payload = revalidate_closed_frozen_model(
            message.data,
            model_type=ContextPluginBound,
            location="message_definition_package.context_publication",
        )
        context = require_closed_frozen_model_instance(
            state,
            model_type=ContextState,
            location="message_definition_package.context_state",
        )
        if (
            message.meta.name != CONTEXT_PLUGIN_BOUND
            or payload.context_id != context.record.context_id
            or payload.binding.binding_message_id != message.meta.id
        ):
            raise PluginDefinitionPackageError(
                "Context Plugin publication identity or owner mismatch"
            )
        if payload.binding.name in builtin_names:
            return None
        return _context_catalog_pin(
            payload.binding.name,
            payload.binding.version,
            payload.binding.content_digest,
            instance_catalog,
        )
    if isinstance(message.data, InstancePluginBound):
        payload = revalidate_closed_frozen_model(
            message.data,
            model_type=InstancePluginBound,
            location="message_definition_package._publication_pin.instance",
        )
        instance_state = require_closed_frozen_model_instance(
            state,
            model_type=InstanceState,
            location="message_definition_package._publication_pin.instance_state",
        )
        package = instance_state.plugins.package(payload.name, payload.version)
        if package is None:
            return None
        if package.content_digest != payload.content_digest:
            raise PluginDefinitionPackageError(
                "message_definition_package._publication_pin requires the exact "
                "Catalog package before Backend binding; "
                f"name={payload.name!r} version={payload.version!r} "
                f"content_digest={payload.content_digest!r}"
            )
        return _PublicationPin(
            name=payload.name,
            package_id=package.package_id,
            content_digest=str(payload.content_digest),
            manifest=package.manifest,
            definition_refs=package.manifest.definitions,
            scope=MessageScope.INSTANCE,
            workspace_authored=package.admitted_for is not None,
        )
    raise PluginDefinitionPackageError(
        "message_definition_package._publication_pin expected an exact "
        "instance.plugin_bound or context.plugin_bound payload; "
        f"message_id={message.meta.id!r} payload={type(message.data).__qualname__}"
    )


def _current_definition_pins(
    state: BaseModel,
    builtin_names: frozenset[PluginName],
    *,
    instance_catalog: InstanceState | None = None,
) -> tuple[_PublicationPin, ...]:
    if isinstance(state, ContextState):
        current: set[tuple[PluginName, PluginVersion, PluginContentDigest]] = set()
        if state.record.lifecycle in {ContextLifecycle.OPEN, ContextLifecycle.CLOSING}:
            for binding in state.record.declarations.plugin_bindings:
                current.add((binding.name, binding.version, binding.content_digest))
        for _, configuration in active_execution_configurations(state):
            for plugin in configuration.plugins:
                if plugin.binding is not None:
                    binding = plugin.binding
                    current.add((binding.name, binding.version, binding.content_digest))
        pins: list[_PublicationPin] = []
        missing: list[tuple[PluginName, PluginVersion]] = []
        for name, version, content_digest in sorted(current):
            if name in builtin_names or _resolves_to_no_package(
                name, version, builtin_names, instance_catalog
            ):
                continue
            try:
                pins.append(
                    _context_catalog_pin(
                        name,
                        version,
                        content_digest,
                        instance_catalog,
                    )
                )
            except ContextDefinitionPinUnavailable as error:
                missing.extend(error.pins)
        if missing:
            raise ContextDefinitionPinUnavailable(tuple(missing))
        return tuple(pins)
    if isinstance(state, InstanceState):
        pins: list[_PublicationPin] = []
        for binding in state.plugins.bindings:
            package = state.plugins.package(binding.name, binding.version)
            if package is None or package.content_digest != binding.content_digest:
                continue
            pins.append(
                _PublicationPin(
                    name=binding.name,
                    package_id=package.package_id,
                    content_digest=str(binding.content_digest),
                    manifest=package.manifest,
                    definition_refs=package.manifest.definitions,
                    scope=MessageScope.INSTANCE,
                    workspace_authored=package.admitted_for is not None,
                )
            )
        return tuple(pins)
    raise PluginDefinitionPackageError(
        "message_definition_package._current_definition_pins: expected "
        f"InstanceState or ContextState; actual={type(state).__qualname__}"
    )


def _resolves_to_no_package(
    name: PluginName,
    version: PluginVersion,
    builtin_names: frozenset[PluginName],
    catalog: InstanceState | None,
) -> bool:
    """A pin nothing in the running Host answers installs no definitions.

    It names a Builtin the Host no longer ships or a package the Catalog holds
    refused; its history rows stay readable through the raw-history contract.
    """

    return catalog is not None and catalog.plugins.resolves_to_no_package(
        name, version, builtin_names=builtin_names
    )


def _context_catalog_pin(
    name: PluginName,
    version: PluginVersion,
    digest: PluginContentDigest,
    catalog: InstanceState | None,
) -> _PublicationPin:
    if catalog is None:
        raise PluginDefinitionPackageError("Context pin requires its Instance Catalog")
    package = catalog.plugins.package(name, version)
    if package is None or package.content_digest != digest:
        raise ContextDefinitionPinUnavailable(((name, version),))
    return _PublicationPin(
        name=name,
        package_id=package.package_id,
        content_digest=str(digest),
        manifest=package.manifest,
        definition_refs=package.manifest.definitions,
        scope=MessageScope.CONTEXT,
        workspace_authored=package.admitted_for is not None,
    )


def _verify_package(
    package: VerifiedPluginPackage,
    *,
    pin: _PublicationPin,
) -> None:
    if package.resource_id != pin.package_id:
        raise PluginDefinitionPackageError(
            "message_definition_package._load_package_definitions ResourceId "
            f"mismatch; expected={pin.package_id!r} actual={package.resource_id!r}"
        )
    actual_content_digest = sha256(package.content).hexdigest()
    if actual_content_digest != package.content_digest:
        raise PluginDefinitionPackageError(
            "message_definition_package._load_package_definitions package digest "
            f"mismatch; resource_id={package.resource_id!r} "
            f"expected={package.content_digest!r} actual={actual_content_digest!r}"
        )
    if actual_content_digest != pin.content_digest:
        raise PluginDefinitionPackageError(
            "message_definition_package._load_package_definitions Catalog digest "
            f"mismatch; resource_id={package.resource_id!r} "
            f"expected={pin.content_digest!r} actual={actual_content_digest!r}"
        )


def _validate_manifest(manifest: PluginManifest, *, pin: _PublicationPin) -> None:
    if manifest.abi != ABI_VERSION:
        raise PluginDefinitionPackageError(
            "message_definition_package._validate_manifest unsupported ABI; "
            f"name={pin.name!r} expected={ABI_VERSION} "
            f"actual={manifest.abi}"
        )
    if manifest.name != str(pin.name):
        raise PluginDefinitionPackageError(
            "message_definition_package._validate_manifest Plugin namespace "
            f"mismatch; expected={pin.name!r} actual={manifest.name!r}"
        )
    if manifest != pin.manifest:
        raise PluginDefinitionPackageError(
            "message_definition_package._validate_manifest differs from committed "
            f"Catalog manifest; name={pin.name!r}"
        )
    if not pin.definition_refs:
        return
    manifest_refs = tuple(
        (definition.name, SchemaVersion(definition.schema_version))
        for definition in manifest.definitions
    )
    published_refs = tuple(
        (definition.name, SchemaVersion(definition.schema_version))
        for definition in pin.definition_refs
    )
    if manifest_refs != published_refs:
        raise PluginDefinitionPackageError(
            "message_definition_package._validate_manifest ordered definition refs "
            f"mismatch; expected={published_refs!r} actual={manifest_refs!r}"
        )


def _validate_presentations(
    artifacts: LoadedPluginMessageArtifacts,
    *,
    pin: _PublicationPin,
) -> None:
    definition_names = frozenset(
        definition.name for definition in artifacts.definitions
    )
    presentation_targets = tuple(
        registration.target for registration in artifacts.presentations
    )
    invalid_targets = tuple(
        target for target in presentation_targets if target not in definition_names
    )
    if invalid_targets:
        raise PluginDefinitionPackageError(
            "message_definition_package._validate_presentations requires package-owned "
            f"MessageDefinition targets; name={pin.name!r} targets={invalid_targets!r}"
        )
    if len(frozenset(presentation_targets)) != len(presentation_targets):
        raise PluginDefinitionPackageError(
            "message_definition_package._validate_presentations requires one "
            f"presentation per target; name={pin.name!r} targets={presentation_targets!r}"
        )
    asynchronous = tuple(
        registration.target
        for registration in artifacts.presentations
        if inspect.iscoroutinefunction(registration.presentation.projector)
    )
    if asynchronous:
        raise PluginDefinitionPackageError(
            "message_definition_package._validate_presentations requires pure "
            f"synchronous behavior; names={asynchronous!r}"
        )


def _validate_definitions(
    definitions: tuple[MessageDefinition, ...],
    *,
    pin: _PublicationPin,
) -> None:
    actual_refs = tuple(
        (definition.name, definition.schema_version) for definition in definitions
    )
    expected_refs = tuple(
        (definition.name, definition.schema_version)
        for definition in pin.definition_refs
    )
    if actual_refs != expected_refs:
        raise PluginDefinitionPackageError(
            "message_definition_package._validate_definitions entrypoint refs "
            f"mismatch; expected={expected_refs!r} actual={actual_refs!r}"
        )
    prefix = f"plugin.{pin.name}."
    invalid_names = tuple(
        definition.name
        for definition in definitions
        if not str(definition.name).startswith(prefix)
    )
    if invalid_names:
        raise PluginDefinitionPackageError(
            "message_definition_package._validate_definitions namespace violation; "
            f"name={pin.name!r} names={invalid_names!r}"
        )
    expected_scope = pin.scope
    if expected_scope is not None:
        scope_mismatches = tuple(
            (definition.name, definition.scope)
            for definition in definitions
            if definition.scope is not expected_scope
        )
        if scope_mismatches:
            raise PluginDefinitionPackageError(
                "message_definition_package._validate_definitions scope mismatch; "
                f"expected={expected_scope.value!r} actual={scope_mismatches!r}"
            )
    asynchronous = tuple(
        definition.name
        for definition in definitions
        if inspect.iscoroutinefunction(definition.reducer)
    )
    if asynchronous:
        raise PluginDefinitionPackageError(
            "message_definition_package._validate_definitions requires pure "
            f"synchronous behavior; names={asynchronous!r}"
        )


__all__ = [
    "LoadedMessageDefinitionPublication",
    "LoadedPluginMessageArtifacts",
    "PinnedPluginMessageDefinitionPublicationLoader",
    "PluginDefinitionPackageError",
    "PluginMessageDeclarationReader",
    "ResourcePluginPackageReader",
    "ScopedPluginPackageReader",
    "StoredPluginMessageDeclarationReader",
    "VerifiedPluginPackage",
    "capture_message_declarations",
    "materialize_message_declarations",
]
