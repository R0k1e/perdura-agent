"""A notice about a failing source starts nothing for an Agent that is done.

A connection that keeps failing states each failure to its Context. Were each
one a reason to run, an Agent that had answered would make a model request per
failure for as long as the connection stayed broken. An Agent that watches the
source is not done with it: nothing else would tell it that its watch is blind.
"""

from pathlib import Path

import pytest
from helpers.context_definitions import context_message_registry
from helpers.context_store import CONTEXT, ContextStore, open_context_store
from helpers.conversation_rows import (
    AGENT,
    CONVERSATION_ROWS,
    channel_rows,
    code_call,
    endpoint_row,
    im_endpoint,
    post,
    running_code,
)
from helpers.work_rows import queued_inference, work_item
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.filesystem_identity import (
    FilesystemIdentity,
    FilesystemNamespace,
)
from perdura.abi.plugin.data_plane import DataPlaneContentRoot
from perdura.abi.plugin.endpoint import im_session_endpoint_id
from perdura.abi.plugin.events import (
    EventSourceValue,
    EventSubscriptionOrigin,
    FileEventSource,
    FilesystemWatchSource,
    MessageEventSource,
    SubscriptionId,
)
from perdura.abi.tool.availability import AgentRole
from perdura.kernel.communication.message_commands import POST_MESSAGE
from perdura.kernel.communication.message_rows import MESSAGE_COMMANDS
from perdura.kernel.context.code_run_state import (
    InferenceAdmission,
    InferenceLifecycle,
    InferencePhase,
)
from perdura.kernel.context.events.models import (
    EventSubscriptionRecord,
    HeldSubscription,
    SubscriptionHoldReason,
)
from perdura.kernel.context.events.source_failure import (
    RECORD_SOURCE_FAILURE,
    RecordSourceFailure,
    SourceHandling,
    SourceIdentity,
    SourceKind,
)
from perdura.kernel.context.events.subscription_rows import SUBSCRIPTION_COMMANDS
from perdura.kernel.context.rows import INPUT
from perdura.kernel.execution.models import ErrorCategory
from perdura.kernel.inbox.next_inference import next_inference
from perdura.kernel.inbox.wake_rows import entry_wakes
from perdura.kernel.run.failure import RunFailure
from perdura.primitive.identities import ChannelId, ContextId, MessageId, OccurredAt
from pydantic import BaseModel

_NOTICE = MessageId("telegram-notice")
_DEFINITIONS = context_message_registry()
_CONNECTION = SourceIdentity(kind=SourceKind.IM, platform="telegram", name="main")
_OTHER_CONNECTION = _CONNECTION.model_copy(update={"name": "second"})
_FILES = SourceIdentity(kind=SourceKind.FILE_EVENTS)
_CHAT = im_session_endpoint_id("telegram", "main", "room")
_ROOM = ChannelId("room")
_WORK = FilesystemIdentity(
    instance_id="instance",
    namespace=FilesystemNamespace.HOST,
    owner_context_id=None,
    path="/work",
)


def _ended(phase: InferencePhase, name: str = "turn", **fields: object):
    return queued_inference(
        name,
        lifecycle=InferenceLifecycle(
            phase=phase,
            terminal_message_id=MessageId(f"{name}-ended"),
            settled_at=OccurredAt(5.0),
            failure=RunFailure(
                category=ErrorCategory.EXECUTION_FAILED,
                developer=DeveloperDiagnostic(summary="No answer."),
                exit_code=1,
                agent_sentence="The model did not answer.",
            )
            if phase is InferencePhase.FAILED
            else None,
        ),
        **fields,
    )


async def _agent(
    tmp_path: Path, *rows: BaseModel, layer: AgentRole = AgentRole.WORKSPACE
) -> ContextStore:
    store = await open_context_store(tmp_path / "domain.db", *CONVERSATION_ROWS, *rows)
    await store.step(lambda tx: tx.put(tx.context.model_copy(update={"layer": layer})))
    return store


async def _notified(
    store: ContextStore,
    handling: SourceHandling = SourceHandling.UNAVAILABLE,
    source: SourceIdentity = _CONNECTION,
) -> None:
    await store.run(
        SUBSCRIPTION_COMMANDS,
        RECORD_SOURCE_FAILURE,
        RecordSourceFailure(
            owner_context_id=CONTEXT,
            source=source,
            handling=handling,
            item="photo" if handling is SourceHandling.ITEM_REFUSED else "",
            reason="" if handling is SourceHandling.RESTORED else "the stream failed",
            message_id=_NOTICE,
            occurred_at=OccurredAt(7.0),
        ),
        command_id="notice",
    )


async def _wakes(store: ContextStore, name: str = _NOTICE) -> bool:
    def question(rows) -> bool:
        entry = rows.get(INPUT, name)
        assert entry is not None
        assert not entry.claimed
        return entry_wakes(rows, entry, _DEFINITIONS)

    return await store.read(question)


def _subscribes(
    source: EventSourceValue, *, hold: SubscriptionHoldReason | None = None, **fields
) -> EventSubscriptionRecord:
    return EventSubscriptionRecord(
        subscription=HeldSubscription(
            subscription_id=SubscriptionId("watch"),
            owner_context_id=fields.pop("owner", CONTEXT),
            origin=fields.pop("origin", EventSubscriptionOrigin.AGENT),
            source=source,
            filesystem_source=FilesystemWatchSource(
                identity=_WORK, requested_identity=_WORK, aliases=()
            )
            if isinstance(source, FileEventSource)
            else None,
        ),
        registered_message_id=MessageId("watch:registered"),
        registered_at=OccurredAt(1.0),
        hold=hold,
        **fields,
    )


