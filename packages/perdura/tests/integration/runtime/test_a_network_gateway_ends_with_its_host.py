"""A network gateway process ends by itself once its Host is gone.

The Host and its process broker are both killed, so nothing is left to end the
gateway. A real Host process starts the real gateway program through the real
broker. Only the namespace constructor is a stand-in, because it needs Linux:
it binds the three listeners and executes the gateway, as the installed one
does.
"""

import asyncio
import json
import os
import signal
import socket
import sys
from contextlib import suppress
from multiprocessing.connection import Connection
from pathlib import Path
from unittest.mock import MagicMock

import anyio
import psutil
import pytest
from helpers.host_crash import hold_host_at_cut, kill_host_at_cut
from helpers.process_command_lines import command_line
from helpers.process_scratch import process_scratch_for_tests
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.infra.process.managed_process import ProcessRegistry
from perdura.infra.process.process_broker import ProcessBroker
from perdura.infra.runtime.sandbox import network_gateway, network_gateway_server
from perdura.infra.runtime.sandbox.network_egress import TaskEgressAuthority
from perdura.infra.runtime.sandbox.network_gateway import TaskNetworkGateway

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.execution")]

_CONSTRUCTOR = """#!{python}
import os, socket, sys
kinds = (socket.SOCK_STREAM, socket.SOCK_DGRAM, socket.SOCK_DGRAM)
listeners = [socket.socket(socket.AF_INET, kind) for kind in kinds]
for listener in listeners:
    listener.bind(("127.0.0.1", 0))
    listener.set_inheritable(True)
listeners[0].listen()
argv = sys.argv[sys.argv.index("--") + 1 :]
os.execv(argv[0], [*argv, *(str(item.fileno()) for item in listeners)])
"""


def _host_with_a_gateway(root: Path, connection: Connection, cut: str) -> None:
    del cut
    constructor = root / "constructor"
    constructor.write_text(_CONSTRUCTOR.format(python=sys.executable))
    constructor.chmod(0o700)

    async def run() -> None:
        authority = TaskEgressAuthority(admission=MagicMock())
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(network_gateway, "CONSTRUCTOR_PATH", str(constructor))
            async with ProcessBroker.running() as broker:
                gateway = TaskNetworkGateway(
                    runtime_identity="killed-host-gateway",
                    egress=authority,
                    host_loopback=authority,
                    task_network=authority.task_network,
                    process_registry=ProcessRegistry(broker),
                    scratch=process_scratch_for_tests(),
                )
                # Once the gateway serves, the Host opens its namespaces, and
                # only Linux has them.
                with suppress(FileNotFoundError):
                    await gateway.start()
                assert gateway.port
                (process,) = (
                    child
                    for child in psutil.Process().children(recursive=True)
                    if network_gateway_server.__name__ in (command_line(child) or ())
                )
                evidence = {
                    "broker": process.ppid(),
                    "gateway": process.pid,
                    "started": process.create_time(),
                    "route": str(gateway.task_local_socket_path),
                }
                hold_host_at_cut(connection, json.dumps(evidence).encode())

    asyncio.run(run())


def _serving(evidence: bytes) -> bool:
    gateway = json.loads(evidence)
    try:
        process = psutil.Process(gateway["gateway"])
        return (
            process.create_time() == gateway["started"]
            and process.status() != psutil.STATUS_ZOMBIE
        )
    except psutil.NoSuchProcess:
        return False


@pytest.mark.parametrize("connected", (False, True), ids=("idle", "connected"))
async def test_a_network_gateway_ends_with_its_host_and_broker(
    tmp_path: Path, connected: bool
) -> None:
    with socket.socket(socket.AF_UNIX) as client:

        def kill_the_broker(evidence: bytes) -> None:
            assert _serving(evidence)
            if connected:
                # A peer that says nothing and stays must not keep the gateway.
                client.connect(json.loads(evidence)["route"])
            os.kill(json.loads(evidence)["broker"], signal.SIGKILL)

        evidence = await kill_host_at_cut(
            _host_with_a_gateway, tmp_path, "serving", kill_first=kill_the_broker
        )
        with anyio.move_on_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            while _serving(evidence):
                await anyio.sleep(0.05)
        outlived = _serving(evidence)
        if outlived:
            os.kill(json.loads(evidence)["gateway"], signal.SIGKILL)
    assert not outlived
    assert not Path(json.loads(evidence)["route"]).exists()
