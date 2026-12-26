"""Native access failures shared by Context application and runtime boundaries."""

from __future__ import annotations

from enum import StrEnum, unique
from typing import NamedTuple, Protocol

from perdura.abi.context import ContextAvailability, ContextLifecycle
from perdura.abi.context_resources import SharedContextResource
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.execution.workdir import FileAccess
from perdura.abi.json import JsonObject
from perdura.abi.observability import ContextOwnerFailure, ContextUnavailableCause
from perdura.abi.tool.handle_status import ReferenceState
from perdura.kernel.actor.log_advance import ContextChanges
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.models import ContextMetadata
from perdura.kernel.context.open_lineage import ContextLifecycleRefused
from perdura.kernel.context.reads import ContextReads
from perdura.kernel.context.resolution import ContextLineage
from perdura.kernel.context.resource_access import context_resource_access
from perdura.kernel.instance.context_provisioning import (
    ContextDeletedError,
    ContextDirectory,
    ContextDirectoryEntry,
    ContextGoneError,
    ContextProvisioningPhase,
)
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.message_log import (
    AppendReceipt,
    MessageLogPage,
    PositionedMessage,
)
from perdura.primitive.identities import (
    ContextId,
    ExportId,
    LogPosition,
    MessageId,
    RunId,
)
from pydantic import BaseModel, ConfigDict


class ContextNotFoundError(ContextGoneError):
    def __init__(self, context_id: ContextId) -> None:
        self.context_id = context_id
        super().__init__(f"Context does not exist: {context_id}")


@unique
class ContextDeletionRefusalReason(StrEnum):
    PERSONAL_ROOT = "personal_root"
    MEMBER_NOT_CLOSED = "member_not_closed"
    LIVE_REFERENCE = "live_reference"


