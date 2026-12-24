"""A real Host opens from admitted metadata without executing Plugin modules."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest
from helpers.subprocess_environment import host_subprocess_environment

pytestmark = pytest.mark.contract_family("runtime.plugins")

_OPEN_HOST = """
import json
import os
import sys
import traceback
from pathlib import Path
from types import CodeType

import anyio

owner_pid = os.getpid()
executed = set()
observations = []
stage = "startup"

def observe(event, arguments):
    if event != "exec" or os.getpid() != owner_pid:
        return
    code = arguments[0]
    if not isinstance(code, CodeType):
        return
    source = code.co_filename.replace("\\\\", "/")
    if "/perdura/plugins/" in source or "/plugin-packages/" in source:
        executed.add(source)
        observations.append({"source": source, "stage": stage, "stack": traceback.format_stack(limit=12)})

sys.addaudithook(observe)

from perdura.bootstrap.application_host import DefaultApplicationServicesFactory
from perdura.infra.transport.remote_access.backend_state import build_local_only_backend_server_state
from perdura.app.application_boundary import BoundaryCallContext, BoundarySourcePlane, BoundaryTraceContext, MutationCallContext
from perdura.contracts.dashboard.contexts import DashboardContextCreateRequest
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import PrincipalId, RequestId

if executed:
    print(json.dumps({"executed_modules": sorted(executed)}))
    sys.exit(0)

async def main():
    global stage
    async with DefaultApplicationServicesFactory().open(
        config=None,
        store_root=Path(sys.argv[1]),
        shutdown_deadline=10.0,
        backend_server_state=build_local_only_backend_server_state(),
    ) as services:
        call = BoundaryCallContext(
            principal_id=PrincipalId("local:operator"),
            capabilities=frozenset(),
            source_plane=BoundarySourcePlane.DASHBOARD,
            request_id=RequestId("metadata-read"),
            trace_context=BoundaryTraceContext(),
        )
        stage = "create_context"
        created = await services.contexts.create(
            MutationCallContext(call=call, idempotency_key=IdempotencyKey("metadata-context")),
            DashboardContextCreateRequest(name="Metadata-only Context"),
        )
        context_id = created.unwrap().context_id
        stage = "context_applications"
        (await services.contexts.read(call, services.contexts.queries.applications, context_id)).unwrap()
        stage = "catalog"
        catalog = (await services.plugins.dashboard_catalog(call, services.plugin_library_runtime)).unwrap()
        print(json.dumps({
            "executed_modules": sorted(executed),
            "context_created": bool(context_id),
            "catalog_size": len(catalog.packages),
            "observations": observations,
        }))

anyio.run(main)
"""


def test_public_host_open_executes_no_plugin_module(tmp_path: Path) -> None:
    result = subprocess.run(
        [sys.executable, "-c", _OPEN_HOST, str(tmp_path / "instance")],
        capture_output=True,
        text=True,
        check=False,
        env=host_subprocess_environment(),
    )
    diagnostics = tmp_path / "host-stderr.txt"
    diagnostics.write_text(result.stderr, encoding="utf-8")
    assert result.returncode == 0, result.stderr[-10000:]
    report = json.loads(result.stdout)
    assert report["context_created"] is True
    assert report["catalog_size"] > 0
    assert report["executed_modules"] == [], json.dumps(report, indent=2)
