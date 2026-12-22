"""Precommit validation and postcommit installation of live definitions."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol, runtime_checkable

from perdura.abi.notice.message import Message
from perdura.abi.notice.message_definition import MessageDefinition
from perdura.abi.notice.message_transform import MessagePresentationRegistration
from perdura.kernel.messaging.definition_installation import (
    CommittedMessageDefinitionInstaller,
    ValidatedMessageDefinitionPublication,
)
from perdura.kernel.messaging.definition_publication_names import (
    CONTEXT_PLUGIN_BOUND,
    INFERENCE_ADMITTED,
    INSTANCE_PLUGIN_BOUND,
    RUN_ADMITTED,
)
from perdura.kernel.messaging.definition_registry import DefinitionInstallationError
from perdura.kernel.messaging.message_log import AppendReceipt
from perdura.primitive.identities import LogPosition
from pydantic import BaseModel


class DefinitionPublicationError(RuntimeError):
    """A live definition publication violates its commit contract."""


class CommittedDefinitionInstallationFailed(RuntimeError):
    """A prevalidated publication could not install after durable commit."""


@dataclass(frozen=True)
class CurrentMessageDefinitionArtifacts:
    """Pinned definitions derived from one Actor's exact current state."""

    definitions: tuple[MessageDefinition, ...]
    presentations: tuple[MessagePresentationRegistration, ...]


@runtime_checkable
class MessageDefinitionPublicationLoader(Protocol):
    """Verify publication packages against the Actor's admitted owner state."""

    async def load(
        self,
        message: Message,
        state: BaseModel,
    ) -> ValidatedMessageDefinitionPublication: ...


@runtime_checkable
class StartupMessageDefinitionLoader(
    MessageDefinitionPublicationLoader,
    Protocol,
):
    """Composition capability for live publications and current-state startup."""

    async def load_current(
        self,
        state: BaseModel,
    ) -> CurrentMessageDefinitionArtifacts: ...


def _is_publication(message: Message) -> bool:
    return message.meta.name in {
        CONTEXT_PLUGIN_BOUND,
        INFERENCE_ADMITTED,
        RUN_ADMITTED,
        INSTANCE_PLUGIN_BOUND,
    }


async def prepare_definition_publications(
    messages: tuple[Message, ...],
    admitted_state: BaseModel,
    loader: MessageDefinitionPublicationLoader,
    installer: CommittedMessageDefinitionInstaller,
) -> tuple[ValidatedMessageDefinitionPublication, ...]:
    """Verify every publication package before its owning batch can commit."""

    publications: list[ValidatedMessageDefinitionPublication] = []
    for message in messages:
        if not _is_publication(message):
            continue
        publication = await loader.load(message, admitted_state)
        if publication.message.meta.id != message.meta.id:
            raise DefinitionPublicationError(
                "definition_publication.py:prepare_definition_publications loader "
                "returned another publication Message; "
                f"expected_message_id={message.meta.id!r} "
                f"actual_message_id={publication.message.meta.id!r}"
            )
        installer.validate(publication)
        publications.append(publication)
    return tuple(publications)


def install_committed_definition_publications(
    *,
    receipt: AppendReceipt,
    messages: tuple[Message, ...],
    publications: tuple[ValidatedMessageDefinitionPublication, ...],
    installer: CommittedMessageDefinitionInstaller,
) -> None:
    """Install prepared publications at their committed batch positions."""

    publications_by_id = {
        publication.message.meta.id: publication for publication in publications
    }
    expected_ids = tuple(
        message.meta.id for message in messages if _is_publication(message)
    )
    if tuple(publications_by_id) != expected_ids:
        raise DefinitionPublicationError(
            "definition_publication.py:install_committed_definition_publications "
            "requires one prepared publication per committed publication Message; "
            f"expected_ids={expected_ids!r} "
            f"actual_ids={tuple(publications_by_id)!r}"
        )
    for index, message in enumerate(messages):
        publication = publications_by_id.get(message.meta.id)
        if publication is None:
            continue
        committed_position = LogPosition(receipt.first_position + index)
        try:
            installer.install(
                committed_position=committed_position,
                publication=publication,
            )
        except DefinitionInstallationError as error:
            raise CommittedDefinitionInstallationFailed(
                "definition_publication.py:install_committed_definition_publications "
                "failed after durable commit; "
                f"committed_position={committed_position} "
                f"message_id={message.meta.id!r} reason={error}"
            ) from error


__all__ = [
    "CommittedDefinitionInstallationFailed",
    "CurrentMessageDefinitionArtifacts",
    "DefinitionPublicationError",
    "MessageDefinitionPublicationLoader",
    "StartupMessageDefinitionLoader",
    "install_committed_definition_publications",
    "prepare_definition_publications",
]
