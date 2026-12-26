"""Single compact redacted ZIP authority for Instance, Context, subtree, and Run diagnosis."""

from __future__ import annotations

import hashlib
import json
import os
import platform
from collections.abc import Iterable, Iterator, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import NamedTuple
from zipfile import BadZipFile, ZipFile

import anyio
import anyio.to_thread
from perdura.abi.observability import SpanRecord
from perdura.abi.runtime_diagnostics import RuntimeDiagnosticRecord
from perdura.app.context_actor_access import require_context_metadata_owner
from perdura.app.runtime_availability import DiagnosisUnavailableError
from perdura.infra.config.host_environment import observe_host_environment
from perdura.infra.config.paths import (
    instance_health_report_path,
    instance_runtime_status_path,
)
from perdura.infra.diagnostics._bundle_contracts import (
    MANIFEST_SCHEMA_VERSION,
    CollectorDiagnostic,
    DiagnosisScope,
    DiagnosticBundle,
    DiagnosticBundleError,
    DiagnosticBundleErrorCode,
    DiagnosticBundleFile,
    DiagnosticContentType,
    DiagnosticEvidenceStatus,
    DiagnosticExportDiagnostics,
    DiagnosticManifest,
    DiagnosticManifestEntry,
    DiagnosticMember,
    DiagnosticMessageContext,
    DiagnosticMessageSource,
    DiagnosticRedactionStatus,
    DiagnosticSection,
    DiagnosticSelection,
    DiagnosticTruncationStatus,
    bundle_name,
    export_diagnostics,
    raise_collection_error,
)
from perdura.infra.diagnostics.archive import write_zip_exclusive
from perdura.infra.diagnostics.bundle_questions import BundledContext, bundled_context
from perdura.infra.diagnostics.diagnostic_bundle_observability import (
    collect_diagnostic_bundle_observability,
)
from perdura.infra.diagnostics.diagnostic_bundle_sandbox import (
    collect_context_core_dumps,
    collect_diagnostic_bundle_sandbox,
)
from perdura.infra.diagnostics.message_log_access import (
    DiagnosticsMessageRecord,
    SqliteDiagnosticsMessageLogReader,
    code_run_ids,
    inference_ids,
    iter_context_roots,
    run_ids,
)
from perdura.infra.diagnostics.redaction import (
    SecretsUnreadable,
    load_registered_secret_replacements,
    redact_text_value,
)
from perdura.infra.persistence.context.layout import (
    context_namespace_root,
    context_store_root,
)
from perdura.infra.persistence.instance.store_layout import (
    instance_message_log_path,
    store_resources_root,
)
from perdura.infra.runtime.instance_row_reads import (
    read_committed_context_directory,
)
from perdura.infra.telemetry.runtime_diagnostics import (
    RuntimeDiagnosticFileReader,
    resolve_runtime_diagnostic_file_path,
)
from perdura.infra.telemetry.span_file import SpanFileReader, resolve_span_file_path
from perdura.infra.update_surface import resolve_product_version
from perdura.kernel.context.code_run_state import (
    ContextInferenceOrigin,
    inference_public_id,
)
from perdura.kernel.instance.context_provisioning import (
    ContextDirectory,
    ContextDirectoryEntry,
)
from perdura.kernel.resource.models import (
    ResourceStoreLocator,
    validate_resource_locator,
)
from perdura.primitive.identities import ContextId, InferenceAddress
from pydantic import BaseModel

_PROCESS_LOG_MAX_BYTES = 32 * 1024 * 1024
_INSTALL_EVIDENCE_MAX_BYTES = 1024 * 1024

# A global export reads one record beyond this bound so the artifact can say
# that its own export ceiling was reached. Store retention remains authoritative
# and bounded; this is only a safety ceiling for a potentially huge archive.
_GLOBAL_DIAGNOSTIC_RECORD_LIMIT = 100_000
_GLOBAL_TRACE_LIMIT = 100_000


class _SpanCollection(NamedTuple):
    records: tuple[SpanRecord, ...]
    truncation_status: DiagnosticTruncationStatus
    diagnostics: tuple[CollectorDiagnostic, ...]


class _DiagnosticCollection(NamedTuple):
    records: tuple[RuntimeDiagnosticRecord, ...]
    truncation_status: DiagnosticTruncationStatus
    diagnostics: tuple[CollectorDiagnostic, ...]


class _ObservabilityScope(NamedTuple):
    """How one archive selects retained diagnostics and spans.

    A subtree sets ``context_ids`` to every canonical selected Context,
    including one whose store cannot be read, and leaves ``run_pairs`` unset.
    An exact Context or Run sets ``run_pairs`` from that readable store.
    Neither set is the Instance read. The two selectors are never combined.
    """

    run_pairs: tuple[tuple[str, str], ...] | None = None
    context_ids: tuple[str, ...] | None = None
    native_origins: tuple[tuple[str, ContextInferenceOrigin], ...] = ()


def _json_file(
    relative_path: str,
    section: DiagnosticSection,
    producer: str,
    payload: object,
) -> DiagnosticBundleFile:
    content = (
        json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    ).encode("utf-8")
    return DiagnosticBundleFile(
        relative_path=relative_path,
        logical_section=section,
        content_type=DiagnosticContentType.JSON,
        producer_collector_name=producer,
        content=content,
    )


