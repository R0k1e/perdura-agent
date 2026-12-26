"""Frozen internal contracts for diagnosis archive collection and rendering."""

from __future__ import annotations

from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import NoReturn

from perdura.infra.config.paths import (
    instance_backend_log_dir,
    instance_config_path,
    instance_runtime_status_path,
)
from perdura.infra.persistence.context.layout import (
    context_namespace_root,
    context_resources_root,
    context_store_path,
    context_store_root,
)
from perdura.primitive.identities import ContextId, LogPosition
from pydantic import BaseModel, ConfigDict

MANIFEST_SCHEMA_VERSION = 1
EXPORT_DIAGNOSTICS_SCHEMA_VERSION = 1


class DiagnosisScope(StrEnum):
    INSTANCE = "instance"
    CONTEXT = "context"
    SUBTREE = "subtree"
    RUN = "run"


class DiagnosticBundleErrorCode(StrEnum):
    STORE_ROOT_MISSING = "store_root_missing"
    CONTEXT_DIRECTORY_MISSING = "context_directory_missing"
    CONTEXT_DIRECTORY_UNREADABLE = "context_directory_unreadable"
    CONTEXT_NOT_IN_DIRECTORY = "context_not_in_directory"
    CONTEXT_ROOT_MISSING = "context_root_missing"
    MESSAGE_LOG_MISSING = "message_log_missing"
    MESSAGE_LOG_UNREADABLE = "message_log_unreadable"
    RUN_MISSING_IN_CONTEXT = "run_missing_in_context"
    BUNDLE_WRITE_FAILED = "bundle_write_failed"
    SECRETS_UNREADABLE = "secrets_unreadable"  # pragma: allowlist secret


class DiagnosticEvidenceStatus(StrEnum):
    COMPLETE = "complete"
    PARTIAL = "partial"


class DiagnosticSection(StrEnum):
    ROOT = "root"
    MESSAGE_LOG = "message_log"
    RESOURCES = "resources"
    NAMESPACE_GENERATION = "namespace_generation"
    STATIC_MANIFEST = "static_manifest"
    OBSERVABILITY = "observability"
    RUNTIME = "runtime"


class DiagnosticContentType(StrEnum):
    JSON = "application/json"
    JSONL = "application/jsonl"
    MARKDOWN = "text/markdown; charset=utf-8"
    TEXT = "text/plain; charset=utf-8"


class DiagnosticRedactionStatus(StrEnum):
    REDACTED = "redacted"


class DiagnosticTruncationStatus(StrEnum):
    NOT_TRUNCATED = "not_truncated"
    TRUNCATED = "truncated"
    UNKNOWN = "unknown"


