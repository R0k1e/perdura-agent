"""The commands an operator types against their own running Host.

One `perdura start` serves them all. Each command is a real process; what it
prints and its exit code are all the test reads.
"""

from __future__ import annotations

import json
import os
import re
import stat
import subprocess
import sys
from collections.abc import AsyncIterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path

import anyio
import grpc
import httpx
import pytest
from helpers.queued_inference import (
    ProviderRefusal,
    execute_python_turn,
    return_expression,
    scripted_inference,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.subprocess_environment import host_subprocess_environment
from opentelemetry.proto.collector.trace.v1 import (
    trace_service_pb2,
    trace_service_pb2_grpc,
)
from perdura.infra.persistence.security.api_token import InstanceApiToken

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("cli.public")]

_REFUSED = ProviderRefusal(400, {"error": {"message": "This model is not served."}})


class _TraceCollector(trace_service_pb2_grpc.TraceServiceServicer):
    """The person's OpenTelemetry collector, on this machine."""

    def __init__(self) -> None:
        self.services: set[str] = set()
        self.span_names: list[str] = []

    def Export(self, request, context):
        for resource in request.resource_spans:
            self.services.update(
                attribute.value.string_value
                for attribute in resource.resource.attributes
                if attribute.key == "service.name"
            )
            for scope in resource.scope_spans:
                self.span_names.extend(span.name for span in scope.spans)
        return trace_service_pb2.ExportTraceServiceResponse()


@dataclass(frozen=True)
class Commands:
    environment: dict[str, str]
    instance: Path

    async def run(self, *arguments: str) -> subprocess.CompletedProcess[bytes]:
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            return await anyio.run_process(
                [sys.executable, "-m", "perdura", *arguments],
                env=self.environment,
                check=False,
            )

    async def local(self, *arguments: str) -> str:
        completed = await self.run("--instance", str(self.instance), *arguments)
        assert completed.returncode == 0, completed.stderr.decode()
        return completed.stdout.decode()


@asynccontextmanager
async def _started_host(commands: Commands) -> AsyncIterator[str]:
    """`perdura start` on a free port; yields the address it printed."""

    async with await anyio.open_process(
        [
            sys.executable,
            "-m",
            "perdura",
            "--instance",
            str(commands.instance),
            "start",
            "--port",
            "0",
            "--no-open",
            "--stop-on-stdin-eof",
        ],
        env=commands.environment,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    ) as host:
        assert host.stdout is not None and host.stdin is not None
        printed = bytearray()
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            while (
                match := re.search(
                    rb"(http://127\.0\.0\.1:\d+)/dashboard/ui#code=", printed
                )
            ) is None:
                printed.extend(await host.stdout.receive())

        async def drain() -> None:
            async for chunk in host.stdout:
                printed.extend(chunk)

        async with anyio.create_task_group() as tasks:
            tasks.start_soon(drain)
            try:
                yield match[1].decode()
            finally:
                await host.stdin.aclose()
                with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    await host.wait()


async def _create_workspace(origin: str, token: str, name: str) -> str:
    async with httpx.AsyncClient(
        base_url=origin,
        trust_env=False,
        headers={"Authorization": f"Bearer {token}"},
    ) as client:
        created = await client.post(
            "/ui-api/v1/contexts",
            json={"name": name, "instructions": "Keep it."},
            headers={"Idempotency-Key": name},
        )
        created.raise_for_status()
        return created.json()["context_id"]


async def _diagnostics(commands: Commands, context_id: str, *more: str) -> list:
    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        while not (
            records := json.loads(
                await commands.local(
                    "observe", "diagnostics", "--context-id", context_id, *more
                )
            )
        ):
            await anyio.sleep(1)
    return records


def _connected(origin: str, token_file: Path, *arguments: str) -> Sequence[str]:
    return (*arguments, "--connect", origin, "--api-token-file", str(token_file))