def _collect_process_log(
    store_root: Path,
) -> tuple[DiagnosticBundleFile | None, tuple[CollectorDiagnostic, ...]]:
    log_dir = store_root / "_instance" / "logs"
    active_log = log_dir / "host.log"
    rotated_logs = tuple(sorted(log_dir.glob("host.*.log.zip")))
    log_paths = (*rotated_logs, *((active_log,) if active_log.is_file() else ()))
    if not log_paths:
        return (
            None,
            (
                CollectorDiagnostic(
                    code="host_log_missing",
                    message=f"No Host log exists under {log_dir.as_posix()!r}.",
                ),
            ),
        )
    fragments: list[bytes] = []
    diagnostics: list[CollectorDiagnostic] = []
    remaining = _PROCESS_LOG_MAX_BYTES
    truncated = False
    for log_path in reversed(log_paths):
        if remaining <= 0:
            truncated = True
            break
        header = f"===== {log_path.name} =====\n".encode()
        budget = max(0, remaining - len(header) - 1)
        try:
            if log_path.suffix == ".zip":
                with ZipFile(log_path) as archive:
                    members = archive.infolist()
                    if len(members) != 1:
                        diagnostics.append(
                            CollectorDiagnostic(
                                code="host_log_rotation_malformed",
                                message=(
                                    "Host log rotation must contain one member; "
                                    f"path={log_path.as_posix()!r} "
                                    f"member_count={len(members)}"
                                ),
                            )
                        )
                        continue
                    source_size = members[0].file_size
                    with archive.open(members[0]) as source:
                        source.seek(max(0, source_size - budget))
                        source_content = source.read(budget)
            else:
                with log_path.open("rb") as source:
                    source_size = os.fstat(source.fileno()).st_size
                    source.seek(max(0, source_size - budget))
                    source_content = source.read(budget)
        except (OSError, BadZipFile) as exc:
            diagnostics.append(
                CollectorDiagnostic(
                    code="host_log_unreadable",
                    message=(
                        "Host log source is unreadable; "
                        f"path={log_path.as_posix()!r} "
                        f"error={type(exc).__name__}: {exc}"
                    ),
                )
            )
            continue
        normalized = source_content.decode("utf-8", errors="replace").encode("utf-8")
        fragment = header + normalized + (b"" if normalized.endswith(b"\n") else b"\n")
        if source_size > budget or len(fragment) > remaining:
            truncated = True
        tail = fragment[-remaining:].decode("utf-8", errors="ignore").encode("utf-8")
        fragments.append(tail)
        remaining -= len(tail)
    if not fragments:
        return None, tuple(diagnostics)
    if truncated:
        diagnostics.append(
            CollectorDiagnostic(
                code="host_log_truncated",
                message=(
                    f"Host log export exceeded {_PROCESS_LOG_MAX_BYTES} bytes "
                    "and retained the newest UTF-8-safe tail."
                ),
            )
        )
    return (
        DiagnosticBundleFile(
            relative_path="host.log",
            logical_section=DiagnosticSection.OBSERVABILITY,
            content_type=DiagnosticContentType.TEXT,
            producer_collector_name="host_process_log",
            truncation_status=(
                DiagnosticTruncationStatus.TRUNCATED
                if truncated
                else DiagnosticTruncationStatus.NOT_TRUNCATED
            ),
            content=b"".join(reversed(fragments)),
        ),
        tuple(diagnostics),
    )


def _values_to_mask(store_root: Path) -> tuple[tuple[str, str], ...]:
    try:
        return load_registered_secret_replacements(store_root)
    except SecretsUnreadable as error:
        raise DiagnosticBundleError(
            code=DiagnosticBundleErrorCode.SECRETS_UNREADABLE,
            location="bundle",
            reason=f"No diagnosis was made. {error}",
            context={},
            diagnostics=None,
        ) from error


def _collect_installation_evidence(
    store_root: Path,
) -> tuple[tuple[DiagnosticBundleFile, ...], tuple[CollectorDiagnostic, ...]]:
    files: list[DiagnosticBundleFile] = []
    diagnostics: list[CollectorDiagnostic] = []
    replacements = _values_to_mask(store_root)
    for path, content_type in (
        (instance_runtime_status_path(store_root), DiagnosticContentType.JSON),
        (instance_health_report_path(store_root), DiagnosticContentType.JSON),
        (store_root / "install_diagnostics.log", DiagnosticContentType.TEXT),
    ):
        try:
            with path.open("rb") as source:
                size = os.fstat(source.fileno()).st_size
                if content_type is DiagnosticContentType.TEXT:
                    source.seek(max(0, size - _INSTALL_EVIDENCE_MAX_BYTES))
                raw = source.read(_INSTALL_EVIDENCE_MAX_BYTES)
        except FileNotFoundError:
            diagnostics.append(
                CollectorDiagnostic(
                    code="installation_evidence_missing",
                    message=f"No recorded installation evidence at {path.as_posix()!r}.",
                )
            )
            continue
        except OSError as exc:
            diagnostics.append(
                CollectorDiagnostic(
                    code="installation_evidence_unreadable",
                    message=f"Installation evidence is unreadable; path={path.as_posix()!r} error={type(exc).__name__}: {exc}",
                )
            )
            continue
        truncated = size > _INSTALL_EVIDENCE_MAX_BYTES
        text = raw.decode("utf-8", errors="replace")
        if content_type is DiagnosticContentType.JSON:
            try:
                payload: object = (
                    json.loads(text)
                    if not truncated
                    else {
                        "collection_status": "truncated",
                        "source_bytes": size,
                        "retained_excerpt": redact_text_value(text, replacements),
                    }
                )
            except json.JSONDecodeError:
                payload = {
                    "collection_status": "invalid_json",
                    "source_text": redact_text_value(text, replacements),
                }
                diagnostics.append(
                    CollectorDiagnostic(
                        code="installation_evidence_invalid_json",
                        message=f"Recorded installation evidence is invalid JSON; path={path.as_posix()!r}.",
                    )
                )
            content = (json.dumps(payload, ensure_ascii=False) + "\n").encode()
        else:
            content = text.encode()
        if truncated:
            diagnostics.append(
                CollectorDiagnostic(
                    code="installation_evidence_truncated",
                    message=f"Installation evidence exceeded {_INSTALL_EVIDENCE_MAX_BYTES} bytes; path={path.as_posix()!r}.",
                )
            )
        files.append(
            DiagnosticBundleFile(
                relative_path=path.name,
                logical_section=DiagnosticSection.RUNTIME,
                content_type=content_type,
                producer_collector_name="installation_evidence",
                truncation_status=DiagnosticTruncationStatus.TRUNCATED
                if truncated
                else DiagnosticTruncationStatus.NOT_TRUNCATED,
                content=content,
            )
        )
    return tuple(files), tuple(diagnostics)


def _resource_evidence(
    context_root: Path,
    records: Iterable[DiagnosticsMessageRecord],
    *,
    context_id: str,
) -> tuple[dict[str, object], tuple[CollectorDiagnostic, ...]]:
    entries: list[dict[str, object]] = []
    diagnostics: list[CollectorDiagnostic] = []
    for record in records:
        if record.message_name != "context.resource_registered" or not isinstance(
            record.data, dict
        ):
            continue
        locator = record.data.get("locator")
        expected_digest = record.data.get("digest")
        expected_size = record.data.get("size")
        resource_path: Path | None = None
        if isinstance(locator, str):
            try:
                validated_locator = ResourceStoreLocator(locator)
                validate_resource_locator(validated_locator)
                resource_root = store_resources_root(context_root).resolve(strict=False)
                candidate = (resource_root / locator).resolve(strict=False)
                if candidate.is_relative_to(resource_root):
                    resource_path = candidate
            except ValueError:
                resource_path = None
        exists = resource_path is not None and resource_path.is_file()
        actual_digest: str | None = None
        actual_size: int | None = None
        if exists and resource_path is not None:
            with resource_path.open("rb") as resource_content:
                actual_digest = hashlib.file_digest(
                    resource_content, "sha256"
                ).hexdigest()
                actual_size = os.fstat(resource_content.fileno()).st_size
        valid = (
            exists
            and isinstance(expected_digest, str)
            and actual_digest == expected_digest
            and isinstance(expected_size, int)
            and actual_size == expected_size
        )
        entry: dict[str, object] = {
            "message_id": record.message_id,
            "resource_id": record.data.get("resource_id"),
            "digest": expected_digest,
            "size": expected_size,
            "media_type": record.data.get("media_type"),
            "locator": locator,
            "content_exists": exists,
            "content_valid": valid,
        }
        entries.append(entry)
        if not valid:
            diagnostics.append(
                CollectorDiagnostic(
                    code="resource_integrity_failed",
                    message=(
                        "Registered resource content is missing or corrupt; "
                        f"context_id={context_id!r} message_id={record.message_id!r} "
                        f"locator={locator!r}"
                    ),
                )
            )
    return {"resources": entries}, tuple(diagnostics)


