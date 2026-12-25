"""A look at a watched folder reads what an acquisition of each entry reads."""

from __future__ import annotations

import asyncio
import os
from itertools import count
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

import pytest
from helpers.file_watch_authority import (
    file_watch_authority,
    prepared_host_watch_source,
)
from hypothesis import given
from hypothesis import strategies as st
from perdura.abi.execution.context import ExecutionSettings
from perdura.abi.execution.driver_spec import LlmDriverSpec
from perdura.abi.execution.filesystem_identity import FilesystemNamespace
from perdura.abi.execution.process_boundary import SandboxMode
from perdura.abi.execution.sandbox import SandboxFileGrant, SandboxProfile
from perdura.abi.execution.sandbox_policy import (
    AlwaysAllowEntry,
    EscalationKind,
    GrantExtent,
)
from perdura.abi.plugin.endpoint import context_endpoint_id
from perdura.abi.plugin.events import (
    EventSubscription,
    EventSubscriptionOrigin,
    FileEventSource,
    SubscriptionId,
)
from perdura.abi.plugin.permission import (
    FilesystemObjectExtent,
    PermissionDeniedError,
    PermissionLevel,
    PermissionUnavailableError,
)
from perdura.abi.tool.availability import AgentRole
from perdura.infra.runtime.file_watch_authority import (
    AuthorizedFileWatchSource,
    FileWatchObservation,
)
from perdura.kernel.actor.state import LOCAL_INSTANCE_ID
from perdura.kernel.context.events.models import EventState
from perdura.kernel.context.file_permissions import CurrentFilePolicy
from perdura.kernel.context.filesystem import ContextFilesystemRoots
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.context.resolution import ContextLineage, resolve_context
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.models import AttemptOrdinal
from perdura.kernel.run.models import RunInvocation, RunRecord
from perdura.primitive.identities import ContextId, MessageId, OperationId, RunId

_ENTRIES = ("a", "b.txt", "folder", "folder/a", "folder/b.txt", "folder/deep/c")
_PLACES = st.tuples(
    st.sampled_from(("real", "alias")),
    st.sampled_from((".", "watched", *(f"watched/{entry}" for entry in _ENTRIES))),
).map("/".join)
_SOME = st.lists(_PLACES, max_size=2)
_LINKS = st.dictionaries(
    st.sampled_from(("link", "folder/link")), st.sampled_from(("a", "folder", "gone"))
)


class _Runtime:
    def __init__(self, state: ContextState, base: Path) -> None:
        self.state = state
        self.base = base

    async def current(self, context_id: ContextId) -> ContextState:
        return (await self.snapshot(context_id)).current_view()

    async def snapshot(self, context_id: ContextId) -> ContextState:
        del context_id
        return self.state

    def filesystem_roots(
        self, context_id: ContextId, run_id: RunId | None
    ) -> ContextFilesystemRoots:
        del context_id, run_id
        return ContextFilesystemRoots(
            workspace=self.base / "real",
            shared=self.base / "shared",
            workspace_namespace=FilesystemNamespace.HOST,
        )


type _Read = dict[str, FileWatchObservation] | str


async def _comparison(source: AuthorizedFileWatchSource, folder: str) -> _Read:
    try:
        entries = await source.list_directory(folder, limit=100)
    except (PermissionError, PermissionDeniedError, PermissionUnavailableError):
        return "refused"
    return {
        entry.name: FileWatchObservation(**entry.model_dump(exclude={"name"}))
        for entry in entries
    }


async def _census(source: AuthorizedFileWatchSource, folder: str) -> _Read:
    """Every page of a look: a page ends when its time does, not its folder."""
    try:
        page = await source.notification_page(folder, watch_directory=lambda _: None)
        entries = list(page.entries)
        while page.rest is not None:
            page = await source.notification_page_after(page.rest)
            assert page is not None, "The folder was not replaced"
            entries.extend(page.entries)
    except (PermissionError, PermissionDeniedError, PermissionUnavailableError):
        return "refused"
    except OSError:
        return "link"
    return {
        entry.name: FileWatchObservation(**entry.model_dump(exclude={"name"}))
        for entry in entries
    }


def _one_by_one(
    source: AuthorizedFileWatchSource, base: Path, folder: str
) -> tuple[_Read, _Read]:
    """What the comparison and the census read when each entry is acquired."""

    compared: _Read = {}
    census: _Read = {}
    for name in os.listdir(base / "real/watched" / folder):
        child = f"{folder}/{name}" if folder else name
        try:
            observed = source.observe(child)
            if isinstance(compared, dict) and observed is not None:
                compared[name] = observed
        except (PermissionError, PermissionDeniedError, PermissionUnavailableError):
            compared = "refused"
        try:
            observed = source.notification_observe(child)
            if isinstance(census, dict) and observed is not None:
                census[name] = observed
        except (PermissionError, PermissionDeniedError, PermissionUnavailableError):
            continue
        except OSError:
            census = "link"
    return compared, census


