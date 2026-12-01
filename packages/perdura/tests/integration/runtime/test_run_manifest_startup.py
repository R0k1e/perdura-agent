"""Starting the runtime leaves durable proof of the configuration it ran under."""

from __future__ import annotations

from pathlib import Path

import pytest
from helpers.config_service import (
    TEST_RUNTIME_OPERATION_TIMEOUT_SECONDS,
    build_test_bootstrap_config,
)
from helpers.instance_cache import plugin_package_root_store_for_tests
from perdura.abi.notice.agent_context import TranscriptPresentation
from perdura.app.application_boundary import (
    BoundaryCallContext,
    BoundarySourcePlane,
    BoundaryTraceContext,
)
from perdura.app.config.final_bootstrap import (
    FinalBootstrapConfig,
    FinalRuntimeBootstrapConfig,
)
from perdura.app.message_history import (
    MAX_HISTORY_PAGE_SIZE,
    MessageHistoryApplicationService,
)
from perdura.bootstrap.application_host import DefaultApplicationServicesFactory
from perdura.infra.transport.remote_access.backend_state import (
    build_local_only_backend_server_state,
)
from perdura.kernel.ablation import AblationLevel, AblationPolicy, ResearchSubAblation
from perdura.kernel.config import StepExecutionConfig
from perdura.kernel.instance.run_manifest import (
    PI_CONTEXT_PROJECTION_ID,
    PI_CONTEXT_PROJECTION_REVISION,
    RUN_MANIFEST_RECORDED_NAME,
)
from perdura.primitive.identities import LogPosition, PrincipalId, RequestId
from returns.result import Success

pytestmark = pytest.mark.contract_family("runtime.host")

_MANIFEST_NAME = str(RUN_MANIFEST_RECORDED_NAME)


def _bootstrap_with(policy: AblationPolicy | None = None) -> FinalBootstrapConfig:
    return FinalBootstrapConfig(
        runtime=FinalRuntimeBootstrapConfig(
            step_execution=StepExecutionConfig(
                runtime_operation_timeout_seconds=(
                    TEST_RUNTIME_OPERATION_TIMEOUT_SECONDS
                )
            ),
            ablation=policy or AblationPolicy(),
        ),
    )


async def _recorded_manifests(
    history: MessageHistoryApplicationService,
) -> tuple[dict[str, object], ...]:
    result = await history.instance(
        BoundaryCallContext(
            request_id=RequestId("run-manifest-history"),
            principal_id=PrincipalId("local:operator"),
            capabilities=frozenset(),
            source_plane=BoundarySourcePlane.DASHBOARD,
            trace_context=BoundaryTraceContext(),
        ),
        after=LogPosition(0),
        limit=MAX_HISTORY_PAGE_SIZE,
    )
    assert isinstance(result, Success), result
    page = result.unwrap()
    assert page.next_after_position is None
    return tuple(
        dict(record.data)
        for record in page.records
        if record.message_name == _MANIFEST_NAME
        if isinstance(record.data, dict)
    )


@pytest.mark.anyio
async def test_a_started_runtime_records_the_configuration_it_resolved(
    tmp_path: Path,
) -> None:
    factory = DefaultApplicationServicesFactory(
        plugin_package_roots=plugin_package_root_store_for_tests()
    )

    async with factory.open(
        config=build_test_bootstrap_config(),
        store_root=tmp_path,
        shutdown_deadline=1.0,
        backend_server_state=build_local_only_backend_server_state(),
    ) as services:
        recorded = await _recorded_manifests(services.history)

    (manifest,) = recorded
    switches = AblationPolicy().switch_states()
    assert manifest["level"] == AblationLevel.FULL.value
    assert {name: manifest[name] for name in switches} == switches
    assert manifest["research_reason"] is None
    assert manifest["projection_id"] == PI_CONTEXT_PROJECTION_ID
    assert manifest["projection_revision"] == PI_CONTEXT_PROJECTION_REVISION
    assert manifest["transcript_presentation"] == (
        TranscriptPresentation.STATE_PROJECTING.value
    )
    assert isinstance(manifest["observation_window"], int)
    assert isinstance(manifest["observation_window_ceiling"], int)
    assert manifest["observation_window_ceiling"] >= manifest["observation_window"]
    assert "context_window" in manifest


