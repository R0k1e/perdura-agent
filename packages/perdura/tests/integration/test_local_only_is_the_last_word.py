""" "Local only" ends public access, whatever else was running.

Every state is asked of the fixture Tailscale client, never of Perdura.
"""

from __future__ import annotations

import asyncio
import json
import os
import signal
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from multiprocessing.connection import Connection
from pathlib import Path

import anyio
import psutil
import pytest
from anyio.abc import TaskGroup
from helpers.fake_tailscale import install_tailscale
from helpers.host_crash import hold_host_at_cut, kill_host_at_cut
from helpers.http_sdk_lane_app import LaneHost, open_lane_host
from helpers.process_command_lines import command_line
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.app.backend_dashboard import BackendSurfaceService
from perdura.contracts.dashboard.backend import (
    BackendAccessView,
    DashboardRemoteAccessAction,
    DashboardRemoteAccessPhase,
    RemoteAccessReasonKind,
)
from perdura.contracts.dashboard.instance_diagnostics import (
    DashboardRuntimeAccountUsageView,
    DashboardRuntimeDiagnosticsView,
)
from perdura.infra.process.managed_process import ProcessRegistry
from perdura.infra.process.process_broker import ProcessBroker
from perdura.infra.transport.remote_access.backend_state import (
    RemoteAccessBackendServerState,
)
from perdura.infra.transport.remote_access.login import build_remote_access_runtime
from perdura.infra.transport.remote_access.tailscale_funnel import (
    TailscaleFunnelController,
    TailscaleFunnelTarget,
)

pytestmark = pytest.mark.anyio

_LOCAL = "http://127.0.0.1:8765"


def _commands_of(client: Client) -> list[psutil.Process]:
    """The fixture client's own processes, whoever started them."""

    return [
        process
        for process in psutil.process_iter()
        if any(str(client.folder) in part for part in command_line(process) or ())
    ]


async def _until(holds: Callable[[], bool]) -> None:
    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        while not holds():
            await anyio.sleep(0.02)


def _closing(record: Path) -> bool:
    return record.exists() and bool(json.loads(record.read_text())["closing"])


class Client:
    """The fixture Tailscale client, as its own files tell."""

    def __init__(self, folder: Path) -> None:
        self.folder = folder

    def file(self, name: str) -> Path:
        return self.folder / f"state.{name}"

    @property
    def public(self) -> bool:
        return self.file("on").exists()

    def hold(self, step: str) -> None:
        self.file(f"at_{step}").unlink(missing_ok=True)
        self.file(f"hold_{step}").touch()

    def release(self, step: str) -> None:
        self.file(f"hold_{step}").unlink()

    async def reached(self, step: str) -> None:
        await _until(self.file(f"at_{step}").exists)


@pytest.fixture
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Client:
    install_tailscale(tmp_path / "bin", monkeypatch)
    found = Client(tmp_path / "bin")
    found.file("in").touch()
    return found


async def _no_setup() -> None:
    return None


async def _account_usage() -> DashboardRuntimeAccountUsageView:
    return DashboardRuntimeAccountUsageView()


@dataclass
class Host:
    """The remote-access part of one Host, as the page calls it."""

    service: BackendSurfaceService
    tasks: TaskGroup

    async def anywhere(self) -> None:
        await self.service.enable_remote_access(local_url=_LOCAL)

    async def local_only(self) -> None:
        await self.service.disable_remote_access(local_url=_LOCAL)

    async def look(self) -> BackendAccessView:
        return await self.service.refresh_access_view(
            actions_allowed=True, local_url=_LOCAL
        )


