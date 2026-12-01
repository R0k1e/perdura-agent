"""Behavior: the Seatbelt probe proves the same profile from any launch directory.

An operator starts the Host from wherever their shell is, often inside a
source checkout under their home. Managed children inherit the working
directory of the process broker, which is the Host's launch directory. The
probe child is a Python interpreter run with `-c` under the probe profile, so
that directory is first on its import path; when the profile does not grant
it, the first import fails and the Host falls back to an unconfined process
boundary. This runs the real `sandbox-exec` through a broker started in a
directory the profile does not grant.
"""

from __future__ import annotations

import platform
import shutil
from pathlib import Path

import pytest
from helpers.process_scratch import process_scratch_for_tests
from perdura.abi.execution.process_boundary import ProcessBoundaryKind
from perdura.infra.process.managed_process import ProcessRegistry
from perdura.infra.process.process_broker import ProcessBroker
from perdura.infra.runtime.sandbox.process_boundary_resolver import (
    probe_os_sandbox_capabilities,
)

pytestmark = pytest.mark.contract_family("runtime.work")

_sandbox_exec = shutil.which("sandbox-exec")


@pytest.mark.skipif(
    platform.system() != "Darwin" or _sandbox_exec is None,
    reason="the probe under test is the Seatbelt realization",
)
async def test_the_seatbelt_probe_passes_when_the_host_starts_in_an_ungranted_directory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert _sandbox_exec is not None
    # A checkout directory that neither holds nor contains the runtime the
    # probe grants, like an operator's shell somewhere in their source tree.
    monkeypatch.chdir(Path(__file__).resolve().parents[5] / "docs")

    async with ProcessBroker.running() as broker:
        registry = ProcessRegistry(broker)
        try:
            probe = await probe_os_sandbox_capabilities(
                ProcessBoundaryKind.SEATBELT,
                _sandbox_exec,
                process_registry=registry,
                scratch=process_scratch_for_tests(),
            )
        finally:
            await registry.shutdown_all()

    assert probe.returncode == 0, probe.stderr
