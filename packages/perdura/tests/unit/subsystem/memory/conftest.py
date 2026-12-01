"""Shared fixtures for subsystem/memory unit tests.

The memory tool tests exercise handle-method dispatch (HandleToolMeta), which
resolves the active sandbox context and the tool invoker
(``perdura.abi.execution.tool_invocation``) from process-global composition-root
slots bound once by sandbox bootstrap in production. Without the real invoker
wired, ``get_tool_invoker()`` raises "no active tool invoker". Resetting both
seams around every test — same as ``extension/tools/conftest.py`` — keeps each
memory test file independently runnable and free of cross-test leakage.
"""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from perdura.abi.execution.current_context import set_sandbox_ctx
from perdura.abi.execution.tool_invocation import set_tool_invoker
from perdura.infra.runtime.sandbox.bootstrap_builtins import invoke_visible_tool_async


@pytest.fixture(autouse=True)
def _reset_sandbox_ctx() -> Iterator[None]:
    set_sandbox_ctx(None)
    set_tool_invoker(invoke_visible_tool_async)
    yield
    set_sandbox_ctx(None)
    set_tool_invoker(None)
