"""Instance-owned recoverable provisioning intents for ordinary Contexts."""

from __future__ import annotations

from collections.abc import Iterable
from enum import StrEnum, unique
from pathlib import PurePosixPath
from typing import Annotated, Literal, Self

from perdura.abi.context import ContextTitleSource
from perdura.abi.execution.context_creation import ContextCreationPreparation
from perdura.abi.execution.sandbox_policy import AlwaysAllowEntry
from perdura.abi.tool.availability import AgentRole
from perdura.kernel.communication.models import ContextEndpointDescriptor
from perdura.kernel.context.models import ContextDeclarations
from perdura.kernel.resource.models import ResourceRecord
from perdura.primitive.derived_index import DerivedIndex
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
)
from perdura.primitive.object_identity import ObjectKind, resolve_digest_identity
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


@unique
class ContextProvisioningPhase(StrEnum):
    INTENT = "intent"
    READY = "ready"
    DELETING = "deleting"
    DELETED = "deleted"


class ContextDeletedError(LookupError):
    """The Context existed and was deleted; only its identity remains."""

    def __init__(self, context_id: ContextId) -> None:
        self.context_id = context_id
        super().__init__(f"Context was deleted: {context_id}")

    @property
    def agent_sentence(self) -> str:
        return "That Agent was deleted; nothing of it can be addressed and nothing was changed."


type SourceOperationIdentity = tuple[ContextId | None, RunId | None, OperationId]


class ContextProvisioningIntent(BaseModel):
    """Creation inputs retained for recovery, never current work metadata."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    context_id: ContextId
    parent_context_id: ContextId | None
    # Personal, a workspace of Personal or a child below one: stated by the
    # creator, never inferred from where the Context sits.
    layer: AgentRole
    operation_id: OperationId
    source_context_id: ContextId | None = None
    source_run_id: RunId | None = None
    source_request_digest: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    title: str | None = Field(default=None, min_length=1)
    title_source: ContextTitleSource = ContextTitleSource.UNKNOWN
    # What the Agent is and answers for; creation carries no work.
    instructions: str
    creation_preparation: ContextCreationPreparation | None = None
    initial_resources: tuple[ResourceRecord, ...] = ()
    initial_responsible: ContextEndpointDescriptor
    initial_declarations: ContextDeclarations
    # A child Agent's copy of its parent's workspace grants at its creation.
    initial_workspace_grants: tuple[AlwaysAllowEntry, ...] = ()
    parent_endpoint: ContextEndpointDescriptor | None
    # An existing Host folder this workspace works in instead of its own
    # directory; recorded resolved, and never owned or removed by the Context.
    workspace_folder: str | None = Field(default=None, min_length=1)

    @model_validator(mode="before")
    @classmethod
    def _read_retired_goal(cls, data: object) -> object:
        # Intents recorded while a Context had a goal carry its text as
        # `goal` and its call signature as `goal_signature`.
        if not isinstance(data, dict) or not {"goal", "goal_signature"} & data.keys():
            return data
        recorded = dict(data)
        recorded.pop("goal_signature", None)
        if "goal" in recorded:
            recorded.setdefault("instructions", recorded.pop("goal"))
        return recorded

    @property
    def source_operation_identity(
        self,
    ) -> tuple[ContextId | None, RunId | None, OperationId]:
        return self.source_context_id, self.source_run_id, self.operation_id

    @field_validator("title")
    @classmethod
    def valid_title(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if not value.strip():
            raise ValueError("Provisioned Context title cannot be blank")
        return value.strip()

    @model_validator(mode="after")
    def valid_parent(self) -> Self:
        if self.source_run_id is not None and self.source_context_id is None:
            raise ValueError("Provisioning source Run requires its actual Context")
        if self.context_id == self.parent_context_id:
            raise ValueError("A Context cannot be provisioned beneath itself")
        if self.initial_responsible.context_id != self.context_id:
            raise ValueError("Initial responsible endpoint belongs to another Context")
        if (self.layer is AgentRole.PERSONAL) != (self.parent_context_id is None):
            raise ValueError("Personal, and only Personal, has no parent Context")
        if self.parent_context_id is None:
            if self.parent_endpoint is not None:
                raise ValueError("A root Context cannot have a parent endpoint")
        elif (
            self.parent_endpoint is None
            or self.parent_endpoint.context_id != self.parent_context_id
        ):
            raise ValueError("Child provisioning requires its actual parent endpoint")
        if self.workspace_folder is not None and (
            self.layer is not AgentRole.WORKSPACE
            or not PurePosixPath(self.workspace_folder).is_absolute()
        ):
            raise ValueError(
                "A workspace folder is an absolute path of a workspace of Personal"
            )
        return self


class ContextDirectoryEntry(BaseModel):
    """A provisioned Context that has not been deleted."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    intent: ContextProvisioningIntent
    provisioning_message_id: MessageId
    phase: Literal[
        ContextProvisioningPhase.INTENT,
        ContextProvisioningPhase.READY,
        ContextProvisioningPhase.DELETING,
    ] = ContextProvisioningPhase.INTENT
    opened_message_id: MessageId | None = None

    @model_validator(mode="after")
    def valid_acknowledgement(self) -> Self:
        if (self.phase is ContextProvisioningPhase.INTENT) != (
            self.opened_message_id is None
        ):
            raise ValueError("Ready Context requires its actual opened acknowledgement")
        return self


