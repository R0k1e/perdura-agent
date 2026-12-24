"""Real SQLite owner faults remain local; rejected commands do not quarantine."""

from pathlib import Path

import anyio
import pytest
from helpers.context_execution import responsible_descriptor
from helpers.http_sdk_lane_app import open_lane_host
from helpers.instance_rows import views
from helpers.native_external_runs import NativeExternalRuns, native_external_runs
from helpers.queued_inference import scripted_inference
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.sqlite_transaction import sqlite_transaction
from perdura.abi.execution.context import ExecutionSettings
from perdura.abi.notice.message import (
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.runtime_diagnostics import (
    RuntimeDiagnosticCode,
    RuntimeDiagnosticDraft,
)
from perdura.abi.tool.availability import AgentRole
from perdura.app.application_boundary import (
    BoundaryCallContext,
    BoundarySourcePlane,
    BoundaryTraceContext,
    UnavailableBoundaryError,
    boundary_error_from_exception,
)
from perdura.app.context_actor_access import ContextRuntimeUnavailableError
from perdura.app.context_lifecycle_use_cases import ContextLifecycleUseCases
from perdura.infra.persistence.context.layout import context_store_path
from perdura.infra.persistence.message_log.sqlite import SQLiteMessageLog
from perdura.infra.plugin.message_definition_package import (
    PinnedPluginMessageDefinitionPublicationLoader,
)
from perdura.infra.telemetry.runtime_diagnostics import (
    BindableRuntimeDiagnosticSink,
    RuntimeDiagnosticFileStore,
)
from perdura.kernel.actor.ref import ActorFaultedError
from perdura.kernel.context.models import ContextDeclarations
from perdura.kernel.context.settings_commands import (
    CHANGE_CONTEXT_SETTINGS,
    ChangeContextSettings,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.instance.context_provisioning import ContextProvisioningIntent
from perdura.kernel.instance.settings_models import (
    CHANGE_INSTANCE_SETTINGS_NAME,
    ChangeInstanceSettings,
    InstanceSettingsPatch,
)
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.idempotency import derive_message_id
from perdura.kernel.messaging.message_log import (
    CommandIdReuseDetected,
    MessageLogOperationFailed,
)
from perdura.kernel.operation.deadline import create_local_deadline
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    OperationId,
    RequestId,
    RuntimeComponentId,
)
from returns.result import Failure

pytestmark = [
    pytest.mark.contract_family("runtime.context"),
    pytest.mark.no_dashboard_release_input,
]


async def provision(opened: NativeExternalRuns, owner: ContextId) -> None:
    parent = opened.instance.state.contexts.personal_context_id
    if parent is None:
        raise ValueError("The actual Instance must have its personal Context")
    await opened.provisioning.create(
        ContextProvisioningIntent(
            context_id=owner,
            parent_context_id=parent,
            layer=AgentRole.PERSONAL if parent is None else AgentRole.WORKSPACE,
            operation_id=OperationId(f"provision:{owner}"),
            title=str(owner),
            instructions="Owner isolation",
            initial_declarations=ContextDeclarations(),
            initial_responsible=responsible_descriptor(owner),
            parent_endpoint=responsible_descriptor(parent),
        )
    )


async def settings_command(
    opened: NativeExternalRuns, owner: ContextId, key: str, model: str
) -> Command:
    state = await opened.contexts.snapshot(owner)
    command_id = CommandId(key)
    return Command(
        command_id=command_id,
        name=CHANGE_CONTEXT_SETTINGS,
        data=ChangeContextSettings(
            context_id=owner,
            expected_revision=state.record.revision,
            settings=ExecutionSettings(default_model_id=model),
            message_id=derive_message_id(command_id, 0),
            occurred_at=opened.instance.command_time(),
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("test.owner-fault"),
            ),
        ),
    )


def reject_next_commit(path: Path) -> None:
    with sqlite_transaction(path) as connection:
        connection.execute("""CREATE TRIGGER reject_actor_state_root BEFORE UPDATE ON actor_state_root
            BEGIN SELECT RAISE(ABORT, 'injected owner commit failure'); END""")


