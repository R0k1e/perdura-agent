"""Recovered watches retain Host publication boundaries under broad grants."""

from pathlib import Path

import anyio
import pytest
from helpers.file_watch_authority import (
    file_watch_authority,
    prepared_host_watch_source,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.execution.context import ExecutionSettings
from perdura.abi.execution.driver_spec import LlmDriverSpec
from perdura.abi.execution.filesystem_identity import FilesystemNamespace
from perdura.abi.execution.process_boundary import SandboxMode
from perdura.abi.plugin.data_plane import DataPlaneContentRoot
from perdura.abi.plugin.endpoint import context_endpoint_id
from perdura.abi.plugin.events import (
    EventSubscription,
    EventSubscriptionOrigin,
    FileEventSource,
    SubscriptionId,
)
from perdura.abi.plugin.permission import (
    AllPermissionObjects,
    FilesystemObjectExtent,
    FilesystemPermissionObject,
    ObjectPermissionRule,
    PermissionConfiguration,
    PermissionLevel,
    PermissionRuleLifetime,
    PermissionRuleProvenance,
)
from perdura.abi.tool.availability import AgentRole
from perdura.infra.config.paths import instance_secrets_dir
from perdura.kernel.actor.state import LOCAL_INSTANCE_ID
from perdura.kernel.context.events.models import EventState
from perdura.kernel.context.filesystem import ContextFilesystemRoots
from perdura.kernel.context.models import ContextDeclarations, ContextRecord
from perdura.kernel.context.resolution import (
    ContextLineage,
    ResolvedContext,
    resolve_context,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.models import AttemptOrdinal
from perdura.kernel.run.models import RunInvocation, RunRecord
from perdura.primitive.identities import ContextId, MessageId, OperationId, RunId

_OWNER = ContextId("watch-storage")
_RUN = RunId("watch-run")


class _Runtime:
    def __init__(self, state: ContextState, workspace: Path):
        self.state = state
        self.workspace = workspace
        self.shared = workspace.parent / "shared"
        self.shared.mkdir()

    async def current(self, context_id: ContextId) -> ContextState:
        return (await self.snapshot(context_id)).current_view()

    async def snapshot(self, context_id: ContextId) -> ContextState:
        assert context_id == _OWNER
        return self.state

    def filesystem_roots(
        self, context_id: ContextId, run_id: RunId | None
    ) -> ContextFilesystemRoots:
        assert context_id == _OWNER
        return ContextFilesystemRoots(
            workspace=self.workspace,
            shared=self.shared,
            workspace_namespace=FilesystemNamespace.HOST,
            workspace_owner_context_id=None,
        )


@pytest.mark.anyio
async def test_all_rw_watch_keeps_private_metadata_out_and_published_siblings_visible(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    instance = tmp_path / "instance"
    secret = instance_secrets_dir(instance)
    secret.mkdir(parents=True)
    (secret / "secret.txt").write_text("private credential")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "public.txt").write_text("published content")
    rule = ObjectPermissionRule(
        id="operator-all",
        object=AllPermissionObjects(instance_id=LOCAL_INSTANCE_ID),
        level=PermissionLevel.READ_WRITE,
        lifetime=PermissionRuleLifetime.CONTINUING,
        owner_context_id=_OWNER,
        provenance=PermissionRuleProvenance.OPERATOR_EDIT,
    )
    record = ContextRecord(
        context_id=_OWNER,
        parent_context_id=None,
        layer=AgentRole.PERSONAL,
        instructions="Watch published files",
        declarations=ContextDeclarations(
            permissions=PermissionConfiguration(rules=(rule,))
        ),
    )
    run = RunRecord(
        responsible_endpoint_id=context_endpoint_id(_OWNER),
        driver=LlmDriverSpec(model_id=None, description="Watch storage"),
        invocation=RunInvocation(
            context_id=_OWNER, run_id=_RUN, operation_id=OperationId("watch")
        ),
        configuration=resolve_context(
            ContextLineage(nodes=(record,)),
            defaults=ExecutionSettings(sandbox=SandboxMode.WORKSPACE_WRITE),
        ),
        permission_goal_epoch=record.permission_goal_epoch,
        attempt=AttemptOrdinal(1),
        system_recovery_ceiling=3,
    )
    subscription = EventSubscription(
        subscription_id=SubscriptionId("watch:ancestor"),
        owner_context_id=_OWNER,
        registered_by_run_id=_RUN,
        origin=EventSubscriptionOrigin.AGENT,
        filesystem_source=prepared_host_watch_source(tmp_path),
        source=FileEventSource(
            directory=str(tmp_path), paths=("**/*",), recursive=True
        ),
    )
    events = EventState().register(subscription, MessageId("registered"))
    state = ContextState(record=record, runs=(run,), events=events)
    runtime = _Runtime(state, workspace)
    authority = file_watch_authority(runtime, instance)
    try:
        registered = state.events.get(subscription.subscription_id)
        assert registered is not None
        # No process/old resource exists: this exercises real source recovery.
        async with authority.hold(state, registered) as source:
            assert source is not None
            private_relative = str(secret.relative_to(tmp_path) / "secret.txt")
            with pytest.raises(PermissionError):
                source.observe(private_relative)
            with pytest.raises(PermissionError):
                source.list_directory(str(secret.relative_to(tmp_path)), limit=10)
            with pytest.raises(PermissionError):
                source.notification_observe(private_relative)
            assert source.observe("workspace/public.txt") is not None
            frontier = source.notification_page(
                "", watch_directory=lambda _: None, limit=None
            ).entries
            assert "instance" not in {entry.name for entry in frontier}
            assert "workspace" in {entry.name for entry in frontier}
            visible = source.notification_page(
                "workspace", watch_directory=lambda _: None, limit=None
            ).entries
            assert {entry.name for entry in visible} == {"public.txt"}
            inbox = workspace / "inbox"
            inbox.mkdir()
            (inbox / "first.txt").write_text("first publication")
            assert {
                entry.name
                for entry in source.list_directory("workspace/inbox", limit=10)
            } == {"first.txt"}
            (inbox / "first.txt").unlink()
            inbox.rmdir()
            inbox.mkdir()
            (inbox / "second.txt").write_text("replacement publication")
            assert {
                entry.name
                for entry in source.list_directory("workspace/inbox", limit=10)
            } == {"second.txt"}

        # A fresh observer owns no prepared view. Cancel the watch during
        # preparation; the original record must not authorize a later read.
        authority.close_context(_OWNER)
        authority = file_watch_authority(runtime, instance)
        entered, release = anyio.Event(), anyio.Event()
        prepare = authority.configurations.prepare_configuration

        async def delayed_preparation(configuration: ResolvedContext) -> None:
            assert not authority.coordinator.held_by_current_task()
            entered.set()
            await release.wait()
            await prepare(configuration)

        async def observe_cancelled_watch() -> None:
            async with authority.hold(state, registered) as source:
                assert source is None

        monkeypatch.setattr(
            authority.configurations, "prepare_configuration", delayed_preparation
        )
        async with anyio.create_task_group() as tasks:
            tasks.start_soon(observe_cancelled_watch)
            try:
                with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    await entered.wait()
                    async with authority.coordinator.hold():
                        runtime.state = state.model_copy(
                            update={
                                "events": events.cancel(
                                    frozenset({subscription.subscription_id})
                                )
                            }
                        )
            finally:
                release.set()
    finally:
        authority.close_context(_OWNER)


@pytest.mark.anyio
async def test_a_stored_none_keeps_the_workdir_and_a_new_root_rebinds(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    record = ContextRecord(
        context_id=_OWNER,
        parent_context_id=None,
        layer=AgentRole.PERSONAL,
        instructions="Observe",
    )
    run = RunRecord(
        responsible_endpoint_id=context_endpoint_id(_OWNER),
        driver=LlmDriverSpec(model_id=None, description="Observe runtime roots"),
        invocation=RunInvocation(
            context_id=_OWNER, run_id=_RUN, operation_id=OperationId("observe")
        ),
        configuration=resolve_context(
            ContextLineage(nodes=(record,)),
            defaults=ExecutionSettings(sandbox=SandboxMode.WORKSPACE_WRITE),
        ),
        permission_goal_epoch=record.permission_goal_epoch,
        attempt=AttemptOrdinal(1),
        system_recovery_ceiling=3,
    )
    runtime = _Runtime(ContextState(record=record, runs=(run,)), workspace)
    authority = file_watch_authority(runtime, tmp_path / "instance")
    roots = (DataPlaneContentRoot.RUN_WORKDIR, DataPlaneContentRoot.CONTEXT_SHARED)
    try:
        first = await authority.runtime_sources(_OWNER, _RUN, roots)
        assert first[DataPlaneContentRoot.RUN_WORKDIR].identity.path == str(workspace)
        refusal = ObjectPermissionRule(
            id="deny-current-workdir",
            object=FilesystemPermissionObject(
                instance_id=LOCAL_INSTANCE_ID,
                namespace=FilesystemNamespace.HOST,
                owner_context_id=None,
                path=str(workspace),
                extent=FilesystemObjectExtent.DIRECTORY,
            ),
            level=PermissionLevel.NONE,
            lifetime=PermissionRuleLifetime.CONTINUING,
            owner_context_id=_OWNER,
            provenance=PermissionRuleProvenance.OPERATOR_EDIT,
        )
        runtime.state = runtime.state.model_copy(
            update={
                "record": record.model_copy(
                    update={
                        "declarations": ContextDeclarations(
                            permissions=PermissionConfiguration(rules=(refusal,))
                        )
                    }
                )
            }
        )
        denied = await authority.runtime_sources(_OWNER, _RUN, roots)
        assert denied[DataPlaneContentRoot.RUN_WORKDIR].identity.path == str(workspace)
        runtime.state = runtime.state.model_copy(update={"record": record})
        replacement = tmp_path / "replacement"
        replacement.mkdir()
        runtime.workspace = replacement
        rebound = await authority.runtime_sources(_OWNER, _RUN, roots)
        assert rebound[DataPlaneContentRoot.RUN_WORKDIR].identity.path == str(
            replacement
        )
        assert (
            rebound[DataPlaneContentRoot.RUN_WORKDIR].identity
            != first[DataPlaneContentRoot.RUN_WORKDIR].identity
        )
        subscriptions = []
        for name in ("first", "second"):
            directory = replacement / name
            directory.mkdir()
            (directory / "entry.txt").write_text(name)
            subscriptions.append(
                EventSubscription(
                    subscription_id=SubscriptionId(f"watch:{name}"),
                    owner_context_id=_OWNER,
                    registered_by_run_id=_RUN,
                    origin=EventSubscriptionOrigin.AGENT,
                    filesystem_source=prepared_host_watch_source(directory),
                    source=FileEventSource(directory=str(directory), paths=("**/*",)),
                )
            )
        events = EventState()
        for index, subscription in enumerate(subscriptions):
            events = events.register(subscription, MessageId(f"registered:{index}"))
        runtime.state = runtime.state.model_copy(update={"events": events})
        records = tuple(events.subscriptions)
        async with authority.hold_many(runtime.state, records) as held:
            assert set(held) == {item.subscription_id for item in subscriptions}
            for source in held.values():
                assert source.observe("entry.txt") is not None
        denied_record = record.model_copy(
            update={
                "declarations": ContextDeclarations(
                    permissions=PermissionConfiguration(
                        rules=(
                            refusal.model_copy(
                                update={
                                    "object": refusal.object.model_copy(
                                        update={"path": str(replacement / "first")}
                                    )
                                }
                            ),
                        )
                    )
                )
            }
        )
        runtime.state = runtime.state.model_copy(update={"record": denied_record})
        async with authority.hold_many(runtime.state, records) as held:
            assert set(held) == {item.subscription_id for item in subscriptions}
        (replacement / "second").rename(replacement / "old-second")
        (replacement / "second").mkdir()
        (replacement / "second" / "entry.txt").write_text("substituted")
        async with authority.hold_many(runtime.state, records) as held:
            assert subscriptions[1].subscription_id not in held
    finally:
        authority.close_context(_OWNER)
