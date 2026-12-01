"""Committed installation boundary for canonical Message definitions."""

from __future__ import annotations

from threading import Lock
from typing import Protocol, runtime_checkable

from perdura.abi.notice.message import (
    Message,
    MessageMeta,
    revalidate_closed_frozen_model,
)
from perdura.abi.notice.message_definition import (
    MessageDefinition,
    MessageScope,
)
from perdura.abi.notice.message_name import MessageName
from perdura.abi.notice.message_transform import (
    MessagePresentation,
    MessagePresentationRegistration,
)
from perdura.abi.notice.message_visibility import MessageVisibility
from perdura.kernel.messaging.definition_publication_names import (
    CONTEXT_PLUGIN_BOUND,
    INSTANCE_PLUGIN_BOUND,
    RUN_ADMITTED,
)
from perdura.kernel.messaging.definition_registry import (
    DefinitionInstallationError,
    DefinitionRegistryError,
    MessageDefinitionRegistry,
)
from perdura.kernel.messaging.delivery_wake import (
    DeliveryWakeRule,
    keep_declared_wake,
)
from perdura.primitive.identities import LogPosition, MessageId, SchemaVersion
from pydantic import BaseModel


@runtime_checkable
class ValidatedMessageDefinitionPublication(Protocol):
    """Verified pinned-package definitions attached to one publish Message."""

    @property
    def message(self) -> Message: ...

    @property
    def definitions(self) -> tuple[MessageDefinition, ...]: ...

    @property
    def presentations(self) -> tuple[MessagePresentationRegistration, ...]: ...


@runtime_checkable
class CommittedMessageDefinitionInstaller(Protocol):
    """Composition-only capability for one committed publication boundary."""

    def validate(
        self,
        publication: ValidatedMessageDefinitionPublication,
    ) -> None: ...

    def install(
        self,
        *,
        committed_position: LogPosition,
        publication: ValidatedMessageDefinitionPublication,
    ) -> None: ...

    def install_current(
        self,
        *,
        definitions: tuple[MessageDefinition, ...],
        presentations: tuple[MessagePresentationRegistration, ...],
    ) -> None: ...


class EffectiveMessageDefinitionRegistry:
    """Stable read-only resolver over atomically replaced immutable snapshots."""

    def __init__(
        self,
        bootstrap: MessageDefinitionRegistry,
        *,
        wake_rule: DeliveryWakeRule = keep_declared_wake,
    ) -> None:
        bootstrap._require_closed()
        self._snapshot = bootstrap
        self._snapshot_lock = Lock()
        self._wake_rule = wake_rule

    @property
    def is_closed(self) -> bool:
        return True

    def snapshot(self) -> MessageDefinitionRegistry:
        """Capture the closed registry for an operation that spans checkpoints."""

        with self._snapshot_lock:
            return self._snapshot

    def _install_snapshot(self, snapshot: MessageDefinitionRegistry) -> None:
        snapshot._require_closed()
        with self._snapshot_lock:
            self._snapshot = snapshot

    def resolve(
        self,
        name: MessageName,
        schema_version: SchemaVersion,
    ) -> MessageDefinition:
        return self.snapshot().resolve(name, schema_version)

    def resolve_current(self, name: MessageName) -> MessageDefinition:
        return self.snapshot().resolve_current(name)

    def supported_versions(self, name: MessageName) -> tuple[SchemaVersion, ...]:
        return self.snapshot().supported_versions(name)

    def resolve_presentation(self, name: MessageName) -> MessagePresentation:
        return self.snapshot().resolve_presentation(name)

    def resolve_visibility(self, name: MessageName) -> MessageVisibility:
        """The registration's visibility, holding the wake this run resolves."""

        declared = self.snapshot().resolve_visibility(name)
        wake = self._wake_rule(name, declared.wake)
        if wake is declared.wake:
            return declared
        return declared.model_copy(update={"wake": wake})

    def has_presentation(self, name: MessageName) -> bool:
        return self.snapshot().has_presentation(name)

    def validate_payload(
        self,
        name: MessageName,
        schema_version: SchemaVersion,
        payload: BaseModel,
    ) -> BaseModel:
        return self.snapshot().validate_payload(name, schema_version, payload)

    def validate_current_payload(
        self,
        name: MessageName,
        payload: BaseModel,
    ) -> BaseModel:
        return self.snapshot().validate_current_payload(name, payload)

    def decode_payload(
        self,
        name: MessageName,
        schema_version: SchemaVersion,
        raw_payload: object,
    ) -> BaseModel:
        return self.snapshot().decode_payload(
            name,
            schema_version,
            raw_payload,
        )


