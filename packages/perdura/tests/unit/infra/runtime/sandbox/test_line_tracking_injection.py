"""Statement attribution and docstrings observed while executing Agent code."""

from __future__ import annotations

from contextlib import asynccontextmanager, nullcontext
from pathlib import Path
from tempfile import TemporaryDirectory

import anyio
import pytest
from hypothesis import given
from hypothesis import strategies as st
from perdura.infra.runtime.sandbox.process_state import SandboxProcessContext
from perdura.primitive.identities import ContextId, RunId

from packages.perdura.tests.unit.infra.runtime.sandbox.test_exec_flow_handle_not_ready import (
    run_step,
)


@pytest.mark.anyio
@pytest.mark.parametrize(
    "header",
    [
        "if True:",
        "for item in [1]:",
        "with scope():",
        "try:",
        "match 1:",
    ],
)
async def test_nested_statements_report_their_executed_line(
    tmp_path: Path, header: str
) -> None:
    observed: list[int] = []
    turns = iter((True, False))
    namespace = {"scope": nullcontext, "once": lambda: next(turns)}
    source = header + "\n    observe()\n"
    line = 2
    if header == "try:":
        source += "finally:\n    pass\n"
    if header == "match 1:":
        source = "match 1:\n    case _:\n        observe()\n"
        line = 3
    # The callback reads the public cursor while the instrumented statement runs.
    context = SandboxProcessContext(
        patch={},
        workdir=str(tmp_path),
        context_id=ContextId("context"),
        run_id=RunId("run"),
        runtime_identity="runtime",
    )
    namespace["observe"] = lambda: observed.append(context.current_line)
    result, _ = await run_step(tmp_path, source, namespace, context=context)
    assert result["exit"] == "normal"
    assert observed == [line]


@pytest.mark.anyio
async def test_an_async_with_body_reports_its_own_line(tmp_path: Path) -> None:
    @asynccontextmanager
    async def scope():
        yield

    context = SandboxProcessContext(
        patch={},
        workdir=str(tmp_path),
        context_id=ContextId("context"),
        run_id=RunId("run"),
        runtime_identity="runtime",
    )
    observed: list[int] = []
    result, _ = await run_step(
        tmp_path,
        "async with scope():\n    observe()",
        {"scope": scope, "observe": lambda: observed.append(context.current_line)},
        context=context,
    )
    assert result["exit"] == "normal"
    assert observed == [2]


@pytest.mark.anyio
async def test_only_the_first_leading_string_is_the_module_docstring(
    tmp_path: Path,
) -> None:
    namespace = {}
    result, _ = await run_step(
        tmp_path, '"first"\n"second"\nvalue = __doc__', namespace
    )
    assert result["exit"] == "normal"
    assert namespace["value"] == "first"


@pytest.mark.anyio
async def test_a_function_keeps_its_docstring_and_uses_the_calling_steps_line(
    tmp_path: Path,
) -> None:
    context = SandboxProcessContext(
        patch={},
        workdir=str(tmp_path),
        context_id=ContextId("context"),
        run_id=RunId("run"),
        runtime_identity="runtime",
    )
    observed: list[int] = []
    namespace = {"observe": lambda: observed.append(context.current_line)}
    result, _ = await run_step(
        tmp_path,
        'def documented():\n    "Kept."\n    observe()\ndocumented()\nvalue = documented.__doc__',
        namespace,
        context=context,
    )
    assert result["exit"] == "normal"
    assert namespace["value"] == "Kept."
    assert observed == [4]


@given(
    headers=st.lists(
        st.sampled_from(["if True:", "for item in [1]:", "with scope():"]),
        min_size=1,
        max_size=8,
    )
)
def test_every_executed_statement_is_preceded_by_its_own_line_marker(
    headers: list[str],
) -> None:
    async def execute(root: Path):
        observed = []
        context = SandboxProcessContext(
            patch={},
            workdir=str(root),
            context_id=ContextId("context"),
            run_id=RunId("run"),
            runtime_identity="runtime",
        )
        source = "\n".join(
            "    " * index + header for index, header in enumerate(headers)
        )
        source += "\n" + "    " * len(headers) + "observe()"
        result, _ = await run_step(
            root,
            source,
            {
                "scope": nullcontext,
                "observe": lambda: observed.append(context.current_line),
            },
            context=context,
        )
        assert result["exit"] == "normal"
        assert observed == [len(headers) + 1]

    with TemporaryDirectory() as directory:
        anyio.run(execute, Path(directory))


@pytest.mark.anyio
async def test_a_class_body_keeps_the_enclosing_statement_line(tmp_path: Path) -> None:
    observed = []
    context = SandboxProcessContext(
        patch={},
        workdir=str(tmp_path),
        context_id=ContextId("context"),
        run_id=RunId("run"),
        runtime_identity="runtime",
    )
    result, _ = await run_step(
        tmp_path,
        "class Holder:\n    observe()",
        {"observe": lambda: observed.append(context.current_line)},
        context=context,
    )
    assert result["exit"] == "normal"
    assert observed == [1]
