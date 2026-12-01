"""The refusal to disable or deactivate a plugin that must stay."""

from __future__ import annotations

from enum import StrEnum, unique

from perdura.kernel.messaging.command_refusal import CommandRefusal
from perdura.primitive.identities import PluginName


@unique
class PluginDisableRefusalReason(StrEnum):
    CORE = "core"
    BUILTIN_INSTANCE = "builtin_instance"
    DEPENDENTS = "dependents"


class PluginDisableRefused(CommandRefusal, ValueError):
    """A plugin may not be disabled or deactivated now; ``str`` is the Agent sentence."""

    def __init__(
        self,
        name: PluginName,
        reason: PluginDisableRefusalReason,
        dependents: tuple[PluginName, ...] = (),
    ) -> None:
        self.name = name
        self.reason = reason
        self.dependents = dependents
        super().__init__(_sentence(name, reason, dependents))


def _sentence(
    name: PluginName,
    reason: PluginDisableRefusalReason,
    dependents: tuple[PluginName, ...],
) -> str:
    if reason is PluginDisableRefusalReason.CORE:
        return f"{name} is a core plugin and stays enabled."
    if reason is PluginDisableRefusalReason.BUILTIN_INSTANCE:
        return f"{name} is a built-in plugin and stays bound at the Instance."
    listed = ", ".join(str(item) for item in dependents)
    return f"{name} is needed by {listed}, which stays enabled until it is disabled."
