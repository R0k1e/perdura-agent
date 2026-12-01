"""Kernel-owned immutable Message definition registry."""

from perdura.abi.notice.message import revalidate_closed_frozen_model
from perdura.abi.notice.message_definition import (
    MessageDefinition,
    MessageDefinitionNotFoundError,
)
from perdura.abi.notice.message_name import MessageName
from perdura.abi.notice.message_transform import MessagePresentation
from perdura.abi.notice.message_visibility import (
    MessageVisibility,
    declared_payload_fields,
)
from perdura.kernel.messaging.presentation_registry import (
    MessagePresentationRegistry,
    RegisteredMessagePresentation,
)
from perdura.primitive.identities import SchemaVersion
from pydantic import BaseModel


class DefinitionRegistryError(ValueError):
    """The Message definition set violates a closure invariant."""


class DefinitionRegistryClosedError(DefinitionRegistryError):
    """A caller attempted to mutate an immutable registry snapshot."""


class DefinitionRegistryNotClosedError(DefinitionRegistryError):
    """A caller attempted lookup before registry closure validation."""


class DefinitionInstallationError(DefinitionRegistryError):
    """A committed publication cannot advance the effective registry."""


class MessageDefinitionRegistry:
    """Bootstrap builder that closes to one immutable exact snapshot.

    Holds exactly one `MessageDefinition` per `MessageName` -- never one per
    `(name, schema_version)`. A definition's own `migration_chain` (or its
    absence) is what decides which stored `schema_version` values `resolve`
    accepts for that name.
    """

    def __init__(self) -> None:
        self._pending: list[MessageDefinition] = []
        self._definitions: dict[MessageName, MessageDefinition] = {}
        self._presentations = MessagePresentationRegistry()
        self._closed = False

    @property
    def is_closed(self) -> bool:
        return self._closed

    def register(self, definition: MessageDefinition) -> None:
        if self._closed:
            raise DefinitionRegistryClosedError(
                "MessageDefinitionRegistry.register: registry is closed; "
                f"name={definition.name!r} version={definition.schema_version}"
            )
        self._pending.append(definition)

    def register_presentation(
        self,
        target: MessageName,
        presentation: MessagePresentation,
        *,
        owner: str,
        visibility: MessageVisibility,
    ) -> None:
        if self._closed:
            raise DefinitionRegistryClosedError(
                "MessageDefinitionRegistry.register_presentation: registry is closed; "
                f"target={target!r} owner={owner!r}"
            )
        self._presentations.register(
            target,
            presentation,
            owner=owner,
            visibility=visibility,
        )

    def close(self) -> None:
        if self._closed:
            return
        definitions: dict[MessageName, MessageDefinition] = {}
        for definition in self._pending:
            if definition.name in definitions:
                raise DefinitionRegistryError(
                    "MessageDefinitionRegistry.close: duplicate Message "
                    f"definition name; name={definition.name!r}"
                )
            definitions[definition.name] = definition
        self._validate_declared_payload_fields(definitions)
        self._definitions = definitions
        self._pending = []
        self._closed = True

    def _validate_declared_payload_fields(
        self,
        definitions: dict[MessageName, MessageDefinition],
    ) -> None:
        """Refuse a visibility declaration naming a field its payload lacks.

        A declared audience or lane reads a payload attribute by name, and a
        name is a string. Checking it here is what keeps a misspelled
        declaration from becoming a `ValueError` inside a Job command
        transaction the first time such a Message is committed.
        """

        for registered in self._presentations.registrations():
            definition = definitions.get(registered.target)
            if definition is None:
                # This registry holds no payload model for that name, so there
                # is nothing to check the declared field names against. The
                # target itself is not this check's subject: plugin-package
                # admission already requires every presentation target to be a
                # definition the same package publishes.
                continue
            available = definition.payload_field_names()
            missing = tuple(
                field
                for field in declared_payload_fields(registered.visibility)
                if field not in available
            )
            if missing:
                raise DefinitionRegistryError(
                    "MessageDefinitionRegistry.close: a visibility declaration "
                    "names payload fields its Message does not have; "
                    f"target={registered.target!r} owner={registered.owner!r} "
                    f"missing={missing!r} "
                    f"payload={definition.name!r}"
                )

    def _require_closed(self) -> None:
        if not self._closed:
            raise DefinitionRegistryNotClosedError(
                "MessageDefinitionRegistry: registry must close before lookup; "
                f"pending_count={len(self._pending)}"
            )

    def definitions(self) -> tuple[MessageDefinition, ...]:
        """Every closed definition, in registration order."""
        self._require_closed()
        return tuple(self._definitions.values())

    def _definitions_for_installation(self) -> tuple[MessageDefinition, ...]:
        self._require_closed()
        return tuple(self._definitions.values())

    def resolve_presentation(self, name: MessageName) -> MessagePresentation:
        self._require_closed()
        return self._presentations.resolve(name)

    def resolve_visibility(self, name: MessageName) -> MessageVisibility:
        self._require_closed()
        return self._presentations.resolve_visibility(name)

    def has_presentation(self, name: MessageName) -> bool:
        self._require_closed()
        return self._presentations.contains(name)

    def _presentations_for_installation(
        self,
    ) -> tuple[RegisteredMessagePresentation, ...]:
        self._require_closed()
        return self._presentations.registrations()

    def resolve(
        self,
        name: MessageName,
        schema_version: SchemaVersion,
    ) -> MessageDefinition:
        self._require_closed()
        definition = self._definitions.get(name)
        if definition is None or not _version_in_range(definition, schema_version):
            raise MessageDefinitionNotFoundError(
                "MessageDefinitionRegistry.resolve: exact definition not found; "
                f"name={name!r} schema_version={schema_version}"
            )
        return definition

    def resolve_current(self, name: MessageName) -> MessageDefinition:
        self._require_closed()
        definition = self._definitions.get(name)
        if definition is None:
            raise MessageDefinitionNotFoundError(
                "MessageDefinitionRegistry.resolve_current: exact definition not "
                f"found; name={name!r}"
            )
        return definition

    def supported_versions(self, name: MessageName) -> tuple[SchemaVersion, ...]:
        self._require_closed()
        definition = self._definitions.get(name)
        if definition is None:
            return ()
        return _version_range(definition)

    def validate_payload(
        self,
        name: MessageName,
        schema_version: SchemaVersion,
        payload: BaseModel,
    ) -> BaseModel:
        definition = self.resolve(name, schema_version)
        return revalidate_closed_frozen_model(
            payload,
            model_type=definition.payload_model(),
            location=f"MessageDefinitionRegistry[{name}@{schema_version}].payload",
        )

    def validate_current_payload(
        self,
        name: MessageName,
        payload: BaseModel,
    ) -> BaseModel:
        definition = self.resolve_current(name)
        return revalidate_closed_frozen_model(
            payload,
            model_type=definition.payload_model(),
            location=f"MessageDefinitionRegistry[{name}].current_payload",
        )

    def decode_payload(
        self,
        name: MessageName,
        schema_version: SchemaVersion,
        raw_payload: object,
    ) -> BaseModel:
        return self.resolve(name, schema_version).decode_payload(
            raw_payload,
            from_version=schema_version,
        )


def _version_range(definition: MessageDefinition) -> tuple[SchemaVersion, ...]:
    chain = definition.migration_chain
    if chain is None:
        return (definition.schema_version,)
    return tuple(
        SchemaVersion(version)
        for version in range(int(chain.baseline), int(chain.current) + 1)
    )


def _version_in_range(
    definition: MessageDefinition,
    schema_version: SchemaVersion,
) -> bool:
    chain = definition.migration_chain
    if chain is None:
        return schema_version == definition.schema_version
    return int(chain.baseline) <= int(schema_version) <= int(chain.current)


__all__ = [
    "DefinitionInstallationError",
    "DefinitionRegistryClosedError",
    "DefinitionRegistryError",
    "DefinitionRegistryNotClosedError",
    "MessageDefinitionRegistry",
]