@pytest.mark.anyio
@pytest.mark.parametrize("cancel_owner_cleanup", (False, True))
async def test_sqlite_fault_quarantines_only_its_context_and_restart_recovers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    cancel_owner_cleanup: bool,
) -> None:
    owner, sibling = ContextId("fault-source"), ContextId("healthy-sibling")
    cleanup_finished = anyio.Event()
    original_close = SQLiteMessageLog.close

    async def close_with_owner_cancellation(log: SQLiteMessageLog) -> None:
        await original_close(log)
        if cancel_owner_cleanup and str(log.owner_id) == str(owner):
            cleanup_finished.set()
            raise anyio.get_cancelled_exc_class()()

    if cancel_owner_cleanup:
        monkeypatch.setattr(SQLiteMessageLog, "close", close_with_owner_cancellation)
    sibling_committed = False
    async with native_external_runs(tmp_path) as opened:
        await provision(opened, owner)
        await provision(opened, sibling)
        before = await opened.contexts.snapshot(owner)
        command = await settings_command(
            opened, owner, "faulting-write", "never-committed"
        )
        reject_next_commit(context_store_path(tmp_path, owner))
        with pytest.raises(ActorFaultedError):
            await opened.contexts.submit(
                owner, command, deadline=create_local_deadline(5)
            )
        with pytest.raises(ContextRuntimeUnavailableError) as unavailable:
            await opened.contexts.snapshot(owner)
        assert isinstance(unavailable.value.__cause__, MessageLogOperationFailed)
        if cancel_owner_cleanup:
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await cleanup_finished.wait()
            with pytest.raises(ContextRuntimeUnavailableError) as after_cleanup:
                await opened.contexts.snapshot(owner)
            assert after_cleanup.value.__cause__ is unavailable.value.__cause__
        service = ContextLifecycleUseCases(
            opened.bootstrap.runtime, wait_timeout_seconds=1
        )
        outcome = await service.read(
            BoundaryCallContext(
                request_id=RequestId("after-owner-fault"),
                principal_id="local:operator",
                capabilities=frozenset(),
                source_plane=BoundarySourcePlane.DASHBOARD,
                trace_context=BoundaryTraceContext(),
            ),
            owner,
        )
        assert isinstance(outcome, Failure)
        assert isinstance(outcome.failure(), UnavailableBoundaryError)
        sibling_command = await settings_command(
            opened, sibling, "healthy-write", "healthy-model"
        )
        await opened.contexts.submit(
            sibling, sibling_command, deadline=create_local_deadline(5)
        )
        assert (
            await opened.contexts.snapshot(sibling)
        ).record.declarations.settings.default_model_id == "healthy-model"
        sibling_committed = True
        assert opened.instance.control_plane_fault is None
        with sqlite_transaction(context_store_path(tmp_path, owner)) as connection:
            connection.execute("DROP TRIGGER reject_actor_state_root")
    assert sibling_committed
    monkeypatch.setattr(SQLiteMessageLog, "close", original_close)
    async with native_external_runs(tmp_path, recover=True) as reopened:
        assert await reopened.contexts.snapshot(owner) == before
        recovered_command = await settings_command(
            reopened, owner, "recovered-write", "recovered-model"
        )
        await reopened.contexts.submit(
            owner, recovered_command, deadline=create_local_deadline(5)
        )
        assert (
            await reopened.contexts.snapshot(owner)
        ).record.declarations.settings.default_model_id == "recovered-model"
        assert (
            await reopened.contexts.snapshot(sibling)
        ).record.declarations.settings.default_model_id == "healthy-model"


@pytest.mark.anyio
async def test_command_identity_conflict_keeps_the_owner_healthy(
    tmp_path: Path,
) -> None:
    owner = ContextId("rejected-command-owner")
    async with native_external_runs(tmp_path) as opened:
        await provision(opened, owner)
        command = await settings_command(opened, owner, "same-command", "first-model")
        await opened.contexts.submit(owner, command, deadline=create_local_deadline(5))
        changed = command.model_copy(
            update={
                "data": command.data.model_copy(
                    update={
                        "settings": ExecutionSettings(default_model_id="other-model")
                    }
                )
            }
        )
        with pytest.raises(CommandIdReuseDetected):
            await opened.contexts.submit(
                owner, changed, deadline=create_local_deadline(5)
            )
        assert (
            await opened.contexts.snapshot(owner)
        ).record.declarations.settings.default_model_id == "first-model"
        next_command = await settings_command(
            opened, owner, "next-command", "next-model"
        )
        await opened.contexts.submit(
            owner, next_command, deadline=create_local_deadline(5)
        )
        assert (
            await opened.contexts.snapshot(owner)
        ).record.declarations.settings.default_model_id == "next-model"


def instance_settings_command(
    opened: NativeExternalRuns, key: str, model: str
) -> Command:
    command_id = CommandId(key)
    return Command(
        command_id=command_id,
        name=CHANGE_INSTANCE_SETTINGS_NAME,
        data=ChangeInstanceSettings(
            patch=InstanceSettingsPatch(default_model_id=model),
            message_id=derive_message_id(command_id, 0),
            occurred_at=opened.instance.command_time(),
            caused_by=None,
        ),
    )