_FILE_WATCH = FileEventSource(
    root=DataPlaneContentRoot.RUN_WORKDIR, directory="/work", paths=("*.txt",)
)


async def _watching(tmp_path: Path, *rows: BaseModel) -> ContextStore:
    return await _agent(
        tmp_path,
        _ended(InferencePhase.SUCCEEDED),
        endpoint_row(im_endpoint(_CHAT, "telegram", "main", "room")),
        *channel_rows(_ROOM, AGENT, _CHAT),
        *rows,
    )


@pytest.mark.parametrize(
    ("watched", "source"),
    [
        (_FILE_WATCH, _FILES),
        (MessageEventSource(channel=str(_ROOM)), _CONNECTION),
        (MessageEventSource(sender=str(_CHAT)), _CONNECTION),
    ],
    ids=["files", "channel", "sender"],
)
async def test_an_agent_that_watches_the_source_is_told_it_went_and_came_back(
    tmp_path: Path, watched: EventSourceValue, source: SourceIdentity
) -> None:
    for handling, wakes in (
        (SourceHandling.UNAVAILABLE, True),
        (SourceHandling.RESTORED, True),
        (SourceHandling.ITEM_REFUSED, False),
    ):
        (tmp_path / handling).mkdir()
        store = await _watching(tmp_path / handling, _subscribes(watched))
        await _notified(store, handling, source)

        assert await _wakes(store) is wakes
        await store.log.close()


@pytest.mark.parametrize(
    ("subscription", "source"),
    [
        (_subscribes(_FILE_WATCH, cancelled=True), _FILES),
        (_subscribes(_FILE_WATCH, hold=SubscriptionHoldReason.OUTCOME_UNKNOWN), _FILES),
        (_subscribes(_FILE_WATCH, owner=ContextId("another")), _FILES),
        (_subscribes(_FILE_WATCH, origin=EventSubscriptionOrigin.RUNTIME), _FILES),
        (_subscribes(_FILE_WATCH), _CONNECTION),
        (_subscribes(MessageEventSource(channel=str(_ROOM))), _FILES),
        (_subscribes(MessageEventSource(channel=str(_ROOM))), _OTHER_CONNECTION),
        (_subscribes(MessageEventSource(channel="elsewhere")), _CONNECTION),
    ],
    ids=[
        "cancelled",
        "paused",
        "another-context",
        "not-the-agents",
        "files-not-a-connection",
        "messages-not-files",
        "another-connection",
        "another-channel",
    ],
)
async def test_a_subscription_that_waits_for_something_else_wakes_nobody(
    tmp_path: Path, subscription: EventSubscriptionRecord, source: SourceIdentity
) -> None:
    store = await _watching(tmp_path, subscription)
    await _notified(store, source=source)

    assert not await _wakes(store)
    await store.log.close()


@pytest.mark.parametrize("handling", list(SourceHandling))
@pytest.mark.parametrize("phase", [InferencePhase.SUCCEEDED, InferencePhase.FAILED])
async def test_a_notice_waits_for_the_next_input_once_the_work_has_ended(
    tmp_path: Path, handling: SourceHandling, phase: InferencePhase
) -> None:
    """It makes no difference whether the notice came before or after the end."""

    for name, before in (("before", True), ("after", False)):
        (tmp_path / name).mkdir()
        store = await _agent(tmp_path / name, queued_inference("turn"))
        if before:
            await _notified(store, handling)
            assert await _wakes(store)
        await store.step(lambda tx: tx.put(_ended(phase)))
        if not before:
            await _notified(store, handling)

        # It stays unread, and nothing starts for it.
        assert not await _wakes(store)

        await store.run(
            MESSAGE_COMMANDS, POST_MESSAGE, post("hello"), command_id="hello"
        )
        assert await _wakes(store, "hello")
        # The Inference that answers the message reads the notice beside it.
        due = await store.read(lambda rows: next_inference(rows, _DEFINITIONS))
        assert due is not None
        assert due.message is not None
        assert due.claimed == (_NOTICE,)
        await store.log.close()


@pytest.mark.parametrize("handling", list(SourceHandling))
@pytest.mark.parametrize(
    "open_work",
    [
        (code_call("wait", "handle.wait", {}),),
        running_code("job"),
        (work_item("task"),),
    ],
    ids=["call", "code", "work-item"],
)
async def test_a_notice_wakes_an_agent_that_still_waits(
    tmp_path: Path, handling: SourceHandling, open_work: tuple[BaseModel, ...]
) -> None:
    store = await _agent(tmp_path, _ended(InferencePhase.SUCCEEDED), *open_work)
    await _notified(store, handling)

    assert await _wakes(store)
    await store.log.close()


@pytest.mark.parametrize(
    ("layer", "inferences"),
    [
        (AgentRole.PERSONAL, (_ended(InferencePhase.SUCCEEDED),)),
        (AgentRole.WORKSPACE, ()),
        (AgentRole.CHILD, (_ended(InferencePhase.CANCELLED),)),
    ],
    ids=["personal", "not-begun", "cancelled"],
)
async def test_a_notice_wakes_an_agent_that_is_not_done(
    tmp_path: Path, layer: AgentRole, inferences: tuple[InferenceAdmission, ...]
) -> None:
    store = await _agent(tmp_path, *inferences, layer=layer)
    await _notified(store)

    assert await _wakes(store)
    await store.log.close()


async def test_maintenance_after_the_last_turn_reopens_nothing(tmp_path: Path) -> None:
    store = await _agent(
        tmp_path,
        _ended(InferencePhase.SUCCEEDED),
        _ended(InferencePhase.SUCCEEDED, "tidy", maintenance=True),
    )
    await _notified(store)

    assert not await _wakes(store)
    await store.log.close()
