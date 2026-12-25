from __future__ import annotations

from perdura.abi.execution.syscall import SyscallErrorCode
from perdura.abi.plugin.context import PluginContext, PluginRuntimeContext
from perdura.abi.plugin.declaration_document import (
    PluginHookDocument,
    PluginHookSurfaceDocument,
)
from perdura.abi.plugin.hooks import (
    Hook,
    HookInput,
    HookPhase,
    HookRefusal,
    HookResult,
    ToolPreUseHookInput,
)
from perdura.abi.plugin.module_reference import PluginCallableReference

_GATED_TOOL_NAME = "shell.run"
_HOOK_NAME = "shell_remove_gate"


class ShellRemoveGateHook(Hook):
    @property
    def name(self) -> str:
        return _HOOK_NAME

    async def run(self, hook_input: HookInput) -> HookResult:
        if not isinstance(hook_input, ToolPreUseHookInput):
            return HookResult()
        command_value = hook_input.args.get("cmd", "")
        if not isinstance(command_value, str) or "rm -rf" not in command_value:
            return HookResult()
        return HookResult(
            refusal=HookRefusal(
                code=SyscallErrorCode("dangerous_shell_command"),
                summary="The command contains rm -rf.",
                details={"tool_name": hook_input.tool_name},
            )
        )


def build_hook(ctx: PluginRuntimeContext) -> Hook:
    del ctx
    return ShellRemoveGateHook()


def register(ctx: PluginContext) -> None:
    # Declares one fixed-phase hook binding. The binding names the tool it
    # gates, so the host enters plugin code only for that tool.
    ctx.declare_hook_surface(
        PluginHookSurfaceDocument(
            hooks=(
                PluginHookDocument(
                    name=_HOOK_NAME,
                    phase=HookPhase.TOOL_PRE_USE,
                    factory=PluginCallableReference(
                        module="dev.perdura/plugin.py", attribute="build_hook"
                    ),
                    tool_names=frozenset({_GATED_TOOL_NAME}),
                ),
            ),
        )
    )