def _namespace_generation_evidence(
    path: Path,
) -> tuple[dict[str, object], CollectorDiagnostic | None]:
    if not path.is_dir():
        return (
            {"exists": False, "path": path.as_posix()},
            CollectorDiagnostic(
                code="namespace_generation_missing",
                message=f"No namespace generation exists at {path.as_posix()!r}.",
            ),
        )
    stat = path.stat(follow_symlinks=False)
    manifests = tuple(sorted(path.glob("*/manifest.json")))
    return (
        {
            "exists": True,
            "path": path.as_posix(),
            "generation_count": len(manifests),
            "manifest_sha256": tuple(
                hashlib.sha256(manifest.read_bytes()).hexdigest()
                for manifest in manifests
            ),
            "modified_at_ns": stat.st_mtime_ns,
            "deserialized": False,
        },
        None,
    )


def _message_lines(source: DiagnosticMessageSource) -> Iterator[bytes]:
    for context in source.contexts:
        reader = SqliteDiagnosticsMessageLogReader(context.path)
        for record in reader.iter_records(
            through=context.through, owner_id=context.context_id
        ):
            if (
                source.run_id is not None
                and source.run_id
                not in (*run_ids((record,)), *inference_ids((record,)))
                and context.code_run_ids.isdisjoint(code_run_ids(record))
            ):
                continue
            yield (
                json.dumps(
                    {
                        "context_id": context.context_id,
                        "message": record.model_dump(mode="json"),
                    },
                    ensure_ascii=False,
                    separators=(",", ":"),
                    sort_keys=True,
                )
                + "\n"
            ).encode("utf-8")


def _jsonl_lines(models: Sequence[BaseModel]) -> bytes:
    lines = (
        json.dumps(
            model.model_dump(mode="json"),
            ensure_ascii=False,
            separators=(",", ":"),
            sort_keys=True,
        )
        for model in models
    )
    rendered = "\n".join(lines)
    if rendered:
        rendered += "\n"
    return rendered.encode("utf-8")


def _reject_mixed_observability_scope(scope: _ObservabilityScope) -> None:
    if scope.context_ids is not None and scope.run_pairs is not None:
        raise ValueError(
            "Diagnosis observability scope accepts canonical Context ids "
            "or Context/Run pairs, not both"
        )


def _read_subtree_diagnostics(
    store: RuntimeDiagnosticFileReader,
    context_ids: tuple[str, ...],
) -> _DiagnosticCollection:
    """Read one Context at a time, including records that name no Inference.

    The safety ceiling bounds the whole subtree. An empty later Context does
    not count as truncation; one record past the ceiling does.
    """

    collected: list[RuntimeDiagnosticRecord] = []
    remaining = _GLOBAL_DIAGNOSTIC_RECORD_LIMIT
    truncated = False
    for context_id in context_ids:
        if remaining <= 0:
            if store.list_records(context_id=ContextId(context_id), limit=1):
                truncated = True
                break
            continue
        records = store.list_records(
            context_id=ContextId(context_id),
            limit=remaining + 1,
        )
        if len(records) > remaining:
            collected.extend(records[:remaining])
            truncated = True
            break
        collected.extend(records)
        remaining -= len(records)
    if not truncated:
        return _DiagnosticCollection(
            tuple(collected), DiagnosticTruncationStatus.NOT_TRUNCATED, ()
        )
    return _DiagnosticCollection(
        tuple(collected),
        DiagnosticTruncationStatus.TRUNCATED,
        (
            CollectorDiagnostic(
                code="diagnostics_export_limit_reached",
                message=(
                    "Subtree diagnostic export reached its safety limit of "
                    f"{_GLOBAL_DIAGNOSTIC_RECORD_LIMIT} records."
                ),
            ),
        ),
    )


def _read_runtime_diagnostics(
    path: Path,
    *,
    scope: _ObservabilityScope,
) -> _DiagnosticCollection:
    """Read retained diagnostics for the selected scope.

    A subtree calls ``list_records(context_id=...)`` for every canonical
    selected Context. That read does not require the Context store or an
    Inference. An exact Context or Run still reads each retained pair. An Instance
    reads the store without a Context filter.
    """

    _reject_mixed_observability_scope(scope)
    store = RuntimeDiagnosticFileReader(path)
    if scope.context_ids is not None:
        return _read_subtree_diagnostics(store, scope.context_ids)
    if scope.run_pairs is None:
        return _DiagnosticCollection(
            store.list_records(limit=_GLOBAL_DIAGNOSTIC_RECORD_LIMIT),
            DiagnosticTruncationStatus.NOT_TRUNCATED,
            (),
        )
    collected: list[RuntimeDiagnosticRecord] = []
    native = {
        (owner, str(inference_public_id(origin))): origin
        for owner, origin in scope.native_origins
    }
    for scoped_context_id, scoped_run_id in scope.run_pairs:
        origin = native.get((scoped_context_id, scoped_run_id))
        if origin is not None:
            collected.extend(
                store.list_records(
                    context_id=ContextId(scoped_context_id),
                    operation_id=origin.operation_id,
                )
            )
        if origin is None or origin.run_id is not None:
            collected.extend(
                store.list_records(
                    context_id=ContextId(scoped_context_id),
                    inference_id=InferenceAddress(scoped_run_id),
                )
            )
    collected = list({record.diagnostic_id: record for record in collected}.values())
    return _DiagnosticCollection(
        tuple(collected), DiagnosticTruncationStatus.NOT_TRUNCATED, ()
    )


def _span_file_observation(
    reader: SpanFileReader,
) -> tuple[DiagnosticTruncationStatus, tuple[CollectorDiagnostic, ...]]:
    """Say when the size-bounded span file already dropped its oldest spans."""

    if not reader.rotated:
        return DiagnosticTruncationStatus.NOT_TRUNCATED, ()
    return (
        DiagnosticTruncationStatus.TRUNCATED,
        (
            CollectorDiagnostic(
                code="spans_retention_pruned",
                message=(
                    "The span file is size-bounded and has already replaced "
                    "its previous generation; the oldest spans are not exported."
                ),
            ),
        ),
    )