class ContextTombstone(BaseModel):
    """What the directory keeps of a deleted Context: its identities only.

    `context_id` lets a read answer deleted rather than not found, and the
    source operation identity keeps a retried provisioning operation from
    provisioning the Context again.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    phase: Literal[ContextProvisioningPhase.DELETED] = ContextProvisioningPhase.DELETED
    context_id: ContextId
    provisioning_message_id: MessageId
    source_context_id: ContextId | None
    source_run_id: RunId | None
    operation_id: OperationId
    deleted_at: OccurredAt

    @property
    def source_operation_identity(self) -> SourceOperationIdentity:
        return self.source_context_id, self.source_run_id, self.operation_id


type ContextDirectoryRecord = Annotated[
    ContextDirectoryEntry | ContextTombstone, Field(discriminator="phase")
]


def directory_record_context_id(
    record: ContextDirectoryEntry | ContextTombstone,
) -> ContextId:
    if isinstance(record, ContextTombstone):
        return record.context_id
    return record.intent.context_id


class ContextDirectory(BaseModel):
    """Every provisioned Context, live in `entries` and deleted in `deleted`."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    personal_context_id: ContextId | None = None
    entries: tuple[ContextDirectoryEntry, ...] = ()
    deleted: tuple[ContextTombstone, ...] = ()

    @model_validator(mode="after")
    def valid_identities(self) -> Self:
        live_context_ids = tuple(entry.intent.context_id for entry in self.entries)
        context_ids = (
            *live_context_ids,
            *(tombstone.context_id for tombstone in self.deleted),
        )
        operation_ids = (
            *(entry.intent.source_operation_identity for entry in self.entries),
            *(tombstone.source_operation_identity for tombstone in self.deleted),
        )
        provisioning_ids = (
            *(entry.provisioning_message_id for entry in self.entries),
            *(tombstone.provisioning_message_id for tombstone in self.deleted),
        )
        if (
            len(set(context_ids)) != len(context_ids)
            or len(set(operation_ids)) != len(operation_ids)
            or len(set(provisioning_ids)) != len(provisioning_ids)
        ):
            raise ValueError("Context directory identities must be unique")
        roots = tuple(
            entry.intent.context_id
            for entry in self.entries
            if entry.intent.layer is AgentRole.PERSONAL
        )
        expected = (
            (self.personal_context_id,) if self.personal_context_id is not None else ()
        )
        if roots != expected:
            raise ValueError("Personal Context must be the directory's sole root")
        if any(
            entry.intent.parent_context_id is not None
            and entry.intent.parent_context_id not in live_context_ids
            for entry in self.entries
        ):
            raise ValueError("A Context directory parent must already be provisioned")
        if self.personal_context_id in {
            tombstone.context_id for tombstone in self.deleted
        }:
            raise ValueError("The personal Context cannot be deleted")
        parents = {
            entry.intent.context_id: entry.intent.parent_context_id
            for entry in self.entries
        }
        rooted: set[ContextId] = set()
        for owner in parents:
            path: set[ContextId] = set()
            pending: ContextId | None = owner
            while pending is not None and pending not in rooted:
                if pending in path:
                    raise ValueError("Context directory parent links contain a cycle")
                path.add(pending)
                pending = parents[pending]
            rooted.update(path)
        return self

    def entry(self, context_id: ContextId) -> ContextDirectoryEntry | None:
        entries = _DIRECTORY_ENTRIES.of(
            self, lambda: {entry.intent.context_id: entry for entry in self.entries}
        )
        return entries.get(context_id)

    def context_for_source(
        self, source_operation_identity: SourceOperationIdentity
    ) -> ContextId | None:
        """Return the Context already provisioned for one creation operation.

        A retry, and a Context minted in the long form before the short form,
        resolves here by its stored operation identity; deleted Contexts keep
        theirs so a retry never provisions again.
        """

        for entry in self.entries:
            if entry.intent.source_operation_identity == source_operation_identity:
                return entry.intent.context_id
        for tombstone in self.deleted:
            if tombstone.source_operation_identity == source_operation_identity:
                return tombstone.context_id
        return None

    def mint_context_id(
        self, digest: str, source_operation_identity: SourceOperationIdentity
    ) -> ContextId:
        """Derive the Context identity of one creation intent inside the writer.

        The same operation resolves to its stored identity. Another operation
        that meets the same short characters extends deterministically.
        """

        return ContextId(
            resolve_digest_identity(
                ObjectKind.AGENT,
                digest,
                existing=self.context_for_source(source_operation_identity),
                held_by_other=lambda candidate: (
                    self.entry(ContextId(candidate)) is not None
                    or self.tombstone(ContextId(candidate)) is not None
                ),
            )
        )

    def tombstone(self, context_id: ContextId) -> ContextTombstone | None:
        return next(
            (item for item in self.deleted if item.context_id == context_id), None
        )

    def descendant_context_ids(self, context_id: ContextId) -> tuple[ContextId, ...]:
        """Read the immutable directory's explicit parent links in directory order.

        A deleted Context has no live descendant: delete removes a whole
        subtree, so a tombstone keeps no parent link.
        """
        if self.entry(context_id) is None:
            raise LookupError("Context is absent from the canonical directory")
        children: dict[ContextId, list[ContextId]] = {}
        for entry in self.entries:
            parent = entry.intent.parent_context_id
            if parent is not None:
                children.setdefault(parent, []).append(entry.intent.context_id)
        pending = list(children.get(context_id, ()))
        for descendant in pending:
            pending.extend(children.get(descendant, ()))
        descendants = set(pending)
        return tuple(
            entry.intent.context_id
            for entry in self.entries
            if entry.intent.context_id in descendants
        )


