from __future__ import annotations

import json
import os
import shutil
import sys
import threading
from collections.abc import Callable
from functools import partial
from pathlib import Path

import anyio
import httpx
import pytest
from anyio.from_thread import run_sync as run_sync_from_worker_thread
from helpers.config_service import (
    build_test_bootstrap_config,
    build_test_runtime_config,
)
from helpers.http_app import create_test_http_app, http_app_token
from helpers.instance_cache import plugin_package_root_store_for_tests
from helpers.queued_inference import (
    execute_python_turn,
    scripted_inference,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.plugin.gateway import GatewayProfile, GatewayProfileId
from perdura.abi.plugin.ownership import IMProfileOwner
from perdura.app.application_boundary import (
    BoundaryCallContext,
    BoundarySourcePlane,
    BoundaryTraceContext,
    MutationCallContext,
)
from perdura.app.config.experiment import ExperimentConfig
from perdura.app.context_memory_access import ContextMemoryAccess
from perdura.app.gateway_session_use_cases import GatewaySessionUseCases
from perdura.app.secret_operations import SecretOperationPort
from perdura.bootstrap import application_host
from perdura.bootstrap.application_host import (
    DefaultApplicationServicesFactory,
    ShutdownClock,
)
from perdura.contracts.public.context_creation import (
    ContextCreateRequest,
    ContextCreateSpec,
)
from perdura.infra.config.host_environment import observe_host_environment
from perdura.infra.config.paths import instance_health_report_path
from perdura.infra.diagnostics import service as diagnostics_service
from perdura.infra.persistence.context.layout import (
    ContextDirectories,
    context_store_path,
)
from perdura.infra.persistence.instance.store_layout import instance_private_root
from perdura.infra.persistence.message_log.run_configuration import (
    read_stored_run_configuration,
)
from perdura.infra.process.managed_process import (
    ManagedProcess,
    ManagedProcessKind,
    ProcessRegistry,
)
from perdura.infra.process.process_broker import ProcessBroker
from perdura.infra.process.process_liveness import (
    ProcessIdentity,
    capture_process_identity,
)
from perdura.infra.runtime import shutdown_debt
from perdura.infra.runtime.builtin_plugin_packages import (
    builtin_plugins_root,
    canonical_builtin_plugin_packages,
)
from perdura.infra.runtime.execution.memory_runtimes import (
    MemoryRuntimeMaterializer,
    MemoryRuntimes,
)
from perdura.infra.runtime.instance_lock import InstanceLockUnavailable
from perdura.infra.runtime.sandbox.process_home import ProcessHomeRegistry
from perdura.infra.runtime.sandbox.spare_sandbox import SpareSandboxProcesses
from perdura.infra.runtime.sandbox.zmq_hub import ZMQHub
from perdura.infra.runtime.shutdown_debt import shutdown_debt_path
from perdura.infra.runtime.stop_budget import HOST_STOP_DEADLINE_SECONDS
from perdura.infra.transport.remote_access.backend_state import (
    build_local_only_backend_server_state,
)
from perdura.kernel.context.actor import ContextActor
from perdura.kernel.context.unread_configuration import UnreadRunConfiguration
from perdura.kernel.operation.stop_clock import SharedStopClock
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import (
    ContextId,
    LogPosition,
    OperationId,
    PluginName,
    RequestId,
)
from pydantic import BaseModel, ConfigDict
from returns.result import Success


class _UnsupportedConfig(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


def _boundary_context(request_id: str) -> BoundaryCallContext:
    return BoundaryCallContext(
        request_id=RequestId(request_id),
        principal_id="local:operator",
        capabilities=frozenset(),
        source_plane=BoundarySourcePlane.LOCAL_CLI,
        trace_context=BoundaryTraceContext(),
    )


def _mutation_context(idempotency_key: str) -> MutationCallContext:
    return MutationCallContext(
        call=_boundary_context(f"request-{idempotency_key}"),
        idempotency_key=IdempotencyKey(idempotency_key),
    )


def _remove_root(root: Path) -> None:
    """Lose the whole Instance root, including what an active sandbox left.

    A copy-on-write Task home leaves an overlay work directory the kernel
    created with no permissions; it is made traversable before it is removed.
    """

    def _retry_accessible(
        function: Callable[[str], object], path: str, _error: BaseException
    ) -> None:
        os.chmod(path, 0o700)
        parent = os.path.dirname(path)
        os.chmod(parent, 0o700)
        if os.path.isdir(path) and not os.path.islink(path):
            shutil.rmtree(path, onexc=_retry_accessible)
        else:
            function(path)

    shutil.rmtree(root, onexc=_retry_accessible)


@pytest.mark.anyio
async def test_builtin_plugin_loading_does_not_starve_event_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    loader_entered = anyio.Event()
    loader_release = threading.Event()

    original_loader = application_host.load_plugins

    def _blocking_loader(*args, **kwargs):
        run_sync_from_worker_thread(loader_entered.set)
        released = loader_release.wait(timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS)
        if not released:
            raise RuntimeError(
                "test_application_host._blocking_loader: event loop did not "
                "advance while built-in Plugin loading was active; "
                f"loader_entered={loader_entered.is_set()} "
                f"loader_release={loader_release.is_set()}"
            )
        return original_loader(*args, **kwargs)

    monkeypatch.setattr(application_host, "load_plugins", _blocking_loader)
    loader_completed = anyio.Event()

    async def _load_plugins() -> None:
        async with DefaultApplicationServicesFactory().open(
            config=build_test_bootstrap_config(),
            store_root=tmp_path,
            shutdown_deadline=HOST_STOP_DEADLINE_SECONDS,
            backend_server_state=build_local_only_backend_server_state(),
        ):
            loader_completed.set()

    async with anyio.create_task_group() as task_group:
        task_group.start_soon(_load_plugins)
        await loader_entered.wait()
        assert loader_completed.is_set() is False
        await anyio.sleep(0)
        loader_release.set()
        await loader_completed.wait()
        task_group.cancel_scope.cancel()


@pytest.mark.anyio
async def test_an_in_flight_health_check_does_not_publish_into_a_replacement_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    entered = anyio.Event()
    release = anyio.Event()
    original = diagnostics_service.run_runtime_checks

    def delayed(*args, **kwargs):
        items = original(*args, **kwargs)
        run_sync_from_worker_thread(entered.set)
        anyio.from_thread.run(release.wait)
        return items

    monkeypatch.setattr(diagnostics_service, "run_runtime_checks", delayed)
    store_root = tmp_path / "instance"
    replacement_report = b"report owned by the replacement directory\n"
    responses: list[httpx.Response] = []
    app = create_test_http_app(store_root)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://perdura.test",
            headers={"Authorization": f"Bearer {http_app_token(app)}"},
        ) as client:

            async def check_health() -> None:
                responses.append(
                    await client.post(
                        "/ui-api/v1/health/check", json={"profile": "runtime"}
                    )
                )

            async with anyio.create_task_group() as tasks:
                tasks.start_soon(check_health)
                try:
                    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                        await entered.wait()
                    _remove_root(store_root)
                    store_root.mkdir()
                    report_path = instance_health_report_path(store_root)
                    report_path.write_bytes(replacement_report)
                    unavailable = await client.get("/api/v1/workspaces")
                    assert unavailable.status_code == 503
                finally:
                    release.set()
            (response,) = responses
            assert response.status_code == 200, response.text
            assert report_path.read_bytes() == replacement_report
            assert response.json()["status"] == "failed"
            diagnostic = await client.get("/ui-api/v1/health")
            assert diagnostic.status_code == 200
            assert diagnostic.json()["status"] == "failed"
    assert report_path.read_bytes() == replacement_report
    assert tuple(store_root.iterdir()) == (report_path,)


@pytest.mark.anyio
@pytest.mark.parametrize("replacement", [False, True])
async def test_host_shutdown_does_not_recreate_an_externally_removed_instance(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    replacement: bool,
) -> None:
    released = anyio.Event()
    original_stop = ZMQHub.stop

    async def stop(self: ZMQHub) -> None:
        await original_stop(self)
        released.set()

    monkeypatch.setattr(ZMQHub, "stop", stop)
    store_root = tmp_path / "instance"
    app = create_test_http_app(store_root)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://perdura.test",
            headers={"Authorization": f"Bearer {http_app_token(app)}"},
        ) as client:
            response = await client.get("/api/v1/workspaces")
            assert response.status_code == 200
            _remove_root(store_root)
            if replacement:
                store_root.mkdir()
                (store_root / "replacement.txt").write_text(
                    "separate owner", encoding="utf-8"
                )
            unavailable = await client.get("/api/v1/workspaces")
            assert unavailable.status_code == 503
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await released.wait()
            health = await client.get("/health")
            assert health.status_code == 200
            diagnostics = await client.get("/ui-api/v1/health")
            assert diagnostics.status_code == 200
            assert diagnostics.json()["status"] == "failed"
            if replacement:
                (store_root / "replacement.txt").unlink()
                store_root.rmdir()
                store_root.mkdir()
                still_unavailable = await client.get("/api/v1/workspaces")
                assert still_unavailable.status_code == 503
    if replacement:
        assert tuple(store_root.iterdir()) == ()
    else:
        assert not store_root.exists(), tuple(store_root.rglob("*"))


