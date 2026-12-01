"""Dangerous-skip confirmation was removed.

full-access does not grant a capability and is not rejected remotely. No
sandbox mode installs a grant.
"""

from __future__ import annotations

import pytest
from perdura.abi.execution.process_boundary import SandboxMode
from perdura.app.execution.sandbox_capability import (
    execution_policy_preset,
    require_boundary_capability,
)
from perdura.primitive.identities import CapabilityToken, InstanceId

_INSTANCE = InstanceId("preset-instance")
_NONE: frozenset[CapabilityToken] = frozenset()


@pytest.mark.parametrize("mode", (*tuple(SandboxMode), None))
def test_no_sandbox_mode_grants_a_capability_or_a_preset(
    mode: SandboxMode | None,
) -> None:
    require_boundary_capability(mode, capabilities=_NONE)
    assert (
        execution_policy_preset(mode, capabilities=_NONE, instance_id=_INSTANCE) is None
    )