@pytest.mark.anyio
async def test_instance_fault_is_stable_while_contexts_keep_serving(
    tmp_path: Path,
) -> None:
    owner = ContextId("survives-instance-fault")
    async with native_external_runs(tmp_path) as opened:
        await provision(opened, owner)
        baseline = instance_settings_command(opened, "instance-baseline", "first-model")
        await opened.instance.submit_instance(baseline)
        changed = instance_settings_command(opened, "instance-baseline", "other-model")
        with pytest.raises(CommandIdReuseDetected):
            await opened.instance.submit_instance(changed)
        assert opened.instance.control_plane_fault is None
        await opened.instance.submit_instance(
            instance_settings_command(opened, "instance-next", "last-model")
        )
        before = opened.instance.state
        reject_next_commit(tmp_path / "instance.db")
        with pytest.raises(MessageLogOperationFailed):
            await opened.instance.submit_instance(
                instance_settings_command(opened, "instance-fault", "not-committed")
            )
        cause = opened.instance.control_plane_fault
        assert isinstance(cause, MessageLogOperationFailed)
        assert isinstance(
            boundary_error_from_exception(cause), UnavailableBoundaryError
        )
        assert opened.instance.state == before
        with sqlite_transaction(tmp_path / "instance.db") as connection:
            connection.execute("DROP TRIGGER reject_actor_state_root")
        with pytest.raises(ActorFaultedError) as later:
            await opened.instance.submit_instance(
                instance_settings_command(opened, "instance-after-fault", "not-retried")
            )
        assert isinstance(
            boundary_error_from_exception(later.value), UnavailableBoundaryError
        )
        assert opened.instance.control_plane_fault is cause
        context_command = await settings_command(
            opened, owner, "context-after-instance-fault", "context-model"
        )
        await opened.contexts.submit(
            owner, context_command, deadline=create_local_deadline(5)
        )
        assert (
            await opened.contexts.snapshot(owner)
        ).record.declarations.settings.default_model_id == "context-model"
    async with native_external_runs(tmp_path, recover=True) as reopened:
        assert reopened.instance.control_plane_fault is None
        assert views(reopened.instance.state) == views(before)
        await reopened.instance.submit_instance(
            instance_settings_command(
                reopened, "instance-after-restart", "recovered-instance-model"
            )
        )
        assert (
            reopened.instance.state.settings.default_model_id
            == "recovered-instance-model"
        )
        assert (
            await reopened.contexts.snapshot(owner)
        ).record.declarations.settings.default_model_id == "context-model"


@pytest.mark.anyio
async def test_ambient_lifetime_cancellation_still_closes_native_owners(
    tmp_path: Path,
) -> None:
    owner = ContextId("ambient-cancellation-owner")
    continued_after_cancellation = False
    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        with anyio.CancelScope() as lifetime:
            async with native_external_runs(tmp_path) as opened:
                await provision(opened, owner)
                before = await opened.contexts.snapshot(owner)
                lifetime.cancel()
                await anyio.sleep_forever()
                continued_after_cancellation = True
        assert lifetime.cancelled_caught
    assert not continued_after_cancellation
    async with native_external_runs(tmp_path, recover=True) as reopened:
        assert await reopened.contexts.snapshot(owner) == before
        command = await settings_command(
            reopened, owner, "after-ambient-cancellation", "recovered"
        )
        await reopened.contexts.submit(
            owner, command, deadline=create_local_deadline(5)
        )
        assert (
            await reopened.contexts.snapshot(owner)
        ).record.declarations.settings.default_model_id == "recovered"


