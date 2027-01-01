"""The commands an operator types against their own running Host.

One `perdura start` serves them all. Each command is a real process; what it
prints and its exit code are all the test reads.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
from collections.abc import AsyncIterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager, closing
from dataclasses import dataclass
from pathlib import Path
from zipfile import ZipFile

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
from perdura.infra.persistence.context.layout import context_store_path
from perdura.infra.persistence.security.api_token import InstanceApiToken
from perdura.primitive.identities import ContextId

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = pytest.mark.anyio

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

                # Keep one completed workspace for observe and export checks.
                inference.enqueue_response(
                    execute_python_turn("Steady work.", return_expression())
                )
                steady = await _create_workspace(origin, token, "Steady desk")
                await inference.await_script_consumed()

                # `observe` reads work while the Host is running.
                obs_ctx = json.loads(
                    await commands.local("observe", "context", "--context-id", steady)
                )
                assert obs_ctx["context_id"] == steady
                obs_usage_ctx = json.loads(
                    await commands.local("observe", "usage", "--context-id", steady)
                )
                assert obs_usage_ctx["summary"]["model_call_count"] >= 1
                obs_usage_inst = json.loads(await commands.local("observe", "usage"))
                assert obs_usage_inst["total"]["model_call_count"] >= 1
                obs_usage_since = json.loads(
                    await commands.local("observe", "usage", "--since", "1h")
                )
                assert obs_usage_since["since"] is not None
                obs_res = json.loads(await commands.local("observe", "resources"))
                assert "series" in obs_res
                obs_wakes = json.loads(
                    await commands.local("observe", "wakes", "--context-id", steady)
                )
                assert obs_wakes["summary"]["inferences"] >= 1
                obs_maint = json.loads(
                    await commands.local(
                        "observe", "maintenance", "--context-id", steady
                    )
                )
                assert "rows" in obs_maint

                # `export` commands work while the Host is running.
                run_traj = tmp_path / "running-trajectory.zip"
                assert json.loads(
                    await commands.local(
                        "export",
                        "trajectory",
                        "--context-id",
                        steady,
                        "--output",
                        str(run_traj),
                    )
                ) == {"output": str(run_traj)}
                with ZipFile(run_traj) as archive:
                    assert "manifest.json" in archive.namelist()
                    assert "canonical/code_runs.jsonl" in archive.namelist()

                run_diag = tmp_path / "running-diagnose.zip"
                assert json.loads(
                    await commands.local(
                        "export", "diagnose", "--output", str(run_diag)
                    )
                ) == {"output": str(run_diag)}
                with ZipFile(run_diag) as archive:
                    assert "runtime-evidence.json" in archive.namelist()

                # Reads succeed and offline writes refuse while the Host holds the Instance.
                assert "models" in json.loads(await commands.local("settings", "get"))
                refused_settings = await commands.run(
                    "--instance", str(instance), "settings", "set", "--seed", "7"
                )
                assert refused_settings.returncode == 2
                assert "INSTANCE_IN_USE" in refused_settings.stderr.decode()
                assert "providers" in json.loads(
                    await commands.local("provider", "list")
                )
                inference.enqueue_response("ok")
                assert (
                    json.loads(await commands.local("provider", "test"))["ok"] is True
                )
                incomplete = await commands.run(
                    "--instance",
                    str(instance),
                    "provider",
                    "test",
                    "--model-id",
                    "provider-test",
                    "--api-base",
                    "http://127.0.0.1",
                )
                assert incomplete.returncode == 2
                error = json.loads(incomplete.stdout)["message"]
                assert all(
                    option in error
                    for option in ("--model-id", "--api-base", "--protocol", "--model")
                )
                refused_provider = await commands.run(
                    "--instance",
                    str(instance),
                    "provider",
                    "set",
                    "--model-id",
                    "fake-model",
                    "--effort",
                    "low",
                )
                assert refused_provider.returncode == 2
                assert "INSTANCE_IN_USE" in refused_provider.stderr.decode()
                refused_uninstall = await commands.run(
                    "--instance", str(instance), "uninstall", "--yes"
                )
                assert refused_uninstall.returncode == 1
                assert "Dashboard:" in await commands.local("dashboard", "--no-open")
                tok_path_text = json.loads(await commands.local("api-token", "path"))[
                    "path"
                ]
                assert Path(tok_path_text).is_file()
                rotated_path = json.loads(await commands.local("api-token", "rotate"))[
                    "path"
                ]
                assert rotated_path == tok_path_text

                # `plugin-deps` reports and installs what a Plugin declares (C10).
                status = await commands.local("plugin-deps", "status", "feishu")
                assert status.startswith("feishu: installed lark-oapi")

            # A stopping Host flushes the spans it still holds (C25).
            assert collector.services == {"ledger-desk"}
            assert collector.span_names

            # Stopped-Host parity: reads/exports/mutations succeed; online-only commands refuse.
            assert "stopped" in (await commands.local("stop")).lower()
            assert (
                await commands.run(
                    "--instance", str(instance), "dashboard", "--no-open"
                )
            ).returncode == 2
            assert (
                await commands.run("--instance", str(instance), "api-token", "rotate")
            ).returncode == 2
            assert (
                await commands.run(
                    "context",
                    "list",
                    "--connect",
                    "http://127.0.0.1:1",
                    "--api-token-file",
                    str(token_file),
                )
            ).returncode == 2
            assert (
                json.loads(
                    await commands.local("observe", "context", "--context-id", steady)
                )["context_id"]
                == steady
            )
            assert (
                json.loads(await commands.local("observe", "usage"))["total"][
                    "model_call_count"
                ]
                >= 1
            )
            assert (
                json.loads(await commands.local("observe", "wakes"))["summary"][
                    "inferences"
                ]
                >= 1
            )
            assert "rows" in json.loads(await commands.local("observe", "maintenance"))
            assert "series" in json.loads(await commands.local("observe", "resources"))
            stopped_traj = tmp_path / "stopped-trajectory.zip"
            assert json.loads(
                await commands.local(
                    "export",
                    "trajectory",
                    "--context-id",
                    steady,
                    "--output",
                    str(stopped_traj),
                )
            ) == {"output": str(stopped_traj)}
            assert (
                json.loads(await commands.local("settings", "set", "--seed", "13"))[
                    "seed"
                ]
                == 13
            )
            inference.enqueue_response("ok")
            assert json.loads(await commands.local("provider", "test"))["ok"] is True

            # Damaged row: instance-wide observe and diagnose name it and show the rest.
            damaged_instance = tmp_path / "damaged-instance"
            shutil.copytree(instance, damaged_instance)
            damaged_db = context_store_path(damaged_instance, ContextId(watch))
            with closing(sqlite3.connect(damaged_db)) as database:
                database.execute(
                    "UPDATE object SET body = ? WHERE kind = 'context'",
                    (b"corrupted-not-valid",),
                )
                database.commit()
            damaged_commands = Commands(environment, damaged_instance)
            damaged_usage = json.loads(await damaged_commands.local("observe", "usage"))
            assert watch in damaged_usage["unavailable_context_ids"]
            assert any(ws["context_id"] == steady for ws in damaged_usage["workspaces"])
            damaged_wakes = json.loads(await damaged_commands.local("observe", "wakes"))
            assert watch in damaged_wakes["unavailable_context_ids"]
            assert damaged_wakes["summary"]["inferences"] >= 1
            damaged_maint = json.loads(
                await damaged_commands.local("observe", "maintenance")
            )
            assert watch in damaged_maint["unavailable_context_ids"]
            damaged_diag = tmp_path / "damaged-diagnose.zip"
            assert json.loads(
                await damaged_commands.local(
                    "export", "diagnose", "--output", str(damaged_diag)
                )
            ) == {"output": str(damaged_diag)}
            with ZipFile(damaged_diag) as archive:
                manifest = json.loads(archive.read("manifest.json"))
                evidence = json.loads(archive.read("runtime-evidence.json"))
            assert manifest["evidence_status"] == "partial"
            assert any(
                item["code"] == "message_log_unreadable" and watch in item["message"]
                for item in manifest["collector_diagnostics"]
            )
            assert any(ctx["context_id"] == steady for ctx in evidence["contexts"])

            # Isolated uninstall inside tmp_path: --keep-data keeps, full removes.
            uninstall_home = tmp_path / "uninstall-home"
            uninstall_instance = uninstall_home / ".perdura"
            shutil.copytree(instance, uninstall_instance)
            uninstall_env = host_subprocess_environment(
                HOME=str(uninstall_home),
                PERDURA_INSTANCE_DIR=str(uninstall_instance),
            )
            uninstall_commands = Commands(uninstall_env, uninstall_instance)
            await uninstall_commands.local("uninstall", "--keep-data", "--yes")
            assert uninstall_instance.exists()
            await uninstall_commands.local("uninstall", "--yes")
            assert not uninstall_instance.exists()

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
