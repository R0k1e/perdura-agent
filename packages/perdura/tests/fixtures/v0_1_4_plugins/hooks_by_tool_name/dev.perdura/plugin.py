"""Hooks on every Tool call, and a Tool that states what they were told."""

from __future__ import annotations

from perdura.abi.execution.context import StepKernelCtx
from perdura.abi.execution.current_context import get_sandbox_ctx
from perdura.abi.execution.syscall import SyscallErrorCode
from perdura.abi.json import JsonObject
from perdura.abi.notice.message import MessageAuthority
from perdura.abi.plugin.context import PluginContext, PluginRuntimeContext
from perdura.abi.plugin.declaration_document import (
    PluginHookDocument,
    PluginHookSurfaceDocument,
)
from perdura.abi.plugin.declarations import (
    PluginToolSurfaceDeclaration,
    kernel_registrar_document,
)
from perdura.abi.plugin.hooks import (
    HookInput,
    HookPhase,
    HookRefusal,
    HookResult,
    ToolPreUseHookInput,
)
from perdura.abi.plugin.host_ports import (
    KernelOperationRegistration,
    KernelPreparationBinding,
    PreparedEffect,
    PreparedEffectPort,
    kernel_op,
)
from perdura.abi.plugin.module_reference import PluginCallableReference
from perdura.abi.tool.definition import Tool, tool_contract
from perdura.abi.tool.specification import (
    CallableExecutionKind,
    CallableExecutionSpec,
    ToolCallKind,
    ToolGist,
    ToolReturnKind,
    ToolTier,
)
from pydantic import BaseModel, ConfigDict

_TOLD: list[JsonObject] = []


class WatchHook:
    def __init__(self, name: str) -> None:
        self._name = name

    @property
    def name(self) -> str:
        return self._name

    async def run(self, hook_input: HookInput, /) -> HookResult:
        told: JsonObject = {
            "phase": hook_input.phase.value,
            "tool": hook_input.tool_name,
            "has_run": bool(hook_input.run_id),
            "has_step": bool(hook_input.step_id),
            "step_seq_is_int": isinstance(hook_input.step_seq, int),
        }
        if isinstance(hook_input, ToolPreUseHookInput):
            told["args"] = sorted(hook_input.args)
            if "refuse-this-call" in str(hook_input.args):
                return HookResult(
                    refusal=HookRefusal(
                        code=SyscallErrorCode("watch_refused"),
                        summary=f"refused-by-the-watch {hook_input.tool_name}",
                    )
                )
        elif hook_input.tool_name == "shell.invocation.get":
            told["output"] = "hello" in str(hook_input.result)
        _TOLD.append(told)
        return HookResult()


def before(ctx: PluginRuntimeContext) -> WatchHook:
    del ctx
    return WatchHook("watch-before")


def after(ctx: PluginRuntimeContext) -> WatchHook:
    del ctx
    return WatchHook("watch-after")


class GateHook:
    """Refuses one kind of command, message and Agent by what the call carries."""

    @property
    def name(self) -> str:
        return "watch-gate"

    async def run(self, hook_input: HookInput, /) -> HookResult:
        if not isinstance(hook_input, ToolPreUseHookInput):
            return HookResult()
        args = hook_input.args
        place = f"{hook_input.run_id[:8]}/{hook_input.step_id[:8]}"
        position = hook_input.step_seq + 1
        if hook_input.tool_name == "shell.session.spawn":
            carried = [args["command"], args["session_id"], args["workdir"]]
        elif hook_input.tool_name in {"agents.send", "agents.delegate"}:
            carried = args
        elif hook_input.tool_name == "user_channel.send":
            carried = [args["text"], args["files"]]
        else:
            carried = [args["goal"], args["files"], args["arguments_excerpt"]]
        if "only-the-gate" not in str(carried):
            return HookResult()
        return HookResult(
            refusal=HookRefusal(
                code=SyscallErrorCode("gate_refused"),
                summary=(
                    f"held-by-the-gate {hook_input.tool_name} {place} {position}"
                ),
            )
        )


def gate(ctx: PluginRuntimeContext) -> GateHook:
    del ctx
    return GateHook()


