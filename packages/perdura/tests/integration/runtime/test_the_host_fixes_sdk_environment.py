"""SDK import settings belong to process bootstrap, before Host workers."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.subprocess_environment import host_subprocess_environment

pytestmark = pytest.mark.contract_family("runtime.provider")

_OPEN_HOST_AND_COUNT_TOKENS = """
import json, os, sys, threading
from pathlib import Path
import anyio
from perdura.bootstrap.application_host import DefaultApplicationServicesFactory
from perdura.infra.transport.remote_access.backend_state import build_local_only_backend_server_state

names = ('LITELLM_LOCAL_MODEL_COST_MAP', 'LITELLM_MODE', 'TIKTOKEN_CACHE_DIR', 'CUSTOM_TIKTOKEN_CACHE_DIR')
workers = []
start = threading.Thread.start
def observed_start(self):
    workers.append({name: os.environ.get(name) for name in names})
    return start(self)
threading.Thread.start = observed_start

async def main():
    async with DefaultApplicationServicesFactory().open(
        config=None,
        store_root=Path(sys.argv[1]),
        shutdown_deadline=10.0,
        backend_server_state=build_local_only_backend_server_state(),
    ):
        configured = {name: os.environ.get(name) for name in names}
        assert configured['LITELLM_LOCAL_MODEL_COST_MAP'] == 'true', configured
        assert configured['LITELLM_MODE'] == 'PRODUCTION', configured
        assert configured['TIKTOKEN_CACHE_DIR'] == configured['CUSTOM_TIKTOKEN_CACHE_DIR'], configured
        assert Path(configured['TIKTOKEN_CACHE_DIR']).is_dir(), configured
        before = dict(os.environ)
        from perdura.plugins.builtin.litellm.sdk import litellm
        counts = [litellm.token_counter(model=model, text='hello') for model in ('gpt-4', 'gpt-4o')]
        assert dict(os.environ) == before
        assert workers and all(worker == configured for worker in workers), workers
        print(json.dumps({'counts': [count > 0 for count in counts], 'workers_configured': True}))

anyio.run(main)
"""


def test_a_host_fixes_sdk_settings_before_workers_and_first_token_count(
    tmp_path: Path,
) -> None:
    completed = subprocess.run(
        [sys.executable, "-c", _OPEN_HOST_AND_COUNT_TOKENS, str(tmp_path / "instance")],
        env=host_subprocess_environment(),
        capture_output=True,
        text=True,
        timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS,
        check=False,
    )

    assert completed.returncode == 0, completed.stderr[-8192:]
    observed = json.loads(completed.stdout.splitlines()[-1])
    assert observed == {"counts": [True, True], "workers_configured": True}


_OPEN_TWO_HTTP_HOSTS = """
import json, os, sys
from pathlib import Path
import anyio
from perdura.bootstrap.http_server import bind_listen_sockets, open_host_server_state
from perdura.infra.config.paths import build_instance_paths

names = ('PERDURA_DASHBOARD_PORT', 'PERDURA_DASHBOARD_URL', 'PERDURA_DASHBOARD_ACCESS_SCOPE', 'PERDURA_DASHBOARD_REMOTE_HOST')
before = {name: os.environ.get(name) for name in names}
async def main():
    Path(sys.argv[1]).mkdir(parents=True)
    first, = bind_listen_sockets(('127.0.0.1',), port=0)
    second, = bind_listen_sockets(('127.0.0.1',), port=0)
    try:
        ports = (first.getsockname()[1], second.getsockname()[1])
        paths = [build_instance_paths(repo_root=Path.cwd(), instance_dir=Path(sys.argv[1]) / str(index)) for index in range(2)]
        async with open_host_server_state(paths=paths[0], shutdown_deadline=10, dashboard_port=ports[0]) as one:
            async with open_host_server_state(paths=paths[1], shutdown_deadline=10, dashboard_port=ports[1]) as two:
                for state, port in zip((one, two), ports, strict=True):
                    assert state.dashboard_url == f'http://127.0.0.1:{port}/dashboard/ui'
                    assert state.transport_authority.local_url == f'http://127.0.0.1:{port}'
                assert {name: os.environ.get(name) for name in names} == before
        print(json.dumps({'distinct_ports': ports[0] != ports[1], 'environment_preserved': True}))
    finally:
        first.close()
        second.close()

anyio.run(main)
"""


def test_http_hosts_hold_their_binding_without_rewriting_the_process_environment(
    tmp_path: Path,
) -> None:
    completed = subprocess.run(
        [sys.executable, "-c", _OPEN_TWO_HTTP_HOSTS, str(tmp_path / "instances")],
        env=host_subprocess_environment(
            PERDURA_DASHBOARD_PORT="1",
            PERDURA_DASHBOARD_URL="http://stale/dashboard/ui",
        ),
        capture_output=True,
        text=True,
        timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS,
        check=False,
    )

    assert completed.returncode == 0, completed.stderr[-8192:]
    observed = json.loads(completed.stdout.splitlines()[-1])
    assert observed == {"distinct_ports": True, "environment_preserved": True}
