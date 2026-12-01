from __future__ import annotations

import errno
import os
import shutil
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest
from loguru import logger
from perdura.abi.tool.async_result import HandleNotReady
from perdura.abi.tool.results import strip_implementation_traceback
from perdura.infra.runtime.sandbox import syscall_refusal
from perdura.infra.runtime.sandbox.process_state import SandboxProcessContext
from perdura.primitive.identities import ContextId, RunId

from packages.perdura.tests.unit.infra.runtime.sandbox.test_exec_flow_handle_not_ready import (
    run_step,
)

_TIMESTAMP_SYSCALLS = frozenset({"utimensat", "utimes", "utime", "futimesat"})
# The filter as it stood before the timestamp syscalls were admitted: the
# boundary whose EPERM cost an Agent a Step, and the only one the explanation
# has anything to say about. With the real admitted set every mapped operation
# is admitted and the reason renders exactly as it always has.
_ADMITTED_WITHOUT_TIMESTAMPS = tuple(
    name
    for name in syscall_refusal.SECCOMP_ADMITTED_SYSCALLS
    if name not in _TIMESTAMP_SYSCALLS
)


def _raise_from_host_boundary() -> None:
    raise RuntimeError("sandbox boundary failure")


@pytest.mark.anyio
async def test_host_traceback_is_complete_and_agent_failure_hides_host_path(
    tmp_path: Path,
) -> None:
    context = SandboxProcessContext(
        context_id=ContextId("context"),
        run_id=RunId("run"),
        runtime_identity="runtime",
        patch={},
        workdir=str(tmp_path),
        runtime_artifacts_root=str(tmp_path),
    )

    def fail_with_evidence():
        with context.tool_scope("state.save", effect=None) as invocation:
            context.append_tool_call(
                invocation=invocation, args={}, result=None, duration_ms=1, error=None
            )
        _raise_from_host_boundary()

    host_diagnostics = []
    sink = logger.add(host_diagnostics.append, level="DEBUG", format="{message}")
    try:
        result, _ = await run_step(
            tmp_path,
            "fail_with_evidence()",
            {"fail_with_evidence": fail_with_evidence},
            context=context,
        )
    finally:
        logger.remove(sink)
    host_path = str(Path(__file__).resolve())
    assert any(host_path in record for record in host_diagnostics)
    assert result["exit"] == "failure"
    assert result["failed_line"] == 1
    [tool_call] = result["tool_calls"]
    assert tool_call["tool_name"] == "state.save"
    assert tool_call["invocation_key"]
    assert host_path not in str(result)


async def _agent_failure_reason(
    monkeypatch: pytest.MonkeyPatch,
    *,
    agent_code: str,
    namespace: dict[str, object],
    sandbox_ns: dict[str, object] | None = None,
) -> str:
    """Observe an ordinary failure through the complete public execution flow."""
    with TemporaryDirectory() as directory:
        result, _ = await run_step(
            Path(directory), agent_code, {**(sandbox_ns or {}), **namespace}
        )
    assert result["exit"] == "failure"
    assert result["failed_code"] == agent_code
    assert result["failed_line"] == 1
    assert result["run_failure"] is False
    assert result["return_contract_refused"] is False
    reason = result["reason"]
    return reason


def _refuse_utime(destination: Path) -> object:
    """Stand in for the kernel refusing `utimensat` with the filter's default."""

    def _raise_operation_not_permitted(
        path: object, *args: object, **kwargs: object
    ) -> None:
        del path, args, kwargs
        raise PermissionError(errno.EPERM, "Operation not permitted", str(destination))

    return _raise_operation_not_permitted


@pytest.mark.anyio
async def test_an_eperm_the_filter_does_not_admit_names_the_syscall(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The incident's failure: `shutil.copy2` refused at its timestamp step.

    The Agent's own line names no operation here, so the sentence is resolved
    from the innermost mapped traceback frame -- `shutil.copystat`, which is
    where `copy2` raises.
    """

    source = tmp_path / "source.pdf"
    source.write_text("source")
    destination = tmp_path / "results" / "report.pdf"
    destination.parent.mkdir()
    monkeypatch.setattr(os, "utime", _refuse_utime(destination))
    monkeypatch.setattr(
        syscall_refusal, "SECCOMP_ADMITTED_SYSCALLS", _ADMITTED_WITHOUT_TIMESTAMPS
    )

    await _agent_failure_reason(
        monkeypatch,
        agent_code="copy(source, destination)",
        namespace={
            "copy": shutil.copy2,
            "source": str(source),
            "destination": str(destination),
        },
    )


@pytest.mark.anyio
async def test_an_eperm_whose_syscall_is_admitted_renders_exactly_as_before(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """With `utimensat` admitted, this EPERM is the filesystem's to explain."""

    source = tmp_path / "source.pdf"
    source.write_text("source")
    destination = tmp_path / "results" / "report.pdf"
    destination.parent.mkdir()
    monkeypatch.setattr(os, "utime", _refuse_utime(destination))

    await _agent_failure_reason(
        monkeypatch,
        agent_code="copy(source, destination)",
        namespace={
            "copy": shutil.copy2,
            "source": str(source),
            "destination": str(destination),
        },
    )


@pytest.mark.anyio
async def test_an_exception_that_is_not_an_eperm_gains_no_sentence(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A missing file names the same operation and is still nobody's refusal."""

    missing = tmp_path / "absent.txt"
    monkeypatch.setattr(
        syscall_refusal, "SECCOMP_ADMITTED_SYSCALLS", _ADMITTED_WITHOUT_TIMESTAMPS
    )

    await _agent_failure_reason(
        monkeypatch,
        agent_code="os.utime(target)",
        namespace={"os": os, "target": str(missing)},
    )


@pytest.mark.anyio
async def test_a_missing_module_states_nothing_when_the_sandbox_has_no_install(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _agent_failure_reason(
        monkeypatch,
        agent_code="import perdura_absent_module",
        namespace={},
    )


@pytest.mark.anyio
async def test_a_missing_submodule_renders_exactly_as_before(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _agent_failure_reason(
        monkeypatch,
        agent_code="import json.perdura_absent_submodule",
        namespace={},
    )


@pytest.mark.anyio
async def test_an_import_error_that_is_not_a_missing_module_renders_as_before(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _agent_failure_reason(
        monkeypatch,
        agent_code="raise ImportError('native extension failed to load')",
        namespace={},
    )


def test_strip_implementation_traceback_drops_perdura_src_frames() -> None:
    def _implementation_raise() -> None:
        raise HandleNotReady("pending")

    try:
        _implementation_raise()
    except HandleNotReady as error:
        strip_implementation_traceback(error)
        assert error.args == ("pending",)
