"""`perdura status` says how many Agents cannot open and what to do next."""

from __future__ import annotations

import json
import shutil
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer
from os import getpid
from pathlib import Path
from time import time

import pytest
from anyio import to_thread
from helpers.conversation_runs import personal_context_id
from helpers.http_sdk_lane_app import open_lane_host
from perdura import __main__ as cli_entrypoint
from perdura.infra.persistence.context.layout import (
    context_store_path,
    is_context_store_directory,
)
from perdura.infra.persistence.message_log import generation_materialization
from perdura.infra.runtime.instance_lock import (
    InstanceLock,
    InstanceLockHolder,
    instance_lock_path,
)
from perdura.primitive.identities import ContextId

pytestmark = pytest.mark.anyio

# Personal and the one workspace it delegated to, as v0.1.4 left them.
_RELEASED = (
    Path(__file__).parents[4]
    / "packages/perdura/tests/fixtures/persisted/released_step_work_1/delegated"
)


@pytest.fixture
def instance(tmp_path: Path) -> Path:
    root = tmp_path / "instance"
    shutil.copytree(_RELEASED / "instance", root)
    for store in (root / "contexts").glob("*/domain.db"):
        # The fixture's empty owned directories have no tracked files.
        for name in ("workspace", "shared", "resources"):
            (store.parent / name).mkdir(exist_ok=True)
    return root


@contextmanager
def _serving(instance: Path) -> Iterator[str]:
    """A Host that holds the Instance and answers as alive."""

    class Alive(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"status": "ok"}')

        def log_message(self, format: str, *args: object) -> None:
            del format, args

    server = HTTPServer(("127.0.0.1", 0), Alive)
    origin = f"http://127.0.0.1:{server.server_port}"
    holder = InstanceLockHolder(
        pid=getpid(), started_at=time(), runtime_id="serving", listen_origin=origin
    )
    thread = threading.Thread(target=server.serve_forever)
    thread.start()
    try:
        with InstanceLock(path=instance_lock_path(instance), holder=holder):
            yield origin
    finally:
        server.shutdown()
        thread.join()
        server.server_close()


def _read(instance: Path, capsys: pytest.CaptureFixture[str]) -> str:
    """The store line; the JSON must agree. The command answered, so it exits 0."""

    capsys.readouterr()
    assert cli_entrypoint.main(["--instance", str(instance), "status"]) == 0
    (line,) = (
        line.removeprefix("Instance store: ")
        for line in capsys.readouterr().out.splitlines()
        if line.startswith("Instance store: ")
    )
    assert cli_entrypoint.main(["--instance", str(instance), "status", "--json"]) == 0
    stated = json.loads(capsys.readouterr().out)
    # A sound Instance answers with the released fields and no other.
    unavailable = stated.get("unavailable_contexts")
    assert (unavailable is None) == (line == "ok")
    if unavailable is not None:
        assert line.endswith(f"; {unavailable['next_step']}")
    return line


async def _status(instance: Path, capsys: pytest.CaptureFixture[str]) -> str:
    # The command runs an event loop of its own.
    return await to_thread.run_sync(_read, instance, capsys)


async def test_a_sound_instance_is_ok_before_and_after_its_upgrade(
    instance: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # Without a Host a store of an earlier release waits for the next start.
    assert await _status(instance, capsys) == "ok"
    async with open_lane_host(instance):
        pass
    assert await _status(instance, capsys) == "ok"
    with _serving(instance):
        assert await _status(instance, capsys) == "ok"


async def test_stores_a_host_could_not_upgrade_are_counted_while_it_serves(
    instance: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    upgrade = generation_materialization.apply_generation_plan

    def fails_on_contexts(target: Path, plan: object) -> None:
        if is_context_store_directory(target.parents[2], target.parent):
            raise ValueError("the upgrade step failed")
        upgrade(target, plan)

    monkeypatch.setattr(
        generation_materialization, "apply_generation_plan", fails_on_contexts
    )
    async with open_lane_host(instance):
        pass

    with _serving(instance) as origin:
        line = await _status(instance, capsys)

    assert line.startswith("Personal and 1 of 1 workspaces cannot open; ")
    assert f"`perdura context list --connect {origin}`" in line
    assert "restart Perdura" in line


@pytest.mark.parametrize("damage", ["empty", "absent", "bytes"])
async def test_a_damaged_workspace_is_counted_with_and_without_a_host(
    instance: Path, capsys: pytest.CaptureFixture[str], damage: str
) -> None:
    async with open_lane_host(instance) as host:
        personal = await personal_context_id(host)
        listed = (await host.http.get("/api/v1/contexts")).json()["items"]
    (workspace,) = (
        item["context_id"] for item in listed if item["context_id"] != personal
    )
    store = context_store_path(instance, ContextId(workspace))
    if damage == "absent":
        store.unlink()
    else:
        store.write_bytes(b"" if damage == "empty" else b"not a store" * 99)

    line = await _status(instance, capsys)
    assert line.startswith("1 of 1 workspaces cannot open; start Perdura")
    with _serving(instance) as origin:
        assert await _status(instance, capsys) == (
            "1 of 1 workspaces cannot open; "
            f"`perdura context list --connect {origin}` names each with the cause"
        )