@asynccontextmanager
async def _host(
    record: Path, *, port: int = 8765, setup=_no_setup, installed: bool = True
) -> AsyncIterator[Host]:
    async with ProcessBroker.running() as broker, anyio.create_task_group() as tasks:
        listener, login = build_remote_access_runtime(task_group=tasks, port=port)
        await listener.take_over(record, ProcessRegistry(broker))
        tasks.start_soon(listener.finish_closing)
        await login.refresh()
        yield Host(
            BackendSurfaceService(
                server_state=RemoteAccessBackendServerState(listener, login),
                client_installed=lambda: installed,
                setup_remote_access_action=setup,
                diagnostics_reader=DashboardRuntimeDiagnosticsView,
                account_usage_reader=_account_usage,
            ),
            tasks,
        )
        tasks.cancel_scope.cancel()


@pytest.mark.parametrize("step", ["enable", "enabled"])
async def test_an_opening_that_runs_is_closed_although_the_page_leaves(
    step: str, client: Client, tmp_path: Path
) -> None:
    async with _host(tmp_path / "remote-access.json") as host:
        client.hold(step)
        host.tasks.start_soon(host.anywhere)
        await client.reached(step)
        async with anyio.create_task_group() as page:
            page.start_soon(host.local_only)
            await _until(lambda: _closing(tmp_path / "remote-access.json"))
            page.cancel_scope.cancel()
        client.release(step)
        await _until(lambda: not (tmp_path / "remote-access.json").exists())
        assert client.file("enable_tried").exists()
        assert not client.public


async def test_an_opening_that_waits_never_opens(
    client: Client, tmp_path: Path
) -> None:
    async with _host(tmp_path / "remote-access.json") as host:
        client.hold("funnel_status")
        async with anyio.create_task_group() as pages:
            pages.start_soon(host.look)
            await client.reached("funnel_status")
            pages.start_soon(host.anywhere)
            await anyio.wait_all_tasks_blocked()
            pages.start_soon(host.local_only)
            await _until(lambda: _closing(tmp_path / "remote-access.json"))
            client.release("funnel_status")
        assert not client.file("enable_tried").exists()
        assert not client.public


async def test_a_preparation_that_ends_after_the_withdrawal_opens_nothing(
    client: Client, tmp_path: Path
) -> None:
    preparing, prepared = anyio.Event(), anyio.Event()

    async def setup() -> None:
        preparing.set()
        await prepared.wait()

    async with _host(tmp_path / "remote-access.json", setup=setup) as host:
        async with anyio.create_task_group() as pages:

            async def prepare() -> None:
                await host.service.setup_remote_access(local_url=_LOCAL)

            pages.start_soon(prepare)
            await preparing.wait()
            await host.local_only()
            prepared.set()
        await _until(client.file("up_done").exists)
        assert not client.file("enable_tried").exists()
        assert not client.public


@pytest.mark.parametrize("port", [8765, 9876])
async def test_the_next_host_ends_a_closing_the_last_one_left(
    port: int, client: Client, tmp_path: Path
) -> None:
    record = tmp_path / "remote-access.json"
    async with _host(record) as host:
        await host.anywhere()
        assert client.public
        client.hold("off")
        host.tasks.start_soon(host.local_only)
        await client.reached("off")
        # Written before the client was asked: a killed Host leaves it too.
        assert _closing(record)
    assert client.public
    client.release("off")
    async with _host(record, port=port):
        await _until(lambda: not record.exists())
        assert not client.public


@pytest.mark.parametrize("failing", ["fail_off", "fail_status"])
async def test_a_failed_closing_says_so_and_goes_on(
    failing: str, client: Client, tmp_path: Path
) -> None:
    record = tmp_path / "remote-access.json"
    async with _host(record) as host:
        await host.anywhere()
        client.file(failing).touch()
        await host.local_only()
        view = await host.look()
        assert client.public
        assert view.phase is DashboardRemoteAccessPhase.FAILED
        assert view.reason.kind is RemoteAccessReasonKind.FUNNEL_CLOSING_UNCONFIRMED
        assert view.reason.detail
        assert view.primary_action is DashboardRemoteAccessAction.DISABLE
        client.file("in").unlink()
        signed_out = await host.look()
        assert signed_out.reason == view.reason
        client.file(failing).unlink()
        await _until(lambda: not record.exists())
        assert not client.public