def admit_context_intent(
    directory: ContextDirectory,
    intent: ContextProvisioningIntent,
    message_id: MessageId,
) -> ContextDirectory:
    for tombstone in directory.deleted:
        if (
            tombstone.source_operation_identity == intent.source_operation_identity
            or tombstone.context_id == intent.context_id
            or tombstone.provisioning_message_id == message_id
        ):
            raise ValueError("A deleted Context is not provisioned again")
    for entry in directory.entries:
        if entry.intent.source_operation_identity == intent.source_operation_identity:
            if entry.intent != intent:
                raise ValueError(
                    "Provisioning operation reused with different creation inputs"
                )
            return directory
        if entry.intent.context_id == intent.context_id:
            raise ValueError(
                "Context identity already belongs to another creation operation"
            )
        if entry.provisioning_message_id == message_id:
            raise ValueError(
                "Provisioning Message identity already belongs to another Context"
            )
    if intent.layer is AgentRole.PERSONAL:
        if directory.personal_context_id is not None:
            raise ValueError("The Instance already has its ordinary personal Context")
    else:
        parent = next(
            (
                entry
                for entry in directory.entries
                if entry.intent.context_id == intent.parent_context_id
            ),
            None,
        )
        if parent is None or parent.phase is not ContextProvisioningPhase.READY:
            raise ValueError(
                "Parent Context must acknowledge its provisioned store first"
            )
        if (intent.layer is AgentRole.WORKSPACE) != (
            parent.intent.layer is AgentRole.PERSONAL
        ):
            raise ValueError("A workspace, and only a workspace, belongs to Personal")
    return ContextDirectory(
        personal_context_id=intent.context_id
        if intent.layer is AgentRole.PERSONAL
        else directory.personal_context_id,
        entries=(
            *directory.entries,
            ContextDirectoryEntry(intent=intent, provisioning_message_id=message_id),
        ),
        deleted=directory.deleted,
    )


