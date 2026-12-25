"""Append-only persistence port for canonical Messages."""

from __future__ import annotations

from pathlib import Path

from perdura.abi.notice.message import Message
from perdura.abi.notice.message_definition import MessageScope
from perdura.kernel.messaging.command import CommandFingerprint
from perdura.primitive.identities import (
    CommandId,
    CommandName,
    LogPosition,
    MessageId,
    OccurredAt,
    SchemaVersion,
)
from pydantic import BaseModel, ConfigDict, Field, model_validator

type FramedMessage = tuple[SchemaVersion, Message]
type PositionedMessage = tuple[LogPosition, SchemaVersion, Message]
type MessageLogPage = tuple[PositionedMessage, ...]


class MessageTimeKey(BaseModel):
    """Exclusive recorded-time position within one named Message stream."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    occurred_at: OccurredAt = Field(strict=True)
    sequence: LogPosition = Field(strict=True, gt=0)
    subposition: int | None = Field(default=None, strict=True, ge=0)


class AppendReceipt(BaseModel):
    """Positions allocated by one committed non-empty Message batch."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    first_position: LogPosition
    last_position: LogPosition
    message_ids: tuple[MessageId, ...]

    @model_validator(mode="after")
    def _validate_batch_positions(self) -> AppendReceipt:
        expected_size = self.last_position - self.first_position + 1
        if (
            self.first_position < 1
            or expected_size < 1
            or expected_size != len(self.message_ids)
        ):
            raise ValueError(
                "AppendReceipt: positions must describe one non-empty contiguous "
                "batch; "
                f"first_position={self.first_position} "
                f"last_position={self.last_position} "
                f"message_count={len(self.message_ids)}"
            )
        return self


