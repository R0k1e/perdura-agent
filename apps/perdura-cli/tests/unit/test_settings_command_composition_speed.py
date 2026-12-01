"""The settings commands open the composition that skips resident machinery.

The settings-command composition skips resident-runtime machinery. `perdura
provider set` and `perdura settings set` open
`ApplicationServicesFactory.open_settings_command`; `settings get` reads the
committed snapshot. Both avoid the full resident `.open`, skipping `ProcessBroker`'s OS subprocess, `ZMQHub`, OS
sandbox-capability probing, full builtin-plugin driver convergence, and Job
recovery/quarantine/resident-supervisor startup.

What the lighter composition saves is exactly that machinery, so the tests
observe whether it was started rather than timing it: a timing comparison of
two compositions on a shared machine measures the machine as much as the
composition.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from uuid import uuid4

import anyio
import pytest
from helpers.instance_cache import plugin_package_root_store_for_tests
from perdura import __main__ as cli_entrypoint
from perdura.app.application_boundary import (
    BoundaryCallContext,
    BoundarySourcePlane,
    BoundaryTraceContext,
    MutationCallContext,
)
from perdura.app.provider_configuration import ProviderSetRequest
from perdura.bootstrap.application_host import DefaultApplicationServicesFactory
from perdura.contracts.config.models import ModelEntryPatch
from perdura.infra.process.process_broker import ProcessBroker, ProcessBrokerLost
from perdura.infra.runtime.sandbox.process_boundary_resolver import (
    ProcessBoundaryResolver,
    ResolvedProcessBoundary,
)
from perdura.infra.runtime.sandbox.zmq_hub import ZMQHub
from perdura.infra.transport.remote_access.backend_state import (
    build_local_only_backend_server_state,
)
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import PrincipalId, RequestId

_TEST_API_KEY = "test-provider-key"  # pragma: allowlist secret

# The resident machinery a Task needs and a settings Command does not, named
# by the entry point that starts each.
_RESIDENT_MACHINERY = frozenset({"process_broker", "zmq_hub", "process_boundary_probe"})


def _record_resident_machinery(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Record every start of resident machinery, and still start it."""

    started: list[str] = []
    real_running = ProcessBroker.running
    real_ensure_started = ZMQHub.ensure_started
    real_resolve = ProcessBoundaryResolver.resolve

    @asynccontextmanager
    async def _running(
        *, on_lost: Callable[[ProcessBrokerLost], None] | None = None
    ) -> AsyncIterator[ProcessBroker]:
        started.append("process_broker")
        async with real_running(on_lost=on_lost) as broker:
            yield broker

    async def _ensure_started(self: ZMQHub) -> None:
        started.append("zmq_hub")
        await real_ensure_started(self)

    async def _resolve(self: ProcessBoundaryResolver) -> ResolvedProcessBoundary:
        started.append("process_boundary_probe")
        return await real_resolve(self)

    monkeypatch.setattr(ProcessBroker, "running", _running)
    monkeypatch.setattr(ZMQHub, "ensure_started", _ensure_started)
    monkeypatch.setattr(ProcessBoundaryResolver, "resolve", _resolve)
    return started


def _mutation_context() -> MutationCallContext:
    return MutationCallContext(
        call=BoundaryCallContext(
            request_id=RequestId(uuid4().hex),
            principal_id=PrincipalId("settings-command-composition-test"),
            capabilities=frozenset(),
            source_plane=BoundarySourcePlane.LOCAL_CLI,
            trace_context=BoundaryTraceContext(),
        ),
        idempotency_key=IdempotencyKey(uuid4().hex),
    )


def _provider_set_request() -> ProviderSetRequest:
    return ProviderSetRequest(
        model_entry=ModelEntryPatch(
            protocol="openai",
            model_name="gpt-composition-test",
            model_id="primary",
            api_base="http://127.0.0.1:9/v1",
            api_key=_TEST_API_KEY,
        ),
        make_default=True,
    )


async def _set_provider_through_settings_command(instance_root: Path) -> None:
    factory = DefaultApplicationServicesFactory()
    async with factory.open_settings_command(
        config=None,
        store_root=instance_root,
    ) as services:
        result = await services.provider_configuration.set_provider(
            _mutation_context(), _provider_set_request()
        )
        result.unwrap()


async def _set_provider_through_full_open(instance_root: Path) -> None:
    factory = DefaultApplicationServicesFactory(
        plugin_package_roots=plugin_package_root_store_for_tests()
    )
    async with factory.open(
        config=None,
        store_root=instance_root,
        shutdown_deadline=10.0,
        backend_server_state=build_local_only_backend_server_state(),
    ) as services:
        result = await services.provider_configuration.set_provider(
            _mutation_context(), _provider_set_request()
        )
        result.unwrap()


@pytest.mark.anyio
async def test_settings_command_composition_starts_no_resident_machinery(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`provider set`'s composition commits the setting without starting any
    of the machinery the full `.open()` starts for the same write."""

    started = _record_resident_machinery(monkeypatch)

    await _set_provider_through_settings_command(tmp_path / "lean")
    lean_started = frozenset(started)
    started.clear()
    await _set_provider_through_full_open(tmp_path / "full")
    full_started = frozenset(started)

    assert full_started == _RESIDENT_MACHINERY, full_started
    assert lean_started == full_started - _RESIDENT_MACHINERY, lean_started


async def _settings_get(instance_root: Path) -> None:
    exit_code = await anyio.to_thread.run_sync(
        cli_entrypoint.main, ["--instance", str(instance_root), "settings", "get"]
    )
    assert exit_code == 0


async def _full_open_settings_read(instance_root: Path) -> None:
    """The same effective read (`runtime.state.settings`), but through the
    full resident `.open()` composition `settings.py` no longer uses."""

    factory = DefaultApplicationServicesFactory(
        plugin_package_roots=plugin_package_root_store_for_tests()
    )
    async with factory.open(
        config=None,
        store_root=instance_root,
        shutdown_deadline=10.0,
        backend_server_state=build_local_only_backend_server_state(),
    ) as services:
        _ = services.runtime.state.settings


@pytest.mark.anyio
async def test_settings_get_uses_the_lighter_composition_too(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Public settings inspection starts none of the execution machinery."""

    started = _record_resident_machinery(monkeypatch)

    await _settings_get(tmp_path / "settings-lean")
    lean_started = frozenset(started)
    started.clear()
    await _full_open_settings_read(tmp_path / "settings-full")
    full_started = frozenset(started)

    assert full_started == _RESIDENT_MACHINERY, full_started
    assert lean_started == full_started - _RESIDENT_MACHINERY, lean_started