class _CommittedMessageDefinitionInstaller:
    def __init__(self, resolver: EffectiveMessageDefinitionRegistry) -> None:
        self._resolver = resolver
        self._installation_lock = Lock()
        self._last_position = LogPosition(0)
        self._publication_ids: set[MessageId] = set()

    def validate(
        self,
        publication: ValidatedMessageDefinitionPublication,
    ) -> None:
        """Reject a conflicting candidate before its publication can append."""

        with self._installation_lock:
            self._candidate_snapshot(publication)

    def install(
        self,
        *,
        committed_position: LogPosition,
        publication: ValidatedMessageDefinitionPublication,
    ) -> None:
        if committed_position < 1:
            raise DefinitionInstallationError(
                "CommittedMessageDefinitionInstaller.install: committed_position "
                f"must be positive; committed_position={committed_position}"
            )
        with self._installation_lock:
            validated_publication_message, next_snapshot = self._candidate_snapshot(
                publication
            )
            if committed_position <= self._last_position:
                raise DefinitionInstallationError(
                    "CommittedMessageDefinitionInstaller.install: publication "
                    "positions must be monotonic; "
                    f"previous_position={self._last_position} "
                    f"committed_position={committed_position}"
                )
            publication_id = validated_publication_message.meta.id
            if publication_id in self._publication_ids:
                raise DefinitionInstallationError(
                    "CommittedMessageDefinitionInstaller.install: publication "
                    f"MessageId was already installed; message_id={publication_id!r}"
                )
            self._resolver._install_snapshot(next_snapshot)
            self._last_position = committed_position
            self._publication_ids.add(publication_id)

    def install_current(
        self,
        *,
        definitions: tuple[MessageDefinition, ...],
        presentations: tuple[MessagePresentationRegistration, ...],
    ) -> None:
        """Install artifacts derived from exact current state before Actor start."""

        with self._installation_lock:
            current_snapshot = self._resolver.snapshot()
            next_snapshot = MessageDefinitionRegistry()
            superseded_names = frozenset(definition.name for definition in definitions)
            for definition in current_snapshot._definitions_for_installation():
                if definition.name in superseded_names:
                    continue
                next_snapshot.register(definition)
            for registered in current_snapshot._presentations_for_installation():
                if registered.target in superseded_names:
                    continue
                next_snapshot.register_presentation(
                    registered.target,
                    registered.presentation,
                    owner=registered.owner,
                    visibility=registered.visibility,
                )
            for definition in definitions:
                next_snapshot.register(definition)
            for registration in presentations:
                next_snapshot.register_presentation(
                    registration.target,
                    registration.presentation,
                    owner=f"current:{registration.target}",
                    visibility=registration.visibility,
                )
            try:
                next_snapshot.close()
            except DefinitionRegistryError as error:
                raise DefinitionInstallationError(
                    "CommittedMessageDefinitionInstaller.install_current: current "
                    f"definition set is invalid; reason={error}"
                ) from error
            self._resolver._install_snapshot(next_snapshot)

    def _candidate_snapshot(
        self,
        publication: ValidatedMessageDefinitionPublication,
    ) -> tuple[Message, MessageDefinitionRegistry]:
        if not isinstance(publication, ValidatedMessageDefinitionPublication):
            raise DefinitionInstallationError(
                "CommittedMessageDefinitionInstaller: expected a validated "
                "publication capability"
            )
        publication_message = publication.message
        published_definitions = publication.definitions
        published_presentations = publication.presentations
        if not isinstance(publication_message, Message):
            raise DefinitionInstallationError(
                "CommittedMessageDefinitionInstaller: validated publication must "
                "carry one canonical Message"
            )
        validated_message = self._revalidate_publication_message(publication_message)
        if not isinstance(published_definitions, tuple) or not all(
            isinstance(definition, MessageDefinition)
            for definition in published_definitions
        ):
            raise DefinitionInstallationError(
                "CommittedMessageDefinitionInstaller: validated publication must "
                "carry a tuple of MessageDefinition values"
            )
        if not isinstance(published_presentations, tuple) or not all(
            isinstance(registration, MessagePresentationRegistration)
            for registration in published_presentations
        ):
            raise DefinitionInstallationError(
                "CommittedMessageDefinitionInstaller: validated publication must "
                "carry a tuple of MessagePresentationRegistration values"
            )
        published_names = frozenset(
            definition.name for definition in published_definitions
        )
        invalid_targets = tuple(
            registration.target
            for registration in published_presentations
            if registration.target not in published_names
        )
        if invalid_targets:
            raise DefinitionInstallationError(
                "CommittedMessageDefinitionInstaller: presentations must target "
                f"definitions in the same publication; targets={invalid_targets!r}"
            )
        publication_scope = self._publication_scope(validated_message)
        scope_mismatches = tuple(
            (definition.name, definition.scope)
            for definition in published_definitions
            if definition.scope is not publication_scope
        )
        if scope_mismatches:
            raise DefinitionInstallationError(
                "CommittedMessageDefinitionInstaller: published definition scope "
                "does not match the publication scope; "
                f"publication_id={validated_message.meta.id!r} "
                f"expected_scope={publication_scope.value!r} "
                f"mismatches={scope_mismatches!r}"
            )
        current_snapshot = self._resolver.snapshot()
        next_snapshot = MessageDefinitionRegistry()
        for definition in current_snapshot._definitions_for_installation():
            if definition.name in published_names:
                # A publication for a name the registry already carries
                # replaces that single definition; the registry never holds
                # two MessageDefinition objects for the same MessageName
                continue
            next_snapshot.register(definition)
        for registered in current_snapshot._presentations_for_installation():
            if registered.target in published_names:
                continue
            next_snapshot.register_presentation(
                registered.target,
                registered.presentation,
                owner=registered.owner,
                visibility=registered.visibility,
            )
        for definition in published_definitions:
            next_snapshot.register(definition)
        for registration in published_presentations:
            next_snapshot.register_presentation(
                registration.target,
                registration.presentation,
                owner=f"published:{registration.target}",
                visibility=registration.visibility,
            )
        try:
            next_snapshot.close()
        except DefinitionRegistryError as error:
            raise DefinitionInstallationError(
                "CommittedMessageDefinitionInstaller: candidate snapshot validation "
                f"failed; publication_id={validated_message.meta.id!r} reason={error}"
            ) from error
        return validated_message, next_snapshot

    def _revalidate_publication_message(self, message: Message) -> Message:
        if not isinstance(message.meta, MessageMeta) or not isinstance(
            message.data, BaseModel
        ):
            raise DefinitionInstallationError(
                "CommittedMessageDefinitionInstaller.install: publication Message "
                "failed deep revalidation; meta and data must be validated models"
            )
        try:
            validated_meta = revalidate_closed_frozen_model(
                message.meta,
                model_type=MessageMeta,
                location=(
                    "CommittedMessageDefinitionInstaller.install.publication.meta"
                ),
            )
            payload_type = type(message.data)
            validated_data = revalidate_closed_frozen_model(
                message.data,
                model_type=payload_type,
                location=(
                    "CommittedMessageDefinitionInstaller.install.publication.data"
                ),
            )
            return Message(meta=validated_meta, data=validated_data)
        except (AttributeError, TypeError, ValueError) as error:
            raise DefinitionInstallationError(
                "CommittedMessageDefinitionInstaller.install: publication Message "
                f"failed deep revalidation; reason={error}"
            ) from error

    def _publication_scope(self, message: Message) -> MessageScope:
        if message.meta.name in {CONTEXT_PLUGIN_BOUND, RUN_ADMITTED}:
            return MessageScope.CONTEXT
        if message.meta.name == INSTANCE_PLUGIN_BOUND:
            return MessageScope.INSTANCE
        raise DefinitionInstallationError(
            "CommittedMessageDefinitionInstaller.install: validated capability "
            "must carry instance.plugin_bound, context.plugin_bound, or "
            "run.admitted; "
            f"message_id={message.meta.id!r} name={message.meta.name!r}"
        )


def compose_effective_message_definition_registry(
    bootstrap: MessageDefinitionRegistry,
    *,
    wake_rule: DeliveryWakeRule = keep_declared_wake,
) -> tuple[
    EffectiveMessageDefinitionRegistry,
    CommittedMessageDefinitionInstaller,
]:
    """Create the resolver and its separately held composition capability."""

    resolver = EffectiveMessageDefinitionRegistry(bootstrap, wake_rule=wake_rule)
    installer = _CommittedMessageDefinitionInstaller(resolver)
    return resolver, installer


__all__ = [
    "CommittedMessageDefinitionInstaller",
    "EffectiveMessageDefinitionRegistry",
    "ValidatedMessageDefinitionPublication",
    "compose_effective_message_definition_registry",
]