async def test_shutdown_joins_a_closing_retry_before_releasing_the_broker(
    client: Client, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "instance"
    monkeypatch.setenv("PERDURA_DASHBOARD_PORT", "8765")
    client.file("on").write_text(_LOCAL)
    client.file("fail_off").touch()
    async with open_lane_host(root) as host:
        await _choose(host, "disable")
        assert client.public
        client.hold("funnel_status")
        await client.reached("funnel_status")
    assert _commands_of(client) == []
    client.release("funnel_status")
    client.file("fail_off").unlink()
    async with open_lane_host(root):
        await _until(lambda: not client.public)


@pytest.mark.parametrize("after_login", [False, True])
async def test_a_rejected_opening_survives_reads_until_the_next_attempt(
    client: Client, tmp_path: Path, after_login: bool
) -> None:
    client.file("fail_enable").touch()
    if after_login:
        client.file("in").unlink()
    async with _host(tmp_path / "remote-access.json") as host:
        if after_login:
            pending = await host.service.start_remote_access_login(local_url=_LOCAL)
            assert pending.authorization_url == "https://login.tailscale.com/a/ledger"
            client.file("in").touch()
        else:
            await host.anywhere()
        for _ in range(2):
            view = await host.look()
            assert view.phase is DashboardRemoteAccessPhase.FAILED
            assert view.mapping == "closed"
            assert view.reason.kind is RemoteAccessReasonKind.FUNNEL_COMMAND_FAILED
            assert view.reason.detail == "Funnel is not enabled on this tailnet"
            assert view.primary_action is DashboardRemoteAccessAction.ENABLE
        assert not client.public
        client.file("fail_enable").unlink()
        await host.anywhere()
        assert client.public
        assert (await host.look()).mapping == "open"


async def test_signing_out_does_not_erase_evidence_of_public_access(
    client: Client, tmp_path: Path
) -> None:
    async with _host(tmp_path / "remote-access.json") as host:
        await host.anywhere()
        client.file("in").unlink()
        client.file("fail_status").touch()
        view = await host.look()
        assert view.mapping == "unknown"
        assert view.primary_action is DashboardRemoteAccessAction.DISABLE


async def test_nothing_is_said_to_be_public_that_was_never_opened(
    client: Client, tmp_path: Path
) -> None:
    client.file("in").unlink()
    client.file("fail_status").touch()
    async with _host(tmp_path / "remote-access.json", installed=False) as host:
        await host.local_only()
        view = await host.look()
        assert view.reason.kind is RemoteAccessReasonKind.CLIENT_NOT_INSTALLED


@pytest.mark.parametrize(("step", "public"), [("enable", False), ("enabled", True)])
async def test_an_opening_cut_off_ends_as_on_or_as_off(
    step: str, public: bool, client: Client, tmp_path: Path
) -> None:
    async with _host(tmp_path / "remote-access.json") as host:
        client.hold(step)
        async with anyio.create_task_group() as page:
            page.start_soon(host.anywhere)
            await client.reached(step)
            page.cancel_scope.cancel()
        client.release(step)
        view = await host.look()
        assert client.public is public
        assert (view.phase is DashboardRemoteAccessPhase.DISABLED) is not public
        assert (view.remote_url is not None) is public
        await host.local_only()
        assert not client.public


@pytest.mark.parametrize("sign_in_waits", [True, False])
async def test_a_page_that_leaves_does_not_lose_the_opening_after_a_sign_in(
    sign_in_waits: bool, client: Client, tmp_path: Path
) -> None:
    async with _host(tmp_path / "remote-access.json") as host:
        client.hold("enable")
        async with anyio.create_task_group() as page:

            async def sign_in() -> None:
                await host.service.start_remote_access_login(local_url=_LOCAL)

            if sign_in_waits:
                client.file("in").unlink()
                client.hold("up")
                await sign_in()
                client.file("in").touch()
                page.start_soon(host.look)
            else:
                page.start_soon(sign_in)
            await client.reached("enable")
            page.cancel_scope.cancel()
        client.release("enable")
        assert not client.public
        if sign_in_waits:
            client.release("up")
        else:
            await host.look()
        await _until(lambda: client.public)


async def test_anywhere_chosen_after_local_only_wins(
    client: Client, tmp_path: Path
) -> None:
    async with _host(tmp_path / "remote-access.json") as host:
        await host.anywhere()
        client.hold("off")
        async with anyio.create_task_group() as pages:
            pages.start_soon(host.local_only)
            await client.reached("off")
            pages.start_soon(host.anywhere)
            await _until(lambda: not _closing(tmp_path / "remote-access.json"))
            client.release("off")
        assert client.public


async def _choose(host: LaneHost, action: str) -> dict:
    answer = await host.http.post(
        f"/ui-api/v1/backend/remote-access/{action}",
        headers={"Idempotency-Key": action},
        timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS,
    )
    answer.raise_for_status()
    return answer.json()


def _host_whose_opening_waits(root: Path, connection: Connection, folder: str) -> None:
    async def run() -> None:
        client = Client(Path(folder))
        async with open_lane_host(root) as host, anyio.create_task_group() as page:
            page.start_soon(_choose, host, "enable")
            await client.reached("enable")
            (broker,) = (
                process.pid
                for process in psutil.Process().children(recursive=True)
                if any(
                    "perdura.infra.process.broker" in part
                    for part in command_line(process) or ()
                )
            )
            hold_host_at_cut(connection, str(broker).encode())

    asyncio.run(run())


@pytest.mark.parametrize("broker_dies_too", [False, True])
async def test_an_approval_opens_nothing_for_a_host_that_was_killed(
    broker_dies_too: bool, client: Client, tmp_path: Path
) -> None:
    """The opening command waits for the approval that a person gives elsewhere."""

    client.hold("enable")
    await kill_host_at_cut(
        _host_whose_opening_waits,
        tmp_path / "instance",
        str(client.folder),
        kill_first=(
            (lambda broker: os.kill(int(broker), signal.SIGKILL))
            if broker_dies_too
            else None
        ),
    )
    if broker_dies_too:
        assert _commands_of(client), "nothing was left for the next Host to end"
    async with open_lane_host(tmp_path / "instance") as host:
        if broker_dies_too:
            assert _commands_of(client) == []
        await _choose(host, "disable")
        client.release("enable")
        await _until(lambda: _commands_of(client) == [])
        assert not client.public


async def test_a_host_sends_every_command_to_the_runner_it_was_given(
    client: Client, tmp_path: Path
) -> None:
    sent: list[tuple[str, ...]] = []

    async def runner(argv: tuple[str, ...]) -> tuple[int, str, str]:
        sent.append(argv)
        return 0, "{}", ""

    controller = TailscaleFunnelController(
        target=TailscaleFunnelTarget(port=8765), command_runner=runner
    )
    async with ProcessBroker.running() as broker:
        await controller.take_over(
            tmp_path / "remote-access.json", ProcessRegistry(broker)
        )
        await controller.enable()

    assert ("tailscale", "funnel", "--yes") in [argv[:3] for argv in sent]
    assert not client.file("enable_tried").exists()


async def test_a_serving_host_starts_no_command_of_a_check_itself(
    client: Client, tmp_path: Path
) -> None:
    """A process started by the Host itself holds its event loop meanwhile."""

    async with _host(tmp_path / "remote-access.json") as host:
        for step in ("status", "funnel_status"):
            client.hold(step)
            host.tasks.start_soon(host.look)
            await client.reached(step)
            own = {child.pid for child in psutil.Process().children()}
            commands = {process.pid for process in _commands_of(client)}
            assert commands
            assert commands.isdisjoint(own)
            client.release(step)
            await _until(lambda: _commands_of(client) == [])
