"""CLI-resolved resident open owns the local cli.run interval."""

from __future__ import annotations

from collections.abc import AsyncIterator, Generator
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from pathlib import Path
from unittest.mock import patch

import pytest
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import (
    InMemorySpanExporter,
)
from perdura.cli.composition.resolution import (
    HOST_APPLICATION_SERVICES,
    CliCompositions,
    ResolvedApplicationServicesFactory,
)
from perdura.cli.context import CliCompositionReference
from perdura.infra.telemetry.startup import try_active
from perdura.infra.transport.remote_access.backend_state import (
    build_local_only_backend_server_state,
)


@pytest.fixture()
def span_recorder() -> Generator[InMemorySpanExporter]:
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    tracer = provider.get_tracer("perdura")
    with patch(
        "perdura.infra.telemetry.startup.get_tracer",
        return_value=tracer,
    ):
        yield exporter
    provider.shutdown()


class _HostFactory:
    def open(
        self,
        *,
        config: object,
        store_root: Path,
        shutdown_deadline: float,
        backend_server_state: object,
    ) -> AbstractAsyncContextManager[object]:
        return _open_inner()


@asynccontextmanager
async def _open_inner() -> AsyncIterator[object]:
    assert try_active() is not None
    yield object()


@pytest.mark.anyio
async def test_resolved_factory_open_emits_cli_run_when_inference_never_arrives(
    tmp_path: Path,
    span_recorder: InMemorySpanExporter,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    compositions = CliCompositions()
    real_resolve = compositions.resolve

    def _resolve(
        reference: CliCompositionReference[object],
    ) -> object:
        if reference is HOST_APPLICATION_SERVICES:
            return _HostFactory
        return real_resolve(reference)

    monkeypatch.setattr(compositions, "resolve", _resolve)
    factory = ResolvedApplicationServicesFactory(compositions)
    async with factory.open(
        config=None,
        store_root=tmp_path,
        shutdown_deadline=1.0,
        backend_server_state=build_local_only_backend_server_state(),
    ):
        assert try_active() is not None
    assert try_active() is None
    names = [span.name for span in span_recorder.get_finished_spans()]
    assert names.count("cli.run") == 1