@pytest.mark.anyio
async def test_owner_local_startup_cancellation_does_not_cancel_siblings(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner, sibling = ContextId("cancelled-opening"), ContextId("startup-sibling")
    diagnostics: list[RuntimeDiagnosticDraft] = []
    original_publish = RuntimeDiagnosticFileStore.publish

    def capture(sink, diagnostic):
        diagnostics.append(diagnostic)
        original_publish(sink, diagnostic)

    monkeypatch.setattr(RuntimeDiagnosticFileStore, "publish", capture)
    original_load = PinnedPluginMessageDefinitionPublicationLoader.load_current

    async def cancel_owner_opening(loader, state):
        if isinstance(state, ContextState) and state.record.context_id == owner:
            raise anyio.get_cancelled_exc_class()()
        return await original_load(loader, state)

    monkeypatch.setattr(
        PinnedPluginMessageDefinitionPublicationLoader,
        "load_current",
        cancel_owner_opening,
    )
    sibling_committed = False
    async with native_external_runs(tmp_path) as opened:
        with pytest.raises(ContextRuntimeUnavailableError):
            await provision(opened, owner)
        owner_failures = [
            record
            for record in diagnostics
            if record.context_id == owner
            and record.code is RuntimeDiagnosticCode.CONTEXT_OWNER_FAILED
        ]
        assert len(owner_failures) == 1
        assert owner_failures[0].cause_type == anyio.get_cancelled_exc_class().__name__
        await provision(opened, sibling)
        command = await settings_command(
            opened, sibling, "after-opening-failure", "healthy"
        )
        await opened.contexts.submit(
            sibling, command, deadline=create_local_deadline(5)
        )
        sibling_committed = True
        retained = next(
            entry.intent
            for entry in opened.instance.state.contexts.entries
            if entry.intent.context_id == owner
        )
    assert sibling_committed
    monkeypatch.setattr(
        PinnedPluginMessageDefinitionPublicationLoader, "load_current", original_load
    )
    async with native_external_runs(tmp_path, recover=True) as reopened:
        ready = await reopened.provisioning.create(retained)
        assert ready.intent == retained
        assert (await reopened.contexts.snapshot(owner)).record.context_id == owner
        assert (
            await reopened.contexts.snapshot(sibling)
        ).record.declarations.settings.default_model_id == "healthy"


@pytest.mark.anyio
async def test_http_owner_fault_retains_diagnostic_and_requires_new_lifetime(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    diagnostics: list[RuntimeDiagnosticDraft] = []
    original_publish = BindableRuntimeDiagnosticSink.publish

    def capture(sink, diagnostic):
        diagnostics.append(diagnostic)
        original_publish(sink, diagnostic)

    monkeypatch.setattr(BindableRuntimeDiagnosticSink, "publish", capture)
    async with scripted_inference(tmp_path, monkeypatch, ()):
        async with open_lane_host(tmp_path) as host:
            created = await host.http.post(
                "/ui-api/v1/contexts",
                json={"name": "Faulted writer"},
                headers={"Idempotency-Key": "fault-owner"},
            )
            assert created.status_code == 200, created.text
            owner = ContextId(created.json()["context_id"])
            path = f"/ui-api/v1/contexts/{owner}"
            before = await host.http.get(path)
            assert before.status_code == 200, before.text
            reject_next_commit(context_store_path(tmp_path, owner))
            failed = await host.http.patch(
                path,
                json={
                    "expected_revision": before.json()["revision"],
                    "title": "Uncommitted",
                },
                headers={"Idempotency-Key": "fault-write"},
            )
            assert failed.status_code == 503, failed.text
            unavailable = await host.http.get(
                path, headers={"X-Request-ID": "owner-unavailable"}
            )
            assert unavailable.status_code == 503, unavailable.text
            assert unavailable.headers["X-Request-ID"] == "owner-unavailable"
            owner_faults = [
                record
                for record in diagnostics
                if record.context_id == owner
                and record.code is RuntimeDiagnosticCode.CONTEXT_OWNER_FAILED
            ]
            assert len(owner_faults) == 1
            assert owner_faults[0].cause_type == "MessageLogOperationFailed"
            for query in ({}, {"context_id": str(owner)}):
                attention = await host.http.get(
                    "/ui-api/v1/diagnostics/attention", params=query
                )
                assert attention.status_code == 200, attention.text
                groups = [
                    group
                    for group in attention.json()
                    if group["subject"]
                    == RuntimeDiagnosticCode.CONTEXT_OWNER_FAILED.value
                ]
                assert len(groups) == 1
                assert groups[0]["context_id"] == owner
                assert groups[0]["inference_id"] is None
            sibling = await host.http.get("/ui-api/v1/personal-context")
            assert sibling.status_code == 200, sibling.text
            with sqlite_transaction(context_store_path(tmp_path, owner)) as connection:
                connection.execute("DROP TRIGGER reject_actor_state_root")
            still_unavailable = await host.http.get(path)
            assert still_unavailable.status_code == 503, still_unavailable.text
            personal = sibling.json()["context_id"]
            scheduling = await host.http.get(f"/api/v1/contexts/{personal}/state")
            assert scheduling.status_code == 200, scheduling.text
            assert scheduling.json()["context_id"] == personal
            assert (
                len(
                    [
                        record
                        for record in diagnostics
                        if record.context_id == owner
                        and record.code is RuntimeDiagnosticCode.CONTEXT_OWNER_FAILED
                    ]
                )
                == 1
            )
        async with open_lane_host(tmp_path) as reopened:
            recovered = await reopened.http.get(path)
            assert recovered.status_code == 200, recovered.text
            assert recovered.json()["title"] == before.json()["title"]
            retained = await reopened.http.get(
                "/ui-api/v1/diagnostics/attention", params={"context_id": str(owner)}
            )
            assert retained.status_code == 200, retained.text
            owner_failures = [
                group
                for group in retained.json()
                if group["subject"] == RuntimeDiagnosticCode.CONTEXT_OWNER_FAILED.value
            ]
            assert len(owner_failures) == 1
            assert owner_failures[0]["context_id"] == owner
            assert owner_failures[0]["occurrence_count"] == 1