def _limit_traces(
    spans: Sequence[SpanRecord],
    scope_description: str,
) -> tuple[
    tuple[SpanRecord, ...], DiagnosticTruncationStatus, CollectorDiagnostic | None
]:
    """Keep the newest `_GLOBAL_TRACE_LIMIT` traces of `spans`, spans grouped by trace."""

    grouped: dict[str, list[SpanRecord]] = {}
    for span in spans:
        grouped.setdefault(span.trace_id, []).append(span)
    if len(grouped) <= _GLOBAL_TRACE_LIMIT:
        return (
            tuple(span for members in grouped.values() for span in members),
            DiagnosticTruncationStatus.NOT_TRUNCATED,
            None,
        )
    newest = sorted(
        grouped,
        key=lambda trace_id: max(span.start_ns for span in grouped[trace_id]),
        reverse=True,
    )[:_GLOBAL_TRACE_LIMIT]
    return (
        tuple(span for trace_id in newest for span in grouped[trace_id]),
        DiagnosticTruncationStatus.TRUNCATED,
        CollectorDiagnostic(
            code="spans_export_limit_reached",
            message=(
                f"{scope_description} reached its safety limit of "
                f"{_GLOBAL_TRACE_LIMIT} traces."
            ),
        ),
    )


async def _collect_spans(
    span_path: Path,
    scope: _ObservabilityScope,
) -> _SpanCollection:
    """Read the retained spans for the exported scope from the span file.

    A subtree keeps spans whose effective Context (the span's own, else its
    trace root's) is one of the canonical selected Contexts, whatever the trace
    root. An exact Context or Run keeps every span of the traces its pairs
    opened. An Instance keeps every span. An empty Context selection reads
    nothing; it does not fall through to the Instance read.
    """

    _reject_mixed_observability_scope(scope)
    reader = SpanFileReader(span_path)
    truncation_status, diagnostics = _span_file_observation(reader)
    if scope.context_ids is not None:
        selected = await reader.list_context_spans(
            context_ids=tuple(
                ContextId(context_id) for context_id in scope.context_ids
            ),
            limit=_GLOBAL_TRACE_LIMIT + 1,
        )
        description = "Subtree span export"
    elif scope.run_pairs is not None:
        selected = []
        native = {
            (owner, str(inference_public_id(origin))): origin
            for owner, origin in scope.native_origins
        }
        for scoped_context_id, scoped_run_id in scope.run_pairs:
            origin = native.get((scoped_context_id, scoped_run_id))
            identities = (
                (InferenceAddress(scoped_run_id),)
                if origin is None
                else tuple(
                    dict.fromkeys(
                        (
                            InferenceAddress(str(origin.operation_id)),
                            InferenceAddress(scoped_run_id),
                        )
                    )
                )
            )
            for identity in identities:
                selected.extend(
                    await reader.list_inference_spans(
                        context_id=ContextId(scoped_context_id), inference_id=identity
                    )
                )
        description = "Run span export"
    else:
        selected = list(await anyio.to_thread.run_sync(reader.read_all))
        description = "Global span export"
    unique = {span.span_id: span for span in selected}
    records, limited_status, limit_diagnostic = _limit_traces(
        tuple(unique.values()), description
    )
    return _SpanCollection(
        records,
        _combine_truncation_status(truncation_status, limited_status),
        (*diagnostics, *((limit_diagnostic,) if limit_diagnostic else ())),
    )


def _combine_truncation_status(
    left: DiagnosticTruncationStatus,
    right: DiagnosticTruncationStatus,
) -> DiagnosticTruncationStatus:
    rank = {
        DiagnosticTruncationStatus.NOT_TRUNCATED: 0,
        DiagnosticTruncationStatus.UNKNOWN: 1,
        DiagnosticTruncationStatus.TRUNCATED: 2,
    }
    return left if rank[left] >= rank[right] else right


def _read_spans(
    span_path: Path,
    *,
    scope: _ObservabilityScope,
) -> _SpanCollection:
    return anyio.run(_collect_spans, span_path, scope)


def _observability_scope(
    scope: DiagnosisScope,
    *,
    run_pairs: tuple[tuple[str, str], ...],
    selection: DiagnosticSelection | None,
    native_origins: tuple[tuple[str, ContextInferenceOrigin], ...] = (),
) -> _ObservabilityScope:
    """Choose the one retained-evidence selector for this archive."""

    if scope is DiagnosisScope.SUBTREE:
        if selection is None:
            raise RuntimeError("Subtree diagnosis lost its canonical selection")
        return _ObservabilityScope(
            context_ids=tuple(member.context_id for member in selection.members)
        )
    if scope is DiagnosisScope.INSTANCE:
        return _ObservabilityScope()
    return _ObservabilityScope(run_pairs=run_pairs, native_origins=native_origins)


def _json_payload(content: bytes) -> object:
    return json.loads(content.decode("utf-8"))


def _host_environment_evidence() -> dict[str, object]:
    """Report what the running host process inherited.

    Values are reported only for the operating system's TLS trust paths and for
    the declared names' boundaries; no declared value is copied, because a
    declared name may carry an instance path a reader does not need.
    """

    observation = observe_host_environment(os.environ)
    return {
        "declared_present": [
            {"name": variable.name, "boundary": variable.boundary.value}
            for variable in observation.declared_present
        ],
        "undeclared_perdura_names": list(observation.undeclared_perdura_names),
        "outbound_tls_trust": [
            {"name": override.name, "path": override.path}
            for override in observation.outbound_tls_overrides
        ],
    }


