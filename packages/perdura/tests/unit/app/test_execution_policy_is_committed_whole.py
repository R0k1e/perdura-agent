"""Settings edits do not turn a sandbox mode into grants or interaction mode."""

from __future__ import annotations

from perdura.abi.execution.process_boundary import SandboxMode
from perdura.app.config.sections.execution import ExecutionSettingsPatch
from perdura.app.execution.sandbox_capability import (
    execution_policy_preset,
    resolve_execution_policy_patch,
)
from perdura.primitive.identities import CapabilityToken, InstanceId


def test_a_full_access_edit_does_not_require_a_capability_or_state_a_policy() -> None:
    assert (
        resolve_execution_policy_patch(
            ExecutionSettingsPatch(sandbox=SandboxMode.FULL_ACCESS),
            capabilities=frozenset(),
        )
        is None
    )
    assert (
        execution_policy_preset(
            SandboxMode.FULL_ACCESS,
            capabilities=frozenset[CapabilityToken](),
            instance_id=InstanceId("local"),
        )
        is None
    )
