"""Runtime hook registry populated by plugins."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field

from perdura.abi.plugin.hooks import Hook, HookPhase, SelectedHook


@dataclass(frozen=True)
class _HookBinding:
    """One selected hook together with the selection it declared."""

    selected: SelectedHook
    tool_names: frozenset[str]

    def selects(self, tool_name: str | None) -> bool:
        if tool_name is None:
            return True
        if not self.tool_names:
            return True
        return tool_name in self.tool_names

    @property
    def order_key(self) -> tuple[str, str]:
        return (self.selected.plugin, self.selected.hook.name)


@dataclass(frozen=True)
class OwnedHookBinding:
    """One hook binding as seen from its owning plugin, across every phase."""

    phase: HookPhase
    hook_name: str
    tool_names: frozenset[str]


@dataclass
class RuntimeHookRegistry:
    """Host-owned mutable hook registry populated by plugins."""

    _bindings_by_phase: dict[HookPhase, list[_HookBinding]] = field(
        default_factory=lambda: defaultdict(list)
    )

    def register_hook(
        self,
        phase: HookPhase,
        hook: Hook,
        *,
        tool_names: frozenset[str] = frozenset(),
        owner: str = "",
    ) -> None:
        hook_name = hook.name
        bindings = self._bindings_by_phase[phase]
        if any(binding.selected.hook.name == hook_name for binding in bindings):
            raise ValueError(
                "RuntimeHookRegistry.register_hook duplicate hook "
                f"name={hook_name!r} phase={phase.value!r}"
            )
        bindings.append(
            _HookBinding(
                selected=SelectedHook(plugin=owner, hook=hook),
                tool_names=tool_names,
            )
        )

    def hooks_for(
        self,
        phase: HookPhase,
        tool_name: str | None = None,
    ) -> tuple[SelectedHook, ...]:
        selected = tuple(
            binding
            for binding in self._bindings_by_phase.get(phase, ())
            if binding.selects(tool_name)
        )
        return tuple(
            binding.selected
            for binding in sorted(selected, key=lambda binding: binding.order_key)
        )

    def unregister_owner(self, owner: str) -> None:
        for phase, bindings in tuple(self._bindings_by_phase.items()):
            kept = [binding for binding in bindings if binding.selected.plugin != owner]
            if kept:
                self._bindings_by_phase[phase] = kept
                continue
            self._bindings_by_phase.pop(phase, None)

    def bindings_for_owner(self, owner: str) -> tuple[OwnedHookBinding, ...]:
        owned = (
            OwnedHookBinding(
                phase=phase,
                hook_name=binding.selected.hook.name,
                tool_names=binding.tool_names,
            )
            for phase, bindings in self._bindings_by_phase.items()
            for binding in bindings
            if binding.selected.plugin == owner
        )
        return tuple(
            sorted(owned, key=lambda binding: (binding.phase.value, binding.hook_name))
        )


__all__ = ["OwnedHookBinding", "RuntimeHookRegistry"]