@given(
    folder=st.sampled_from(("", "folder")),
    protected=_SOME,
    grants=st.lists(st.tuples(_PLACES, st.sampled_from(GrantExtent)), max_size=2),
    excluded=_SOME,
    scoped=_SOME,
    scoped_grants=_SOME,
    file_grants=_SOME,
    links=_LINKS,
    through_alias=st.booleans(),
)
def test_a_look_at_a_folder_reads_what_each_acquisition_reads(
    folder: str,
    protected: list[str],
    grants: list[tuple[str, GrantExtent]],
    excluded: list[str],
    scoped: list[str],
    scoped_grants: list[str],
    file_grants: list[str],
    links: dict[str, str],
    through_alias: bool,
) -> None:
    with TemporaryDirectory() as temporary:
        base = Path(temporary).resolve()
        watched = base / "real/watched"
        for entry in ("a", "b.txt", "folder/a", "folder/b.txt", "folder/deep/c"):
            (watched / entry).parent.mkdir(parents=True, exist_ok=True)
            (watched / entry).write_text(entry, encoding="utf-8")
        for link, target in links.items():
            (watched / link).symlink_to(watched / target)
        (base / "alias").symlink_to(base / "real")

        def paths(places: list[str]) -> tuple[str, ...]:
            return tuple(os.path.normpath(base / place) for place in places)

        reader = ContextRecord(
            context_id=ContextId("watcher"),
            parent_context_id=None,
            layer=AgentRole.PERSONAL,
            instructions="Watch a folder",
        )
        policy = CurrentFilePolicy(
            instance_id=LOCAL_INSTANCE_ID,
            context_id=reader.context_id,
            goal_epoch=reader.permission_goal_epoch,
            lineage=ContextLineage(
                nodes=(reader,),
                sandbox=SandboxMode.WORKSPACE_WRITE,
                protected_read_roots=paths(protected),
                always_allow=tuple(
                    AlwaysAllowEntry(
                        kind=EscalationKind.READ_PROTECTED,
                        target=os.path.normpath(base / place),
                        extent=extent,
                    )
                    for place, extent in grants
                ),
            ),
            home=base / "home",
        )
        storage = SandboxProfile(
            profile_id="watch",
            file_excluded_roots=paths(excluded),
            file_scoped_roots=paths(scoped),
            file_scoped_grants=paths(scoped_grants),
            file_grants=tuple(
                SandboxFileGrant(
                    path=path,
                    extent=FilesystemObjectExtent.EXACT,
                    level=PermissionLevel.READ,
                )
                for path in paths(file_grants)
            ),
        )
        spelling = base / ("alias" if through_alias else "real") / "watched"
        asyncio.run(_compare(base, spelling, folder, policy, storage))


async def _compare(
    base: Path,
    spelling: Path,
    folder: str,
    policy: CurrentFilePolicy,
    storage: SandboxProfile,
) -> None:
    subscription = EventSubscription(
        subscription_id=SubscriptionId("watch:folder"),
        owner_context_id=policy.context_id,
        registered_by_run_id=None,
        origin=EventSubscriptionOrigin.AGENT,
        filesystem_source=prepared_host_watch_source(spelling),
        source=FileEventSource(directory=str(spelling), paths=("**/*",)),
    )
    events = EventState().register(subscription, MessageId("registered"))
    record = policy.lineage.nodes[-1]
    run = RunRecord(
        responsible_endpoint_id=context_endpoint_id(record.context_id),
        driver=LlmDriverSpec(model_id=None, description="Watch a folder"),
        invocation=RunInvocation(
            context_id=record.context_id,
            run_id=RunId("run"),
            operation_id=OperationId("watch"),
        ),
        configuration=resolve_context(
            ContextLineage(nodes=(record,)),
            defaults=ExecutionSettings(sandbox=SandboxMode.WORKSPACE_WRITE),
        ),
        permission_goal_epoch=record.permission_goal_epoch,
        attempt=AttemptOrdinal(1),
        system_recovery_ceiling=3,
    )
    state = ContextState(record=record, runs=(run,), events=events)
    (base / "instance").mkdir()
    authority = file_watch_authority(_Runtime(state, base), base / "instance")

    async def current_policy(_state: ContextState) -> CurrentFilePolicy:
        return policy

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(authority.configurations, "runtime_file_policy", current_policy)
        patch.setattr(
            authority,
            "profile",
            SimpleNamespace(
                compile_for_owner=lambda **_: SimpleNamespace(profile=storage)
            ),
        )
        async with authority.hold(state, state.events.subscriptions[0]) as source:
            if source is None:
                # The watched folder itself is refused, so nothing is read.
                return
            compared = await _comparison(source, folder)
            census = await _census(source, folder)
            # A page whose time is over after one entry, as on a busy machine.
            patch.setattr(
                "perdura.infra.runtime.file_watch_authority.time",
                SimpleNamespace(monotonic=count().__next__),
            )
            paged = await _census(source, folder)
            each_compared, each_census = _one_by_one(source, base, folder)
            try:
                with source.borrow_directory(folder):
                    pass
            except (PermissionError, PermissionDeniedError, PermissionUnavailableError):
                assert (compared, census, paged) == ("refused",) * 3
            else:
                assert compared == each_compared
                assert census == each_census
                assert paged == each_census
    authority.close_context(record.context_id)