def _context_evidence(
    *,
    store_root: Path,
    context_root: Path,
    records: Iterable[DiagnosticsMessageRecord],
    selected_run_ids: tuple[str, ...],
    context: BundledContext,
    generated_at: datetime,
) -> tuple[
    dict[str, object],
    tuple[dict[str, object], ...],
    tuple[dict[str, object], ...],
    tuple[CollectorDiagnostic, ...],
]:
    context_id = str(context.metadata.context_id)
    resource_evidence, resource_diagnostics = _resource_evidence(
        context_root, records, context_id=context_id
    )
    db_result = collect_diagnostic_bundle_observability(
        store_root=store_root,
        context_id=context_id,
        run_id=selected_run_ids[0] if selected_run_ids else "-",
        generated_at=generated_at,
    )
    db_health: object = {}
    for payload in db_result.files:
        if payload.relative_path == "observability/db-health.json":
            db_health = _json_payload(payload.content)
            break
    run_entries: list[dict[str, object]] = []
    profiles: list[dict[str, object]] = []
    core_dumps: list[dict[str, object]] = []
    diagnostics = [
        *resource_diagnostics,
        *(
            CollectorDiagnostic(code=warning.code, message=warning.message)
            for warning in db_result.warnings
            if not warning.code.startswith("backend_log")
        ),
    ]
    for run_id in selected_run_ids:
        generation, generation_diagnostic = _namespace_generation_evidence(
            context_namespace_root(store_root, ContextId(context_id))
        )
        if generation_diagnostic is not None:
            diagnostics.append(generation_diagnostic)
        sandbox = collect_diagnostic_bundle_sandbox(
            store_root=store_root, context_id=context_id
        )
        for payload in sandbox.files:
            if payload.relative_path == "profile" and not payload.content.startswith(
                b"No sandbox profile captured"
            ):
                profiles.append(
                    {
                        "context_id": context_id,
                        "run_id": run_id,
                        "content": payload.content.decode("utf-8", errors="replace"),
                    }
                )
        diagnostics.extend(
            CollectorDiagnostic(code=warning.code, message=warning.message)
            for warning in sandbox.warnings
            if warning.code != "sandbox_profile_missing"
        )
        run_entries.append(
            {
                "run_id": run_id,
                "namespace_generation": generation,
            }
        )
    # A dump names the CodeRun whose code was on the stack when its process
    # died; it belongs to the selected executions through that CodeRun.
    execution_of = {
        code_run_id: execution
        for code_run_id, execution in context.execution_of.items()
        if execution in selected_run_ids
    }
    dumps, dump_warnings = collect_context_core_dumps(
        store_root=store_root, context_id=context_id, code_run_ids=execution_of
    )
    core_dumps.extend(
        {
            "context_id": context_id,
            "run_id": execution_of[dump.code_run_id],
            "code_run_id": dump.code_run_id,
            "dump": dump.model_dump(mode="json"),
        }
        for dump in dumps
    )
    diagnostics.extend(
        CollectorDiagnostic(code=warning.code, message=warning.message)
        for warning in dump_warnings
    )
    evidence = {
        "context_id": context_id,
        "database": db_health,
        "resources": resource_evidence["resources"],
        "runs": run_entries,
    }
    return evidence, tuple(profiles), tuple(core_dumps), tuple(diagnostics)


def _read_context_records(
    *,
    store_root: Path,
    context_id: str | None,
    context_root: Path,
    scope: DiagnosisScope,
    run_id: str | None,
    directory_entry: ContextDirectoryEntry | None,
) -> tuple[Path, BundledContext]:
    location = "bundle.build_diagnostic_bundle"
    if not context_root.is_dir():
        raise_collection_error(
            code=DiagnosticBundleErrorCode.CONTEXT_ROOT_MISSING,
            location=location,
            reason="Context root does not exist.",
            context={"context_root": context_root.as_posix()},
            store_root=store_root,
            scope=scope,
            context_id=context_id,
            run_id=run_id,
        )
    message_log = context_root / "domain.db"
    if not message_log.is_file():
        raise_collection_error(
            code=DiagnosticBundleErrorCode.MESSAGE_LOG_MISSING,
            location=location,
            reason="Context MessageLog does not exist.",
            context={"message_log": message_log.as_posix()},
            store_root=store_root,
            scope=scope,
            context_id=context_id,
            run_id=run_id,
        )
    try:
        context = SqliteDiagnosticsMessageLogReader(message_log).read(bundled_context)
        owner = str(context.metadata.context_id)
        if (context_id is not None and owner != context_id) or context_store_root(
            store_root, ContextId(owner)
        ) != context_root:
            raise ValueError(
                "Diagnostics current owner does not match its selected Context placement"
            )
    except Exception as exc:
        raise_collection_error(
            code=DiagnosticBundleErrorCode.MESSAGE_LOG_UNREADABLE,
            location=location,
            reason="Context MessageLog is not a readable current-generation store.",
            context={"message_log": message_log.as_posix(), "exception": str(exc)},
            store_root=store_root,
            scope=scope,
            context_id=context_id,
            run_id=run_id,
        )
    if directory_entry is not None:
        try:
            require_context_metadata_owner(context.metadata, directory_entry)
        except ValueError as exc:
            raise_collection_error(
                code=DiagnosticBundleErrorCode.MESSAGE_LOG_UNREADABLE,
                location=location,
                reason=str(exc),
                context={
                    "message_log": message_log.as_posix(),
                    "context_id": str(directory_entry.intent.context_id),
                },
                store_root=store_root,
                scope=scope,
                context_id=context_id,
                run_id=run_id,
            )
    return context_root, context


class _AddressedContext(NamedTuple):
    context_id: str | None
    root: Path
    required: bool
    directory_entry: ContextDirectoryEntry | None


def _scope(
    context_id: str | None,
    run_id: str | None,
    *,
    include_descendants: bool,
) -> DiagnosisScope:
    if include_descendants:
        if context_id is None or run_id is not None:
            raise ValueError(
                "bundle.build_diagnostic_bundle: include_descendants requires "
                "context_id and refuses run_id"
            )
        return DiagnosisScope.SUBTREE
    if run_id is not None and context_id is None:
        raise ValueError(
            "bundle.build_diagnostic_bundle: run_id requires its owning context_id"
        )
    if context_id is None:
        return DiagnosisScope.INSTANCE
    if run_id is None:
        return DiagnosisScope.CONTEXT
    return DiagnosisScope.RUN


def _load_directory(
    store_root: Path,
    *,
    scope: DiagnosisScope,
    context_id: str | None,
    run_id: str | None,
) -> ContextDirectory:
    """Read the committed Instance directory, which names each Context.

    A missing canonical log is distinct from an unreadable one. This never
    creates the log and never lists context directories.
    """

    location = "bundle.build_diagnostic_bundle"
    log_path = instance_message_log_path(store_root)
    if not log_path.is_file():
        raise_collection_error(
            code=DiagnosticBundleErrorCode.CONTEXT_DIRECTORY_MISSING,
            location=location,
            reason="Canonical Instance Context directory does not exist.",
            context={"message_log": log_path.as_posix()},
            store_root=store_root,
            scope=scope,
            context_id=context_id,
            run_id=run_id,
        )
    try:
        return anyio.run(read_committed_context_directory, store_root)
    except Exception as exc:
        raise_collection_error(
            code=DiagnosticBundleErrorCode.CONTEXT_DIRECTORY_UNREADABLE,
            location=location,
            reason="Canonical Instance Context directory is not readable.",
            context={
                "message_log": log_path.as_posix(),
                "exception": str(exc),
            },
            store_root=store_root,
            scope=scope,
            context_id=context_id,
            run_id=run_id,
        )


def _stated(error: DiagnosticBundleError) -> str:
    detail = error.context.get("exception", "")
    return error.reason + (f" ({detail})" if detail else "")


