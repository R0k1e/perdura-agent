"""A sandbox mode does not expand into grants or a capability gate."""

from __future__ import annotations

import pytest
from perdura.abi.execution.process_boundary import SandboxMode
from perdura.app.execution.sandbox_capability import execution_policy_preset
from perdura.primitive.identities import CapabilityToken, InstanceId

_INSTANCE = InstanceId("preset-instance")
_NONE: frozenset[CapabilityToken] = frozenset()


@pytest.mark.parametrize("mode", (*tuple(SandboxMode), None))
def test_no_sandbox_mode_installs_a_permission_preset(
    mode: SandboxMode | None,
) -> None:
    assert (
        execution_policy_preset(mode, capabilities=_NONE, instance_id=_INSTANCE) is None
    )