@pytest.mark.anyio
async def test_background_execution_detects_root_loss_and_releases_without_an_http_wake(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store_root = tmp_path / "instance"
    entered = threading.Event()
    released = anyio.Event()
    original_stop = ZMQHub.stop

    async def stop(self: ZMQHub) -> None:
        await original_stop(self)
        released.set()

    monkeypatch.setattr(ZMQHub, "stop", stop)
    turn = execute_python_turn(
        "Write a marker",
        "from pathlib import Path\nPath(me.agentdir).mkdir(parents=True, exist_ok=True)\n(Path(me.agentdir) / 'executed.txt').write_text('executed')\nreturn",
    )
    async with scripted_inference(store_root, monkeypatch, (turn,)) as inference:
        inference.hold_first_response()
        entered = inference.first_response_requested
        app = create_test_http_app(store_root)
        try:
            async with app.router.lifespan_context(app):
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app),
                    base_url="http://perdura.test",
                    headers={"Authorization": f"Bearer {http_app_token(app)}"},
                ) as client:
                    created = await client.post(
                        "/api/v1/contexts",
                        headers={"Idempotency-Key": "root-loss:execution"},
                        json={
                            "instructions": "write marker",
                            "spec": {"model_id": "fake-model", "mcp_servers": []},
                        },
                    )
                    assert created.status_code == 200, created.text
                    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                        assert await anyio.to_thread.run_sync(
                            entered.wait, RUNTIME_OBSERVATION_BUDGET_SECONDS
                        )
                    _remove_root(store_root)
                    inference.release_first_response()
                    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                        await released.wait()
                    health = await client.get("/health")
                    assert health.status_code == 200
                    diagnostics = await client.get("/ui-api/v1/health")
                    assert diagnostics.status_code == 200
                    assert diagnostics.json()["status"] == "failed"
        finally:
            inference.release_first_response()
    assert not store_root.exists(), tuple(store_root.rglob("*"))


