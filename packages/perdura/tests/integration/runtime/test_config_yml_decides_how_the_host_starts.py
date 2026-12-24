"""`config.yml` as a person edits it: a mistyped key is refused, tracing is exported.

Each case is one `perdura start` process, because a process installs its tracing
once and reads its file at start.
"""

from __future__ import annotations

import socket
import subprocess
import sys
import threading
from concurrent import futures
from pathlib import Path

import anyio
import grpc
import pytest
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.subprocess_environment import host_subprocess_environment
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import (
    ExportTraceServiceRequest,
    ExportTraceServiceResponse,
)

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.host")]


class _Collector(grpc.GenericRpcHandler):
    """An OTLP collector that keeps what it is sent."""

    def __init__(self) -> None:
        self.received: list[ExportTraceServiceRequest] = []
        self.arrived = threading.Event()

    def service(
        self, handler_call_details: grpc.HandlerCallDetails
    ) -> grpc.RpcMethodHandler:
        assert handler_call_details.method.endswith("TraceService/Export")
        return grpc.unary_unary_rpc_method_handler(
            self._export,
            request_deserializer=ExportTraceServiceRequest.FromString,
            response_serializer=ExportTraceServiceResponse.SerializeToString,
        )

    def _export(
        self, request: ExportTraceServiceRequest, context: grpc.ServicerContext
    ) -> ExportTraceServiceResponse:
        self.received.append(request)
        self.arrived.set()
        return ExportTraceServiceResponse()


async def _start(instance: Path, config: str) -> tuple[int, str]:
    """The exit code of one `perdura start` and all it printed."""

    instance.mkdir()
    (instance / "config.yml").write_text(config)
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    command = Path(sys.executable).with_name("perdura")
    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        ended = await anyio.run_process(
            [str(command), "start", "--check-and-stop", "--port", str(port)],
            env=host_subprocess_environment(PERDURA_INSTANCE_DIR=str(instance)),
            stderr=subprocess.STDOUT,
            check=False,
        )
    return ended.returncode, ended.stdout.decode()


async def test_a_mistyped_key_stops_the_start_and_is_named(tmp_path: Path) -> None:
    code, printed = await _start(tmp_path / "instance", "runtme:\n  execution: {}\n")
    assert code != 0
    assert "runtme" in printed


async def test_traces_reach_the_collector_the_file_names(tmp_path: Path) -> None:
    collector = _Collector()
    server = grpc.server(futures.ThreadPoolExecutor(1), handlers=(collector,))
    port = server.add_insecure_port("127.0.0.1:0")
    server.start()
    try:
        code, printed = await _start(
            tmp_path / "instance",
            "otel:\n"
            "  exporter_type: otlp\n"
            "  service_name: perdura-at-home\n"
            f"  endpoint: http://127.0.0.1:{port}\n",
        )
        assert code == 0, printed
        assert collector.arrived.is_set()
    finally:
        server.stop(None)
    names = {
        attribute.value.string_value
        for request in collector.received
        for spans in request.resource_spans
        for attribute in spans.resource.attributes
        if attribute.key == "service.name"
    }
    assert names == {"perdura-at-home"}