def _addressed_contexts(
    store_root: Path,
    *,
    context_id: str | None,
    run_id: str | None,
    scope: DiagnosisScope,
) -> tuple[
    tuple[_AddressedContext, ...],
    DiagnosticSelection | None,
    tuple[CollectorDiagnostic, ...],
]:
    """The Contexts to read, and what is unknown of them when nothing names them."""

    if scope is not DiagnosisScope.SUBTREE:
        if context_id is None:
            roots = tuple(iter_context_roots(store_root))
            names: dict[Path, str] = {}
            unnamed: tuple[CollectorDiagnostic, ...] = ()
            if roots:
                try:
                    named = _load_directory(
                        store_root, scope=scope, context_id=None, run_id=None
                    )
                except DiagnosticBundleError as error:
                    unnamed = (
                        CollectorDiagnostic(
                            code=error.code.value,
                            message=(
                                f"{_stated(error)}; a damaged Context is named by "
                                "its folder, not by its id"
                            ),
                        ),
                    )
                else:
                    names = {
                        context_store_root(store_root, entry.intent.context_id): str(
                            entry.intent.context_id
                        )
                        for entry in named.entries
                    }
            return (
                tuple(
                    _AddressedContext(names.get(path), path, False, None)
                    for path in roots
                ),
                None,
                unnamed,
            )
        return (
            (
                _AddressedContext(
                    context_id,
                    context_store_root(store_root, ContextId(context_id)),
                    True,
                    None,
                ),
            ),
            None,
            (),
        )
    if context_id is None:
        raise RuntimeError("Subtree scope lost context_id")
    directory = _load_directory(
        store_root, scope=scope, context_id=context_id, run_id=run_id
    )
    root_id = ContextId(context_id)
    if directory.entry(root_id) is None:
        raise_collection_error(
            code=DiagnosticBundleErrorCode.CONTEXT_NOT_IN_DIRECTORY,
            location="bundle.build_diagnostic_bundle",
            reason=(
                "Requested Context is not a live member of the canonical "
                "Instance directory."
            ),
            context={"context_id": context_id},
            store_root=store_root,
            scope=scope,
            context_id=context_id,
            run_id=run_id,
        )
    member_ids = (root_id, *directory.descendant_context_ids(root_id))
    addressed: list[_AddressedContext] = []
    members: list[DiagnosticMember] = []
    for member_id in member_ids:
        entry = directory.entry(member_id)
        if entry is None:
            raise RuntimeError(f"Subtree member left the directory: {member_id}")
        parent = entry.intent.parent_context_id
        members.append(
            DiagnosticMember(
                context_id=str(member_id),
                parent_context_id=None if parent is None else str(parent),
                store_readable=True,
            )
        )
        addressed.append(
            _AddressedContext(
                str(member_id),
                context_store_root(store_root, member_id),
                member_id == root_id,
                entry,
            )
        )
    return (
        tuple(addressed),
        DiagnosticSelection(root_context_id=context_id, members=tuple(members)),
        (),
    )


