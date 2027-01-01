"""A Host loads its model library once it is ready, beside its work.

Each Host runs in a process of its own: what a process has imported, and
whether it ends while something still loads, is seen nowhere else.
"""

from __future__ import annotations

import json
import subprocess
import sys
from functools import partial
from pathlib import Path

import anyio
import pytest
from anyio import to_thread
from helpers.queued_inference import scripted_inference
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.subprocess_environment import host_subprocess_environment

pytestmark = [pytest.mark.anyio, pytest.mark.no_dashboard_release_input]

# Holds each import of the library until `release`, and serves a real Host.
_SERVE = """
import importlib, json, os, signal, sys, threading
from pathlib import Path
import anyio, httpx
from perdura.bootstrap.http_server import bind_listen_sockets, serve_bound_sockets
from perdura.infra.config.paths import build_instance_paths
from perdura.infra.persistence.security.api_token import InstanceApiToken

root = Path(sys.argv[1])
begun, release, loads, seen = threading.Event(), threading.Event(), [], {}
load = importlib.import_module

def held(name, package=None):
    if name == 'litellm' and name not in sys.modules:
        loads.append(name)
        begun.set()
        release.wait()
    return load(name, package)

importlib.import_module = held

async def serve(use):
    ready = anyio.Event()
    def on_ready():
        seen['loading_when_ready'] = begun.is_set()
        ready.set()
    listener, = bind_listen_sockets(('127.0.0.1',), port=0)
    url = f'http://127.0.0.1:{listener.getsockname()[1]}'
    paths = build_instance_paths(repo_root=Path.cwd(), instance_dir=root)
    async with anyio.create_task_group() as tasks:
        tasks.start_soon(serve_bound_sockets, [listener], paths, 10.0, False, False, on_ready)
        await ready.wait()
        await anyio.to_thread.run_sync(begun.wait)
        async with httpx.AsyncClient(base_url=url, trust_env=False) as page:
            seen['health'] = (await page.get('/health')).status_code
        await use(url)
        os.kill(os.getpid(), signal.SIGTERM)
    print(json.dumps(seen))
"""

_STOP_WHILE_LOADING = (
    _SERVE
    + """
async def use(url):
    seen['loaded'] = 'litellm' in sys.modules

anyio.run(serve, use)
"""
)

_ASK_WHILE_LOADING = (
    _SERVE
    + """
from perdura.sdk import Client, ContextCreateRequest, ContextCreateSpec, IdempotencyKey

async def use(url):
    async with Client.connect(url, token=InstanceApiToken(root).read()) as sdk:
        created = await sdk.contexts.create(
            ContextCreateRequest(
                instructions='Say you are ready.',
                spec=ContextCreateSpec(model_id='fake-model', mcp_servers=()),
            ),
            idempotency_key=IdempotencyKey('create'),
        )
        created.unwrap()
        seen['loaded'] = 'litellm' in sys.modules
        release.set()
        while not Path(sys.argv[1] + '.answered').exists():
            await anyio.sleep(0.02)
    seen['loads'] = len(loads)
    import tiktoken.registry
    seen['tables'] = sorted(tiktoken.registry.ENCODINGS)

anyio.run(serve, use)
"""
)

_OBSERVE = """
import json, sys
from pathlib import Path
import anyio
from perdura.bootstrap.application_host import DefaultApplicationServicesFactory
from perdura.infra.telemetry.resource_sampler import resolve_resource_file_path
from perdura.infra.transport.remote_access.backend_state import build_local_only_backend_server_state

async def main():
    root = Path(sys.argv[1])
    async with DefaultApplicationServicesFactory().open(
        config=None,
        store_root=root,
        shutdown_deadline=10.0,
        backend_server_state=build_local_only_backend_server_state(),
    ):
        while not resolve_resource_file_path(root).exists():
            await anyio.sleep(0.02)
        print(json.dumps({'loaded': 'litellm' in sys.modules}))

anyio.run(main)
"""


def _host(script: str, root: Path) -> subprocess.Popen[str]:
    return subprocess.Popen(  # noqa: S603 -- fixed interpreter argv, no shell
        [sys.executable, "-c", script, str(root)],
        env=host_subprocess_environment(),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


async def _ended(host: subprocess.Popen[str]) -> dict[str, object]:
    """What the Host's process printed last."""

    try:
        out, err = await to_thread.run_sync(
            partial(host.communicate, timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS)
        )
    finally:
        host.kill()
    assert host.returncode == 0, err[-8192:]
    return json.loads(out.splitlines()[-1])


async def test_a_host_is_ready_answers_and_stops_while_the_library_loads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "instance"
    root.mkdir()
    async with scripted_inference(root, monkeypatch, ()):
        seen = await _ended(_host(_STOP_WHILE_LOADING, root))

    assert seen == {"loading_when_ready": False, "health": 200, "loaded": False}


async def test_a_message_waits_for_the_one_loading_and_a_turn_needs_one_table(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "instance"
    root.mkdir()
    async with scripted_inference(root, monkeypatch, ("Ready.",)) as inference:

        async def tell_the_host() -> None:
            while not inference.all_scripted_responses_sent.is_set():
                await anyio.sleep(0.02)
            Path(f"{root}.answered").touch()

        async with anyio.create_task_group() as answering:
            answering.start_soon(tell_the_host)
            seen = await _ended(_host(_ASK_WHILE_LOADING, root))
            answering.cancel_scope.cancel()

    assert seen["loaded"] is False
    assert seen["loads"] == 1
    assert seen["tables"] == ["cl100k_base"]


async def test_observing_a_host_without_turns_loads_no_library(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "instance"
    root.mkdir()
    async with scripted_inference(root, monkeypatch, ()):
        seen = await _ended(_host(_OBSERVE, root))

    assert seen == {"loaded": False}
