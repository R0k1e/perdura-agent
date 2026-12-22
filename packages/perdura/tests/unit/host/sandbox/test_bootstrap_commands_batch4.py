from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from perdura.infra.runtime.sandbox.bootstrap_commands import (
    check_undefined_name_details,
    dispatch_command,
    handle_check_code,
    handle_exec_module,
)
from perdura.infra.runtime.sandbox.function_provenance import ToolMaps


def _ctx() -> SimpleNamespace:
    return SimpleNamespace(
        pending_syscalls={},
        exec_task=None,
        context_id="context-1",
        run_id="run-1",
    )


def test_check_undefined_names_recurses_into_function_body() -> None:
    missing = check_undefined_name_details(
        "def priority_vendor_next_step():\n    _missing = []\n    return missing\n",
        set(),
    )

    assert [item.name for item in missing] == ["missing"]


@pytest.mark.parametrize(
    ("case_value_1", "case_value_2", "case_value_3"),
    [
        pytest.param(
            "runtime",
            "msg = me.mailbox[1][0]\nvalue = me.instructions\n",
            "me",
            id="handle_check_code_accepts_agent_definition_names",
        ),
        pytest.param(
            "task-failed",
            "raise RunFailed('stop')\n",
            "RunFailed",
            id="handle_check_code_accepts_task_failed_runtime_name",
        ),
    ],
)
def test_handle_check_code_accepts_agent_definition_names(
    monkeypatch: pytest.MonkeyPatch,
    case_value_1: str,
    case_value_2: str,
    case_value_3: str,
) -> None:
    class _NS(dict[str, object]):
        def __init__(self) -> None:
            super().__init__()
            self._kernel_ns: dict[str, object] = {}

        def public_name_set(self) -> set[str]:
            return {case_value_3}

    messages: list[dict[str, object]] = []
    monkeypatch.setattr(
        "perdura.infra.runtime.sandbox.bootstrap_commands.write_msg",
        lambda _ctx, payload: messages.append(payload),
    )
    ns = _NS()
    ns._kernel_ns = {}
    handle_check_code(
        {
            "_seq": case_value_1,
            "code": case_value_2,
            "known_public_names": [case_value_3],
        },
        ns,
        _ctx(),
    )
    assert messages == [
        {"type": "check_code_ok", "_seq": case_value_1, "errors": [], "warnings": []}
    ]


