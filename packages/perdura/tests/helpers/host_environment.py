"""One fixed host for tests that recover instance state.

Recovery needs the default the host contributes, its timezone. A test that read the real
host would assert differently on a laptop in Shanghai than on CI in UTC, so it
is given a host that never moves. Tests about discovery itself use the real one.
"""

from __future__ import annotations

import os

from perdura.abi.execution.process_environment import (
    HostExecutionSnapshot,
    capture_host_execution_snapshot,
)
from perdura.kernel.instance.settings_models import HostEnvironmentDefaults

TEST_HOST_DEFAULTS = HostEnvironmentDefaults(timezone_name="UTC")


def real_host_execution_snapshot(**overrides: str) -> HostExecutionSnapshot:
    """The snapshot a Host would take at startup, for tests that spawn processes.

    A test that launches a real subprocess needs the real Host `PATH` to find a
    real executable, so this reads the running environment exactly once, the
    same way the composition root does.
    """

    return capture_host_execution_snapshot({**os.environ, **overrides})


__all__ = ["TEST_HOST_DEFAULTS", "real_host_execution_snapshot"]
