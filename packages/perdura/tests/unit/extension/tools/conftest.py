"""Shared fixtures for extension/tools unit tests.

Handle-method dispatch (HandleToolMeta) resolves the active sandbox context from
the process-global slot via ``get_sandbox_ctx_optional``. Many tests in this
package install a fake context with ``set_sandbox_ctx`` and never clear it, which
leaks into later tests and makes them order-dependent. Resetting the global slot
around every test keeps each test file independently runnable.

The tool invoker (``perdura.abi.execution.tool_invocation``) is the same kind
of process-global composition-root seam, bound once by sandbox bootstrap in
production; tests get the real ``invoke_visible_tool_async`` wired by default so
handle-method dispatch behaves exactly as it did before the seam existed.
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
