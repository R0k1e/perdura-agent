"""Shell tool and Handle-method contracts declare their effect on the world.

Tools declare their effect: every agent-visible Tool and Handle-method contract
carries an explicit ``ToolEffect``: ``OBSERVE`` for read-only surfaces a
``done_when`` check script may call, ``MUTATE`` for anything that changes
external or session state (the unmarked default, so an unclassified method is
merely absent from a check context rather than dangerously present there).
This pins the shell module's classification field by field so a future
contract edit that silently reverts a read-only method to the ``MUTATE``
default — or a new shell method that never gets classified at all — fails
here instead of drifting unnoticed into (or out of) a check context.
"""

from __future__ import annotations

from perdura.abi.tool.specification import ToolEffect
from perdura.plugins.builtin.shell.driver import (
    ShellExternalTool,
    ShellInvocationHandle,
    ShellNewSessionTool,
    ShellSessionHandle,
    ShellSudoTool,
)

# Every method the shell module itself declares on ShellInvocationHandle,
# excluding the universal ``state`` method injected by shared handle
# infrastructure (out of this module's scope to classify).
_SHELL_INVOCATION_METHOD_EFFECTS = {
    "get": ToolEffect.OBSERVE,
    "cancel": ToolEffect.MUTATE,
    "observe": ToolEffect.OBSERVE,
    "history": ToolEffect.OBSERVE,
}

# Every method the shell module itself declares on ShellSessionHandle,
# excluding the universal ``state`` method.
_SHELL_SESSION_METHOD_EFFECTS = {
    "close": ToolEffect.MUTATE,
    "history": ToolEffect.OBSERVE,
    "spawn": ToolEffect.MUTATE,
}


def _declared_method_effects(handle_type: type) -> dict[str, ToolEffect]:
    return {
        method.name: method.effect
        for method in handle_type.contract.methods
        if method.name != "state"
    }


def test_shell_invocation_handle_method_effects_are_classified() -> None:
    assert _declared_method_effects(ShellInvocationHandle) == (
        _SHELL_INVOCATION_METHOD_EFFECTS
    )


def test_shell_session_handle_method_effects_are_classified() -> None:
    assert _declared_method_effects(ShellSessionHandle) == (
        _SHELL_SESSION_METHOD_EFFECTS
    )


def test_shell_new_session_tool_is_mutate() -> None:
    """Opening a session starts an external bash process — a mutation."""
    assert ShellNewSessionTool.contract.effect is ToolEffect.MUTATE


def test_shell_one_shot_tools_are_mutate() -> None:
    assert ShellSudoTool.contract.effect is ToolEffect.MUTATE
    assert ShellExternalTool.contract.effect is ToolEffect.MUTATE