@local_launch_effect(
    LaunchEffect.PREPARED_RUNTIME,
    reason="Launches only the prepared perdura CLI with a temporary instance and an ephemeral port; the installer on PATH is a fixture script.",
)
async def test_an_operator_reads_and_manages_a_running_host_from_the_command_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    instance = tmp_path / "instance"
    instance.mkdir()
    collector = _TraceCollector()
    receiver = grpc.server(ThreadPoolExecutor(max_workers=2))
    trace_service_pb2_grpc.add_TraceServiceServicer_to_server(collector, receiver)
    port = receiver.add_insecure_port("127.0.0.1:0")
    receiver.start()
    (instance / "config.yml").write_text(
        "otel:\n"
        "  service_name: ledger-desk\n"
        "  exporter_type: otlp\n"
        f"  endpoint: http://127.0.0.1:{port}\n"
    )
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    installed = tmp_path / "installer-arguments"
    installer = bin_dir / "uv"
    installer.write_text(f'#!/bin/sh\nprintf \'%s\\n\' "$@" > "{installed}"\n')
    installer.chmod(installer.stat().st_mode | stat.S_IXUSR)

    try:
        async with scripted_inference(instance, monkeypatch, ()) as inference:
            environment = host_subprocess_environment(
                OPENAI_API_KEY=os.environ["OPENAI_API_KEY"]
            )
            commands = Commands(environment, instance)
            async with _started_host(commands) as origin:
                token = InstanceApiToken(instance).read()
                token_file = tmp_path / "api-token"
                token_file.write_text(token)
                token_file.chmod(0o600)

                async def answered(*arguments: str) -> object:
                    completed = await commands.run(
                        *_connected(origin, token_file, *arguments)
                    )
                    assert completed.returncode == 0, completed.stderr.decode()
                    return json.loads(completed.stdout)

                async def refused(*arguments: str) -> object:
                    completed = await commands.run(
                        *_connected(origin, token_file, *arguments)
                    )
                    assert completed.returncode == 2, completed.stdout.decode()
                    return json.loads(completed.stderr.decode().splitlines()[-1])

                inference.enqueue_response(
                    execute_python_turn("Doing it.", return_expression())
                )
                ledger = await _create_workspace(origin, token, "Quince ledger")
                await inference.await_script_consumed()

                # `context list` names each Context and its layer (C9).
                listed = await answered("context", "list")
                layers = {item["context_id"]: item["layer"] for item in listed["items"]}
                assert layers[ledger] == "workspace"
                assert "personal" in layers.values()

                # `workspace show`, `archive`, `restore`, `delete` (C8).
                shown = await answered("workspace", "show", ledger)
                assert shown["workspace_id"] == ledger
                stale = str(shown["revision"] + 7)
                assert await refused(
                    "workspace", "archive", ledger, "--expected-revision", stale
                )
                archived = await answered(
                    "workspace",
                    "archive",
                    ledger,
                    "--expected-revision",
                    str(shown["revision"]),
                    "--wait-for-archived",
                )
                restored = await answered(
                    "workspace",
                    "restore",
                    ledger,
                    "--expected-revision",
                    str(archived["revision"]),
                )
                assert restored["lifecycle"] != archived["lifecycle"]
                assert restored == await answered("workspace", "show", ledger)
                await answered(
                    "workspace",
                    "archive",
                    ledger,
                    "--expected-revision",
                    str(restored["revision"]),
                    "--wait-for-archived",
                )
                await answered("workspace", "delete", ledger)
                assert await refused("workspace", "show", ledger)
                remaining = await answered("workspace", "list")
                assert ledger not in {
                    item["workspace_id"] for item in remaining["items"]
                }

                # A failed job leaves diagnostics to read (C15).
                # The model refuses this one.
                inference.enqueue_response(_REFUSED)
                watch = await _create_workspace(origin, token, "Crate watch")
                records = await _diagnostics(commands, watch)
                assert {record["context_id"] for record in records} == {watch}
                assert len(await _diagnostics(commands, watch, "--limit", "1")) == 1

                # `plugin-deps` reports and installs what a Plugin declares (C10).
                status = await commands.local("plugin-deps", "status", "feishu")
                assert status.startswith("feishu: installed lark-oapi")

            # A stopping Host flushes the spans it still holds (C25).
            assert collector.services == {"ledger-desk"}
            assert collector.span_names

        commands.environment["PATH"] = (
            f"{bin_dir}{os.pathsep}{commands.environment['PATH']}"
        )
        report = await commands.local("plugin-deps", "install", "feishu")
        assert "feishu: installed lark-oapi" in report
        asked = installed.read_text().splitlines()
        assert asked[asked.index("--target") + 1].startswith(str(instance))
        assert any(argument.startswith("lark-oapi") for argument in asked)

        # `remote-access setup` signs a signed-out device in (R2).
        signed_in = tmp_path / "signed-in"
        tailscale = bin_dir / "tailscale"
        tailscale.write_text(
            "#!/bin/sh\n"
            'if [ "$1" = "up" ]; then\n'
            "  echo 'To authenticate, visit https://login.tailscale.com/a/desk'\n"
            f"  touch '{signed_in}'\n"
            f"elif [ -f '{signed_in}' ]; then\n"
            '  printf \'{"BackendState":"Running","TailscaleIPs":["100.64.0.1"]}\'\n'
            "else\n"
            '  printf \'{"BackendState":"NeedsLogin"}\'\n'
            "fi\n"
        )
        tailscale.chmod(0o755)
        set_up = await commands.local("remote-access", "setup", "--no-sudo")
        assert "https://login.tailscale.com/a/desk" in set_up
        assert signed_in.is_file()
    finally:
        receiver.stop(None)

    # A key the configuration does not know stops the start (C24).
    (instance / "config.yml").write_text("observability: {}\n")
    stopped = await commands.run(
        "--instance", str(instance), "start", "--port", "0", "--no-open"
    )
    assert stopped.returncode != 0
    assert "observability" in (stopped.stdout + stopped.stderr).decode()


@local_launch_effect(
    LaunchEffect.PREPARED_RUNTIME,
    reason="Launches only the prepared perdura CLI with a temporary instance and an ephemeral port.",
)
@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "Model-call spans carry no context id, so `observe trace` refuses the "
        "trace that the same Context's diagnostics report"
    ),
)
async def test_the_trace_a_diagnostic_reports_can_be_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    instance = tmp_path / "instance"
    instance.mkdir()
    async with scripted_inference(instance, monkeypatch, (_REFUSED,)):
        environment = host_subprocess_environment(
            OPENAI_API_KEY=os.environ["OPENAI_API_KEY"]
        )
        commands = Commands(environment, instance)
        async with _started_host(commands) as origin:
            token = InstanceApiToken(instance).read()
            watch = await _create_workspace(origin, token, "Crate watch")
            records = await _diagnostics(commands, watch)
    traced = next(record["trace_id"] for record in records if record.get("trace_id"))
    completed = await commands.run(
        "--instance",
        str(instance),
        "observe",
        "trace",
        "--trace-id",
        traced,
        "--context-id",
        watch,
    )
    assert completed.returncode == 0, completed.stderr.decode()[-300:]
    assert traced in completed.stdout.decode()
