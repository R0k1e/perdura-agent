"""Upgrading onto a Host without optional SDKs installs what the Instance uses.

Real Hosts run without `lark-oapi` or `playwright`, installing local wheels
offline (`UV_NO_INDEX`, `UV_OFFLINE`, `UV_NO_CACHE`, `UV_FIND_LINKS`) and
connecting Feishu only to a local loopback fake server.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import signal
import sqlite3
from contextlib import closing
from pathlib import Path
from subprocess import DEVNULL

import anyio
import httpx
import pytest
from helpers.attached_im_chat import attach_chat, chat_activation_turns
from helpers.context_store import reopen_context_store
from helpers.context_view import ContextView
from helpers.conversation_runs import personal_context_id, post_directed_message
from helpers.held_loop_clock import held_loop_clock
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_app import create_test_http_app
from helpers.http_sdk_lane_app import open_lane_host
from helpers.plugin_dependency_install import (
    DUMMY_FEISHU_APP_ID,
    RELEASED_V014,
    LocalFakeFeishuServer,
    ask_dependency,
    build_no_extras_wheelhouse,
    dependency_client,
    free_port,
    no_extras_env,
    offline_uv_installer,
    personal_context_db,
    put_operation,
    run_real_host,
    seed_v014_browser_store,
    seed_v014_feishu_store,
    stored_install_operations,
    wait_until,
    write_offline_uv,
)
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    QueuedInferenceServer,
    configure_local_provider,
    execute_python_turn,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.scripted_feishu_transport import ScriptedFeishuTransport
from helpers.stored_context import StoredContext
from loguru import logger
from perdura.abi.execution.syscall import (
    HostOperationOrigin,
    OperationOutcome,
    OperationPhase,
    SyscallName,
    SyscallRequest,
    SyscallResult,
)
from perdura.abi.notice.message import MessageAuthority
from perdura.abi.plugin.endpoint import EndpointKind, context_endpoint_id
from perdura.abi.plugin.gateway import GatewayProfile, gateway_profile_id
from perdura.abi.plugin.gateway_profile_generation import (
    GatewayProfileFailureKind,
    GatewayProfileFailureStage,
    GatewayProfileRuntimeFailure,
    RuntimeGenerationId,
)
from perdura.abi.plugin.implementation import PluginImplementationLoadError
from perdura.abi.plugin.ownership import IMProfileOwner
from perdura.app.im_session_attachment import attach_im_session
from perdura.app.plugin.gateway import gateway_connection_view
from perdura.app.setup_dashboard_service import IMProfileSnapshot
from perdura.bootstrap.application_host import ShutdownClock
from perdura.contracts.dashboard.plugins import PluginDependencyState
from perdura.infra.persistence.instance.store_layout import (
    instance_cache_root,
    instance_plugin_python_root,
    instance_replaced_plugin_python_root,
)
from perdura.infra.persistence.message_log.record_payload import unpack_record_payload
from perdura.infra.plugin.dependency_installation import (
    DEPENDENCY_RESTART_WAIT_LIMIT_SECONDS,
    PLUGIN_DEPENDENCIES_INSTALL,
)
from perdura.infra.runtime.host_restart import HostRestartReason
from perdura.kernel.communication.channel_rows import CHANNEL_COMMANDS
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.communication.models import ImEndpointDescriptor
from perdura.kernel.context.code_run_state import CodeRunOutcome
from perdura.kernel.instance.gateway_profile_generations import (
    MARK_GATEWAY_PROFILE_RUNTIME_FAILED,
    MarkGatewayProfileRuntimeFailed,
)
from perdura.kernel.instance.gateways import (
    REGISTER_GATEWAY_PROFILE,
    RegisterGatewayProfile,
)
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.idempotency import derive_message_id
from perdura.kernel.operation.records import NativeOperationRecord
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
    PluginName,
)
from perdura.sdk import ContextCreateRequest, ContextCreateSpec, IdempotencyKey
from returns.result import Success

pytestmark = pytest.mark.anyio


@pytest.fixture(scope="module")
def no_extras_runtime(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, Path]:
    return build_no_extras_wheelhouse(tmp_path_factory.mktemp("no-extras-runtime"))


async def test_v014_feishu_store_auto_installs_restarts_and_receives_redelivered_message(
    tmp_path: Path, no_extras_runtime: tuple[Path, Path]
) -> None:
    python_path, wheelhouse = no_extras_runtime
    instance_dir, browsers_dir = tmp_path / "feishu-v014", tmp_path / "browsers"
    browsers_dir.mkdir()
    seed_v014_feishu_store(instance_dir, enabled=True)

    fake_feishu = LocalFakeFeishuServer()
    await fake_feishu.start()
    fake_feishu.enqueue_text_message("om_while_upgrading", "hello while upgrading")
    try:
        async with (
            run_real_host(
                python_path,
                instance_dir,
                find_links=wheelhouse,
                browsers_path=browsers_dir,
                extra_env={"PERDURA_TEST_FEISHU_ADDR": f"127.0.0.1:{fake_feishu.port}"},
            ) as host,
            httpx.AsyncClient() as client,
        ):
            await host.wait_healthy(client)
            ready = await host.wait_dependency_state(
                client, "feishu", {PluginDependencyState.READY}
            )
            assert ready.state is PluginDependencyState.READY
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await fake_feishu.acked_event.wait()
            assert fake_feishu.connected_apps == [DUMMY_FEISHU_APP_ID], host.read_log()
            assert fake_feishu.acked == ["om_while_upgrading"]
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                while True:
                    presence = (
                        await client.get(
                            f"{host.base_url}/ui-api/v1/plugins/im/presence",
                            headers=host.headers(),
                        )
                    ).json()
                    if presence and presence[0]["last_received_at"] is not None:
                        break
                    await anyio.sleep(0.05)
            connections = (
                await client.get(
                    f"{host.base_url}/ui-api/v1/plugins/im/connections",
                    headers=host.headers(),
                )
            ).json()
            assert connections[0]["status"] == "ready"
            assert (
                await host.get_dependency(client, "tool-browser")
            ).state is PluginDependencyState.MISSING
            await host.stop()

        ops = stored_install_operations(instance_dir)
        assert [op.outcome for op in ops] == [OperationOutcome.SUCCEEDED]
        assert ops[0].request.arguments["requirements"] == ["lark-oapi>=1.3.0"]

        empty = tmp_path / "empty"
        empty.mkdir()
        async with (
            run_real_host(
                python_path,
                instance_dir,
                find_links=empty,
                browsers_path=browsers_dir,
                extra_env={"PERDURA_TEST_FEISHU_ADDR": f"127.0.0.1:{fake_feishu.port}"},
            ) as second_host,
            httpx.AsyncClient() as client,
        ):
            await second_host.wait_healthy(client)
            assert (
                await second_host.get_dependency(client, "feishu")
            ).state is PluginDependencyState.READY
            await second_host.stop()
        assert len(stored_install_operations(instance_dir)) == 1
    finally:
        await fake_feishu.close()


def _told_of_the_account(instance_dir: Path) -> list[str]:
    """What the one Context the account serves was told of it."""

    told = []
    for path in sorted(instance_dir.glob("contexts/*/domain.db")):
        with closing(sqlite3.connect(path)) as log:
            told += [
                name
                for (name,) in log.execute(
                    "SELECT name FROM message_log "
                    "WHERE name LIKE 'event.source_%' ORDER BY seq"
                )
            ]
    return told


class _PersonalAtRest(StoredContext):
    """Personal between two Hosts, as an attachment of a chat takes it."""

    @property
    def context_id(self) -> ContextId:
        return self.store.context_id

    def command_id(self, operation: str) -> CommandId:
        return CommandId(operation)

    def clock(self) -> OccurredAt:
        return self.command_time()


async def _attach_the_chat(instance_dir: Path) -> None:
    path = personal_context_db(instance_dir)
    with closing(sqlite3.connect(path)) as db:
        ((body,),) = db.execute("SELECT body FROM object WHERE kind = 'context'")
    personal = ContextId(json.loads(unpack_record_payload(body))["context_id"])
    store = await reopen_context_store(path, context_id=personal)
    owner = IMProfileOwner.instance()
    await attach_im_session(
        _PersonalAtRest(store, commands=CHANNEL_COMMANDS, time=1798090300.0),
        descriptor=ImEndpointDescriptor(
            kind=EndpointKind.IM,
            platform="feishu",
            connection="main",
            session="oc_test_chat",
            name="Release room",
            owner_context_id=personal,
            profile_id=gateway_profile_id(owner, "feishu", "main"),
            profile_owner=owner,
        ),
        member_endpoint_id=context_endpoint_id(personal),
    )
    await store.log.close()


async def test_a_context_hears_that_its_account_lost_its_packages_and_is_back(
    tmp_path: Path, no_extras_runtime: tuple[Path, Path]
) -> None:
    python_path, wheelhouse = no_extras_runtime
    instance_dir, browsers_dir = tmp_path / "feishu-v014", tmp_path / "browsers"
    browsers_dir.mkdir()
    seed_v014_feishu_store(instance_dir, enabled=True)
    packages = instance_plugin_python_root(instance_dir)
    fake_feishu = LocalFakeFeishuServer()
    await fake_feishu.start()
    fake_feishu.enqueue_text_message("om_first", "hello")

    async def a_host(*told: str, ready: bool) -> None:
        async with (
            run_real_host(
                python_path,
                instance_dir,
                find_links=wheelhouse,
                browsers_path=browsers_dir,
                extra_env={"PERDURA_TEST_FEISHU_ADDR": f"127.0.0.1:{fake_feishu.port}"},
            ) as host,
            httpx.AsyncClient() as client,
        ):
            await host.wait_healthy(client)
            await host.wait_dependency_state(
                client,
                "feishu",
                {
                    PluginDependencyState.READY
                    if ready
                    else PluginDependencyState.MISSING
                },
            )
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await fake_feishu.acked_event.wait()
                while _told_of_the_account(instance_dir) != list(told):
                    await anyio.sleep(0.05)
            await host.stop()

    away, back = "event.source_unavailable", "event.source_restored"
    try:
        await a_host(ready=True)
        await _attach_the_chat(instance_dir)
        # An installation that succeeded is not repeated, so they stay away.
        packages.rename(tmp_path / "packages")
        for _host in range(2):
            await a_host(away, ready=False)
        (tmp_path / "packages").rename(packages)
        for _host in range(2):
            await a_host(away, back, ready=True)
    finally:
        await fake_feishu.close()


@pytest.mark.parametrize("evidence", ["permission", "operation"])
async def test_v014_browser_store_auto_installs_and_exposes_browser_module(
    tmp_path: Path, no_extras_runtime: tuple[Path, Path], evidence: str
) -> None:
    python_path, wheelhouse = no_extras_runtime
    instance_dir, browsers_dir = (
        tmp_path / f"browser-{evidence}",
        tmp_path / f"b-{evidence}",
    )
    browsers_dir.mkdir()
    seed_v014_browser_store(instance_dir, evidence=evidence)
    async with (
        run_real_host(
            python_path, instance_dir, find_links=wheelhouse, browsers_path=browsers_dir
        ) as host,
        httpx.AsyncClient() as client,
    ):
        await host.wait_healthy(client)
        ready = await host.wait_dependency_state(
            client, "tool-browser", {PluginDependencyState.READY}
        )
        assert ready.state is PluginDependencyState.READY
        assert (browsers_dir / "chromium-test-bin").is_file()
        tools = (
            await client.get(
                f"{host.base_url}/ui-api/v1/plugins/tools", headers=host.headers()
            )
        ).json()
        assert "browser" in {node["node_id"] for node in tools}
        assert (
            await host.get_dependency(client, "feishu")
        ).state is PluginDependencyState.MISSING
        await host.stop()
    assert [op.outcome for op in stored_install_operations(instance_dir)] == [
        OperationOutcome.SUCCEEDED
    ]


@pytest.mark.parametrize("kind", ["new", "unused_v014", "disabled_feishu"])
async def test_new_instance_and_unused_or_disabled_stores_download_nothing(
    tmp_path: Path, no_extras_runtime: tuple[Path, Path], kind: str
) -> None:
    python_path, wheelhouse = no_extras_runtime
    instance_dir, browsers_dir = tmp_path / f"store-{kind}", tmp_path / f"b-{kind}"
    browsers_dir.mkdir()
    if kind == "unused_v014":
        shutil.copytree(RELEASED_V014, instance_dir)
    elif kind == "disabled_feishu":
        seed_v014_feishu_store(instance_dir, enabled=False)
    async with (
        run_real_host(
            python_path, instance_dir, find_links=wheelhouse, browsers_path=browsers_dir
        ) as host,
        httpx.AsyncClient() as client,
    ):
        await host.wait_healthy(client)
        assert (
            await host.get_dependency(client, "feishu")
        ).state is PluginDependencyState.MISSING
        assert (
            await host.get_dependency(client, "tool-browser")
        ).state is PluginDependencyState.MISSING
        await host.stop()
    assert not instance_plugin_python_root(instance_dir).exists()
    assert stored_install_operations(instance_dir) == []


async def test_offline_failed_attempt_stays_usable_and_retries_once_on_next_start(
    tmp_path: Path, no_extras_runtime: tuple[Path, Path]
) -> None:
    python_path, wheelhouse = no_extras_runtime
    instance_dir, empty, browsers_dir = (
        tmp_path / "offline",
        tmp_path / "empty",
        tmp_path / "b",
    )
    empty.mkdir()
    browsers_dir.mkdir()
    seed_v014_feishu_store(instance_dir, enabled=True)

    async with (
        run_real_host(
            python_path, instance_dir, find_links=empty, browsers_path=browsers_dir
        ) as host,
        httpx.AsyncClient() as client,
    ):
        await host.wait_healthy(client)
        failed = await host.wait_dependency_state(
            client, "feishu", {PluginDependencyState.FAILED}
        )
        assert failed.failure and failed.requirements == ("lark-oapi>=1.3.0",)
        connections = (
            await client.get(
                f"{host.base_url}/ui-api/v1/plugins/im/connections",
                headers=host.headers(),
            )
        ).json()
        assert "perdura plugin-deps install feishu" in connections[0]["guide"]
        log_text = host.read_log()
        assert (
            "lark-oapi>=1.3.0" in log_text
            and "perdura plugin-deps install feishu" in log_text
        )
        await host.stop()
    assert [op.outcome for op in stored_install_operations(instance_dir)] == [
        OperationOutcome.FAILED
    ]

    fake_feishu = LocalFakeFeishuServer()
    await fake_feishu.start()
    try:
        async with (
            run_real_host(
                python_path,
                instance_dir,
                find_links=wheelhouse,
                browsers_path=browsers_dir,
                extra_env={"PERDURA_TEST_FEISHU_ADDR": f"127.0.0.1:{fake_feishu.port}"},
            ) as second_host,
            httpx.AsyncClient() as client,
        ):
            await second_host.wait_healthy(client)
            ready = await second_host.wait_dependency_state(
                client, "feishu", {PluginDependencyState.READY}
            )
            assert ready.state is PluginDependencyState.READY
            await second_host.stop()
    finally:
        await fake_feishu.close()
    assert [op.outcome for op in stored_install_operations(instance_dir)] == [
        OperationOutcome.FAILED,
        OperationOutcome.SUCCEEDED,
    ]


async def test_cancelled_and_succeeded_retry_rules_follow_recorded_requirements(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    instance_dir = tmp_path / "retry-rules"
    seed_v014_feishu_store(instance_dir, enabled=True)
    tools = offline_uv_installer(instance_dir, monkeypatch)
    (tools / "held").touch()

    app = create_test_http_app(instance_dir)
    async with app.router.lifespan_context(app), dependency_client(app) as client:
        await wait_until(lambda: (tools / "waiting").exists())
        assert (
            await ask_dependency(client, "feishu", action="cancel")
        ).state is PluginDependencyState.MISSING
    assert [op.outcome for op in stored_install_operations(instance_dir)] == [
        OperationOutcome.CANCELLED
    ]
    (tools / "held").unlink()

    # CANCELLED for the same requirements does not retry on the next start.
    reopened = create_test_http_app(instance_dir)
    async with (
        reopened.router.lifespan_context(reopened),
        dependency_client(reopened) as client,
    ):
        assert (
            await ask_dependency(client, "feishu")
        ).state is PluginDependencyState.MISSING
        assert (tools / "runs").read_text() == "x"

    # SUCCEEDED for the same requirements yet still missing warns once without looping.
    db_path = personal_context_db(instance_dir)
    context_id = stored_install_operations(instance_dir)[0].context_id
    now = OccurredAt(1798090200.0)

    def _succeeded_record(
        op_id: str, arguments: dict[str, object]
    ) -> NativeOperationRecord:
        return NativeOperationRecord(
            operation_id=OperationId(op_id),
            context_id=context_id,
            run_id=None,
            origin=HostOperationOrigin(),
            request=SyscallRequest(
                name=PLUGIN_DEPENDENCIES_INSTALL,
                arguments=arguments,
                result_authority=MessageAuthority.RUNTIME,
            ),
            request_message_id=MessageId(f"msg-{op_id}"),
            phase=OperationPhase.SETTLED,
            outcome=OperationOutcome.SUCCEEDED,
            result=SyscallResult(value={"requirements": ["lark-oapi>=1.3.0"]}),
            requested_at=now,
            terminal_at=now,
            terminal_message_id=MessageId(f"msg-{op_id}-done"),
            deadline_at=None,
            host_handle_source_operation_id=None,
        )

    put_operation(
        db_path,
        _succeeded_record(
            "op-same-reqs",
            {
                "plugin": "feishu",
                "version": "0.1.0",
                "requirements": ["lark-oapi>=1.3.0"],
            },
        ),
    )
    warnings: list[str] = []
    sink_id = logger.add(lambda msg: warnings.append(str(msg)), level="WARNING")
    try:
        same_req = create_test_http_app(instance_dir)
        async with (
            same_req.router.lifespan_context(same_req),
            dependency_client(same_req),
        ):
            await wait_until(
                lambda: any("not restarting in a loop" in line for line in warnings)
            )
            assert (tools / "runs").read_text() == "x"
    finally:
        logger.remove(sink_id)

    # Older record without requirements counts as different requirements and retries once.
    put_operation(
        db_path,
        _succeeded_record("op-legacy", {"plugin": "feishu", "version": "0.1.0"}),
    )
    newer = create_test_http_app(instance_dir)
    async with newer.router.lifespan_context(newer), dependency_client(newer) as client:
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            while (
                await ask_dependency(client, "feishu")
            ).state is not PluginDependencyState.RESTARTING:
                await anyio.sleep(0.02)
        assert (tools / "runs").read_text() == "xx"


async def test_killed_auto_install_cleans_up_and_retries_once_on_next_start(
    tmp_path: Path, no_extras_runtime: tuple[Path, Path]
) -> None:
    python_path, wheelhouse = no_extras_runtime
    instance_dir, browsers_dir = tmp_path / "killed", tmp_path / "b"
    browsers_dir.mkdir()
    seed_v014_feishu_store(instance_dir, enabled=True)
    site = instance_plugin_python_root(instance_dir)
    site.mkdir(parents=True)
    (site / "earlier.py").write_text("kept = True\n", encoding="utf-8")

    tools = write_offline_uv(tmp_path / "tools")
    (tools / "held").touch()
    env = no_extras_env(
        python_path,
        find_links=wheelhouse,
        browsers_path=browsers_dir,
        extra_env={"PATH": f"{tools}{os.pathsep}{os.environ['PATH']}"},
    )
    async with await anyio.open_process(
        [
            str(python_path),
            "-m",
            "perdura",
            "--instance",
            str(instance_dir),
            "start",
            "--no-open",
            "--stop-on-stdin-eof",
            "--port",
            str(free_port()),
            "--host-launch",
            "initial",
        ],
        stdout=DEVNULL,
        stderr=DEVNULL,
        env=env,
    ) as process:
        await wait_until(lambda: (tools / "waiting").exists())
        os.kill(process.pid, signal.SIGKILL)
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            await process.wait()

    (tools / "held").unlink()
    assert (tools / "runs").read_text() == "x" and not (site / "half.py").exists()

    fake_feishu = LocalFakeFeishuServer()
    await fake_feishu.start()
    try:
        async with (
            run_real_host(
                python_path,
                instance_dir,
                find_links=wheelhouse,
                browsers_path=browsers_dir,
                extra_env={"PERDURA_TEST_FEISHU_ADDR": f"127.0.0.1:{fake_feishu.port}"},
            ) as second_host,
            httpx.AsyncClient() as client,
        ):
            await second_host.wait_healthy(client)
            ready = await second_host.wait_dependency_state(
                client, "feishu", {PluginDependencyState.READY}
            )
            assert ready.state is PluginDependencyState.READY
            assert (site / "earlier.py").read_text(encoding="utf-8") == "kept = True\n"
            assert not instance_replaced_plugin_python_root(instance_dir).exists()
            assert not list(
                (instance_cache_root(instance_dir) / "plugin-python").glob("staging-*")
            )
            await second_host.stop()
    finally:
        await fake_feishu.close()
    assert [op.outcome for op in stored_install_operations(instance_dir)] == [
        OperationOutcome.OUTCOME_UNKNOWN,
        OperationOutcome.SUCCEEDED,
    ]


async def test_restart_waits_for_running_code_and_bounds_never_ending_code_with_held_clock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def question_id(state: ContextView) -> str | None:
        return next(
            (
                str(m.message_id)
                for m in state.messages
                if getattr(m.content, "text", None) == "Ready?"
            ),
            None,
        )

    # 1. Code that finishes cleanly is not interrupted before restart.
    instance_dir = tmp_path / "running-code"
    offline_uv_installer(instance_dir, monkeypatch)
    stop = ShutdownClock()
    with QueuedInferenceServer(["Done."] * 4) as inference:
        await configure_local_provider(instance_dir, inference.port, monkeypatch)
        inference.answer_when(
            "run-and-wait",
            execute_python_turn(
                "Ask and wait.",
                "question = await me.dashboard.send('Ready?')\n(await question.response())['text']",
            ),
        )
        async with open_lane_host(instance_dir, shutdown_clock=stop) as host:
            context = await personal_context_id(host)
            server = host_server_state(host.app)
            await post_directed_message(host, context, "run-and-wait")
            waiting = await wait_for_context_state(
                server,
                context_id=context,
                predicate=lambda s: bool(s.open_code_runs)
                and question_id(s) is not None,
                what="waiting question from running CodeRun",
            )
            await ask_dependency(host.http, "feishu", action="install")
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                while (
                    await ask_dependency(host.http, "feishu")
                ).state is not PluginDependencyState.RESTARTING:
                    await anyio.sleep(0.02)
            assert stop.restart is None
            channel = operator_channel_id(ContextId(context))
            res = await host.http.post(
                f"/api/v1/contexts/{context}/channels/{channel}/messages",
                json={"message": "go", "reply_to_message_id": question_id(waiting)},
                headers={"Idempotency-Key": "go", "X-Request-ID": "go"},
            )
            assert res.status_code == 200, res.text
            final_state = await wait_for_context_state(
                server,
                context_id=context,
                predicate=lambda s: not s.open_code_runs and bool(s.code_run_ends),
                what="running CodeRun to finish cleanly",
            )
            assert [end.outcome for end in final_state.code_run_ends] == [
                CodeRunOutcome.SUCCEEDED
            ]
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                while stop.restart is None:
                    await anyio.sleep(0.02)
            assert (
                stop.restart.reason is HostRestartReason.PLUGIN_DEPENDENCIES_INSTALLED
            )

    # 2. Held clock: code that never ends restarts at 10 minutes and logs the running Context.
    stuck_dir = tmp_path / "stuck-code"
    offline_uv_installer(stuck_dir, monkeypatch)
    stuck_stop = ShutdownClock()
    logs: list[str] = []
    sink_id = logger.add(lambda msg: logs.append(str(msg)), level="INFO")
    try:
        with QueuedInferenceServer(["Done."] * 2) as inference:
            await configure_local_provider(stuck_dir, inference.port, monkeypatch)
            inference.answer_when(
                "never-end",
                execute_python_turn(
                    "Ask forever.",
                    "question = await me.dashboard.send('Ready?')\n(await question.response())['text']",
                ),
            )
            async with open_lane_host(stuck_dir, shutdown_clock=stuck_stop) as host:
                context = await personal_context_id(host)
                server = host_server_state(host.app)
                await post_directed_message(host, context, "never-end")
                await wait_for_context_state(
                    server,
                    context_id=context,
                    predicate=lambda s: bool(s.open_code_runs)
                    and question_id(s) is not None,
                    what="never-ending CodeRun waiting",
                )
                await ask_dependency(host.http, "feishu", action="install")
                await wait_until(
                    lambda: any("waiting for running code" in line for line in logs)
                )
                with held_loop_clock() as clock:
                    for _ in range(50):
                        await asyncio.sleep(0)
                    assert stuck_stop.restart is None
                    clock.advance(DEPENDENCY_RESTART_WAIT_LIMIT_SECONDS)
                    for _ in range(200):
                        if stuck_stop.restart is not None:
                            break
                        await asyncio.sleep(0)
                assert stuck_stop.restart is not None
                assert (
                    stuck_stop.restart.reason
                    is HostRestartReason.PLUGIN_DEPENDENCIES_INSTALLED
                )
                assert any(
                    context in line and "restart wait limit reached" in line
                    for line in logs
                )
    finally:
        logger.remove(sink_id)


async def test_restart_breaks_deadlock_when_code_waits_on_missing_feishu_channel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    instance_dir = tmp_path / "missing-channel-deadlock"
    with (
        pytest.MonkeyPatch.context() as setup_patch,
        QueuedInferenceServer(
            chat_activation_turns(ScriptedFeishuTransport.chat_id)
        ) as inference,
    ):
        await configure_local_provider(instance_dir, inference.port, setup_patch)
        transport = ScriptedFeishuTransport(setup_patch)
        async with open_lane_host(instance_dir) as host:
            try:
                attached = await attach_chat(host, inference, transport)
                view = await wait_for_context_state(
                    host_server_state(host.app),
                    context_id=attached.context_id,
                    predicate=lambda s: any(
                        getattr(m.content, "text", None) == "Connection ready."
                        for m in s.messages
                    ),
                    what="greeting anchor on attached Feishu chat",
                )
                feishu_anchor = next(
                    str(m.message_id)
                    for m in view.messages
                    if getattr(m.content, "text", None) == "Connection ready."
                )
            finally:
                transport.close()

    def _missing_sdk(*_args: object, **_kwargs: object) -> object:
        raise PluginImplementationLoadError(
            plugin=PluginName("feishu"),
            module="live_adapter",
            cause="lark-oapi missing",
        )

    tools = offline_uv_installer(instance_dir, monkeypatch)
    monkeypatch.setattr(
        "perdura.infra.runtime.gateway.im_adapter_coordinator.build_restored_im_adapter",
        _missing_sdk,
    )
    (tools / "held").touch()
    stop = ShutdownClock()
    logs: list[str] = []
    sink_id = logger.add(lambda msg: logs.append(str(msg)), level="INFO")
    try:
        with QueuedInferenceServer(["Done."]) as inference:
            await configure_local_provider(instance_dir, inference.port, monkeypatch)
            inference.answer_when(
                "wait-on-feishu",
                execute_python_turn(
                    "Wait for the Feishu reply.",
                    "from perdura.abi.tool.communication_message import CommunicationMessageHandle\n"
                    f"await CommunicationMessageHandle(message_id={feishu_anchor!r}).response()\n",
                ),
            )
            async with open_lane_host(instance_dir, shutdown_clock=stop) as host:
                await wait_until(lambda: (tools / "waiting").exists())
                await post_directed_message(host, attached.context_id, "wait-on-feishu")
                await wait_for_context_state(
                    host_server_state(host.app),
                    context_id=attached.context_id,
                    predicate=lambda s: bool(s.open_code_runs),
                    what="CodeRun waiting on missing Feishu channel",
                )
                (tools / "held").unlink()
                await wait_until(
                    lambda: any("waiting for running code" in line for line in logs)
                )
                with held_loop_clock() as clock:
                    for _ in range(50):
                        await asyncio.sleep(0)
                    assert stop.restart is None
                    clock.advance(DEPENDENCY_RESTART_WAIT_LIMIT_SECONDS)
                    for _ in range(200):
                        if stop.restart is not None:
                            break
                        await asyncio.sleep(0)
                assert stop.restart is not None
                assert (
                    stop.restart.reason
                    is HostRestartReason.PLUGIN_DEPENDENCIES_INSTALLED
                )
                assert any(
                    attached.context_id in line and "restart wait limit reached" in line
                    for line in logs
                )
    finally:
        logger.remove(sink_id)


async def test_damaged_context_row_does_not_end_search_or_host_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    instance_dir = tmp_path / "damaged-row"
    with QueuedInferenceServer(["Done."]) as inference:
        await configure_local_provider(instance_dir, inference.port, monkeypatch)
        async with open_lane_host(instance_dir) as host:
            personal = await personal_context_id(host)
            created = await host.sdk.contexts.create(
                ContextCreateRequest(
                    instructions="Healthy context",
                    spec=ContextCreateSpec(model_id=SCRIPTED_MODEL_ID, mcp_servers=()),
                ),
                idempotency_key=IdempotencyKey("healthy-ctx"),
            )
            assert isinstance(created, Success), created
            second = str(created.unwrap().context_id)

    now = OccurredAt(1798090300.0)
    dbs = {
        json.loads(
            unpack_record_payload(
                sqlite3.connect(p)
                .execute("SELECT body FROM object WHERE kind = 'context'")
                .fetchone()[0]
            )
        )["context_id"]: p
        for p in (instance_dir / "contexts").glob("*/domain.db")
    }
    bad_db = sqlite3.connect(dbs[personal])
    try:
        bad_db.execute(
            "INSERT INTO object (kind, key, body, checksum, changed) "
            "VALUES ('operation', 'op-corrupt', ?, 0, 1)",
            (b"not-valid-payload",),
        )
        bad_db.commit()
    finally:
        bad_db.close()

    put_operation(
        dbs[second],
        NativeOperationRecord(
            operation_id=OperationId("op-healthy-browser"),
            context_id=ContextId(second),
            run_id=None,
            origin=HostOperationOrigin(),
            request=SyscallRequest(
                name=SyscallName("browser.create"),
                arguments={},
                result_authority=MessageAuthority.RUNTIME,
            ),
            request_message_id=MessageId("msg-healthy-browser"),
            phase=OperationPhase.SETTLED,
            outcome=OperationOutcome.SUCCEEDED,
            result=SyscallResult(value={}),
            requested_at=now,
            terminal_at=now,
            terminal_message_id=MessageId("msg-healthy-browser-done"),
            deadline_at=None,
            host_handle_source_operation_id=None,
        ),
    )

    tools = offline_uv_installer(instance_dir, monkeypatch)
    (tools / "held").touch()
    reopened = create_test_http_app(instance_dir)
    async with (
        reopened.router.lifespan_context(reopened),
        dependency_client(reopened) as client,
    ):
        await wait_until(lambda: (tools / "waiting").exists())
        assert (
            await ask_dependency(client, "tool-browser")
        ).state is PluginDependencyState.INSTALLING
        await ask_dependency(client, "tool-browser", action="cancel")
        assert (await client.get("/health")).status_code == 200


async def test_damaged_newest_operation_still_finds_older_browser_call_behind_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    instance_dir = tmp_path / "damaged-newest-op"
    app = create_test_http_app(instance_dir)
    async with app.router.lifespan_context(app):
        personal = host_server_state(
            app
        ).services.runtime.state.contexts.personal_context_id
        assert personal is not None

    db_path = personal_context_db(instance_dir)
    now = OccurredAt(1798090350.0)
    put_operation(
        db_path,
        NativeOperationRecord(
            operation_id=OperationId("op-older-browser"),
            context_id=personal,
            run_id=None,
            origin=HostOperationOrigin(),
            request=SyscallRequest(
                name=SyscallName("browser.create"),
                arguments={},
                result_authority=MessageAuthority.RUNTIME,
            ),
            request_message_id=MessageId("msg-older-browser"),
            phase=OperationPhase.SETTLED,
            outcome=OperationOutcome.SUCCEEDED,
            result=SyscallResult(value={}),
            requested_at=now,
            terminal_at=now,
            terminal_message_id=MessageId("msg-older-browser-done"),
            deadline_at=None,
            host_handle_source_operation_id=None,
        ),
    )
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            "INSERT INTO object (kind, key, body, checksum, changed) "
            "VALUES ('operation', 'op-newest-corrupt', ?, 0, 1)",
            (b"not-valid-payload",),
        )
        conn.commit()
    finally:
        conn.close()

    tools = offline_uv_installer(instance_dir, monkeypatch)
    (tools / "held").touch()
    reopened = create_test_http_app(instance_dir)
    async with (
        reopened.router.lifespan_context(reopened),
        dependency_client(reopened) as client,
    ):
        await wait_until(lambda: (tools / "waiting").exists())
        assert (
            await ask_dependency(client, "tool-browser")
        ).state is PluginDependencyState.INSTALLING
        await ask_dependency(client, "tool-browser", action="cancel")


async def test_im_adapter_import_error_with_dependencies_installed_is_not_missing_dependency(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    instance_dir = tmp_path / "im-internal-import-error"
    seed_v014_feishu_store(instance_dir, enabled=True)

    def _internal_import_bug(*_args: object, **_kwargs: object) -> object:
        raise ImportError("internal adapter bug")

    monkeypatch.setattr(
        "perdura.infra.runtime.gateway.im_adapter_coordinator.build_restored_im_adapter",
        _internal_import_bug,
    )
    app = create_test_http_app(instance_dir)
    async with (
        app.router.lifespan_context(app),
        dependency_client(app) as client,
    ):
        runtime = host_server_state(app).services.runtime
        await wait_until(
            lambda: any(
                f.platform == "feishu" and f.connection_name == "main"
                for f in runtime.state.gateways.runtime_failures
            )
        )
        failure = next(
            f
            for f in runtime.state.gateways.runtime_failures
            if f.platform == "feishu" and f.connection_name == "main"
        )
        assert failure.error_type == "ImportError"
        assert "internal adapter bug" in failure.error_message
        assert failure.kind is GatewayProfileFailureKind.OTHER
        response = await client.get("/ui-api/v1/plugins/im/connections")
        assert response.status_code == 200
        feishu_conn = next(
            item
            for item in response.json()
            if item["platform"] == "feishu" and item["name"] == "main"
        )
        assert "perdura plugin-deps install" not in (feishu_conn.get("guide") or "")


async def test_gateway_connection_guide_uses_missing_dependency_kind_for_any_im_plugin(
    tmp_path: Path,
) -> None:
    app = create_test_http_app(tmp_path / "im-guide")
    async with app.router.lifespan_context(app):
        runtime = host_server_state(app).services.runtime
        profile_id = gateway_profile_id(IMProfileOwner.instance(), "telegram", "main")
        register_id = CommandId("gateway-profile:telegram:main")
        await runtime.submit_instance(
            Command(
                command_id=register_id,
                name=REGISTER_GATEWAY_PROFILE,
                data=RegisterGatewayProfile(
                    profile=GatewayProfile(
                        profile_id=profile_id,
                        owner=IMProfileOwner.instance(),
                        platform="telegram",
                        connection_name="main",
                    ),
                    message_id=derive_message_id(register_id, 0),
                    occurred_at=runtime.command_time(),
                ),
            )
        )
        failure = GatewayProfileRuntimeFailure(
            profile_id=profile_id,
            platform="telegram",
            connection_name="main",
            generation_id=RuntimeGenerationId("gen-1"),
            stage=GatewayProfileFailureStage.CONNECT,
            kind=GatewayProfileFailureKind.MISSING_DEPENDENCY,
            error_type="SomeOtherSdkImportError",
            error_message="telegram sdk missing",
        )
        command_id = CommandId("gateway-runtime:gen-1:failed")
        await runtime.submit_instance(
            Command(
                command_id=command_id,
                name=MARK_GATEWAY_PROFILE_RUNTIME_FAILED,
                data=MarkGatewayProfileRuntimeFailed(
                    failure=failure,
                    message_id=derive_message_id(command_id, 0),
                    occurred_at=runtime.command_time(),
                ),
            )
        )
        snapshot = IMProfileSnapshot(
            owner=IMProfileOwner.instance(),
            platform="telegram",
            name="main",
            enabled=True,
            configured=True,
            fields={},
        )
        view = gateway_connection_view(runtime, snapshot)
        assert "perdura plugin-deps install telegram" in view.guide


async def test_check_and_stop_does_not_trigger_auto_install(
    tmp_path: Path, no_extras_runtime: tuple[Path, Path]
) -> None:
    python_path, _ = no_extras_runtime
    instance_dir, empty, browsers_dir = (
        tmp_path / "check-stop",
        tmp_path / "e",
        tmp_path / "b",
    )
    empty.mkdir()
    browsers_dir.mkdir()
    seed_v014_feishu_store(instance_dir, enabled=True)
    env = no_extras_env(python_path, find_links=empty, browsers_path=browsers_dir)
    completed = await anyio.run_process(
        [
            str(python_path),
            "-m",
            "perdura",
            "--instance",
            str(instance_dir),
            "start",
            "--check-and-stop",
            "--no-open",
            "--port",
            "0",
        ],
        env=env,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr.decode("utf-8", errors="replace")
    assert stored_install_operations(instance_dir) == []
    assert not instance_plugin_python_root(instance_dir).exists()