def test_handle_check_code_accepts_public_runtime_names(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _NS(dict[str, object]):
        def __init__(self) -> None:
            super().__init__()
            self._kernel_ns: dict[str, object] = {}

        def public_name_set(self) -> set[str]:
            return {"report"}

    messages: list[dict[str, object]] = []
    monkeypatch.setattr(
        "perdura.infra.runtime.sandbox.bootstrap_commands.write_msg",
        lambda _ctx, payload: messages.append(payload),
    )
    ns = _NS()
    ns._kernel_ns = {}

    handle_check_code(
        {
            "_seq": "public-runtime",
            "code": "value = report.upper()\n",
            "known_public_names": [],
        },
        ns,
        _ctx(),
    )

    assert messages == [
        {
            "type": "check_code_ok",
            "_seq": "public-runtime",
            "errors": [],
            "warnings": [],
        }
    ]


def test_handle_check_code_accepts_agent_definition_runtime_binding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _NS(dict[str, object]):
        def __init__(self) -> None:
            super().__init__()
            self._kernel_ns: dict[str, object] = {}

        def public_name_set(self) -> set[str]:
            return {"me"}

    messages: list[dict[str, object]] = []
    monkeypatch.setattr(
        "perdura.infra.runtime.sandbox.bootstrap_commands.write_msg",
        lambda _ctx, payload: messages.append(payload),
    )
    ns = _NS()
    ns._kernel_ns = {}

    handle_check_code(
        {
            "_seq": "missing-host-contract",
            "code": "msg = me.mailbox[0]\n",
        },
        ns,
        _ctx(),
    )

    assert messages == [
        {
            "type": "check_code_ok",
            "_seq": "missing-host-contract",
            "errors": [],
            "warnings": [],
        }
    ]


def test_handle_check_code_reports_an_undefined_name_inside_a_function(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _NS(dict[str, object]):
        def __init__(self) -> None:
            super().__init__()
            self._kernel_ns: dict[str, object] = {}

    messages: list[dict[str, object]] = []
    monkeypatch.setattr(
        "perdura.infra.runtime.sandbox.bootstrap_commands.write_msg",
        lambda _ctx, payload: messages.append(payload),
    )
    ns = _NS()
    ns._kernel_ns = {}

    handle_check_code(
        {
            "_seq": "scope",
            "code": (
                "def priority_vendor_next_step():\n"
                "    _missing = []\n"
                "    return missing\n"
            ),
        },
        ns,
        _ctx(),
    )

    assert len(messages) == 1
    response = messages[0]
    assert response["type"] == "check_code_ok"
    assert response["_seq"] == "scope"
    assert response["errors"]
    assert response["warnings"] == []


def test_handle_check_code_returns_syntax_warnings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _NS(dict[str, object]):
        def __init__(self) -> None:
            super().__init__()
            self._kernel_ns: dict[str, object] = {}

    messages: list[dict[str, object]] = []
    monkeypatch.setattr(
        "perdura.infra.runtime.sandbox.bootstrap_commands.write_msg",
        lambda _ctx, payload: messages.append(payload),
    )
    ns = _NS()
    ns._kernel_ns = {}

    handle_check_code({"_seq": "2", "code": 'pattern = "a\\|b"'}, ns, _ctx())

    # The gate's contract is that a syntax warning is reported, located, and
    # attributed -- not that CPython phrases it a particular way. 3.14 expanded
    # this message with a suggestion, which broke an assertion on the whole
    # string while the reported warning stayed correct.
    [reported] = messages
    assert reported["type"] == "check_code_ok"
    assert reported["_seq"] == "2"
    assert reported["errors"] == []
    warnings = reported["warnings"]
    assert isinstance(warnings, list)
    [warning] = warnings
    assert isinstance(warning, str)
    assert warning.startswith("SyntaxWarning at line 1:")
    assert "escape sequence" in warning
    assert "\\|" in warning


@pytest.mark.asyncio
async def test_dispatch_command_schedules_one_owned_exec_handler(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    loop = asyncio.get_running_loop()
    ctx = _ctx()
    ns = {}
    tool_maps = ToolMaps()
    release = asyncio.Event()

    async def _exec(*args: object) -> None:
        del args
        await release.wait()

    monkeypatch.setattr(
        "perdura.infra.runtime.sandbox.bootstrap_commands.exec_step_flow",
        AsyncMock(side_effect=_exec),
    )

    dispatch_command(
        {"type": "exec", "step_id": "step-1", "seq": 0, "code": "x = 1"},
        ctx,
        ns,
        tool_maps,
        loop,
    )

    assert ctx.exec_task is not None
    with pytest.raises(RuntimeError, match="overlapping exec commands"):
        dispatch_command(
            {"type": "exec", "step_id": "step-2", "seq": 1, "code": "x = 2"},
            ctx,
            ns,
            tool_maps,
            loop,
        )
    release.set()
    await ctx.exec_task
    await asyncio.sleep(0)
    assert ctx.exec_task is None


def test_exec_module_updates_namespace_and_reports_success(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    messages: list[dict[str, object]] = []
    monkeypatch.setattr(
        "perdura.infra.runtime.sandbox.bootstrap_commands.write_msg",
        lambda _ctx, payload: messages.append(payload),
    )
    namespace: dict[str, object] = {}

    handle_exec_module(
        {"_seq": "module-1", "name": "example", "code": "answer = 42"},
        namespace,
        _ctx(),
        ToolMaps(),
    )

    assert namespace["answer"] == 42
    assert messages == [
        {
            "type": "exec_module_ok",
            "_seq": "module-1",
            "tools": [],
        }
    ]
