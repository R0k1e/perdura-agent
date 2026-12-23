"""A fresh workspace is observed by code before its first memory write."""

from __future__ import annotations

from ast import literal_eval
from pathlib import Path

import pytest
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import headers, open_lane_host
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    code_tool_turn,
    scripted_inference,
)
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.execution.syscall import OperationOutcome
from perdura.infra.persistence.context.layout import ContextDirectories
from perdura.kernel.context.code_run_state import CodeRunOutcome
from perdura.kernel.context.inference_reading import inference_read_facts
from perdura.primitive.identities import ContextId

pytestmark = pytest.mark.contract_family("runtime.namespace")


@pytest.mark.anyio
async def test_native_fresh_workspace_is_observed_before_its_first_memory_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    turns = (
        code_tool_turn(
            "Observe the workspace before making a memory entry.",
            """entries = sorted(path.name for path in me.workspace.iterdir())
await show({"workspace_inventory": entries})
entries""",
        ),
        code_tool_turn(
            "Record the first memory concept.",
            """assert entries == [], entries
await wiki.write(
    "first-inventory.md", "insight", "First workspace inventory",
    "The first workspace inventory precedes its first memory concept.",
    description="Use when checking the initial workspace inventory",
)""",
        ),
        "The initial inventory and memory entry are recorded.",
    )
    async with scripted_inference(tmp_path, monkeypatch, turns) as inference:
        async with open_lane_host(tmp_path) as host:
            server = host_server_state(host.app)
            runtime = server.services.runtime
            created = await host.http.post(
                "/api/v1/contexts",
                json={
                    "instructions": "Observe an empty workdir before writing memory.",
                    "spec": {"model_id": SCRIPTED_MODEL_ID, "mcp_servers": []},
                },
                headers=headers("native-workdir-inventory", "native-workdir-inventory"),
            )
            assert created.status_code == 200, created.text
            context_id = ContextId(str(created.json()["context_id"]))
            state = await wait_for_context_state(
                server,
                context_id=str(context_id),
                predicate=lambda snapshot: bool(inference_read_facts(snapshot))
                and inference_read_facts(snapshot)[-1].phase is RunPhase.SUCCEEDED,
                what="the explicit workspace observation and memory operation to settle",
            )
            first, second = state.code_runs.settled
            assert first.outcome is CodeRunOutcome.SUCCEEDED, first.traceback
            assert second.outcome is CodeRunOutcome.SUCCEEDED, second.traceback
            assert first.value_excerpt is not None
            assert literal_eval(first.value_excerpt) == []
            (shown,) = state.code_runs.records[0].shown
            assert shown.text is not None
            assert "workspace_inventory" in shown.text
            assert "[]" in shown.text
            assert not any(
                operation.name == "memory.write_entry" for operation in first.operations
            )
            (write,) = [
                operation
                for operation in second.operations
                if operation.name == "memory.write_entry"
            ]
            assert write.outcome is OperationOutcome.SUCCEEDED, write
            directories = ContextDirectories(
                instance_root=host.store_root, directory=lambda: runtime.state.contexts
            )
            root = directories.memory(context_id)
            assert root.is_dir()
            assert (root / "first-inventory.md").is_file()
            assert not state.steps
            assert inference.request_count == 3
            assert inference.exhausted_requests == 0
