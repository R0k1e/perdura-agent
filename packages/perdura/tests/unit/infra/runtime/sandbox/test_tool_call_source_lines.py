"""Line tracking attributes every tool call to the statement line that issued it."""

from __future__ import annotations

import ast
from pathlib import Path

from perdura.infra.runtime.sandbox.deadline_stop import (
    AGENT_CODE_FILENAME,
    LineTrackingInjector,
    make_track_line,
)
from perdura.infra.runtime.sandbox.process_state import SandboxProcessContext
from perdura.primitive.identities import ContextId, StepId


def _run_tracked(tmp_path: Path, code: str) -> list[int | None]:
    ctx = SandboxProcessContext(
        patch={},
        workdir=str(tmp_path),
        context_id=ContextId("ctx-lines"),
        run_id=None,
        runtime_identity="rt-lines",
    )
    ctx.current_step_id = StepId("step-lines")
    recorded_lines: list[int | None] = []

    def probe() -> None:
        with ctx.tool_scope("probe.call", None) as invocation:
            recorded_lines.append(invocation.source_line)

    tree = ast.parse(code, filename=AGENT_CODE_FILENAME)
    tree = LineTrackingInjector().visit(tree)
    ast.fix_missing_locations(tree)
    namespace: dict[str, object] = {
        "__builtins__": __builtins__,
        "__track_line__": make_track_line(ctx),
        "probe": probe,
    }
    exec(  # noqa: S102 - the test runs code as the Agent does
        compile(tree, AGENT_CODE_FILENAME, "exec"), namespace
    )
    return recorded_lines


def test_a_tool_call_records_the_statement_line_that_issued_it(tmp_path: Path) -> None:
    code = "first = 1\nsecond = 2\nprobe()\nfourth = 4\nprobe()\n"

    assert _run_tracked(tmp_path, code) == [3, 5]


def test_a_tool_call_nested_in_a_block_records_its_own_line(tmp_path: Path) -> None:
    code = (
        "flag = True\n"
        "if flag:\n"
        "    x = 1\n"
        "    probe()\n"
        "for _ in range(2):\n"
        "    y = 2\n"
        "    probe()\n"
    )

    assert _run_tracked(tmp_path, code) == [4, 7, 7]


def test_a_tool_call_inside_a_helper_keeps_the_calling_statement_line(
    tmp_path: Path,
) -> None:
    code = (
        "def run_helper():\n"
        "    '''Helper docstring preserved.'''\n"
        "    step = 1\n"
        "    probe()\n"
        "\n"
        "before = 0\n"
        "run_helper()\n"
        "between = 1\n"
        "if True:\n"
        "    run_helper()\n"
    )

    assert _run_tracked(tmp_path, code) == [7, 10]
