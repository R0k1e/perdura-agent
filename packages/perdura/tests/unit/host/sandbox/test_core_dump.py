"""A dying sandbox dumps the CodeRun it was running, and keeps its own death signal."""

from __future__ import annotations

import asyncio
import signal
import sys
from pathlib import Path

import pytest
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.subprocess_environment import subprocess_environment
from perdura.abi.execution.agent_signal import AgentSignal
from perdura.infra.persistence.context.layout import core_dump_root
from perdura.infra.process.managed_process import (
    ManagedProcess,
    ManagedProcessKind,
    ProcessRegistry,
)
from perdura.kernel.execution.termination import CoreDump, core_dump_path

_DIE_WHILE_RUNNING_CODE = """
import os
import resource
import signal
import sys
from perdura.infra.runtime.sandbox.core_dump import install_core_dump_signal_handlers
from perdura.infra.runtime.sandbox.process_state import SandboxProcessContext
from perdura.primitive.identities import ContextId

resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
ctx = SandboxProcessContext(
    patch={"max_var_value_len": 200},
    workdir=sys.argv[1],
    runtime_artifacts_root=sys.argv[1],
    context_id=ContextId("context"),
    run_id=None,
    runtime_identity="runtime",
)
ctx.code_run_id = "r_dying"
ctx.in_agent_exec = True
install_core_dump_signal_handlers(ctx)
os.kill(os.getpid(), signal.SIGABRT)
"""


async def _die_while_running_code(
    artifacts_root: Path, process_registry: ProcessRegistry, home: Path
) -> int | None:
    process = await ManagedProcess.spawn(
        [sys.executable, "-c", _DIE_WHILE_RUNNING_CODE, str(artifacts_root)],
        env=subprocess_environment(HOME=str(home)),
        kind=ManagedProcessKind.PROBE,
        registry=process_registry,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        result = await process.communicate(timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS)
    finally:
        await process.finalize()
    return result.returncode


@pytest.mark.asyncio
async def test_a_dying_code_run_leaves_a_dump_that_names_it(
    tmp_path: Path,
    process_registry: ProcessRegistry,
) -> None:
    artifacts = tmp_path / "artifacts"
    core_dump_root(artifacts, "runtime").mkdir(parents=True)

    returncode = await _die_while_running_code(artifacts, process_registry, tmp_path)

    assert returncode == -signal.SIGABRT
    dump = CoreDump.model_validate_json(
        core_dump_path(artifacts, "runtime").read_text(encoding="utf-8")
    )
    assert (dump.context_id, dump.code_run_id) == ("context", "r_dying")
    assert dump.exit_signal is AgentSignal.SIGABRT
    assert "SIGABRT" in dump.reason


@pytest.mark.asyncio
async def test_a_writer_that_cannot_write_does_not_raise(
    tmp_path: Path,
    process_registry: ProcessRegistry,
) -> None:
    returncode = await _die_while_running_code(
        tmp_path / "never-created", process_registry, tmp_path
    )
    assert returncode == -signal.SIGABRT
    assert not (tmp_path / "never-created").exists()