class CommandCommitReceipt(BaseModel):
    """Definition-independent evidence for one committed Command batch."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    command_fingerprint: CommandFingerprint
    receipt: AppendReceipt


class MessageLogError(RuntimeError):
    """Base error for MessageLog boundary failures."""


class CommandIdReuseDetected(MessageLogError):
    """The same CommandId was presented with a different fingerprint."""

    def __init__(
        self,
        *,
        command_id: CommandId,
        command_name: CommandName,
        stored_fingerprint: CommandFingerprint,
        requested_fingerprint: CommandFingerprint,
    ) -> None:
        self.command_id = command_id
        self.command_name = command_name
        self.stored_fingerprint = stored_fingerprint
        self.requested_fingerprint = requested_fingerprint
        super().__init__(
            "MessageLog.commit_batch: CommandId fingerprint mismatch; "
            f"command_id={command_id!r} "
            f"command_name={command_name!r} "
            f"stored_fingerprint={stored_fingerprint!r} "
            f"requested_fingerprint={requested_fingerprint!r}"
        )


class ConcurrentWriterDetected(MessageLogError):
    """The scoped log advanced after its owning Actor captured a position."""

    def __init__(
        self,
        *,
        expected_position: LogPosition,
        actual_position: LogPosition,
    ) -> None:
        self.expected_position = expected_position
        self.actual_position = actual_position
        super().__init__(
            "MessageLog.commit_batch: stale expected LogPosition; "
            f"expected_position={expected_position} actual_position={actual_position}"
        )


class LegacyRuntimeStateDetected(MessageLogError):
    """A database is not an exact current-generation MessageLog store."""

    def __init__(
        self,
        *,
        path: Path,
        detected_tables: tuple[str, ...],
        actual_generation: int,
        expected_generation: int,
        reason: str,
        headline: str = (
            "MessageLog.open: runtime store is not the exact current generation"
        ),
    ) -> None:
        self.path = path
        self.detected_tables = detected_tables
        self.actual_generation = actual_generation
        self.expected_generation = expected_generation
        self.reason = reason
        super().__init__(
            f"{headline}; "
            f"path={path} reason={reason} detected_tables={detected_tables!r} "
            f"actual_generation={actual_generation} "
            f"expected_generation={expected_generation}. "
            "Open the selected Instance through its readiness boundary; exact-current "
            "MessageLog adapters never migrate or partially open stores."
        )


class MessageLogValidationFailed(MessageLogError):
    """A caller supplied a value that cannot cross the MessageLog boundary."""

    def __init__(self, *, location: str, reason: str, context: str) -> None:
        self.location = location
        self.reason = reason
        self.context = context
        super().__init__(
            f"{location}: MessageLog boundary validation failed; "
            f"reason={reason} context={context}"
        )


class MessageLogOperationFailed(MessageLogError):
    """The persistence adapter could not complete one named operation."""

    def __init__(self, *, location: str, path: Path, reason: str) -> None:
        self.location = location
        self.path = path
        self.reason = reason
        super().__init__(
            f"{location}: MessageLog persistence operation failed; "
            f"path={str(path)!r} reason={reason}"
        )


class MessageLogCommitRolledBack(MessageLogOperationFailed):
    """A commit lacked a machine resource, and nothing of it was kept.

    The store is intact and its writer goes on, so only the request fails.
    """


class MessageLogCapabilityUnavailable(MessageLogError):
    """The admitted store lacks a declared optional read capability."""

    def __init__(self, *, location: str, path: Path, capability: str) -> None:
        self.location = location
        self.path = path
        self.capability = capability
        super().__init__(
            f"{location}: MessageLog capability unavailable; "
            f"path={str(path)!r} capability={capability!r}"
        )


class MessageLogClosed(MessageLogError):
    """The log was closed before this operation reached it.

    Closure is a lifecycle boundary, not a fault: an Actor whose runtime is
    being released closes its log while readers may still be following it, so a
    reader that observes this has reached the end of what this log can tell it.
    """

    def __init__(self, *, location: str, path: Path, scope: MessageScope) -> None:
        self.location = location
        self.path = path
        self.scope = scope
        super().__init__(
            f"{location}: MessageLog is closed; "
            f"path={str(path)!r} scope={scope.value!r}"
        )


class StoreRefused(MessageLogError):
    """The rows of a store do not read, or belong to another owner."""

    def __init__(self, *, path: Path, scope: MessageScope, reason: str) -> None:
        self.path = path
        self.scope = scope
        self.reason = reason
        super().__init__(
            "The store cannot serve its owner; "
            f"path={str(path)!r} scope={scope.value!r} reason={reason}"
        )


class StoredRowInvalid(MessageLogError):
    """One stored object is not what a Command wrote, or not what this build reads."""

    def __init__(
        self, *, kind: str, key: str, reason: str, number: int | None = None
    ) -> None:
        self.kind = kind
        self.key = key
        self.reason = reason
        # The order in which the row was first put, which says where to read on.
        self.number = number
        super().__init__(
            f"A stored row does not read; kind={kind!r} key={key!r} reason={reason}"
        )


class MessageLogDecodeFailed(LegacyRuntimeStateDetected):
    """One stored row cannot be decoded under the exact scoped definition set."""

    def __init__(
        self,
        *,
        path: Path,
        scope: MessageScope,
        position: LogPosition,
        message_id: str,
        name: str,
        actual_version: int,
        supported_versions: tuple[int, ...],
        actual_generation: int,
        expected_generation: int,
        reason: str,
    ) -> None:
        self.scope = scope
        self.position = position
        self.message_id = message_id
        self.name = name
        self.actual_version = actual_version
        self.supported_versions = supported_versions
        decode_context = (
            f"scope={scope.value} seq={position} message_id={message_id!r} "
            f"name={name!r} actual_version={actual_version} "
            f"supported_versions={supported_versions!r} error={reason}"
        )
        super().__init__(
            path=path,
            detected_tables=("message_log",),
            actual_generation=actual_generation,
            expected_generation=expected_generation,
            reason=f"message_log_decode_failure {decode_context}",
            # A row that will not decode is not evidence of a generation
            # mismatch, and saying so when the two generations agree sends the
            # reader looking at the store instead of at the payload contract.
            headline=(
                "MessageLog.open: one stored row does not decode under the "
                "current definitions"
                if actual_generation == expected_generation
                else "MessageLog.open: one stored row does not decode, and the "
                "store is not the exact current generation"
            ),
        )


__all__ = [
    "AppendReceipt",
    "CommandCommitReceipt",
    "CommandIdReuseDetected",
    "ConcurrentWriterDetected",
    "FramedMessage",
    "LegacyRuntimeStateDetected",
    "MessageLogCapabilityUnavailable",
    "MessageLogClosed",
    "MessageLogCommitRolledBack",
    "MessageLogDecodeFailed",
    "MessageLogError",
    "MessageLogOperationFailed",
    "MessageLogPage",
    "MessageLogValidationFailed",
    "MessageTimeKey",
    "PositionedMessage",
    "StoreRefused",
    "StoredRowInvalid",
]
