"""Recovered watches retain Host publication boundaries under broad grants."""

import os
from pathlib import Path
from threading import Event

import anyio
import pytest
from helpers.file_watch_authority import (
    file_watch_authority,
    prepared_host_watch_source,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.watched_context import open_watched_context
from perdura.abi.execution.filesystem_identity import FilesystemNamespace
from perdura.abi.plugin.access_level import FilesystemObjectExtent
from perdura.abi.plugin.events import (
    EventSubscription,
    EventSubscriptionOrigin,
    FileEventSource,
    SubscriptionId,
)
from perdura.abi.plugin.permission import (
    AllPermissionObjects,
    FilesystemPermissionObject,
    ObjectPermissionRule,
    PermissionLevel,
    PermissionRuleLifetime,
    PermissionRuleProvenance,
)
from perdura.infra.config.paths import instance_secrets_dir
from perdura.kernel.context.resolution import (
    ResolvedContext,
)
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID
from perdura.primitive.identities import ContextId

_OWNER = ContextId("watch-storage")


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
    subscription = EventSubscription(
        subscription_id=SubscriptionId("watch:ancestor"),
        owner_context_id=_OWNER,
        origin=EventSubscriptionOrigin.AGENT,
        filesystem_source=prepared_host_watch_source(tmp_path),
        source=FileEventSource(
            directory=str(tmp_path), paths=("**/*",), recursive=True
        ),
    )
    runtime = await open_watched_context(instance, _OWNER, workspace=workspace)
    await runtime.permits(rule)
    registered = await runtime.watches(subscription)
    state = await runtime.now(_OWNER)
    authority = file_watch_authority(runtime, instance)
    try:
        # No process/old resource exists: this exercises real source recovery.
        async with authority.hold_many(state, (registered,)) as held:
            source = held.get(registered.subscription.subscription_id)
            assert source is not None
            private_relative = str(secret.relative_to(tmp_path) / "secret.txt")
            with pytest.raises(PermissionError):
                source.observe(private_relative)
            with pytest.raises(PermissionError):
                await source.list_directory(str(secret.relative_to(tmp_path)), limit=10)
            with pytest.raises(PermissionError):
                source.notification_observe(private_relative)
            assert source.observe("workspace/public.txt") is not None
            frontier = (
                await source.notification_page("", watch_directory=lambda _: None)
            ).entries
            assert "instance" not in {entry.name for entry in frontier}
            assert "workspace" in {entry.name for entry in frontier}
            visible = (
                await source.notification_page(
                    "workspace", watch_directory=lambda _: None
                )
            ).entries
            assert {entry.name for entry in visible} == {"public.txt"}
            inbox = workspace / "inbox"
            inbox.mkdir()
            (inbox / "first.txt").write_text("first publication")
            assert {
                entry.name
                for entry in await source.list_directory("workspace/inbox", limit=10)
            } == {"first.txt"}
            (inbox / "first.txt").unlink()
            inbox.rmdir()
            inbox.mkdir()
            (inbox / "second.txt").write_text("replacement publication")
            assert {
                entry.name
                for entry in await source.list_directory("workspace/inbox", limit=10)
            } == {"second.txt"}

            # A worker thread reads the folder. The loop runs meanwhile, and a
            # release it makes then closes the source after this observation.
            scandir, may_read = os.scandir, Event()

            def wait_then_list(folder: int) -> object:
                assert may_read.wait(RUNTIME_OBSERVATION_BUDGET_SECONDS)
                return scandir(folder)

            async def release_meanwhile() -> None:
                authority.release(_OWNER, subscription.subscription_id)
                may_read.set()

            monkeypatch.setattr(os, "scandir", wait_then_list)
            async with anyio.create_task_group() as tasks:
                tasks.start_soon(release_meanwhile)
                assert [
                    entry.name
                    for entry in await source.list_directory(
                        "workspace/inbox", limit=10
                    )
                ] == ["second.txt"]
            monkeypatch.setattr(os, "scandir", scandir)
        with pytest.raises(PermissionError):
            source.observe("workspace/public.txt")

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
            async with authority.hold_many(state, (registered,)) as held:
                source = held.get(registered.subscription.subscription_id)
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
                        await runtime.stops_watching(subscription.subscription_id)
            finally:
                release.set()
    finally:
        authority.close_context(_OWNER)
        await runtime.close()


@pytest.mark.anyio
async def test_registered_watch_sources_keep_their_approved_identity(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    runtime = await open_watched_context(
        tmp_path / "instance", _OWNER, workspace=workspace
    )
    authority = file_watch_authority(runtime, tmp_path / "instance")
    try:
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
        replacement = tmp_path / "replacement"
        replacement.mkdir()
        runtime.workspace = replacement
        subscriptions = []
        for name in ("first", "second"):
            directory = replacement / name
            directory.mkdir()
            (directory / "entry.txt").write_text(name)
            subscriptions.append(
                EventSubscription(
                    subscription_id=SubscriptionId(f"watch:{name}"),
                    owner_context_id=_OWNER,
                    origin=EventSubscriptionOrigin.AGENT,
                    filesystem_source=prepared_host_watch_source(directory),
                    source=FileEventSource(directory=str(directory), paths=("**/*",)),
                )
            )
        records = tuple([await runtime.watches(item) for item in subscriptions])
        state = await runtime.now(_OWNER)
        async with authority.hold_many(state, records) as held:
            assert set(held) == {item.subscription_id for item in subscriptions}
            for source in held.values():
                assert source.observe("entry.txt") is not None
        await runtime.permits(
            refusal.model_copy(
                update={
                    "object": refusal.object.model_copy(
                        update={"path": str(replacement / "first")}
                    )
                }
            )
        )
        state = await runtime.now(_OWNER)
        async with authority.hold_many(state, records) as held:
            assert set(held) == {item.subscription_id for item in subscriptions}
        (replacement / "second").rename(replacement / "old-second")
        (replacement / "second").mkdir()
        (replacement / "second" / "entry.txt").write_text("substituted")
        async with authority.hold_many(state, records) as held:
            assert subscriptions[1].subscription_id not in held
    finally:
        authority.close_context(_OWNER)
        await runtime.close()
