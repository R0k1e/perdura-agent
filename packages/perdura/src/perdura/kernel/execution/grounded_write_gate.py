"""Derive this Context's known canonical path/byte versions from Operations."""

from __future__ import annotations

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


def _show_content_hash(
    operation: OperationRecord, *, threshold_bytes: int
) -> str | None:
    """Read an observed show digest within the existing capture bound."""

    if operation.outcome is not OperationOutcome.SUCCEEDED:
        return None
    value = operation.succeeded_result.value
    if not isinstance(value, dict):
        return None
    if value.get("observed_content") is False:
        return None
    sha256 = value.get("sha256")
    if not isinstance(sha256, str):
        return None
    content_bytes = value.get("content_bytes")
    if isinstance(content_bytes, int) and content_bytes > threshold_bytes:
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


def _observed_digest(operation: OperationRecord, *, threshold_bytes: int) -> str | None:
    if operation.outcome is not OperationOutcome.SUCCEEDED:
        return None
    arguments = operation.request.arguments
    if str(operation.request.name) == "file.read" and isinstance(arguments, dict):
        digest = arguments.get("content_hash")
        size = arguments.get("byte_size")
        if (
            isinstance(digest, str)
            and isinstance(size, int)
            and size <= threshold_bytes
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
    digest = arguments.get("after_sha256")
    return digest if isinstance(digest, str) else None


def _memory_write_seeds(
    operation: OperationRecord, *, threshold_bytes: int
) -> tuple[GroundedWriteGrant, ...]:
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
    grants: list[GroundedWriteGrant] = []
    document_file = value.get("document_file")
    sha256 = value.get("sha256")
    content_bytes = value.get("content_bytes")
    if (
        isinstance(document_file, str)
        and document_file.strip()
        and isinstance(sha256, str)
        and sha256
        and not (isinstance(content_bytes, int) and content_bytes > threshold_bytes)
    ):
        grants.append(GroundedWriteGrant(path=document_file, sha256=sha256))
    granted_paths: set[str] = {grant.path for grant in grants}
    index_file = value.get("index_file")
    index_sha256 = value.get("index_sha256")
    index_content_bytes = value.get("index_content_bytes")
    if (
        isinstance(index_file, str)
        and index_file.strip()
        and isinstance(index_sha256, str)
        and index_sha256
        and not (
            isinstance(index_content_bytes, int)
            and index_content_bytes > threshold_bytes
        )
    ):
        resolved = index_file
        if resolved not in granted_paths:
            grants.append(GroundedWriteGrant(path=resolved, sha256=index_sha256))
            granted_paths.add(resolved)
    extra_indexes = value.get("index_files")
    if isinstance(extra_indexes, list):
        for item in extra_indexes:
            if not isinstance(item, dict):
                continue
            extra_path = item.get("path")
            extra_sha = item.get("sha256")
            extra_bytes = item.get("content_bytes")
            if not (
                isinstance(extra_path, str)
                and extra_path.strip()
                and isinstance(extra_sha, str)
                and extra_sha
            ):
                continue
            if isinstance(extra_bytes, int) and extra_bytes > threshold_bytes:
                continue
            resolved = extra_path
            if resolved in granted_paths:
                continue
            grants.append(GroundedWriteGrant(path=resolved, sha256=extra_sha))
            granted_paths.add(resolved)
    return tuple(grants)


def grounded_write_grants(
    *,
    context_id: ContextId,
    operations: OperationState,
    threshold_bytes: int = _DEFAULT_GROUNDING_CAPTURE_THRESHOLD_BYTES,
) -> tuple[GroundedWriteGrant, ...]:
    """Project every known byte version for the next Context Step."""

    known_hash_by_path: dict[str, set[str]] = {}
    for operation in operations.of_context(context_id):
        if operation.context_id != context_id:
            continue
        memory_seeds = _memory_write_seeds(operation, threshold_bytes=threshold_bytes)
        if memory_seeds:
            for memory_seed in memory_seeds:
                known_hash_by_path.setdefault(memory_seed.path, set()).add(
                    memory_seed.sha256
                )
            continue
        raw_path = _observed_path(operation)
        if raw_path is None:
            continue
        resolved_path = raw_path
        direction = file_operation_direction(str(operation.request.name))
        digest = (
            _observed_digest(operation, threshold_bytes=threshold_bytes)
            if direction is FileOperationDirection.READ
            else _written_digest(operation)
            if direction is FileOperationDirection.WRITE
            else None
        )
        if digest:
            known_hash_by_path.setdefault(resolved_path, set()).add(digest)
    grants = [
        GroundedWriteGrant(path=path, sha256=digest)
        for path in sorted(known_hash_by_path)
        for digest in sorted(known_hash_by_path[path])
    ]
    return tuple(grants)


__all__ = ["grounded_write_grants"]
