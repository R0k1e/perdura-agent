"""A faulted InstanceActor is unavailable through the Host boundary and health."""

from __future__ import annotations

from pathlib import Path

import anyio
import pytest
from helpers.config_service import build_test_bootstrap_config
from helpers.instance_cache import plugin_package_root_store_for_tests
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.sqlite_transaction import sqlite_transaction
from perdura.app.application_boundary import (
    BoundaryCallContext,
    BoundarySourcePlane,
    BoundaryTraceContext,
    MutationCallContext,
)
from perdura.app.application_services import ApplicationServices
from perdura.app.config.scoped_settings import (
    ScopedModelsSettingsPatch,
    ScopedSettingsPatch,
)
from perdura.app.health import HealthItem
from perdura.bootstrap.application_host import DefaultApplicationServicesFactory
from perdura.contracts.public.problem import RemoteProblemKind
from perdura.infra.transport.remote_access.backend_state import (
    build_local_only_backend_server_state,
)
from perdura.primitive.health import HealthProfile, HealthStatus
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import RequestId
from returns.result import Failure, Success

_RUNTIME_PHASE_HEALTH_ITEM_ID = "runtime.phase"


def _boundary_context(request_id: str) -> BoundaryCallContext:
    return BoundaryCallContext(
        request_id=RequestId(request_id),
        principal_id=None,
        capabilities=frozenset(),
        source_plane=BoundarySourcePlane.LOCAL_CLI,
        trace_context=BoundaryTraceContext(),
    )


def _mutation_context(idempotency_key: str) -> MutationCallContext:
    return MutationCallContext(
        call=_boundary_context(f"request-{idempotency_key}"),
        idempotency_key=IdempotencyKey(idempotency_key),
    )


async def _patch_default_model(services: ApplicationServices, key: str, model_id: str):
    return await services.settings.dashboard_patch_instance(
        _mutation_context(key),
        services.runtime,
        ScopedSettingsPatch(
            models=ScopedModelsSettingsPatch(default_model_id=model_id)
        ),
    )


def _runtime_phase_status(report_items: tuple[HealthItem, ...]) -> HealthStatus:
    for item in report_items:
        if str(item.id) == _RUNTIME_PHASE_HEALTH_ITEM_ID:
            return item.status
    raise AssertionError(
        f"Expected {_RUNTIME_PHASE_HEALTH_ITEM_ID!r} in the STARTUP health report"
    )


def _install_actor_state_root_abort_trigger(database_path: Path) -> None:
    """Make the next instance commit fail through SQLite's real error path."""

    with sqlite_transaction(database_path) as connection:
        connection.execute(
            """
            CREATE TRIGGER reject_actor_state_root
            BEFORE UPDATE ON actor_state_root
            BEGIN
                SELECT RAISE(ABORT, 'injected instance commit_batch failure');
            END
            """
        )


@pytest.mark.anyio
async def test_a_faulted_backend_is_visible(tmp_path: Path) -> None:
    factory = DefaultApplicationServicesFactory(
        plugin_package_roots=plugin_package_root_store_for_tests()
    )

    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        async with factory.open(
            config=build_test_bootstrap_config(),
            store_root=tmp_path,
            shutdown_deadline=1.0,
            backend_server_state=build_local_only_backend_server_state(),
        ) as services:
            baseline = await _patch_default_model(
                services, "instance-a", "model-primary"
            )
            assert isinstance(baseline, Success), baseline
            baseline_health = await services.health.check(HealthProfile.STARTUP)
            assert _runtime_phase_status(baseline_health.items) is HealthStatus.OK

            # A command-id reuse conflict is isolated to the request and leaves
            # the InstanceActor available for the next valid command.
            reused_key = await _patch_default_model(
                services, "instance-a", "model-different"
            )
            assert isinstance(reused_key, Failure), reused_key
            assert reused_key.failure().kind is RemoteProblemKind.IDEMPOTENCY_CONFLICT
            still_alive = await _patch_default_model(
                services, "instance-b", "model-primary"
            )
            assert isinstance(still_alive, Success), still_alive

            database_path = tmp_path / "_instance" / "db" / "domain.db"
            _install_actor_state_root_abort_trigger(database_path)
            faulting = await _patch_default_model(
                services, "instance-c", "model-faulted"
            )
            assert isinstance(faulting, Failure), faulting
            assert faulting.failure().kind is RemoteProblemKind.UNAVAILABLE

            with sqlite_transaction(database_path) as connection:
                connection.execute("DROP TRIGGER reject_actor_state_root")

            after_fault = await _patch_default_model(
                services, "instance-d", "model-after-fault"
            )
            assert isinstance(after_fault, Failure), after_fault
            assert after_fault.failure().kind is RemoteProblemKind.UNAVAILABLE

            post_fault_health = await services.health.check(HealthProfile.STARTUP)
            assert _runtime_phase_status(post_fault_health.items) is not HealthStatus.OK


pytestmark = pytest.mark.contract_family("runtime.execution")
