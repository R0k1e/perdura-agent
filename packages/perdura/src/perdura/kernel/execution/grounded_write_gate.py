"""Derive this Context's known canonical path/byte versions from Operations."""

from __future__ import annotations

import re
from collections.abc import Iterable

from perdura.abi.execution.file_write_capture import (
    GroundedWriteGrant,
)
from perdura.abi.execution.syscall import (
    OperationOutcome,
    OperationRecord,
    OperationState,
)
from perdura.kernel.config import SecurityConfig
from perdura.kernel.vfs.policy.access_policy import (
    FileOperationDirection,
    file_operation_direction,
    recorded_file_path,
)
from perdura.primitive.identities import ContextId

_MEMORY_WRITE_ENTRY = "memory.write_entry"

# The mutation check and its projection share the configured capture bound.
_DEFAULT_GROUNDING_CAPTURE_THRESHOLD_BYTES = (
    SecurityConfig().write_capture_threshold_bytes
)


class GroundedWriteVersion(GroundedWriteGrant):
    """A known byte version and the bound required to reuse its observation."""

    byte_size: int | None = None


def _over_threshold(byte_size: object, threshold_bytes: int | None) -> bool:
    return (
        threshold_bytes is not None
        and isinstance(byte_size, int)
        and byte_size > threshold_bytes
    )


def _recorded_size(value: object) -> int | None:
    return value if isinstance(value, int) else None


def _recorded_digest(value: object) -> str | None:
    # Earlier read records accepted opaque content hashes. Keep those facts
    # in the ledger without treating them as comparable SHA-256 byte versions.
    return (
        value
        if isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value)
        else None
    )


def _show_content_hash(
    operation: OperationRecord, *, threshold_bytes: int | None
) -> str | None:
    """Read an observed show digest within the existing capture bound."""

    if operation.outcome is not OperationOutcome.SUCCEEDED:
        return None
    value = operation.succeeded_result.value
    if not isinstance(value, dict):
        return None
    if value.get("observed_content") is False:
        return None
    sha256 = _recorded_digest(value.get("sha256"))
    if sha256 is None:
        return None
    content_bytes = value.get("content_bytes")
    if _over_threshold(content_bytes, threshold_bytes):
        return None
    return sha256


def _observed_path(operation: OperationRecord) -> str | None:
    """Keep the canonical identity recorded when the observation happened."""
    if str(operation.request.name) == "file.show":
        if operation.outcome is not OperationOutcome.SUCCEEDED:
            return None
        value = operation.succeeded_result.value
        if not isinstance(value, dict):
            return None
        path = value.get("resolved_path")
        return path if isinstance(path, str) and path else None
    return recorded_file_path(operation.request)


def _observed_digest(
    operation: OperationRecord, *, threshold_bytes: int | None
) -> str | None:
    if operation.outcome is not OperationOutcome.SUCCEEDED:
        return None
    arguments = operation.request.arguments
    if str(operation.request.name) == "file.read" and isinstance(arguments, dict):
        digest = _recorded_digest(arguments.get("content_hash"))
        size = arguments.get("byte_size")
        if (
            digest is not None
            and isinstance(size, int)
            and not _over_threshold(size, threshold_bytes)
        ):
            return digest
        return None
    return _show_content_hash(operation, threshold_bytes=threshold_bytes)


def _written_digest(operation: OperationRecord) -> str | None:
    if operation.outcome is not OperationOutcome.SUCCEEDED:
        return None
    arguments = operation.request.arguments
    if not isinstance(arguments, dict):
        return None
    return _recorded_digest(arguments.get("after_sha256"))


