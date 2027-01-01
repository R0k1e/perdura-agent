"""An id the directory does not hold is no Context."""

from pathlib import Path

import pytest
from helpers.context_owner import bare_context_artifacts
from perdura.app.context_actor_access import ContextNotFoundError
from perdura.infra.runtime.context_supervisor import ContextSupervisor
from perdura.infra.telemetry.runtime_diagnostics import BindableRuntimeDiagnosticSink
from perdura.kernel.actor.log_advance import LogAdvanceHub
from perdura.kernel.instance.context_provisioning import ContextDirectory
from perdura.primitive.identities import ContextId, OccurredAt


@pytest.mark.anyio
async def test_unknown_context_lookup_uses_the_context_not_found_domain(
    tmp_path: Path,
) -> None:
    directory = ContextDirectory()
    supervisor = ContextSupervisor(
        diagnostics=BindableRuntimeDiagnosticSink(),
        instance_root=tmp_path,
        activity=LogAdvanceHub(location="Context missing test activity"),
        directory=lambda: directory,
        artifacts=bare_context_artifacts(tmp_path),
        clock=lambda: OccurredAt(1),
        mailbox_capacity=4,
        command_timeout_seconds=5,
        shutdown_timeout_seconds=5,
    )

    async with supervisor.running():
        with pytest.raises(ContextNotFoundError) as raised:
            await supervisor.now(ContextId("missing"))

    assert raised.value.context_id == "missing"