def build_diagnostic_bundle(
    *,
    store_root: Path,
    context_id: str | None = None,
    run_id: str | None = None,
    include_descendants: bool = False,
) -> DiagnosticBundle:
    """Build one compact Instance, Context, subtree, or Run diagnosis archive."""

    selected_scope = _scope(context_id, run_id, include_descendants=include_descendants)
    root = store_root.resolve(strict=False)
    if not root.is_dir():
        raise_collection_error(
            code=DiagnosticBundleErrorCode.STORE_ROOT_MISSING,
            location="bundle.build_diagnostic_bundle",
            reason="Instance root does not exist.",
            context={"store_root": root.as_posix()},
            store_root=store_root,
            scope=selected_scope,
            context_id=context_id,
            run_id=run_id,
        )
    selected_contexts, selection, unnamed = _addressed_contexts(
        root,
        context_id=context_id,
        run_id=run_id,
        scope=selected_scope,
    )
    generated_at = datetime.now(UTC)
    message_contexts: list[DiagnosticMessageContext] = []
    context_evidence: list[dict[str, object]] = []
    profiles: list[dict[str, object]] = []
    core_dumps: list[dict[str, object]] = []
    diagnostics: list[CollectorDiagnostic] = [*unnamed]
    run_candidates: tuple[str, ...] = ()
    run_scope_pairs: list[tuple[str, str]] = []
    native_scope_origins: list[tuple[str, ContextInferenceOrigin]] = []
    readable_by_id: dict[str, bool] = {}
    instance_evidence_incomplete = bool(unnamed)
    for addressed in selected_contexts:
        try:
            context_root, context = _read_context_records(
                store_root=root,
                context_id=addressed.context_id,
                context_root=addressed.root,
                scope=selected_scope,
                run_id=run_id,
                directory_entry=addressed.directory_entry,
            )
        except DiagnosticBundleError as exc:
            if addressed.required:
                raise
            if selection is not None and addressed.context_id is not None:
                readable_by_id[addressed.context_id] = False
                diagnostics.append(
                    CollectorDiagnostic(
                        code=f"descendant_{exc.code.value}",
                        message=f"context_id={addressed.context_id}: {exc.reason}",
                    )
                )
            else:
                instance_evidence_incomplete = True
                label = (
                    f"context_id={addressed.context_id}"
                    if addressed.context_id is not None
                    else f"context_root={addressed.root.name}"
                )
                diagnostics.append(
                    CollectorDiagnostic(
                        code=exc.code.value, message=f"{label}: {_stated(exc)}"
                    )
                )
            continue
        if addressed.context_id is not None:
            readable_by_id[addressed.context_id] = True
        selected_context_id = str(context.metadata.context_id)
        candidate_run_ids = tuple(context.origins)
        if selected_scope is DiagnosisScope.RUN:
            if run_id is None:
                raise RuntimeError("Run scope lost run_id")
            if run_id not in candidate_run_ids:
                raise_collection_error(
                    code=DiagnosticBundleErrorCode.RUN_MISSING_IN_CONTEXT,
                    location="bundle.build_diagnostic_bundle",
                    reason="Run has no Messages in the selected Context MessageLog.",
                    context={"context_id": selected_context_id, "run_id": run_id},
                    store_root=root,
                    scope=selected_scope,
                    context_id=selected_context_id,
                    run_id=run_id,
                    run_candidates=candidate_run_ids[-5:],
                )
            selected_run_ids = (run_id,)
            run_candidates = candidate_run_ids[-5:]
        else:
            selected_run_ids = candidate_run_ids
        message_contexts.append(
            DiagnosticMessageContext(
                path=context_root / "domain.db",
                context_id=selected_context_id,
                through=context.position,
                code_run_ids=frozenset(
                    code_run_id
                    for code_run_id, execution in context.execution_of.items()
                    if execution == run_id
                ),
            )
        )
        evidence, context_profiles, context_core_dumps, context_diagnostics = (
            _context_evidence(
                store_root=root,
                context_root=context_root,
                records=SqliteDiagnosticsMessageLogReader(
                    context_root / "domain.db"
                ).iter_records(
                    through=context.position,
                    owner_id=selected_context_id,
                ),
                selected_run_ids=selected_run_ids,
                context=context,
                generated_at=generated_at,
            )
        )
        context_evidence.append(evidence)
        profiles.extend(context_profiles)
        core_dumps.extend(context_core_dumps)
        diagnostics.extend(context_diagnostics)
        if selected_scope in {DiagnosisScope.CONTEXT, DiagnosisScope.RUN}:
            native_scope_origins.extend(
                (selected_context_id, origin)
                for execution, origin in context.origins.items()
                if execution in selected_run_ids
            )
            run_scope_pairs.extend(
                (selected_context_id, scoped_run_id)
                for scoped_run_id in selected_run_ids
            )
    evidence_status = (
        DiagnosticEvidenceStatus.PARTIAL
        if instance_evidence_incomplete
        else DiagnosticEvidenceStatus.COMPLETE
    )
    if selection is not None:
        members = tuple(
            member.model_copy(
                update={"store_readable": readable_by_id[member.context_id]}
            )
            for member in selection.members
        )
        selection = DiagnosticSelection(
            root_context_id=selection.root_context_id,
            members=members,
        )
        if any(not member.store_readable for member in members):
            evidence_status = DiagnosticEvidenceStatus.PARTIAL
            diagnostics.append(
                CollectorDiagnostic(
                    code="incomplete_evidence",
                    message=(
                        "One or more selected descendant Context stores "
                        "could not be read."
                    ),
                )
            )
    diagnostic_file_path = resolve_runtime_diagnostic_file_path(root)
    span_file_path = resolve_span_file_path(root)
    observability_scope = _observability_scope(
        selected_scope,
        run_pairs=tuple(run_scope_pairs),
        selection=selection,
        native_origins=tuple(native_scope_origins),
    )
    diagnostic_collection = _read_runtime_diagnostics(
        diagnostic_file_path, scope=observability_scope
    )
    span_collection = _read_spans(span_file_path, scope=observability_scope)
    diagnostics.extend(diagnostic_collection.diagnostics)
    diagnostics.extend(span_collection.diagnostics)
    runtime_diagnostic_records = diagnostic_collection.records
    span_records = span_collection.records
    runtime_evidence = {
        "schema_version": 1,
        "scope": selected_scope.value,
        "instance": {
            "root": root.as_posix(),
            "host_environment": _host_environment_evidence(),
        },
        "contexts": context_evidence,
    }
    files: list[DiagnosticBundleFile] = [
        DiagnosticBundleFile(
            relative_path="messages.jsonl",
            logical_section=DiagnosticSection.MESSAGE_LOG,
            content_type=DiagnosticContentType.JSONL,
            producer_collector_name="message_log",
            content=DiagnosticMessageSource(
                contexts=tuple(message_contexts), run_id=run_id
            ),
        ),
        _json_file(
            "runtime-evidence.json",
            DiagnosticSection.RUNTIME,
            "runtime_evidence",
            runtime_evidence,
        ),
    ]
    process_log, process_log_diagnostics = _collect_process_log(root)
    diagnostics.extend(process_log_diagnostics)
    if process_log is not None:
        files.append(process_log)
    installation_files, installation_diagnostics = _collect_installation_evidence(root)
    files.extend(installation_files)
    diagnostics.extend(installation_diagnostics)
    if profiles:
        files.append(
            _json_file(
                "sandbox-profiles.json",
                DiagnosticSection.RUNTIME,
                "sandbox_profiles",
                {"schema_version": 1, "profiles": profiles},
            )
        )
    if core_dumps:
        files.append(
            _json_file(
                "core-dumps.json",
                DiagnosticSection.RUNTIME,
                "agent_core_dumps",
                {"schema_version": 1, "core_dumps": core_dumps},
            )
        )
    if runtime_diagnostic_records:
        files.append(
            DiagnosticBundleFile(
                relative_path="diagnostics.jsonl",
                logical_section=DiagnosticSection.RUNTIME,
                content_type=DiagnosticContentType.JSONL,
                producer_collector_name="runtime_diagnostics",
                truncation_status=diagnostic_collection.truncation_status,
                content=_jsonl_lines(runtime_diagnostic_records),
            )
        )
    if span_records:
        files.append(
            DiagnosticBundleFile(
                relative_path="spans.jsonl",
                logical_section=DiagnosticSection.OBSERVABILITY,
                content_type=DiagnosticContentType.JSONL,
                producer_collector_name="trace_spans",
                truncation_status=span_collection.truncation_status,
                content=_jsonl_lines(span_records),
            )
        )
    selected_diagnostics = export_diagnostics(
        store_root=root,
        scope=selected_scope,
        context_id=context_id,
        run_id=run_id,
        generated_at=generated_at,
        collector_diagnostics=tuple(diagnostics),
        run_candidates=run_candidates,
        evidence_status=evidence_status,
        selection=selection,
    )
    return DiagnosticBundle(
        generated_at=generated_at,
        bundle_name=bundle_name(selected_scope, context_id, run_id),
        scope=selected_scope,
        context_id=context_id,
        run_id=run_id,
        evidence_status=evidence_status,
        selection=selection,
        files=tuple(files),
        export_diagnostics=selected_diagnostics,
    )


def build_failed_diagnostic_bundle(
    diagnostics: DiagnosticExportDiagnostics,
) -> DiagnosticBundle:
    """Build a partial archive retaining manifest and available Host logs."""

    store_root = Path(diagnostics.selected_paths.store_root)
    files: list[DiagnosticBundleFile] = []
    updated_diagnostics = diagnostics
    if store_root.is_dir():
        process_log, process_diagnostics = _collect_process_log(store_root)
        if process_log is not None:
            files.append(process_log)
        installation_files, installation_diagnostics = _collect_installation_evidence(
            store_root
        )
        files.extend(installation_files)
        updated_diagnostics = diagnostics.model_copy(
            update={
                "collector_diagnostics": (
                    *diagnostics.collector_diagnostics,
                    *process_diagnostics,
                    *installation_diagnostics,
                )
            }
        )
    return DiagnosticBundle(
        generated_at=diagnostics.generated_at,
        bundle_name=bundle_name(
            diagnostics.scope,
            diagnostics.context_id,
            diagnostics.run_id,
        ),
        scope=diagnostics.scope,
        context_id=diagnostics.context_id,
        run_id=diagnostics.run_id,
        evidence_status=updated_diagnostics.evidence_status,
        selection=updated_diagnostics.selection,
        files=tuple(files),
        export_diagnostics=updated_diagnostics,
    )