class CollectorDiagnostic(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    code: str
    message: str


class DiagnosticSelectedPaths(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    store_root: str
    config: str
    runtime_status: str
    context_root: str | None
    message_log: str | None
    resource_root: str | None
    namespace_generation: str | None
    backend_log_dir: str


class DiagnosticMember(BaseModel):
    """One Context the subtree selector addressed, readable or not."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    context_id: str
    parent_context_id: str | None
    store_readable: bool


class DiagnosticSelection(BaseModel):
    """Root, membership, and canonical parent edges for one subtree export."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    root_context_id: str
    members: tuple[DiagnosticMember, ...]


class DiagnosticExportDiagnostics(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    schema_version: int
    generated_at: datetime
    scope: DiagnosisScope
    context_id: str | None
    run_id: str | None
    evidence_status: DiagnosticEvidenceStatus = DiagnosticEvidenceStatus.COMPLETE
    selection: DiagnosticSelection | None = None
    selected_paths: DiagnosticSelectedPaths
    collector_diagnostics: tuple[CollectorDiagnostic, ...]
    error_code: DiagnosticBundleErrorCode | None
    error_location: str | None
    error_reason: str | None
    error_context: dict[str, str]
    run_candidates: tuple[str, ...]


class DiagnosticManifestEntry(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    relative_path: str
    logical_section: DiagnosticSection
    content_type: DiagnosticContentType
    byte_size: int
    sha256: str
    redaction_status: DiagnosticRedactionStatus
    truncation_status: DiagnosticTruncationStatus
    producer_collector_name: str


class DiagnosticManifest(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    schema_version: int
    generated_at: datetime
    bundle_name: str
    scope: DiagnosisScope
    context_id: str | None
    run_id: str | None
    evidence_status: DiagnosticEvidenceStatus = DiagnosticEvidenceStatus.COMPLETE
    selection: DiagnosticSelection | None = None
    perdura_version: str
    python_version: str
    os_info: str
    selected_paths: DiagnosticSelectedPaths
    collector_diagnostics: tuple[CollectorDiagnostic, ...]
    error_code: DiagnosticBundleErrorCode | None
    error_location: str | None
    error_reason: str | None
    error_context: dict[str, str]
    run_candidates: tuple[str, ...]
    files: tuple[DiagnosticManifestEntry, ...]


class DiagnosticMessageContext(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    path: Path
    context_id: str
    through: LogPosition
    # The CodeRuns of the selected execution: what ends one names no execution.
    code_run_ids: frozenset[str] = frozenset()


class DiagnosticMessageSource(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    contexts: tuple[DiagnosticMessageContext, ...]
    run_id: str | None


class DiagnosticBundleFile(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    relative_path: str
    logical_section: DiagnosticSection
    content_type: DiagnosticContentType
    producer_collector_name: str
    truncation_status: DiagnosticTruncationStatus = (
        DiagnosticTruncationStatus.NOT_TRUNCATED
    )
    content: bytes | DiagnosticMessageSource


class DiagnosticBundle(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    generated_at: datetime
    bundle_name: str
    scope: DiagnosisScope
    context_id: str | None
    run_id: str | None
    evidence_status: DiagnosticEvidenceStatus = DiagnosticEvidenceStatus.COMPLETE
    selection: DiagnosticSelection | None = None
    files: tuple[DiagnosticBundleFile, ...]
    export_diagnostics: DiagnosticExportDiagnostics


class DiagnosticBundleError(RuntimeError):
    def __init__(
        self,
        *,
        code: DiagnosticBundleErrorCode,
        location: str,
        reason: str,
        context: dict[str, str],
        diagnostics: DiagnosticExportDiagnostics | None,
    ) -> None:
        self.code = code
        self.location = location
        self.reason = reason
        self.context = context
        self.diagnostics = diagnostics
        context_text = ", ".join(
            f"{key}={value!r}" for key, value in sorted(context.items())
        )
        super().__init__(f"{location}: {reason}; context={context_text}")


def bundle_name(
    scope: DiagnosisScope,
    context_id: str | None,
    run_id: str | None,
) -> str:
    if scope is DiagnosisScope.INSTANCE:
        return "perdura-diagnosis"
    if context_id is None:
        raise ValueError(
            "_bundle_contracts.bundle_name: Context and Run diagnosis require context_id"
        )
    if scope in {DiagnosisScope.CONTEXT, DiagnosisScope.SUBTREE}:
        return f"perdura-diagnosis-{context_id}"
    if run_id is None:
        raise ValueError("_bundle_contracts.bundle_name: Run diagnosis requires run_id")
    return f"perdura-diagnosis-{context_id}-{run_id}"


def selected_paths(
    store_root: Path,
    context_id: str | None,
    run_id: str | None,
) -> DiagnosticSelectedPaths:
    root = store_root.resolve(strict=False)
    context_root = (
        context_store_root(root, ContextId(context_id))
        if context_id is not None
        else None
    )
    return DiagnosticSelectedPaths(
        store_root=root.as_posix(),
        config=instance_config_path(root).as_posix(),
        runtime_status=instance_runtime_status_path(root).as_posix(),
        context_root=context_root.as_posix() if context_root is not None else None,
        message_log=context_store_path(root, ContextId(context_id)).as_posix()
        if context_id is not None
        else None,
        resource_root=context_resources_root(root, ContextId(context_id)).as_posix()
        if context_id is not None
        else None,
        namespace_generation=context_namespace_root(
            root, ContextId(context_id)
        ).as_posix()
        if context_id is not None and run_id is not None
        else None,
        backend_log_dir=instance_backend_log_dir(root).as_posix(),
    )


def export_diagnostics(
    *,
    store_root: Path,
    scope: DiagnosisScope,
    context_id: str | None,
    run_id: str | None,
    generated_at: datetime,
    collector_diagnostics: tuple[CollectorDiagnostic, ...] = (),
    error_code: DiagnosticBundleErrorCode | None = None,
    error_location: str | None = None,
    error_reason: str | None = None,
    error_context: dict[str, str] | None = None,
    run_candidates: tuple[str, ...] = (),
    evidence_status: DiagnosticEvidenceStatus = DiagnosticEvidenceStatus.COMPLETE,
    selection: DiagnosticSelection | None = None,
) -> DiagnosticExportDiagnostics:
    return DiagnosticExportDiagnostics(
        schema_version=EXPORT_DIAGNOSTICS_SCHEMA_VERSION,
        generated_at=generated_at,
        scope=scope,
        context_id=context_id,
        run_id=run_id,
        evidence_status=evidence_status,
        selection=selection,
        selected_paths=selected_paths(store_root, context_id, run_id),
        collector_diagnostics=collector_diagnostics,
        error_code=error_code,
        error_location=error_location,
        error_reason=error_reason,
        error_context=error_context or {},
        run_candidates=run_candidates,
    )


def raise_collection_error(
    *,
    code: DiagnosticBundleErrorCode,
    location: str,
    reason: str,
    context: dict[str, str],
    store_root: Path,
    scope: DiagnosisScope,
    context_id: str | None,
    run_id: str | None,
    run_candidates: tuple[str, ...] = (),
) -> NoReturn:
    generated_at = datetime.now(UTC)
    diagnostic = CollectorDiagnostic(code=code.value, message=reason)
    evidence_status = (
        DiagnosticEvidenceStatus.PARTIAL
        if scope is DiagnosisScope.SUBTREE
        else DiagnosticEvidenceStatus.COMPLETE
    )
    raise DiagnosticBundleError(
        code=code,
        location=location,
        reason=reason,
        context=context,
        diagnostics=export_diagnostics(
            store_root=store_root,
            scope=scope,
            context_id=context_id,
            run_id=run_id,
            generated_at=generated_at,
            collector_diagnostics=(diagnostic,),
            error_code=code,
            error_location=location,
            error_reason=reason,
            error_context=context,
            run_candidates=run_candidates,
            evidence_status=evidence_status,
        ),
    )