@pytest.mark.anyio
async def test_application_host_opens_and_reopens_one_fresh_instance(
    tmp_path: Path,
) -> None:
    factory = DefaultApplicationServicesFactory(
        plugin_package_roots=plugin_package_root_store_for_tests()
    )

    async with factory.open(
        config=build_test_bootstrap_config(),
        store_root=tmp_path,
        shutdown_deadline=HOST_STOP_DEADLINE_SECONDS,
        backend_server_state=build_local_only_backend_server_state(),
    ) as first:
        assert first.context_creation is not None
        assert first.contexts is not None
        assert first.history is not None

    domain_log = tmp_path / "_instance" / "db" / "domain.db"
    assert domain_log.is_file()

    async with factory.open(
        config=build_test_bootstrap_config(),
        store_root=tmp_path,
        shutdown_deadline=HOST_STOP_DEADLINE_SECONDS,
        backend_server_state=build_local_only_backend_server_state(),
    ) as reopened:
        assert reopened.runtime is not None


@pytest.mark.anyio
async def test_application_host_reopens_an_email_profile_without_an_im_adapter(
    tmp_path: Path,
) -> None:
    factory = DefaultApplicationServicesFactory(
        plugin_package_roots=plugin_package_root_store_for_tests()
    )
    profile = GatewayProfile(
        profile_id=GatewayProfileId("email:mailbox"),
        owner=IMProfileOwner.instance(),
        platform="email",
        connection_name="mailbox",
    )
    async with factory.open(
        config=build_test_bootstrap_config(),
        store_root=tmp_path,
        shutdown_deadline=HOST_STOP_DEADLINE_SECONDS,
        backend_server_state=build_local_only_backend_server_state(),
    ) as first:
        binding = first.runtime.state.plugins.binding(PluginName("email"))
        assert binding is not None
        await first.plugins.write_instance_config(
            first.runtime,
            "email",
            str(binding.version),
            {
                "profiles": [
                    {
                        "name": "mailbox",
                        "enabled": True,
                        "fields": {
                            "email_address": "agent@example.test",
                            "imap_host": "127.0.0.1",
                            "imap_port": "1",
                            "smtp_host": "127.0.0.1",
                            "smtp_port": "1",
                            "username": "agent",
                            "password": "fixture-only",  # pragma: allowlist secret
                        },
                    }
                ]
            },
            IdempotencyKey("configure-email-profile"),
        )
        await GatewaySessionUseCases(first.runtime).register_profile(
            profile, operation_id=OperationId("persist-email-profile")
        )
    async with factory.open(
        config=build_test_bootstrap_config(),
        store_root=tmp_path,
        shutdown_deadline=HOST_STOP_DEADLINE_SECONDS,
        backend_server_state=build_local_only_backend_server_state(),
    ) as reopened:
        assert profile in GatewaySessionUseCases(reopened.runtime).profiles()