def _validate_rendered_structured_content(
    *,
    relative_path: str,
    content_type: DiagnosticContentType,
    content: bytes,
    diagnostics: DiagnosticExportDiagnostics,
) -> None:
    if content_type not in {
        DiagnosticContentType.JSON,
        DiagnosticContentType.JSONL,
    }:
        return
    label = "JSONL" if content_type is DiagnosticContentType.JSONL else "JSON"
    try:
        text = content.decode("utf-8")
        if content_type is DiagnosticContentType.JSON:
            json.loads(text)
        else:
            for line in text.splitlines():
                if line.strip():
                    json.loads(line)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        context = {"relative_path": relative_path, "exception": str(exc)}
        if isinstance(exc, json.JSONDecodeError):
            context["line"] = str(exc.lineno)
        raise DiagnosticBundleError(
            code=DiagnosticBundleErrorCode.BUNDLE_WRITE_FAILED,
            location="bundle._render_bundle_files",
            reason=(f"Rendered {relative_path} is invalid {label} after redaction."),
            context=context,
            diagnostics=diagnostics,
        ) from exc


def _render_file_chunks(
    file: DiagnosticBundleFile,
    *,
    replacements: tuple[tuple[str, str], ...],
    diagnostics: DiagnosticExportDiagnostics,
    entries: list[DiagnosticManifestEntry],
) -> Iterator[bytes]:
    digest = hashlib.sha256()
    byte_size = 0
    chunks = (
        (file.content,)
        if isinstance(file.content, bytes)
        else _message_lines(file.content)
    )
    for raw in chunks:
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise DiagnosticBundleError(
                code=DiagnosticBundleErrorCode.BUNDLE_WRITE_FAILED,
                location="bundle._render_bundle_files",
                reason=f"Rendered {file.relative_path} is not valid UTF-8.",
                context={"relative_path": file.relative_path, "exception": str(exc)},
                diagnostics=diagnostics,
            ) from exc
        content = redact_text_value(text, replacements).encode("utf-8")
        _validate_rendered_structured_content(
            relative_path=file.relative_path,
            content_type=file.content_type,
            content=content,
            diagnostics=diagnostics,
        )
        digest.update(content)
        byte_size += len(content)
        yield content
    entries.append(
        DiagnosticManifestEntry(
            relative_path=file.relative_path,
            logical_section=file.logical_section,
            content_type=file.content_type,
            byte_size=byte_size,
            sha256=digest.hexdigest(),
            redaction_status=DiagnosticRedactionStatus.REDACTED,
            truncation_status=file.truncation_status,
            producer_collector_name=file.producer_collector_name,
        )
    )


def _manifest_chunks(
    bundle: DiagnosticBundle,
    *,
    replacements: tuple[tuple[str, str], ...],
    entries: list[DiagnosticManifestEntry],
) -> Iterator[bytes]:
    diagnostics = bundle.export_diagnostics
    manifest = DiagnosticManifest(
        schema_version=MANIFEST_SCHEMA_VERSION,
        generated_at=bundle.generated_at,
        bundle_name=bundle.bundle_name,
        scope=bundle.scope,
        context_id=bundle.context_id,
        run_id=bundle.run_id,
        evidence_status=bundle.evidence_status,
        selection=bundle.selection,
        perdura_version=resolve_product_version(),
        python_version=platform.python_version(),
        os_info=platform.platform(),
        selected_paths=diagnostics.selected_paths,
        collector_diagnostics=diagnostics.collector_diagnostics,
        error_code=diagnostics.error_code,
        error_location=diagnostics.error_location,
        error_reason=diagnostics.error_reason,
        error_context=diagnostics.error_context,
        run_candidates=diagnostics.run_candidates,
        files=tuple(entries),
    )
    manifest_text = manifest.model_dump_json(indent=2) + "\n"
    manifest_content = redact_text_value(
        manifest_text,
        replacements,
    ).encode("utf-8")
    _validate_rendered_structured_content(
        relative_path="manifest.json",
        content_type=DiagnosticContentType.JSON,
        content=manifest_content,
        diagnostics=diagnostics,
    )
    yield manifest_content


def _render_bundle_files(
    bundle: DiagnosticBundle,
) -> dict[str, bytes | Iterable[bytes]]:
    replacements = _values_to_mask(
        Path(bundle.export_diagnostics.selected_paths.store_root)
    )
    entries: list[DiagnosticManifestEntry] = []
    rendered: dict[str, bytes | Iterable[bytes]] = {
        file.relative_path: _render_file_chunks(
            file,
            replacements=replacements,
            diagnostics=bundle.export_diagnostics,
            entries=entries,
        )
        for file in bundle.files
    }
    rendered["manifest.json"] = _manifest_chunks(
        bundle, replacements=replacements, entries=entries
    )
    return rendered


def write_diagnostic_bundle(bundle: DiagnosticBundle, output_path: Path) -> Path:
    """Write one ZIP artifact; directory and JSON writers are unsupported."""

    if output_path.suffix.lower() != ".zip":
        raise DiagnosticBundleError(
            code=DiagnosticBundleErrorCode.BUNDLE_WRITE_FAILED,
            location="bundle.write_diagnostic_bundle",
            reason="Diagnosis output must use the .zip suffix.",
            context={"output_path": str(output_path)},
            diagnostics=bundle.export_diagnostics,
        )
    files = _render_bundle_files(bundle)
    try:
        return write_zip_exclusive(output_path, files)
    except DiagnosticBundleError:
        raise
    except FileExistsError as exc:
        raise DiagnosticBundleError(
            code=DiagnosticBundleErrorCode.BUNDLE_WRITE_FAILED,
            location="bundle.write_diagnostic_bundle",
            reason="Diagnosis output path already exists; refusing to overwrite it.",
            context={"output_path": str(output_path)},
            diagnostics=bundle.export_diagnostics,
        ) from exc
    except Exception as exc:
        raise DiagnosticBundleError(
            code=DiagnosticBundleErrorCode.BUNDLE_WRITE_FAILED,
            location="bundle.write_diagnostic_bundle",
            reason="Failed to write diagnosis archive.",
            context={"output_path": str(output_path), "exception": str(exc)},
            diagnostics=bundle.export_diagnostics,
        ) from exc


def write_inference_diagnostic_bundle(
    store_root: Path,
    context_id: ContextId,
    inference_id: InferenceAddress,
    output: Path,
) -> None:
    try:
        bundle = build_diagnostic_bundle(
            store_root=store_root, context_id=str(context_id), run_id=str(inference_id)
        )
        write_diagnostic_bundle(bundle, output)
    except DiagnosticBundleError as error:
        if error.code in {
            DiagnosticBundleErrorCode.CONTEXT_ROOT_MISSING,
            DiagnosticBundleErrorCode.RUN_MISSING_IN_CONTEXT,
        }:
            raise LookupError("Inference diagnosis was not found.") from error
        raise DiagnosisUnavailableError(error.reason) from error


__all__ = [
    "DiagnosisScope",
    "DiagnosticBundle",
    "DiagnosticBundleError",
    "DiagnosticBundleErrorCode",
    "build_diagnostic_bundle",
    "build_failed_diagnostic_bundle",
    "write_diagnostic_bundle",
]
