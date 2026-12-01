"""Lifecycle binder for owner-scoped Plugin registrations."""

from __future__ import annotations

import inspect
from collections import defaultdict
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING

from perdura.app.plugin_host.activation import (
    PluginActivationRuntimeContext,
)
from perdura.app.plugin_host.registry_contracts import (
    PluginActivationCallbackFn,
    PluginShutdownCallback,
)
from perdura.app.plugin_host.status import (
    PluginDiagnostic,
    PluginLoadPhase,
)

if TYPE_CHECKING:
    from perdura.app.plugin_host.registry import PluginRegistry


@dataclass
class _PluginLifecycleBinder:
    shutdown_callbacks_by_owner: dict[str, list[PluginShutdownCallback]] = field(
        default_factory=lambda: defaultdict(list)
    )
    activation_callbacks_by_owner: dict[str, list[PluginActivationCallbackFn]] = field(
        default_factory=lambda: defaultdict(list)
    )

    def register_shutdown_callback(
        self,
        callback: PluginShutdownCallback,
        *,
        owner: str,
    ) -> None:
        if not owner:
            raise ValueError(
                "_PluginLifecycleBinder.register_shutdown_callback: "
                "owner must be non-empty"
            )
        self.shutdown_callbacks_by_owner[owner].append(callback)

    def register_activation_callback(
        self,
        callback: PluginActivationCallbackFn,
        *,
        owner: str,
    ) -> None:
        if not owner:
            raise ValueError(
                "_PluginLifecycleBinder.register_activation_callback: "
                "owner must be non-empty"
            )
        self.activation_callbacks_by_owner[owner].append(callback)

    async def shutdown_owner(self, owner: str) -> tuple[PluginDiagnostic, ...]:
        callbacks = tuple(self.shutdown_callbacks_by_owner.pop(owner, ()))
        diagnostics: list[PluginDiagnostic] = []
        for callback_idx, callback in enumerate(callbacks):
            try:
                callback_result = callback()
                if inspect.isawaitable(callback_result):
                    await callback_result
            except Exception as exc:
                diagnostics.append(
                    PluginDiagnostic(
                        phase=PluginLoadPhase.SHUTDOWN,
                        exception_type=type(exc).__name__,
                        message=(
                            "_PluginLifecycleBinder.shutdown_owner: "
                            f"shutdown callback failed owner={owner!r} "
                            f"callback_idx={callback_idx} "
                            f"with {type(exc).__name__}: {exc}"
                        ),
                    )
                )
        return tuple(diagnostics)

    async def activate_owner(
        self,
        owner: str,
        ctx: PluginActivationRuntimeContext,
    ) -> None:
        callbacks = tuple(self.activation_callbacks_by_owner.get(owner, ()))
        for callback in callbacks:
            callback_result = callback(ctx)
            if inspect.isawaitable(callback_result):
                await callback_result

    def unregister_owner(self, owner: str) -> None:
        self.shutdown_callbacks_by_owner.pop(owner, None)
        self.activation_callbacks_by_owner.pop(owner, None)


def register_shutdown_callback(
    self: PluginRegistry,
    callback: PluginShutdownCallback,
    *,
    owner: str,
) -> None:
    self._plugin_lifecycle_binder.register_shutdown_callback(
        callback,
        owner=owner,
    )


def register_activation_callback(
    self: PluginRegistry,
    callback: PluginActivationCallbackFn,
    *,
    owner: str,
) -> None:
    self._plugin_lifecycle_binder.register_activation_callback(
        callback,
        owner=owner,
    )


async def shutdown_owner(
    self: PluginRegistry, owner: str
) -> tuple[PluginDiagnostic, ...]:
    diagnostics = await self._plugin_lifecycle_binder.shutdown_owner(owner)
    return tuple(
        replace(
            diagnostic,
            message=diagnostic.message.replace(
                "_PluginLifecycleBinder.shutdown_owner",
                "PluginRegistry.shutdown_owner",
            ),
        )
        for diagnostic in diagnostics
    )


async def activate_owner(
    self: PluginRegistry,
    owner: str,
    ctx: PluginActivationRuntimeContext,
) -> None:
    await self._plugin_lifecycle_binder.activate_owner(owner, ctx)