@pytest.mark.anyio
async def test_application_host_reopens_a_recovered_context_after_a_builtin_byte_change(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Start re-pins the Context to the shipped Builtin and keeps its history."""

    builtin_source_root = tmp_path / "builtin-source"
    shutil.copytree(builtin_plugins_root(), builtin_source_root)
    restart_probe = builtin_source_root / "email" / "restart-probe.bin"
    restart_probe.write_bytes(b"D1")
    monkeypatch.setattr(
        "perdura.bootstrap.application_host.shipped_builtin_plugin_packages",
        partial(canonical_builtin_plugin_packages, source_root=builtin_source_root),
    )
    factory = DefaultApplicationServicesFactory(
        plugin_package_roots=plugin_package_root_store_for_tests()
    )
    store_root = tmp_path / "instance"
    backend_server_state = build_local_only_backend_server_state()

    async with factory.open(
        config=build_test_bootstrap_config(),
        store_root=store_root,
        shutdown_deadline=HOST_STOP_DEADLINE_SECONDS,
        backend_server_state=backend_server_state,
    ) as first:
        first_binding = first.runtime.state.plugins.binding(PluginName("email"))
        assert first_binding is not None
        first_digest = first_binding.content_digest
        started = await first.context_creation.create(
            _mutation_context("builtin-restart-context"),
            ContextCreateRequest(
                instructions="Keep this Context present across a Builtin byte transition",
                spec=ContextCreateSpec(model_id="model-primary", mcp_servers=()),
            ),
        )
        assert isinstance(started, Success), started
        run = started.unwrap()
        context_id = ContextId(str(run.context_id))
        subscription = first.runtime.subscribe(context_id)
        try:
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                snapshot = first.runtime.resident_state(context_id)
                while not snapshot.code_runs.admissions:
                    await subscription.receive()
                    snapshot = first.runtime.resident_state(context_id)
            historical_pins = snapshot.definition_pins
        finally:
            await subscription.aclose()

    restart_probe.write_bytes(b"D2")

    async with factory.open(
        config=build_test_bootstrap_config(),
        store_root=store_root,
        shutdown_deadline=HOST_STOP_DEADLINE_SECONDS,
        backend_server_state=backend_server_state,
    ) as second:
        second_binding = second.runtime.state.plugins.binding(PluginName("email"))
        assert second_binding is not None
        assert second_binding.content_digest != first_digest
        assert any(
            pin.name == PluginName("email") and pin.content_digest == first_digest
            for pin in historical_pins
        )
        # The facts recorded before the restart name a configuration with the
        # older email digest, and it stays readable beside the inference's
        # current one.
        reopened = await second.runtime.snapshot(context_id)
        store = context_store_path(store_root, context_id)
        recorded = tuple(
            read_stored_run_configuration(store, configuration.sha256)
            if isinstance(configuration, UnreadRunConfiguration)
            else configuration
            for configuration in reopened.run_configurations()
        )
        assert any(
            item.binding is not None
            and item.binding.name == PluginName("email")
            and item.binding.content_digest == first_digest
            for configuration in recorded
            for item in configuration.plugins
        )
        assert set(historical_pins) <= set(reopened.definition_pins)
        second_plugins = second.runtime.state.plugins
        second_instance_log_position = second.runtime.state.log_position

    async with factory.open(
        config=build_test_bootstrap_config(),
        store_root=store_root,
        shutdown_deadline=HOST_STOP_DEADLINE_SECONDS,
        backend_server_state=backend_server_state,
    ) as third:
        third_binding = third.runtime.state.plugins.binding(PluginName("email"))
        assert third_binding is not None
        assert third_binding == second_plugins.binding(PluginName("email"))
        # One record, and exactly one: opening an instance now resolves this
        # run's context bounds and records them once, so a third open writes
        # its own manifest and nothing else. Stated as the one record it is
        # rather than as a bare inequality, so a second write here -- a
        # reconciliation this scenario exists to rule out -- still fails.
        assert third.runtime.state.log_position == LogPosition(
            int(second_instance_log_position) + 1
        )


@pytest.mark.anyio
async def test_application_host_accepts_programmatic_and_file_backed_bootstrap(
    tmp_path: Path,
) -> None:
    factory = DefaultApplicationServicesFactory(
        plugin_package_roots=plugin_package_root_store_for_tests()
    )
    async with factory.open(
        config=build_test_bootstrap_config(),
        store_root=tmp_path / "programmatic",
        shutdown_deadline=HOST_STOP_DEADLINE_SECONDS,
        backend_server_state=build_local_only_backend_server_state(),
    ):
        pass
    async with factory.open(
        config=None,
        store_root=tmp_path / "file-backed",
        shutdown_deadline=HOST_STOP_DEADLINE_SECONDS,
        backend_server_state=build_local_only_backend_server_state(),
    ):
        pass


@pytest.mark.anyio
async def test_application_host_refuses_experiment_config_before_startup(
    tmp_path: Path,
) -> None:
    factory = DefaultApplicationServicesFactory(
        plugin_package_roots=plugin_package_root_store_for_tests()
    )
    with pytest.raises(TypeError, match="unsupported configuration model"):
        async with factory.open(
            config=ExperimentConfig(
                runtime=build_test_runtime_config(), observation_window_ceiling=40
            ),
            store_root=tmp_path,
            shutdown_deadline=HOST_STOP_DEADLINE_SECONDS,
            backend_server_state=build_local_only_backend_server_state(),
        ):
            raise AssertionError("experiment config unexpectedly opened")
    assert not (tmp_path / "_instance" / "db" / "domain.db").exists()


@pytest.mark.anyio
async def test_application_host_rejects_unknown_config_before_startup(
    tmp_path: Path,
) -> None:
    factory = DefaultApplicationServicesFactory(
        plugin_package_roots=plugin_package_root_store_for_tests()
    )
    with pytest.raises(TypeError, match="unsupported configuration model"):
        async with factory.open(
            config=_UnsupportedConfig(),
            store_root=tmp_path,
            shutdown_deadline=HOST_STOP_DEADLINE_SECONDS,
            backend_server_state=build_local_only_backend_server_state(),
        ):
            raise AssertionError("unsupported config unexpectedly opened")
    assert not (tmp_path / "_instance" / "db" / "domain.db").exists()


@pytest.mark.anyio
async def test_instance_lock_refusal_preserves_its_live_host_sockets(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started_hubs: list[ZMQHub] = []
    original_start = ZMQHub.ensure_started

    async def observe_started_hub(hub: ZMQHub) -> None:
        await original_start(hub)
        if hub not in started_hubs:
            started_hubs.append(hub)

    monkeypatch.setattr(ZMQHub, "ensure_started", observe_started_hub)
    factory = DefaultApplicationServicesFactory(
        plugin_package_roots=plugin_package_root_store_for_tests()
    )
    async with factory.open(
        config=build_test_bootstrap_config(),
        store_root=tmp_path,
        shutdown_deadline=HOST_STOP_DEADLINE_SECONDS,
        backend_server_state=build_local_only_backend_server_state(),
    ):
        assert len(started_hubs) == 1
        first_hub = started_hubs[0]
        owned_sockets = tuple(
            Path(address.removeprefix("ipc://"))
            for address in (first_hub.cmd_addr, first_hub.evt_addr)
        )
        async with factory.open(
            config=build_test_bootstrap_config(),
            store_root=tmp_path / "unrelated-instance",
            shutdown_deadline=HOST_STOP_DEADLINE_SECONDS,
            backend_server_state=build_local_only_backend_server_state(),
        ):
            assert len(started_hubs) == 2
        with pytest.raises(InstanceLockUnavailable):
            async with factory.open(
                config=build_test_bootstrap_config(),
                store_root=tmp_path,
                shutdown_deadline=HOST_STOP_DEADLINE_SECONDS,
                backend_server_state=build_local_only_backend_server_state(),
            ):
                raise AssertionError("contending application host unexpectedly opened")
        assert len(started_hubs) == 2
        assert all(path.is_socket() for path in owned_sockets)
    assert all(not path.exists() for path in owned_sockets)


@pytest.mark.anyio
async def test_startup_reports_an_undeclared_perdura_name_without_refusing_it(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A misspelled PERDURA_ name is evidence, not a refusal.

    The prefix is a repository-wide namespace, so refusing an undeclared one
    would break deployments whose CI or tooling legitimately sets others.
    """

    monkeypatch.setenv("PERDURA_INSTANCE_DIRECTORY", str(tmp_path / "typo"))
    factory = DefaultApplicationServicesFactory(
        plugin_package_roots=plugin_package_root_store_for_tests()
    )

    async with factory.open(
        config=build_test_bootstrap_config(),
        store_root=tmp_path / "instance",
        shutdown_deadline=HOST_STOP_DEADLINE_SECONDS,
        backend_server_state=build_local_only_backend_server_state(),
    ) as services:
        assert services.context_creation is not None

    observation = observe_host_environment(os.environ)
    assert "PERDURA_INSTANCE_DIRECTORY" in observation.undeclared_perdura_names


@pytest.mark.anyio
async def test_startup_admits_an_inherited_outbound_tls_trust_override(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """SSL_CERT_FILE is the operating system's contract, not Perdura configuration."""

    monkeypatch.setenv("SSL_CERT_FILE", str(tmp_path / "private_ca.pem"))
    factory = DefaultApplicationServicesFactory(
        plugin_package_roots=plugin_package_root_store_for_tests()
    )

    async with factory.open(
        config=build_test_bootstrap_config(),
        store_root=tmp_path / "instance",
        shutdown_deadline=HOST_STOP_DEADLINE_SECONDS,
        backend_server_state=build_local_only_backend_server_state(),
    ) as services:
        assert services.context_creation is not None


@pytest.mark.anyio
async def test_shutdown_exits_within_the_deadline_when_a_step_never_finishes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A shutdown releases what it holds or states what it kept.

    ``zmq_hub.stop()`` is wedged forever. An unbounded step would hang the
    process past any declared deadline; the shared budget bounds the whole
    teardown.
    """
    monkeypatch.setattr(ZMQHub, "stop", lambda self: anyio.sleep_forever())
    factory = DefaultApplicationServicesFactory(
        plugin_package_roots=plugin_package_root_store_for_tests()
    )
    shutdown_deadline = 0.3

    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        async with factory.open(
            config=build_test_bootstrap_config(),
            store_root=tmp_path,
            shutdown_deadline=shutdown_deadline,
            backend_server_state=build_local_only_backend_server_state(),
        ):
            pass


@pytest.mark.anyio
async def test_shutdown_budget_is_shared_a_slow_first_step_shortens_the_rest(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A slow step draws down the one shared budget rather than getting its
    own full ``shutdown_deadline`` -- the defect this replaces would have
    let each step's own timeout sum past the declared total.
    """
    shutdown_deadline = 1.0
    now = 0.0
    hub_delay = 0.4
    real_stop = ZMQHub.stop

    async def _slow_stop(self: ZMQHub) -> None:
        nonlocal now
        now += hub_delay
        await real_stop(self)

    captured_grace_s: list[float] = []
    real_shutdown_all = ProcessRegistry.shutdown_all

    async def _capturing_shutdown_all(self: ProcessRegistry, *, grace_s: float) -> None:
        captured_grace_s.append(grace_s)
        await real_shutdown_all(self, grace_s=grace_s)

    monkeypatch.setattr(ZMQHub, "stop", _slow_stop)
    monkeypatch.setattr(ProcessRegistry, "shutdown_all", _capturing_shutdown_all)
    factory = DefaultApplicationServicesFactory(
        plugin_package_roots=plugin_package_root_store_for_tests()
    )

    async with factory.open(
        config=build_test_bootstrap_config(),
        store_root=tmp_path,
        shutdown_deadline=shutdown_deadline,
        backend_server_state=build_local_only_backend_server_state(),
    ):
        now = anyio.current_time()
        monkeypatch.setattr("perdura.bootstrap.application_host.monotonic", lambda: now)
        monkeypatch.setattr(
            "perdura.bootstrap.application_host.current_time", lambda: now
        )

    assert captured_grace_s == pytest.approx([shutdown_deadline - hub_delay])


@pytest.mark.anyio
async def test_broker_close_uses_the_exhausted_host_shutdown_budget(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured_timeouts: list[float | None] = []
    real_close = ProcessBroker.aclose

    async def close(self: ProcessBroker, *, timeout: float | None = None) -> None:
        captured_timeouts.append(timeout)
        await real_close(self, timeout=10.0 if timeout is None else timeout)

    monkeypatch.setattr(ProcessBroker, "aclose", close)
    monkeypatch.setattr(ZMQHub, "stop", lambda self: anyio.sleep_forever())
    async with DefaultApplicationServicesFactory().open(
        config=build_test_bootstrap_config(),
        store_root=tmp_path,
        shutdown_deadline=0.05,
        backend_server_state=build_local_only_backend_server_state(),
    ):
        pass

    assert captured_timeouts[0] == 0.0


@pytest.mark.anyio
@pytest.mark.parametrize("failed_owner", ("hub", "registry", "snapshot", "publication"))
async def test_shutdown_release_failure_preserves_the_budget_and_other_owners(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failed_owner: str,
) -> None:
    captured_timeouts: list[float] = []
    home_released = anyio.Event()
    hubs: list[ZMQHub] = []
    real_stop = ZMQHub.stop
    real_shutdown = ProcessRegistry.shutdown_all
    real_close = ProcessBroker.aclose
    real_home_close = ProcessHomeRegistry.aclose
    real_snapshot = ProcessBroker.snapshot_release_identities
    real_publish = shutdown_debt.ShutdownDebtPublication.publish

    async def stop(self: ZMQHub) -> None:
        hubs.append(self)
        if failed_owner == "hub":
            raise OSError("injected owned release failure")
        await real_stop(self)

    async def shutdown(self: ProcessRegistry, *, grace_s: float) -> None:
        if failed_owner == "registry":
            raise OSError("injected owned release failure")
        await real_shutdown(self, grace_s=grace_s)

    async def close(self: ProcessBroker, *, timeout: float = 10.0) -> None:
        captured_timeouts.append(timeout)
        await real_close(self, timeout=timeout)

    async def close_homes(self: ProcessHomeRegistry) -> None:
        await real_home_close(self)
        home_released.set()

    def snapshot(self: ProcessBroker) -> tuple[ProcessIdentity, ...]:
        if failed_owner == "snapshot":
            raise OSError("injected owned release failure")
        return real_snapshot(self)

    def publish(
        self: shutdown_debt.ShutdownDebtPublication,
        record: shutdown_debt.ShutdownDebtRecord,
    ) -> bool:
        if failed_owner == "publication":
            raise OSError("injected owned release failure")
        return real_publish(self, record)

    monkeypatch.setattr(ZMQHub, "stop", stop)
    monkeypatch.setattr(ProcessRegistry, "shutdown_all", shutdown)
    monkeypatch.setattr(ProcessBroker, "aclose", close)
    monkeypatch.setattr(ProcessHomeRegistry, "aclose", close_homes)
    monkeypatch.setattr(ProcessBroker, "snapshot_release_identities", snapshot)
    monkeypatch.setattr(shutdown_debt.ShutdownDebtPublication, "publish", publish)
    try:
        with pytest.raises(OSError, match="injected owned release failure"):
            async with DefaultApplicationServicesFactory().open(
                config=build_test_bootstrap_config(),
                store_root=tmp_path,
                shutdown_deadline=1.0,
                backend_server_state=build_local_only_backend_server_state(),
            ):
                pass

        assert captured_timeouts[0] <= 1.0
        assert home_released.is_set()
        if failed_owner in ("hub", "registry"):
            assert shutdown_debt_path(tmp_path).is_file()
    finally:
        for hub in hubs:
            await real_stop(hub)


@pytest.mark.anyio
async def test_cancelled_host_shutdown_retains_owned_hub_recovery_evidence(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hubs: list[ZMQHub] = []
    real_start = ZMQHub.ensure_started
    real_stop = ZMQHub.stop

    async def start(self: ZMQHub) -> None:
        await real_start(self)
        if self not in hubs:
            hubs.append(self)

    monkeypatch.setattr(ZMQHub, "ensure_started", start)
    monkeypatch.setattr(ZMQHub, "stop", lambda self: anyio.sleep_forever())
    try:
        with anyio.CancelScope() as lifetime:
            async with DefaultApplicationServicesFactory().open(
                config=build_test_bootstrap_config(),
                store_root=tmp_path,
                shutdown_deadline=0.05,
                backend_server_state=build_local_only_backend_server_state(),
            ):
                lifetime.cancel()

        # The stop starts the evidence write but joins it only within what is
        # left of its deadline; a busy machine spends that on the unwind, so
        # the record can land after the stop returns.
        path = instance_private_root(tmp_path) / "process_home_debt.json"
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            while not path.exists():
                await anyio.sleep(0.01)
        debt = json.loads(path.read_text(encoding="utf-8"))
        recorded_paths = {entry["path"] for entry in debt["hub_sockets"]}
        owned_paths = {
            address.removeprefix("ipc://")
            for hub in hubs
            for address in (hub.cmd_addr, hub.evt_addr)
        }
        assert recorded_paths == owned_paths
        assert all(entry["inode"] > 0 for entry in debt["hub_sockets"])
        monkeypatch.setattr(ZMQHub, "stop", real_stop)
        async with DefaultApplicationServicesFactory().open(
            config=build_test_bootstrap_config(),
            store_root=tmp_path,
            shutdown_deadline=1.0,
            backend_server_state=build_local_only_backend_server_state(),
        ):
            assert all(not Path(path).exists() for path in recorded_paths)
    finally:
        for hub in hubs:
            await real_stop(hub)


@pytest.mark.anyio
@pytest.mark.parametrize("hub_stops", (False, True))
async def test_hub_evidence_is_written_before_the_bounded_stop_begins(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    hub_stops: bool,
) -> None:
    """A stop that exits during its release still leaves the hub evidence.

    The hub stop is the first bounded release step: what is on disk when it is
    entered is what an immediate process exit there leaves behind. A spent
    budget must not keep the evidence from being there, and a confirmed stop
    clears it.
    """
    hubs: list[ZMQHub] = []
    evidence_at_stop: list[set[str]] = []
    real_start = ZMQHub.ensure_started
    real_stop = ZMQHub.stop
    path = shutdown_debt_path(tmp_path)

    async def start(self: ZMQHub) -> None:
        await real_start(self)
        if self not in hubs:
            hubs.append(self)

    async def stop(self: ZMQHub) -> None:
        evidence_at_stop.append(_recorded_hub_socket_paths(path))
        if hub_stops:
            await real_stop(self)
        else:
            await anyio.sleep_forever()

    async def spend_the_budget(self: SpareSandboxProcesses) -> None:
        await anyio.sleep_forever()

    monkeypatch.setattr(ZMQHub, "ensure_started", start)
    monkeypatch.setattr(ZMQHub, "stop", stop)
    if not hub_stops:
        monkeypatch.setattr(SpareSandboxProcesses, "aclose", spend_the_budget)
    try:
        async with DefaultApplicationServicesFactory().open(
            config=build_test_bootstrap_config(),
            store_root=tmp_path,
            shutdown_deadline=HOST_STOP_DEADLINE_SECONDS if hub_stops else 0.05,
            backend_server_state=build_local_only_backend_server_state(),
        ):
            pass

        owned_paths = {
            address.removeprefix("ipc://")
            for hub in hubs
            for address in (hub.cmd_addr, hub.evt_addr)
        }
        assert evidence_at_stop == [owned_paths]
        if hub_stops:
            assert not path.exists()
        else:
            assert _recorded_hub_socket_paths(path) == owned_paths
    finally:
        for hub in hubs:
            await real_stop(hub)
        await shutdown_debt.reclaim_shutdown_debt(tmp_path)


def _recorded_hub_socket_paths(path: Path) -> set[str]:
    debt = json.loads(path.read_text(encoding="utf-8"))
    return {entry["path"] for entry in debt["hub_sockets"]}


@pytest.mark.anyio
async def test_resource_publication_failure_does_not_skip_owned_release(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    released_hubs: list[ZMQHub] = []
    real_stop = ZMQHub.stop

    def fail_publication() -> None:
        raise OSError("resource evidence storage unavailable")

    async def stop(self: ZMQHub) -> None:
        await real_stop(self)
        released_hubs.append(self)

    _patch_debt_publication(monkeypatch, tmp_path, fail_publication)
    monkeypatch.setattr(ZMQHub, "stop", stop)
    factory = DefaultApplicationServicesFactory()
    async with factory.open(
        config=build_test_bootstrap_config(),
        store_root=tmp_path,
        shutdown_deadline=HOST_STOP_DEADLINE_SECONDS,
        backend_server_state=build_local_only_backend_server_state(),
    ):
        pass

    assert len(released_hubs) == 1
    with pytest.raises(OSError, match="storage unavailable"):
        async with factory.open(
            config=build_test_bootstrap_config(),
            store_root=tmp_path,
            shutdown_deadline=HOST_STOP_DEADLINE_SECONDS,
            backend_server_state=build_local_only_backend_server_state(),
        ):
            pytest.fail("Host served after its resource evidence publication failed")


@pytest.mark.asyncio(loop_scope="session")
async def test_host_reclaims_the_exact_outstanding_process_before_serving(
    tmp_path: Path,
    process_registry: ProcessRegistry,
) -> None:
    process = await ManagedProcess.spawn(
        (sys.executable, "-c", "import sys; sys.stdin.buffer.read()"),
        kind=ManagedProcessKind.SETUP,
        stdin=-1,
        registry=process_registry,
    )
    try:
        identity = capture_process_identity(process.pid)
        assert identity is not None
        assert shutdown_debt.ShutdownDebtPublication(tmp_path).publish(
            shutdown_debt.ShutdownDebtRecord(processes=(identity,))
        )

        async with DefaultApplicationServicesFactory().open(
            config=build_test_bootstrap_config(),
            store_root=tmp_path,
            shutdown_deadline=HOST_STOP_DEADLINE_SECONDS,
            backend_server_state=build_local_only_backend_server_state(),
        ):
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                returncode = await process.wait()
            assert returncode != 0
    finally:
        await process.hard_kill()


@pytest.mark.anyio
async def test_a_clean_shutdown_states_and_writes_nothing_new(
    tmp_path: Path,
) -> None:
    """Reclaim on a clean instance is silent, and so is a clean shutdown.

    Nothing is outstanding on this path, so there is nothing to name: the
    debt sidecar this same instance's next start would read is never created.
    """
    factory = DefaultApplicationServicesFactory(
        plugin_package_roots=plugin_package_root_store_for_tests()
    )

    async with factory.open(
        config=build_test_bootstrap_config(),
        store_root=tmp_path,
        shutdown_deadline=HOST_STOP_DEADLINE_SECONDS,
        backend_server_state=build_local_only_backend_server_state(),
    ):
        pass

    assert not shutdown_debt_path(tmp_path).exists()


def test_shutdown_clock_remaining_is_reduced_by_elapsed_time_since_mark(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = 100.0
    monkeypatch.setattr("perdura.bootstrap.application_host.monotonic", lambda: now)
    clock = ShutdownClock()
    clock.mark()
    now += 0.25

    assert clock.remaining(1.0) == 0.75


def test_shutdown_clock_a_second_mark_does_not_restart_the_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = 100.0
    monkeypatch.setattr("perdura.bootstrap.application_host.monotonic", lambda: now)
    clock = ShutdownClock()
    clock.mark()
    now += 0.25
    clock.mark()

    assert clock.remaining(1.0) == 0.75


def test_one_shutdown_clock_does_not_mark_another_hosts_provider_stop() -> None:
    first = ShutdownClock()
    second = ShutdownClock()
    first.mark()

    assert first.provider_stop.is_set()
    assert not second.provider_stop.is_set()


def test_an_unmarked_or_absent_shutdown_clock_leaves_the_deadline_unchanged() -> None:
    """A caller with no upstream drain phase gets exactly today's behaviour."""
    assert ShutdownClock().remaining(3.0) == 3.0


@pytest.mark.anyio
async def test_a_pre_consumed_shutdown_clock_shortens_the_teardown(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The HTTP connection drain shares the same budget.

    A ``ShutdownClock`` marked and partly spent *before* teardown even starts
    -- standing in for uvicorn's own connection drain having already consumed
    part of the one declared deadline -- must leave the composition root's
    teardown correspondingly less time, not a fresh full ``shutdown_deadline``.

    The budget each teardown was handed is read where it is applied, as the
    process registry's grace, with the teardown's own clock frozen so that
    nothing after the budget is fixed can draw it down. How long either host
    took to start is then no part of the observation.
    """
    shutdown_deadline = 1.0
    pre_consumed = 0.6
    elapsed = 0.0
    monkeypatch.setattr(application_host, "current_time", lambda: 0.0)
    monkeypatch.setattr(application_host, "monotonic", lambda: elapsed)
    applied_grace_s: list[float] = []
    real_shutdown_all = ProcessRegistry.shutdown_all

    async def _capturing_shutdown_all(self: ProcessRegistry, *, grace_s: float) -> None:
        applied_grace_s.append(grace_s)
        await real_shutdown_all(self, grace_s=grace_s)

    monkeypatch.setattr(ProcessRegistry, "shutdown_all", _capturing_shutdown_all)

    async def _open_and_close(
        store_root: Path, shutdown_clock: ShutdownClock | None
    ) -> float:
        factory = DefaultApplicationServicesFactory(
            plugin_package_roots=plugin_package_root_store_for_tests()
        )
        async with factory.open(
            config=build_test_bootstrap_config(),
            store_root=store_root,
            shutdown_deadline=shutdown_deadline,
            shutdown_clock=shutdown_clock,
            backend_server_state=build_local_only_backend_server_state(),
        ):
            pass
        (grace_s,) = applied_grace_s
        applied_grace_s.clear()
        return grace_s

    fresh_grace_s = await _open_and_close(tmp_path / "fresh", None)

    clock = ShutdownClock()
    clock.mark()
    elapsed = pre_consumed
    marked_grace_s = await _open_and_close(tmp_path / "marked", clock)

    # With no clock the teardown draws a fresh full deadline; a clock marked
    # `pre_consumed` seconds before the host even opened leaves at most what
    # remains of the same one deadline.
    assert fresh_grace_s == shutdown_deadline
    assert marked_grace_s <= shutdown_deadline - pre_consumed


@pytest.mark.anyio
async def test_direct_factory_exit_shares_context_unwind_with_teardown(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A direct factory exit starts the one stop clock before Context unwind.

    No HTTP server marks the clock on this path. The personal Context's actor
    spends part of the declared deadline while the factory is leaving, and the
    process grace that follows has to be what remains. A clock that starts
    only when resource teardown begins would hand that grace a fresh deadline.
    """

    shutdown_deadline = 1.0
    unwind_delay = 0.5
    quiesced = False
    real_quiesce = ContextActor.quiesce

    async def _slow_quiesce(self: ContextActor) -> None:
        nonlocal quiesced
        if not quiesced:
            quiesced = True
            await anyio.sleep(unwind_delay)
        await real_quiesce(self)

    captured_grace_s: list[float] = []
    real_shutdown_all = ProcessRegistry.shutdown_all

    async def _capturing_shutdown_all(self: ProcessRegistry, *, grace_s: float) -> None:
        captured_grace_s.append(grace_s)
        await real_shutdown_all(self, grace_s=grace_s)

    monkeypatch.setattr(ProcessRegistry, "shutdown_all", _capturing_shutdown_all)
    factory = DefaultApplicationServicesFactory(
        plugin_package_roots=plugin_package_root_store_for_tests()
    )
    async with factory.open(
        config=build_test_bootstrap_config(),
        store_root=tmp_path,
        shutdown_deadline=shutdown_deadline,
        backend_server_state=build_local_only_backend_server_state(),
    ):
        # Arm only for the exit. Startup must not spend the delay.
        monkeypatch.setattr(ContextActor, "quiesce", _slow_quiesce)

    assert quiesced
    (grace_s,) = captured_grace_s
    assert grace_s < shutdown_deadline - unwind_delay + 0.15


@pytest.mark.anyio
async def test_an_omitted_shutdown_deadline_is_the_shared_host_stop(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Opening the factory without a deadline still builds the host on the shared stop.

    The memory owner is constructed with the budget Host stop will actually
    enforce. Callers that pass their own deadline keep that value.
    """

    applied: list[float] = []
    real_init = MemoryRuntimes.__init__

    def _recording_init(
        self: MemoryRuntimes,
        *,
        materializer: MemoryRuntimeMaterializer,
        access: ContextMemoryAccess,
        secret_backend: SecretOperationPort,
        directories: ContextDirectories,
        cleanup_timeout_seconds: float,
        stop_clock: SharedStopClock | None = None,
    ) -> None:
        applied.append(cleanup_timeout_seconds)
        real_init(
            self,
            materializer=materializer,
            access=access,
            secret_backend=secret_backend,
            directories=directories,
            cleanup_timeout_seconds=cleanup_timeout_seconds,
            stop_clock=stop_clock,
        )

    monkeypatch.setattr(MemoryRuntimes, "__init__", _recording_init)
    factory = DefaultApplicationServicesFactory(
        plugin_package_roots=plugin_package_root_store_for_tests()
    )
    async with factory.open(
        config=build_test_bootstrap_config(),
        store_root=tmp_path,
        backend_server_state=build_local_only_backend_server_state(),
    ) as services:
        assert services.runtime is not None

    assert applied
    assert set(applied) == {HOST_STOP_DEADLINE_SECONDS}


pytestmark = pytest.mark.contract_family("runtime.host")


def _patch_debt_publication(
    monkeypatch: pytest.MonkeyPatch, root: Path, before: Callable[[], None]
) -> None:
    """Gate both public durable I/O paths of a shutdown evidence publication."""
    target = shutdown_debt_path(root)
    write_bytes = shutdown_debt.write_bytes
    unlink = Path.unlink

    def write(path, *args, **kwargs):
        if path == target:
            before()
        return write_bytes(path, *args, **kwargs)

    def remove(path, *args, **kwargs):
        if path == target:
            before()
        return unlink(path, *args, **kwargs)

    monkeypatch.setattr(shutdown_debt, "write_bytes", write)
    monkeypatch.setattr(Path, "unlink", remove)
