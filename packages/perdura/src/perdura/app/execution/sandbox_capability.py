"""Creation no longer expands a sandbox mode into grants or interaction mode.

full-access releases the OS sandbox and does not require a capability token,
does not imply non-interactive, and does not install an all-object grant.
"""

from __future__ import annotations

from perdura.abi.execution.process_boundary import SandboxMode
from perdura.app.config.sections.execution import ExecutionSettingsPatch
from perdura.primitive.identities import CapabilityToken, InstanceId

DANGEROUS_SANDBOX_CAPABILITY = CapabilityToken("sandbox-policy:dangerous")


class DangerousSandboxCapabilityMissing(PermissionError):
    """Retained so older callers can still name the error. Nothing raises it."""


def require_boundary_capability(
    sandbox_mode: SandboxMode | None,
    *,
    capabilities: frozenset[CapabilityToken],
) -> None:
    """full-access is an ordinary setting. No capability gates it."""

    del sandbox_mode, capabilities


def execution_policy_preset(
    sandbox_mode: SandboxMode | None,
    *,
    capabilities: frozenset[CapabilityToken],
    instance_id: InstanceId,
) -> None:
    """A sandbox mode does not write grants or the interaction mode."""

    del sandbox_mode, capabilities, instance_id
    return None


def resolve_execution_policy_patch(
    patch: ExecutionSettingsPatch | None,
    *,
    capabilities: frozenset[CapabilityToken],
) -> None:
    """A context patch does not carry the sandbox pair."""

    del patch, capabilities
    return None


__all__ = (
    "DANGEROUS_SANDBOX_CAPABILITY",
    "DangerousSandboxCapabilityMissing",
    "execution_policy_preset",
    "require_boundary_capability",
    "resolve_execution_policy_patch",
)