def acknowledge_context_ready(
    directory: ContextDirectory,
    context_id: ContextId,
    provisioning_message_id: MessageId,
    opened_message_id: MessageId,
) -> ContextDirectory:
    entry = next(
        (entry for entry in directory.entries if entry.intent.context_id == context_id),
        None,
    )
    if entry is None:
        raise LookupError(f"Context provisioning intent is absent: {context_id}")
    if entry.provisioning_message_id != provisioning_message_id:
        raise ValueError(
            "Context readiness acknowledgement names another provisioning intent"
        )
    if entry.phase is not ContextProvisioningPhase.INTENT:
        if entry.opened_message_id != opened_message_id:
            raise ValueError(
                "Context readiness was acknowledged by another opened Message"
            )
        return directory
    acknowledged = ContextDirectoryEntry(
        intent=entry.intent,
        provisioning_message_id=entry.provisioning_message_id,
        phase=ContextProvisioningPhase.READY,
        opened_message_id=opened_message_id,
    )
    return ContextDirectory(
        personal_context_id=directory.personal_context_id,
        entries=tuple(
            acknowledged if candidate is entry else candidate
            for candidate in directory.entries
        ),
        deleted=directory.deleted,
    )


def deletion_subtree(
    directory: ContextDirectory, context_id: ContextId
) -> tuple[ContextId, ...]:
    """The Context and every descendant, the root first, in directory order."""

    return (context_id, *directory.descendant_context_ids(context_id))


def mark_contexts_deleting(
    directory: ContextDirectory, context_ids: tuple[ContextId, ...]
) -> ContextDirectory:
    """Mark one whole READY subtree DELETING before any of its files go."""

    _require_whole_subtree(directory, context_ids)
    pending = frozenset(context_ids)
    entries: list[ContextDirectoryEntry] = []
    changed = False
    for entry in directory.entries:
        if entry.intent.context_id not in pending:
            entries.append(entry)
            continue
        if entry.phase is ContextProvisioningPhase.INTENT:
            raise ValueError("A Context is deleted only after its store is ready")
        if entry.phase is ContextProvisioningPhase.READY:
            changed = True
            entry = entry.model_copy(
                update={"phase": ContextProvisioningPhase.DELETING}
            )
        entries.append(entry)
    if not changed:
        return directory
    return ContextDirectory(
        personal_context_id=directory.personal_context_id,
        entries=tuple(entries),
        deleted=directory.deleted,
    )


def mark_contexts_deleted(
    directory: ContextDirectory,
    context_ids: tuple[ContextId, ...],
    deleted_at: OccurredAt,
) -> ContextDirectory:
    """Replace one whole DELETING subtree by its identity tombstones."""

    _require_whole_subtree(directory, context_ids)
    pending = frozenset(context_ids)
    removed = tuple(
        entry for entry in directory.entries if entry.intent.context_id in pending
    )
    if any(entry.phase is not ContextProvisioningPhase.DELETING for entry in removed):
        raise ValueError("Only a Context marked deleting becomes a tombstone")
    return ContextDirectory(
        personal_context_id=directory.personal_context_id,
        entries=tuple(
            entry
            for entry in directory.entries
            if entry.intent.context_id not in pending
        ),
        deleted=(
            *directory.deleted,
            *(
                ContextTombstone(
                    context_id=entry.intent.context_id,
                    provisioning_message_id=entry.provisioning_message_id,
                    source_context_id=entry.intent.source_context_id,
                    source_run_id=entry.intent.source_run_id,
                    operation_id=entry.intent.operation_id,
                    deleted_at=deleted_at,
                )
                for entry in removed
            ),
        ),
    )


def _require_whole_subtree(
    directory: ContextDirectory, context_ids: Iterable[ContextId]
) -> None:
    named = tuple(context_ids)
    if not named:
        raise ValueError("A deletion names at least its root Context")
    if directory.entry(named[0]) is None:
        raise LookupError(f"Context is absent from the canonical directory: {named[0]}")
    if named[0] == directory.personal_context_id:
        raise ValueError("The personal Context cannot be deleted")
    if named != deletion_subtree(directory, named[0]):
        raise ValueError("A deletion names exactly one whole subtree, root first")


_DIRECTORY_ENTRIES: DerivedIndex[
    ContextDirectory, dict[ContextId, ContextDirectoryEntry]
] = DerivedIndex()
