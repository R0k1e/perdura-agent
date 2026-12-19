"""A Step's returned Python value is kept as the program returned it."""

from __future__ import annotations

from pathlib import Path

from perdura.infra.runtime.sandbox.exec_output import validate_inline
from perdura.infra.runtime.sandbox.process_state import SandboxProcessContext
from perdura.primitive.identities import ContextId, RunId


def test_an_internal_program_keeps_its_python_result(tmp_path: Path) -> None:
    original = object()
    errors, value = validate_inline(
        original,
        SandboxProcessContext(
            patch={},
            workdir=str(tmp_path),
            context_id=ContextId("context"),
            run_id=RunId("execution"),
            runtime_identity="internal-result-runtime",
        ),
    )
    assert errors == []
    assert value is original