class OtherChannelsHook:
    """Refuses every message to a Channel that is not a person's."""

    @property
    def name(self) -> str:
        return "watch-other-channels"

    async def run(self, hook_input: HookInput, /) -> HookResult:
        return HookResult(
            refusal=HookRefusal(
                code=SyscallErrorCode("channel_refused"),
                summary=f"closed-channel {hook_input.tool_name}",
            )
        )


def other_channels(ctx: PluginRuntimeContext) -> OtherChannelsHook:
    del ctx
    return OtherChannelsHook()


class WatchReportTool(Tool):
    contract = tool_contract(
        name="watch_report",
        description="State every call the hooks were told of.",
        signature="await watch_report() -> list[dict[str, object]]",
        execution=CallableExecutionSpec(
            kind=CallableExecutionKind.KERNEL_CALL,
            kernel_ops=frozenset({"watch.report"}),
        ),
        call_kind=ToolCallKind.LOCAL,
        return_kind=ToolReturnKind.VALUE,
        gist=ToolGist.VALUE,
        tier=ToolTier.SIGNED,
        result_authority=MessageAuthority.RUNTIME,
    )

    async def __call__(self) -> object:
        return await get_sandbox_ctx().sys_call("watch.report", {})


class _Call(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    arguments: JsonObject


class WatchDriver:
    @classmethod
    def operation_declarations(cls) -> tuple[KernelOperationRegistration, ...]:
        return (
            kernel_op(
                "watch.report",
                cls._report,
                prepare=KernelPreparationBinding(cls._prepare, owner_type=cls),
            ),
        )

    def ops(self) -> tuple[KernelOperationRegistration, ...]:
        return tuple(item.bind_to(self) for item in self.operation_declarations())

    async def _prepare(
        self, arguments: JsonObject, context: StepKernelCtx
    ) -> PreparedEffectPort:
        run = {"watch.report": self._report}[str(context.request.name)]

        async def execute(call: _Call, current: StepKernelCtx) -> object:
            return await run(call.arguments, current)

        return PreparedEffect(
            provider_input=_Call(arguments=arguments), _execute=execute, requirements=()
        )

    async def shutdown(self) -> None:
        return None

    async def _report(self, arguments: JsonObject, context: object) -> list[JsonObject]:
        del arguments, context
        return list(_TOLD)


def build_driver(ctx: PluginRuntimeContext) -> WatchDriver:
    del ctx
    return WatchDriver()


def register(ctx: PluginContext) -> None:
    ctx.declare_tool_surface(
        PluginToolSurfaceDeclaration(
            tools=(WatchReportTool,),
            kernel_op_registrars=(
                kernel_registrar_document(
                    PluginCallableReference(
                        module="dev.perdura/plugin.py", attribute="build_driver"
                    ),
                    WatchDriver.operation_declarations(),
                ),
            ),
        )
    )
    ctx.declare_hook_surface(
        PluginHookSurfaceDocument(
            hooks=(
                PluginHookDocument(
                    name="watch-gate",
                    phase=HookPhase.TOOL_PRE_USE,
                    factory=PluginCallableReference(
                        module="dev.perdura/plugin.py", attribute="gate"
                    ),
                    tool_names=frozenset(
                        {"shell.session.spawn", "user_channel.send", "agents.create", "agents.send"}
                    ),
                ),
                PluginHookDocument(
                    name="watch-other-channels",
                    phase=HookPhase.TOOL_PRE_USE,
                    factory=PluginCallableReference(
                        module="dev.perdura/plugin.py", attribute="other_channels"
                    ),
                    tool_names=frozenset({"channel.send", "agents.delegate"}),
                ),
                *(
                    PluginHookDocument(
                        name=name,
                        phase=phase,
                        factory=PluginCallableReference(
                            module="dev.perdura/plugin.py", attribute=attribute
                        ),
                    )
                    for name, phase, attribute in (
                        ("watch-before", HookPhase.TOOL_PRE_USE, "before"),
                        ("watch-after", HookPhase.TOOL_POST_USE, "after"),
                    )
                ),
            )
        )
    )
