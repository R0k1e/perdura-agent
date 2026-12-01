"""A failed diagnostic write preserves the sandbox's original death signal."""

from __future__ import annotations

import asyncio
import signal
import sys
from pathlib import Path

import pytest
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.subprocess_environment import subprocess_environment
from perdura.infra.process.managed_process import (
    ManagedProcess,
    ManagedProcessKind,
    ProcessRegistry,
)


@pytest.mark.asyncio
async def test_a_writer_that_cannot_write_does_not_raise(
    tmp_path: Path,
    process_registry: ProcessRegistry,
) -> None:
    process = await ManagedProcess.spawn(
        [
            sys.executable,
            "-c",
            """
import os
import resource
import signal
import sys
from perdura.infra.runtime.sandbox.core_dump import install_core_dump_signal_handlers
from perdura.infra.runtime.sandbox.process_state import SandboxProcessContext
from perdura.primitive.identities import ContextId, RunId, StepId, StepSeq

resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
ctx = SandboxProcessContext(
    patch={"max_var_value_len": 200},
    workdir=sys.argv[1],
    runtime_artifacts_root=sys.argv[1],
    context_id=ContextId("context"),
    run_id=RunId("run"),
    runtime_identity="runtime",
)
ctx.begin_step_identity(
    step_id=StepId("step"), step_index=StepSeq(4), first_operation_ordinal=2,
)
ctx.in_agent_exec = True
install_core_dump_signal_handlers(ctx)
os.kill(os.getpid(), signal.SIGABRT)
""",
            str(tmp_path / "never-created"),
        ],
        env=subprocess_environment(HOME=str(tmp_path)),
        kind=ManagedProcessKind.PROBE,
        registry=process_registry,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        result = await process.communicate(timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS)
    finally:
        await process.finalize()
    assert result.returncode == -signal.SIGABRT
    assert not (tmp_path / "never-created").exists()