class ContextDeletionBlocker(BaseModel):
    """One fact that stops a delete: a member, or a reference into the subtree."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    context_id: ContextId
    lifecycle: ContextLifecycle
    run_id: RunId | None = None
    reference_id: MessageId | None = None
    export_id: ExportId | None = None
    source_context_id: ContextId | None = None


class ContextDeletionRefused(ContextCommandRefused):
    """A delete was refused before anything changed; `blockers` name why."""

    def __init__(
        self,
        *,
        reason: ContextDeletionRefusalReason,
        context_id: ContextId,
        blockers: tuple[ContextDeletionBlocker, ...],
    ) -> None:
        self.reason = reason
        self.context_id = context_id
        self.blockers = blockers
        super().__init__(
            f"{reason.value}: Context {context_id} cannot be deleted; "
            f"blockers={len(blockers)}"
        )

    def detail(self) -> JsonObject:
        return {
            "reason": self.reason.value,
            "context_id": self.context_id,
            "blockers": [
                blocker.model_dump(mode="json", exclude_none=True)
                for blocker in self.blockers
            ],
        }


class DamagedRow(NamedTuple):
    """The kind and the key of a stored row that does not read."""

    kind: str
    key: str


class ContextRuntimeUnavailableError(RuntimeError):
    """`context_id` names the Context whose owner cannot serve.

    A quarantined owner states its typed cause; a transient exclusion such as
    deletion or shutdown states none.
    """

    def __init__(
        self,
        context_id: ContextId,
        *,
        cause: ContextUnavailableCause | None = None,
        failure: ContextOwnerFailure | None = None,
        plugins: tuple[str, ...] = (),
        record: DamagedRow | None = None,
    ) -> None:
        if failure is not None and cause is not ContextUnavailableCause.OWNER_FAILED:
            raise ValueError(
                "A Context owner failure kind requires the owner_failed cause"
            )
        self.context_id = context_id
        self.cause = cause
        self.failure = failure
        self.plugins = plugins
        self.record = record
        named = "" if record is None else f"; kind={record.kind!r} key={record.key!r}"
        super().__init__(f"Context owner is unavailable: {context_id}{named}")

    def detail(self) -> JsonObject:
        """The typed facts every boundary states about this owner."""

        detail: JsonObject = {"context_id": self.context_id}
        if self.cause is not None:
            detail["cause"] = self.cause.value
            detail["plugins"] = list(self.plugins)
        if self.failure is not None:
            detail["failure"] = self.failure.value
        if self.record is not None:
            detail["record"] = {"kind": self.record.kind, "key": self.record.key}
        return detail

    @property
    def _broken(self) -> str:
        if self.cause is ContextUnavailableCause.DEFINITION_PIN_UNAVAILABLE:
            return (
                "the Plugin packages it is bound to are missing from the Catalog "
                f"({', '.join(self.plugins)})"
            )
        if self.failure is ContextOwnerFailure.RECORDS_INVALID:
            named = "" if self.record is None else f" ({' '.join(self.record)})"
            return f"a stored record it needs is damaged{named}"
        if self.failure is ContextOwnerFailure.STORE_FAILED:
            return "its store could not be read or written"
        return "its owner stopped with an error"

    @property
    def lasting_reason(self) -> str | None:
        """Why the Context cannot open, unless it may open when tried again."""

        if self.cause is None or (
            self.failure is not None and self.failure.is_tried_again
        ):
            return None
        return self._broken

    @property
    def agent_sentence(self) -> str:
        """The fact an Agent reads when a call addressed this Context."""

        subject = f"Agent {self.context_id} is unavailable"
        if self.cause is ContextUnavailableCause.DEFINITION_PIN_UNAVAILABLE:
            return f"{subject}: {self._broken}."
        if self.cause is ContextUnavailableCause.PARENT_UNAVAILABLE:
            return f"{subject}: a Context above it cannot open."
        if self.cause is ContextUnavailableCause.OWNER_FAILED:
            if self.failure is ContextOwnerFailure.RECORDS_INVALID:
                return f"{subject}: {self._broken}."
            tried_again = {
                ContextOwnerFailure.STORE_NOT_OPENED: "its store could not be opened, for a reason the system did not give",
                ContextOwnerFailure.OPEN_FILES_EXHAUSTED: "Perdura has no open files left",
                ContextOwnerFailure.MEMORY_EXHAUSTED: "Perdura has no memory left",
                ContextOwnerFailure.DISK_FULL: "the disk is full",
            }
            if self.failure in tried_again:
                return (
                    f"{subject}: {tried_again[self.failure]}. Perdura tries it "
                    "again until it opens."
                )
            return f"{subject}: {self._broken}. It stays unavailable until Perdura restarts."
        return f"{subject} right now."

    def seen_from(
        self, context_id: ContextId
    ) -> tuple[
        ContextUnavailableCause | None, ContextOwnerFailure | None, tuple[str, ...]
    ]:
        """The cause, owner failure and missing packages as `context_id` sees them.

        When the owner that cannot serve is an ancestor's, the cause is that
        ancestor; its failure and packages belong to the ancestor.
        """

        if context_id == self.context_id:
            return self.cause, self.failure, self.plugins
        if self.cause is None:
            return None, None, ()
        return ContextUnavailableCause.PARENT_UNAVAILABLE, None, ()

    def agent_handle_fields(self, context_id: ContextId) -> JsonObject:
        """What an AgentHandle on `context_id` knows while this owner cannot serve.

        It is unavailable, with the sentence a call through it is refused
        with. When the owner that cannot serve is an ancestor's, the cause is
        that ancestor. A stated cause keeps it unavailable for this Host
        lifetime, so the reference is present; without one the owner may
        serve again and nobody can tell whether it is there.
        """

        cause, failure, _plugins = self.seen_from(context_id)
        fields: JsonObject = {
            "context_id": context_id,
            "availability": ContextAvailability.UNAVAILABLE.value,
            "unavailable_reason": self.agent_sentence,
            "reference": (
                ReferenceState.PRESENT if cause is not None else ReferenceState.UNKNOWN
            ).value,
        }
        if cause is not None:
            fields["unavailable_cause"] = cause.value
        if failure is not None:
            fields["unavailable_failure"] = failure.value
        return fields


class SavedContentLost(ContextRuntimeUnavailableError):
    """One record of a Context cannot be read, because its saved file is gone."""

    @property
    def agent_sentence(self) -> str:
        named = "" if self.record is None else f" ({' '.join(self.record)})"
        return f"The saved content is lost: its file is gone{named}."


def known_context_entry(
    directory: ContextDirectory, context_id: ContextId
) -> ContextDirectoryEntry:
    entry = directory.entry(context_id)
    if entry is None:
        if directory.tombstone(context_id) is not None:
            raise ContextDeletedError(context_id)
        raise ContextNotFoundError(context_id)
    if entry.phase is ContextProvisioningPhase.DELETING:
        raise ContextDeletedError(context_id)
    return entry


def ready_context_entry(
    directory: ContextDirectory, context_id: ContextId
) -> ContextDirectoryEntry:
    entry = known_context_entry(directory, context_id)
    if entry.phase is not ContextProvisioningPhase.READY:
        raise ContextRuntimeUnavailableError(context_id)
    return entry


def require_context_metadata_owner(
    metadata: ContextMetadata, entry: ContextDirectoryEntry
) -> None:
    if (
        metadata.context_id != entry.intent.context_id
        or metadata.parent_context_id != entry.intent.parent_context_id
        or metadata.provisioning_message_id != entry.provisioning_message_id
    ):
        raise ValueError("Recovered Context does not match its Instance directory")
    if (
        entry.phase is ContextProvisioningPhase.READY
        and metadata.opened_message_id != entry.opened_message_id
    ):
        raise ValueError("Recovered Context has a different opening acknowledgement")


class ContextAccessDenied(PermissionError):
    """The authenticated principal cannot exercise the requested Context capability."""


class ContextLineageNotOpen(ContextAccessDenied):
    """Access refused because the Context or an ancestor is not open.

    It carries the one typed lifecycle refusal, so every boundary states
    which Context and which lifecycle refused, whatever path refused it.
    """

    def __init__(self, refusal: ContextLifecycleRefused) -> None:
        self.refusal = refusal
        super().__init__(str(refusal))


def require_context_control_access(
    lineage: ContextLineage, grantee: ContextId, access: FileAccess
) -> None:
    """Apply the same source-owned grant to admitted Agent and Event effects."""
    granted = context_resource_access(lineage, grantee, SharedContextResource.CONTEXT)
    if granted is None or (
        access is FileAccess.READ_WRITE and granted is not FileAccess.READ_WRITE
    ):
        raise ContextAccessDenied(
            "Context target requires an explicit matching control grant"
        )


class ContextLogAdvanceSubscription(Protocol):
    """Body-free wake hints; canonical Message bodies remain in the owner log."""

    async def receive(self) -> LogPosition: ...

    async def aclose(self) -> None: ...


class ContextChangeSubscription(Protocol):
    """Which Contexts advanced since the previous receive, without bodies."""

    async def receive(self) -> ContextChanges: ...

    async def aclose(self) -> None: ...


class ContextActorAccess(ContextReads, Protocol):
    """Internal capability for already-admitted execution, never an ingress grant."""

    async def submit(
        self, context_id: ContextId, command: Command, *, deadline: LocalDeadline
    ) -> AppendReceipt: ...

    def require_available(self, context_id: ContextId) -> None:
        """Raise `ContextRuntimeUnavailableError` when its owner cannot serve."""
        ...

    def subscribe(self, context_id: ContextId) -> ContextLogAdvanceSubscription: ...

    async def get_message(
        self, context_id: ContextId, message_id: MessageId
    ) -> PositionedMessage | None: ...

    async def read_after(
        self, context_id: ContextId, position: LogPosition, *, limit: int
    ) -> MessageLogPage: ...
