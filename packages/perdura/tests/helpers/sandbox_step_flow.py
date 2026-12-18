"""Run one Agent Step through the sandbox's public Step execution flow."""

from __future__ import annotations

import json
import time
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest
from perdura.abi.execution.sandbox_submission import SandboxSubmissionKind
from perdura.infra.runtime.sandbox import exec_flow
from perdura.infra.runtime.sandbox.exec_flow import ToolMaps
from perdura.infra.runtime.sandbox.process_state import SandboxProcessContext
from perdura.primitive.identities import ContextId, RunId
from perdura.primitive.operation_identity import FIRST_SANDBOX_OPERATION_ORDINAL


async def run_step(
    root: Path,
    source: str,
    namespace: dict[str, object],
    *,
    context: SandboxProcessContext | None = None,
) -> tuple[dict[str, object], SandboxProcessContext]:
    """Execute a block and observe the serialized result on its output socket."""
    messages: list[dict[str, object]] = []

    class Socket:
        def send_multipart(self, frames: list[bytes]) -> None:
            messages.append(json.loads(frames[-1]))

    ctx = context or SandboxProcessContext(
        patch={},
        workdir=str(root),
        runtime_artifacts_root=str(root),
        context_id=ContextId("context"),
        run_id=RunId("run"),
        runtime_identity="runtime",
    )
    ctx.pub_socket = Socket()
    ctx.patch.setdefault("max_var_value_len", 1024)
    ctx.runtime_artifacts_root = str(root)

    async def entropy(context: SandboxProcessContext) -> None:
        context.entropy_pool = bytes(4096)

    with (
        TemporaryDirectory(prefix="perdura-step-output-") as artifacts,
        pytest.MonkeyPatch.context() as patch,
    ):
        ctx.runtime_artifacts_root = artifacts
        patch.setattr(exec_flow, "refill_entropy_pool", entropy)
        await exec_flow.exec_step_flow(
            {
                "seq": 0,
                "submission_kind": SandboxSubmissionKind.AGENT_STEP.value,
                "code": source,
                "submission_token": "step-public",
                "first_operation_ordinal": FIRST_SANDBOX_OPERATION_ORDINAL,
                "deadline_at": time.time() + 60,
                "kill_at": time.time() + 70,
                "text_output_spool": "output.txt",
            },
            namespace,
            ctx,
            ToolMaps(),
        )
    results = [message for message in messages if message.get("type") == "exec_result"]
    assert len(results) == 1
    return results[0], ctx
