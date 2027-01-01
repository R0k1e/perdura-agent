"""Local OpenTelemetry spans, retained by whole trace.

The exporter runs inside the BatchSpanProcessor's export thread, outside the
asyncio event loop, and owns the only writer of the file.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import Lock
from typing import IO

from anyio import to_thread
from opentelemetry.sdk.resources import SERVICE_NAME
from opentelemetry.sdk.trace import ReadableSpan
from opentelemetry.sdk.trace.export import SpanExporter, SpanExportResult
from perdura.abi.json import JsonObject
from perdura.abi.observability import SpanRecord, TraceSummary
from perdura.abi.runtime_diagnostics import DEFAULT_RETENTION_MAX_TRACES
from perdura.primitive.identities import ContextId, InferenceAddress
from pydantic import TypeAdapter, ValidationError

SPAN_FILE_NAME = "spans.jsonl"
ROTATED_SPAN_FILE_NAME = "spans.1.jsonl"

_JSON_OBJECT = TypeAdapter(JsonObject)
_INFERENCE_ID_KEY = "perdura.inference_id"
_LEGACY_RUN_ID_KEY = "perdura.run_id"
_CONTEXT_ID_KEY = "perdura.context_id"


def resolve_span_file_path(instance_dir: Path) -> Path:
    """Return the active span file; it sits beside the Host log."""
    return instance_dir / "_instance" / "logs" / SPAN_FILE_NAME


def _rotated_path(path: Path) -> Path:
    return path.with_name(ROTATED_SPAN_FILE_NAME)


def _retention_path(path: Path) -> Path:
    return path.with_suffix(".retention")


@contextmanager
def _replacing(path: Path) -> Iterator[IO[bytes]]:
    with NamedTemporaryFile(dir=path.parent, mode="wb", delete=False) as handle:
        temporary = Path(handle.name)
        try:
            yield handle
            handle.close()
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def _remember(latest: dict[str, int], span: SpanRecord) -> None:
    latest[span.trace_id] = max(latest.get(span.trace_id, 0), span.start_ns)


def _newest(latest: dict[str, int], limit: int) -> dict[str, int]:
    return dict(
        sorted(latest.items(), key=lambda item: (item[1], item[0]), reverse=True)[
            :limit
        ]
    )


def _limit(path: Path) -> int | None:
    try:
        return int(_retention_path(path).read_text(encoding="ascii"))
    except FileNotFoundError:
        return None


def _lines(path: Path) -> Iterator[tuple[bytes, SpanRecord]]:
    # Read the tail first so a concurrent compaction cannot hide it.
    for file in (path, _rotated_path(path)):
        try:
            handle = file.open("rb")
        except FileNotFoundError:
            continue
        with handle:
            for line in handle:
                try:
                    yield line, SpanRecord.model_validate_json(line)
                except ValidationError:
                    # A torn final line from an interrupted write is not a span.
                    continue


class JsonlSpanExporter(SpanExporter):
    """The active file appends new spans. Pruning compacts the retained traces."""

    def __init__(
        self, path: Path, *, max_traces: int = DEFAULT_RETENTION_MAX_TRACES
    ) -> None:
        if max_traces < 1:
            raise ValueError(f"max_traces must be positive, got {max_traces}")
        self._path = path
        self._max_traces = max_traces
        self._latest: dict[str, int] | None = None
        self._lock = Lock()

    def export(self, spans: Sequence[ReadableSpan]) -> SpanExportResult:
        batch = tuple(
            record for span in spans if (record := _span_record(span)) is not None
        )
        if not batch:
            return SpanExportResult.SUCCESS
        try:
            with self._lock:
                self._path.parent.mkdir(exist_ok=True)
                latest = self._latest
                if latest is None:
                    latest = {}
                    for _, span in _lines(self._path):
                        _remember(latest, span)
                    previous = _limit(self._path)
                    if previous is not None and previous != self._max_traces:
                        latest = _newest(latest, previous)
                        self._compact((), latest)
                        _retention_path(self._path).unlink()
                for span in batch:
                    _remember(latest, span)
                if (
                    len(latest) > self._max_traces
                    and not _retention_path(self._path).exists()
                ):
                    with _replacing(_retention_path(self._path)) as marker:
                        marker.write(str(self._max_traces).encode("ascii"))
                if len(latest) > self._max_traces + self._max_traces // 10:
                    latest = _newest(latest, self._max_traces)
                    self._compact(batch, latest)
                else:
                    with self._path.open("a", encoding="utf-8") as handle:
                        handle.writelines(_encode(span) + "\n" for span in batch)
                self._latest = latest
        except OSError:
            self._latest = None
            return SpanExportResult.FAILURE
        return SpanExportResult.SUCCESS

    def _compact(
        self,
        batch: tuple[SpanRecord, ...],
        kept: dict[str, int],
    ) -> None:
        with _replacing(_rotated_path(self._path)) as handle:
            for line, span in _lines(self._path):
                if span.trace_id in kept:
                    handle.write(line)
                    if not line.endswith(b"\n"):
                        handle.write(b"\n")
            for span in batch:
                if span.trace_id in kept:
                    handle.write((_encode(span) + "\n").encode())
        self._path.unlink(missing_ok=True)

    def shutdown(self) -> None:
        return None


def _encode(record: SpanRecord) -> str:
    return record.model_dump_json()


def _span_record(span: ReadableSpan) -> SpanRecord | None:
    context = span.get_span_context()
    if context is None:
        return None
    attributes = {str(key): value for key, value in (span.attributes or {}).items()}
    resource = span.resource.attributes if span.resource is not None else {}
    parent = span.parent
    start_ns = int(span.start_time or 0)
    end_ns = int(span.end_time or 0)
    context_id = str(attributes.get(_CONTEXT_ID_KEY, ""))
    inference_id = str(
        attributes.get(_INFERENCE_ID_KEY, attributes.get(_LEGACY_RUN_ID_KEY, ""))
    )
    return SpanRecord(
        span_id=format(context.span_id, "016x"),
        trace_id=format(context.trace_id, "032x"),
        parent_span_id=format(parent.span_id, "016x") if parent is not None else None,
        name=span.name,
        start_ns=start_ns,
        end_ns=end_ns,
        duration_ns=max(0, end_ns - start_ns),
        status_code=span.status.status_code.name,
        status_message=span.status.description or "",
        service_name=str(resource.get(SERVICE_NAME, "")),
        context_id=ContextId(context_id) if context_id else None,
        inference_id=InferenceAddress(inference_id) if inference_id else None,
        attributes=_json_attributes(attributes),
    )


def _json_attributes(attributes: dict[str, object]) -> JsonObject:
    # Attribute values may be tuples or other OpenTelemetry sequence types.
    decoded = _JSON_OBJECT.validate_json(json.dumps(attributes, default=str))
    return decoded


class SpanFileReader:
    """Read the span file pair; every read sees the spans retained right now."""

    def __init__(self, path: Path) -> None:
        self._path = path

    @property
    def path(self) -> Path:
        return self._path

    @property
    def rotated(self) -> bool:
        """Whether older traces were pruned."""
        return (
            _rotated_path(self._path).is_file() or _retention_path(self._path).is_file()
        )

    def _read(
        self, *, trace_ids: set[str] | None = None, metadata: bool = False
    ) -> tuple[SpanRecord, ...]:
        retained: dict[str, SpanRecord] = {}
        latest: dict[str, int] = {}
        for _, span in _lines(self._path):
            _remember(latest, span)
            if trace_ids is not None and span.trace_id not in trace_ids:
                continue
            if metadata:
                span = span.model_copy(update={"attributes": {}, "status_message": ""})
            retained[span.span_id] = span
        limit = _limit(self._path)
        if limit is not None and len(latest) > limit:
            keep = _newest(latest, limit)
            retained = {
                key: span for key, span in retained.items() if span.trace_id in keep
            }
        return _with_effective_identity(tuple(retained.values()))

    def read_all(self) -> tuple[SpanRecord, ...]:
        """Every retained span with its effective Context and Run.

        A span that records no Context or Run takes its trace root's.
        """
        return self._read()

    async def list_recent_traces(
        self,
        limit: int = 50,
        *,
        context_id: ContextId | None = None,
        inference_id: InferenceAddress | None = None,
        inference_aliases: tuple[InferenceAddress, ...] = (),
    ) -> list[TraceSummary]:
        if limit < 1:
            raise ValueError(
                f"SpanFileReader.list_recent_traces: limit must be >= 1; got {limit}"
            )
        spans = await to_thread.run_sync(lambda: self._read(metadata=True))
        return _summaries(
            spans,
            limit,
            context_id=context_id,
            inference_id=inference_id,
            inference_aliases=inference_aliases,
        )

    async def get_trace_spans(self, trace_id: str) -> list[SpanRecord]:
        spans = await to_thread.run_sync(lambda: self._read(trace_ids={trace_id}))
        return _in_order(spans)

    async def list_inference_spans(
        self, *, context_id: ContextId, inference_id: InferenceAddress
    ) -> list[SpanRecord]:
        """Every retained span of the traces one Inference opened."""
        spans = await to_thread.run_sync(lambda: self._read(metadata=True))
        owned = {
            span.trace_id
            for span in spans
            if span.context_id == context_id and span.inference_id == inference_id
        }
        return _in_order(await to_thread.run_sync(lambda: self._read(trace_ids=owned)))

    async def list_context_spans(
        self, *, context_ids: tuple[ContextId, ...], limit: int
    ) -> list[SpanRecord]:
        """Spans whose effective Context is one of `context_ids`.

        The effective Context is the span's own Context, else its trace root's.
        At most `limit` traces are admitted, newest first per Context in the
        order given; spans of another Context on an admitted trace are omitted.
        """
        if limit < 1:
            raise ValueError(
                f"SpanFileReader.list_context_spans: limit must be >= 1; got {limit}"
            )
        if not context_ids:
            return []
        spans = await to_thread.run_sync(lambda: self._read(metadata=True))
        selected = set(context_ids)
        latest: dict[tuple[ContextId, str], int] = {}
        for span in spans:
            effective = span.context_id
            if effective is None or effective not in selected:
                continue
            key = (effective, span.trace_id)
            latest[key] = max(latest.get(key, 0), span.start_ns)
        admitted: list[str] = []
        for context_id in context_ids:
            ranked = sorted(
                (
                    (start, trace_id)
                    for (owner, trace_id), start in latest.items()
                    if owner == context_id
                ),
                reverse=True,
            )
            for _start, trace_id in ranked[:limit]:
                if trace_id not in admitted:
                    admitted.append(trace_id)
                if len(admitted) >= limit:
                    break
            if len(admitted) >= limit:
                break
        records = await to_thread.run_sync(lambda: self._read(trace_ids=set(admitted)))
        by_trace: dict[str, list[SpanRecord]] = {trace: [] for trace in admitted}
        for span in records:
            if span.context_id in selected:
                by_trace[span.trace_id].append(span)
        return [span for trace_id in admitted for span in _in_order(by_trace[trace_id])]


def _with_effective_identity(
    spans: tuple[SpanRecord, ...],
) -> tuple[SpanRecord, ...]:
    roots = {span.trace_id: span for span in spans if span.parent_span_id is None}
    projected: list[SpanRecord] = []
    for span in spans:
        root = roots.get(span.trace_id)
        if root is None or (span.context_id and span.inference_id):
            projected.append(span)
            continue
        projected.append(
            span.model_copy(
                update={
                    "context_id": span.context_id or root.context_id,
                    "inference_id": span.inference_id or root.inference_id,
                }
            )
        )
    return tuple(projected)


def _in_order(spans: Iterable[SpanRecord]) -> list[SpanRecord]:
    return sorted(spans, key=lambda span: span.start_ns)


def _summaries(
    spans: Sequence[SpanRecord],
    limit: int,
    *,
    context_id: ContextId | None,
    inference_id: InferenceAddress | None,
    inference_aliases: tuple[InferenceAddress, ...] = (),
) -> list[TraceSummary]:
    by_trace: dict[str, list[SpanRecord]] = {}
    for span in spans:
        by_trace.setdefault(span.trace_id, []).append(span)
    summaries: list[TraceSummary] = []
    for trace_id, members in by_trace.items():
        root = next((span for span in members if span.parent_span_id is None), None)
        if root is None:
            continue
        if context_id is not None and root.context_id != context_id:
            continue
        if inference_id is not None and root.inference_id not in (
            inference_id,
            *inference_aliases,
        ):
            continue
        start_ns = min(span.start_ns for span in members)
        summaries.append(
            TraceSummary(
                trace_id=trace_id,
                root_name=root.name,
                context_id=root.context_id,
                inference_id=root.inference_id
                if inference_id is None
                else inference_id,
                status=root.status_code,
                start_ns=start_ns,
                duration_ns=max(span.end_ns for span in members) - start_ns,
                span_count=len(members),
            )
        )
    summaries.sort(key=lambda summary: summary.start_ns, reverse=True)
    return summaries[:limit]


__all__ = [
    "ROTATED_SPAN_FILE_NAME",
    "SPAN_FILE_NAME",
    "JsonlSpanExporter",
    "SpanFileReader",
    "resolve_span_file_path",
]