@pytest.mark.anyio
async def test_each_run_of_one_instance_records_its_own_manifest(
    tmp_path: Path,
) -> None:
    factory = DefaultApplicationServicesFactory(
        plugin_package_roots=plugin_package_root_store_for_tests()
    )
    degraded = _bootstrap_with(AblationPolicy(level=AblationLevel.MINUS_L))

    async with factory.open(
        config=build_test_bootstrap_config(),
        store_root=tmp_path,
        shutdown_deadline=1.0,
        backend_server_state=build_local_only_backend_server_state(),
    ):
        pass
    async with factory.open(
        config=degraded,
        store_root=tmp_path,
        shutdown_deadline=1.0,
        backend_server_state=build_local_only_backend_server_state(),
    ) as second:
        recorded = await _recorded_manifests(second.history)

    assert [entry["level"] for entry in recorded] == [
        AblationLevel.FULL.value,
        AblationLevel.MINUS_L.value,
    ]
    assert [entry["namespace_persistence"] for entry in recorded] == [True, True]
    assert [entry["past_is_retrievable"] for entry in recorded] == [True, False]
    assert [entry["commitment_authority"] for entry in recorded] == [True, True]
    assert [entry["transcript_presentation"] for entry in recorded] == [
        TranscriptPresentation.STATE_PROJECTING.value,
        TranscriptPresentation.STATE_PROJECTING.value,
    ]
    assert [entry["projection_revision"] for entry in recorded] == [
        PI_CONTEXT_PROJECTION_REVISION,
        PI_CONTEXT_PROJECTION_REVISION,
    ]


@pytest.mark.anyio
async def test_a_non_ladder_withdrawal_reaches_the_log_with_its_reason(
    tmp_path: Path,
) -> None:
    factory = DefaultApplicationServicesFactory(
        plugin_package_roots=plugin_package_root_store_for_tests()
    )
    without_guide = _bootstrap_with(
        AblationPolicy(research=ResearchSubAblation(guide=False, reason="appendix A.3"))
    )

    async with factory.open(
        config=without_guide,
        store_root=tmp_path,
        shutdown_deadline=1.0,
        backend_server_state=build_local_only_backend_server_state(),
    ) as services:
        (recorded,) = await _recorded_manifests(services.history)

    assert recorded["guide"] is False
    assert recorded["research_reason"] == "appendix A.3"
    assert recorded["effect_settlement"] is True
    assert recorded["projection_id"] == PI_CONTEXT_PROJECTION_ID
    assert recorded["projection_revision"] == PI_CONTEXT_PROJECTION_REVISION
    assert recorded["transcript_presentation"] == (
        TranscriptPresentation.STATE_PROJECTING.value
    )


@pytest.mark.anyio
async def test_minus_pi_records_the_ordinary_transcript(tmp_path: Path) -> None:
    factory = DefaultApplicationServicesFactory(
        plugin_package_roots=plugin_package_root_store_for_tests()
    )

    async with factory.open(
        config=_bootstrap_with(AblationPolicy(level=AblationLevel.MINUS_PI)),
        store_root=tmp_path,
        shutdown_deadline=1.0,
        backend_server_state=build_local_only_backend_server_state(),
    ) as services:
        (recorded,) = await _recorded_manifests(services.history)

    assert recorded["level"] == AblationLevel.MINUS_PI.value
    assert recorded["context_bounded"] is False
    assert recorded["namespace_persistence"] is True
    assert recorded["past_is_retrievable"] is True
    assert recorded["event_wake"] is True
    assert recorded["projection_id"] == PI_CONTEXT_PROJECTION_ID
    assert recorded["projection_revision"] == PI_CONTEXT_PROJECTION_REVISION
    assert recorded["transcript_presentation"] == (
        TranscriptPresentation.ORDINARY_TRANSCRIPT.value
    )
