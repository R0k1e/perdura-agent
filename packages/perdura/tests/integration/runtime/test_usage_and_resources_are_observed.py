"""An operator reads Instance usage and resources from a running or stopped Host.

A real Host served on loopback answers `perdura observe usage` and
`observe resources` with what it has not written yet. After it stops, the same
figures are read from the bounded files and the recorded stores, and the
Instance total is the sum of its Contexts.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import anyio
import pytest
import uvicorn
from anyio import to_thread
from helpers.http_app import bind_test_http_authority, create_test_http_app
from helpers.queued_inference import reserve_local_port, scripted_inference
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.served_http_app import SignalFreeUvicornServer
from perdura import __main__ as cli_entrypoint
from perdura.infra.persistence.security.api_token import InstanceApiToken
from perdura.infra.telemetry.resource_sampler import resolve_resource_file_path
from perdura.infra.telemetry.usage_file import resolve_usage_file_path
from perdura.sdk import (
    Client,
    ContextCreateRequest,
    ContextCreateSpec,
    IdempotencyKey,
)
from returns.result import Success

pytestmark = [
    pytest.mark.anyio,
    pytest.mark.contract_family("runtime.host"),
    pytest.mark.no_dashboard_release_input,
]


@asynccontextmanager
async def _listening_host(root: Path) -> AsyncIterator[str]:
    """A Host listening where its Instance lock says it does."""
    port = reserve_local_port()
    base_url = f"http://127.0.0.1:{port}"
    app = create_test_http_app(root, dashboard_port=port)
    bind_test_http_authority(app, local_url=base_url)
    server = SignalFreeUvicornServer(
        uvicorn.Config(
            app, host="127.0.0.1", port=port, access_log=False, log_config=None
        )
    )
    async with anyio.create_task_group() as tasks:
        tasks.start_soon(server.serve)
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            while not server.started:
                await anyio.sleep(0.02)
        try:
            yield base_url
        finally:
            server.should_exit = True


async def _observe(
    root: Path, capsys: pytest.CaptureFixture[str], *arguments: str
) -> dict[str, object]:
    capsys.readouterr()
    exit_code = await to_thread.run_sync(
        cli_entrypoint.main, ["--instance", str(root), "observe", *arguments]
    )
    output = capsys.readouterr()
    assert exit_code == 0, output.err
    return json.loads(output.out)


async def test_usage_and_resources_read_the_same_from_a_running_and_a_stopped_host(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root = tmp_path / "instance"
    root.mkdir()
    async with scripted_inference(root, monkeypatch, ("Done.", "Done.")):
        async with _listening_host(root) as base_url:
            token = InstanceApiToken(root).read()
            async with Client.connect(base_url, token=token) as sdk:
                for name in ("first", "second"):
                    created = await sdk.contexts.create(
                        ContextCreateRequest(
                            instructions="Say you are ready.",
                            spec=ContextCreateSpec(
                                model_id="fake-model", mcp_servers=()
                            ),
                        ),
                        idempotency_key=IdempotencyKey(f"create-{name}"),
                    )
                    assert isinstance(created, Success), created
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                while True:
                    live = await _observe(root, capsys, "usage")
                    if live["total"]["model_call_count"] >= 2:
                        break
                    await anyio.sleep(0.1)
            live_window = await _observe(root, capsys, "usage", "--since", "2h")
            live_resources = await _observe(root, capsys, "resources")

        stopped = await _observe(root, capsys, "usage")
        stopped_window = await _observe(root, capsys, "usage", "--since", "2h")
        stopped_resources = await _observe(root, capsys, "resources")
        per_context = [
            await _observe(
                root, capsys, "usage", "--context-id", str(row["context_id"])
            )
            for row in stopped["workspaces"]
        ]

    assert resolve_usage_file_path(root).is_file()
    assert resolve_resource_file_path(root).is_file()
    assert live["total"]["model_call_count"] == 2
    # Personal, which made no call, and the two workspaces.
    assert len(live["workspaces"]) == 3
    for field in ("model_call_count", "input_tokens", "output_tokens"):
        assert live["total"][field] == live_window["total"][field]
        assert live["total"][field] == stopped["total"][field]
        assert live["total"][field] == stopped_window["total"][field]
    for row, context in zip(stopped["workspaces"], per_context, strict=True):
        assert row["context_count"] == 1
        assert row["usage"]["input_tokens"] == context["summary"]["total_input_tokens"]
    assert stopped["total"]["input_tokens"] == sum(
        context["summary"]["total_input_tokens"] for context in per_context
    )
    for report in (live_resources, stopped_resources):
        metrics = {(row["context_id"], row["metric"]) for row in report["series"]}
        assert (None, "host_rss_bytes") in metrics
        for row in stopped["workspaces"]:
            if not row["usage"]["model_call_count"]:
                continue
            assert (row["context_id"], "records") in metrics
            assert (row["context_id"], "db_bytes") in metrics
