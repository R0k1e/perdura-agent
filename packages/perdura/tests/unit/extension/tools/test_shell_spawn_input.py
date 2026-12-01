"""Agent-facing spawn/sudo/external body parameter is ``input``.

Protects advertised signatures, HandleTool kwargs, parsed_args keys, and the
sys_call JSON keys those Agent calls emit. Does not pin first-paragraph
teaching prose.
"""

from __future__ import annotations

import inspect

import pytest
from perdura.plugins.builtin.shell.driver import (
    ShellExternalTool,
    ShellSessionHandle,
    ShellSudoTool,
)


def _spawn_call_signature() -> inspect.Signature:
    return inspect.signature(ShellSessionHandle.spawn.__call__)


def test_spawn_sudo_and_external_call_parameters_are_input_not_stdin() -> None:
    spawn_parameters = _spawn_call_signature().parameters
    sudo_parameters = inspect.signature(ShellSudoTool.__call__).parameters
    external_parameters = inspect.signature(ShellExternalTool.__call__).parameters

    for parameters in (spawn_parameters, sudo_parameters, external_parameters):
        assert "input" in parameters


def test_spawn_stdin_keyword_is_unexpected() -> None:
    with pytest.raises(TypeError):
        _spawn_call_signature().bind_partial(None, ["echo"], stdin="body")

    bound = _spawn_call_signature().bind_partial(None, ["echo"], input="body")
    assert bound.arguments["input"] == "body"


def test_spawn_handle_tool_payload_key_is_input() -> None:
    handle = ShellSessionHandle(session_id="session-1", workdir="/work")
    payload = ShellSessionHandle.spawn.build_handle_method_data(
        handle,
        {
            "command": ["python3", "-"],
            "timeout": 20,
            "env": None,
            "input": "print(1)",
        },
    )

    assert payload["input"] == "print(1)"