def _memory_write_seeds(
    operation: OperationRecord, *, threshold_bytes: int | None
) -> tuple[GroundedWriteVersion, ...]:
    """The Context create grants a successful Host ``memory.write_entry`` seeds.

    ``wiki.write`` mutates the document and its directory index on the Host, so
    the sandbox never recorded a create. The succeeded result carries each
    file's absolute path and after-content sha256; seeding those hashes is the
    created-file rule for this write.
    """

    if str(operation.request.name) != _MEMORY_WRITE_ENTRY:
        return ()
    if operation.outcome is not OperationOutcome.SUCCEEDED:
        return ()
    value = operation.succeeded_result.value
    if not isinstance(value, dict):
        return ()
    grants: list[GroundedWriteVersion] = []
    document_file = value.get("document_file")
    sha256 = _recorded_digest(value.get("sha256"))
    content_bytes = value.get("content_bytes")
    if (
        isinstance(document_file, str)
        and document_file.strip()
        and sha256 is not None
        and not _over_threshold(content_bytes, threshold_bytes)
    ):
        grants.append(
            GroundedWriteVersion(
                path=document_file,
                sha256=sha256,
                byte_size=_recorded_size(content_bytes),
            )
        )
    granted_paths: set[str] = {grant.path for grant in grants}
    index_file = value.get("index_file")
    index_sha256 = _recorded_digest(value.get("index_sha256"))
    index_content_bytes = value.get("index_content_bytes")
    if (
        isinstance(index_file, str)
        and index_file.strip()
        and index_sha256 is not None
        and not _over_threshold(index_content_bytes, threshold_bytes)
    ):
        resolved = index_file
        if resolved not in granted_paths:
            grants.append(
                GroundedWriteVersion(
                    path=resolved,
                    sha256=index_sha256,
                    byte_size=_recorded_size(index_content_bytes),
                )
            )
            granted_paths.add(resolved)
    extra_indexes = value.get("index_files")
    if isinstance(extra_indexes, list):
        for item in extra_indexes:
            if not isinstance(item, dict):
                continue
            extra_path = item.get("path")
            extra_sha = _recorded_digest(item.get("sha256"))
            extra_bytes = item.get("content_bytes")
            if not (
                isinstance(extra_path, str)
                and extra_path.strip()
                and extra_sha is not None
            ):
                continue
            if _over_threshold(extra_bytes, threshold_bytes):
                continue
            resolved = extra_path
            if resolved in granted_paths:
                continue
            grants.append(
                GroundedWriteVersion(
                    path=resolved,
                    sha256=extra_sha,
                    byte_size=_recorded_size(extra_bytes),
                )
            )
            granted_paths.add(resolved)
    return tuple(grants)


def operation_grounded_write_versions(
    operation: OperationRecord, *, threshold_bytes: int | None = None
) -> tuple[GroundedWriteVersion, ...]:
    """Project the byte versions one committed successful Operation established."""

    memory_seeds = _memory_write_seeds(operation, threshold_bytes=threshold_bytes)
    if memory_seeds:
        return memory_seeds
    path = _observed_path(operation)
    if path is None:
        return ()
    direction = file_operation_direction(str(operation.request.name))
    byte_size = None
    if direction is FileOperationDirection.READ:
        digest = _observed_digest(operation, threshold_bytes=threshold_bytes)
        if digest is None:
            return ()
        if str(operation.request.name) == "file.read":
            arguments = operation.request.arguments
            if isinstance(arguments, dict):
                byte_size = _recorded_size(arguments.get("byte_size"))
        else:
            value = operation.succeeded_result.value
            if isinstance(value, dict):
                byte_size = _recorded_size(value.get("content_bytes"))
    elif direction is FileOperationDirection.WRITE:
        digest = _written_digest(operation)
    else:
        return ()
    return (
        (GroundedWriteVersion(path=path, sha256=digest, byte_size=byte_size),)
        if digest
        else ()
    )


def merge_grounded_write_versions(
    existing: tuple[GroundedWriteVersion, ...],
    observed: Iterable[GroundedWriteVersion],
) -> tuple[GroundedWriteVersion, ...]:
    """Retain every known version at the smallest bound that established it."""

    known = {(grant.path, grant.sha256): grant for grant in existing}
    changed = False
    for grant in observed:
        key = (grant.path, grant.sha256)
        previous = known.get(key)
        if previous is not None and (
            previous.byte_size is None
            or (grant.byte_size is not None and previous.byte_size <= grant.byte_size)
        ):
            continue
        known[key] = grant
        changed = True
    return tuple(known.values()) if changed else existing


def grants_for_known_versions(
    versions: Iterable[GroundedWriteVersion], *, threshold_bytes: int
) -> tuple[GroundedWriteGrant, ...]:
    return tuple(
        GroundedWriteGrant(path=grant.path, sha256=grant.sha256)
        for grant in sorted(versions, key=lambda grant: (grant.path, grant.sha256))
        if not _over_threshold(grant.byte_size, threshold_bytes)
    )


def grounded_write_grants(
    *,
    context_id: ContextId,
    operations: OperationState,
    threshold_bytes: int = _DEFAULT_GROUNDING_CAPTURE_THRESHOLD_BYTES,
) -> tuple[GroundedWriteGrant, ...]:
    """Project every known byte version for the next Context Step."""

    versions = merge_grounded_write_versions(
        (),
        (
            grant
            for operation in operations.of_context(context_id)
            if operation.context_id == context_id
            for grant in operation_grounded_write_versions(
                operation, threshold_bytes=threshold_bytes
            )
        ),
    )
    return grants_for_known_versions(versions, threshold_bytes=threshold_bytes)


__all__ = [
    "GroundedWriteVersion",
    "grants_for_known_versions",
    "grounded_write_grants",
    "merge_grounded_write_versions",
    "operation_grounded_write_versions",
]
