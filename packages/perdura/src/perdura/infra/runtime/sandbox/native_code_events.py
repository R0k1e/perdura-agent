"""The timer Code action surface installed in the managed Python namespace."""

from dataclasses import dataclass
from types import SimpleNamespace

from perdura.abi.plugin.events import TimerEverySource
from perdura.infra.runtime.sandbox.process_state import SandboxProcessContext
from perdura.infra.runtime.sandbox.syscall_bus import SandboxCtxBus


@dataclass(frozen=True)
class _CodeAction:
    program: str
    arguments: dict[str, object]


def native_code_events(context: SandboxProcessContext) -> SimpleNamespace:
    bus = SandboxCtxBus(context)

    def every(seconds: float, *, max_fires: int) -> TimerEverySource:
        return TimerEverySource(seconds=seconds, max_fires=max_fires)

    def code(
        program: str, *, arguments: dict[str, object] | None = None
    ) -> _CodeAction:
        return _CodeAction(program, {} if arguments is None else dict(arguments))

    async def subscribe(
        *, source: TimerEverySource, action: _CodeAction, name: str | None = None
    ) -> str:
        if not isinstance(source, TimerEverySource) or not isinstance(
            action, _CodeAction
        ):
            raise TypeError("Use a timer source and events.action.code")
        transfer = bus.export_python_value(action.arguments).model_dump(mode="json")
        result = await bus.sys_call(
            "event.register_subscription",
            {
                "source": source.model_dump(mode="json"),
                "action": {
                    "kind": "code",
                    "name": name or "Timer code",
                    "program": action.program,
                    "arguments_transfer": transfer,
                },
                "name": name,
            },
        )
        if not isinstance(result, str) or not result:
            raise ValueError("Timer registration returned no subscription ID")
        return result

    return SimpleNamespace(
        source=SimpleNamespace(timer=SimpleNamespace(every=every)),
        action=SimpleNamespace(code=code),
        subscribe=subscribe,
    )
