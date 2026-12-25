"""A WorkItem ends once, delivers its files as versions, and tells who waits."""

from pathlib import Path

import pytest
from helpers.context_store import CONTEXT, ContextStore, open_context_store
from helpers.conversation_rows import (
    AGENT,
    CONVERSATION,
    CONVERSATION_ROWS,
    PERSON,
    code_call,
    post,
)
from helpers.row_commands import commit, refuse
from helpers.work_rows import (
    completes,
    delivered,
    held_item,
    resource,
    subscribes,
    work_item,
)
from perdura.abi.execution.run_owned_operations import WorkCancellationOutcome
from perdura.abi.execution.syscall import OperationOutcome, OperationPhase
from perdura.abi.plugin.events import EventFunctionAction
from perdura.abi.plugin.interaction_intent import InteractionIntent
from perdura.abi.plugin.interaction_protocol import (
    CollectSecretRequest,
    CollectSecretResponse,
    ConfirmationRequest,
    ConfirmationResponse,
    SecretField,
    SecretReferenceAnswer,
)
from perdura.abi.plugin.ownership import OwnerScopeKind
from perdura.kernel.communication.message_rows import write_post
from perdura.kernel.communication.models import (
    InteractionRequestContent,
    InteractionResponseContent,
    MessageContentKind,
)
from perdura.kernel.context.change import derive_context_changed_message_id
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.context_sections import (
    ContextEntry,
    ContextSegment,
    StoredContextEntry,
)
from perdura.kernel.context.rows import (
    INPUT,
    PENDING_FIRING,
    RESULT_PUBLICATION,
    RESULT_VERSION,
    SUBSCRIPTION,
    ContextTransaction,
)
from perdura.kernel.context.section_rows import sections_head
from perdura.kernel.context.work import item_rows
from perdura.kernel.context.work.commands import (
    CANCEL_WORK,
    COMPLETE_WORK,
    CREATE_WORK,
    START_WORK,
    UPDATE_WORK,
)
from perdura.kernel.context.work.item_rows import WORK_COMMANDS, require_item
from perdura.kernel.context.work.models import (
    CancelWorkItem,
    CompleteWorkItem,
    CreateWorkItem,
    StartWorkItem,
    UpdateWorkItem,
)
from perdura.kernel.context.work.origin import WorkItemOrigin
from perdura.kernel.context.work.projection import (
    work_item_handle_data,
    work_terminal_data,
)
from perdura.kernel.context.work.records import (
    WORK_CANCELLATION_NOTE_CHARS,
    WorkCancellationReason,
    WorkDelegation,
    WorkPhase,
    WorkReturn,
    WorkWait,
    WorkWaitKind,
)
from perdura.kernel.context.work.state import WorkRefusal, WorkTransitionError
from perdura.kernel.context.work.terminal import WorkTerminal
from perdura.kernel.context.work.wait_rows import end_waits, wait_ended, wait_for
from perdura.kernel.messaging.row_commands import row_command
from perdura.primitive.identities import (
    ContextId,
    LogPosition,
    MessageId,
    OccurredAt,
    WorkItemId,
)


def _creates(
    name: str, message: str, *refs: str, context: ContextId = CONTEXT
) -> CreateWorkItem:
    return CreateWorkItem(
        work_item_id=WorkItemId(name),
        context_id=context,
        goal=f"Do {name}",
        initial_refs=tuple(MessageId(ref) for ref in refs),
        origin=WorkItemOrigin.AGENT,
        message_id=MessageId(message),
        occurred_at=OccurredAt(2.0),
    )


def _updates(name: str, message: str, **fields: object) -> UpdateWorkItem:
    return UpdateWorkItem.model_validate(
        {
            "work_item_id": WorkItemId(name),
            "message_id": MessageId(message),
            "occurred_at": OccurredAt(3.0),
            **fields,
        }
    )


def _cancels(name: str, message: str, **fields: object) -> CancelWorkItem:
    return CancelWorkItem.model_validate(
        {
            "work_item_id": WorkItemId(name),
            "reason": WorkCancellationReason.REQUESTED,
            "message_id": MessageId(message),
            "occurred_at": OccurredAt(3.0),
            **fields,
        }
    )


def _reopens(name: str, message: str) -> StartWorkItem:
    return StartWorkItem(
        work_item_id=WorkItemId(name),
        message_id=MessageId(message),
        occurred_at=OccurredAt(4.0),
    )


async def test_an_item_is_created_once_and_cites_the_message_it_came_from(
    tmp_path: Path,
) -> None:
    store = await open_context_store(tmp_path / "domain.db", *CONVERSATION_ROWS)
    await store.step(lambda tx: write_post(tx, post("asked")))

    facts = await commit(
        store,
        WORK_COMMANDS,
        CREATE_WORK,
        _creates("plan", "created", "asked"),
        command_id="create",
    )

    assert facts == ("work.created",)
    item = await held_item(store, "plan")
    assert (item.phase, item.refs[0].channel_id) == (WorkPhase.ACTIVE, CONVERSATION)
    for data, error, match in (
        (_creates("plan", "again"), WorkTransitionError, "already exists"),
        (_creates("two", "two", "a", "a"), WorkTransitionError, "unique MessageIds"),
        (
            _creates("other", "other", context=ContextId("context-2")),
            ContextCommandRefused,
            "another Context",
        ),
    ):
        await refuse(store, WORK_COMMANDS, CREATE_WORK, data, error=error, match=match)
    await store.log.close()


async def test_an_item_keeps_when_it_was_created_changed_and_ended(
    tmp_path: Path,
) -> None:
    store = await open_context_store(tmp_path / "domain.db")
    steps = (
        (CREATE_WORK, _creates("plan", "created"), 2.0),
        (UPDATE_WORK, _updates("plan", "updated", progress="Half"), 3.0),
        (COMPLETE_WORK, completes("plan", "ended", at=5.0), 5.0),
        (START_WORK, _reopens("plan", "again"), 4.0),
    )
    positions: list[LogPosition] = []
    for command, data, at in steps:
        await store.run(WORK_COMMANDS, command, data, command_id=data.message_id)
        stored = await store.log.get(data.message_id)
        assert stored is not None
        positions.append(stored[0])
        clock = (await held_item(store, "plan")).clock
        assert (clock.updated_at, clock.position) == (at, positions[-1])

    clock = (await held_item(store, "plan")).clock
    # An update is no event of its own, and a restart keeps the last end.
    assert (clock.created_at, clock.terminal_at) == (2.0, 5.0)
    assert clock.events == (2.0, 5.0, 4.0)
    assert positions == sorted(set(positions))
    await store.run(
        WORK_COMMANDS, CANCEL_WORK, _cancels("plan", "stopped"), command_id="stop"
    )
    clock = (await held_item(store, "plan")).clock
    assert (clock.terminal_at, clock.events) == (3.0, (2.0, 5.0, 4.0, 3.0))
    await store.log.close()


async def test_a_completed_item_reopens_and_a_cancelled_one_does_not(
    tmp_path: Path,
) -> None:
    store = await open_context_store(
        tmp_path / "domain.db",
        work_item(
            "done",
            phase=WorkPhase.COMPLETED,
            terminal_message_id=MessageId("ended"),
        ),
        work_item("active"),
        work_item("stopped", phase=WorkPhase.CANCELLED),
    )

    await commit(
        store,
        WORK_COMMANDS,
        START_WORK,
        _reopens("done", "started"),
        command_id="start",
    )

    item = await held_item(store, "done")
    assert (item.phase, item.terminal_message_id) == (WorkPhase.ACTIVE, None)
    for name in ("active", "stopped"):
        with pytest.raises(WorkRefusal) as refused:
            await store.run(
                WORK_COMMANDS, START_WORK, _reopens(name, name), command_id=name
            )
        assert refused.value.agent_sentence.startswith(
            "The reopen method needs a completed WorkItem"
        )
    await refuse(
        store,
        WORK_COMMANDS,
        START_WORK,
        _reopens("absent", "absent"),
        error=ContextCommandRefused,
        match="WorkItem does not exist; work_item_id='absent'",
    )
    await store.log.close()


async def test_an_update_writes_only_what_it_names(tmp_path: Path) -> None:
    store = await open_context_store(
        tmp_path / "domain.db",
        work_item("plan", done_when=("Written",)),
        work_item("done", phase=WorkPhase.COMPLETED),
    )

    await commit(
        store,
        WORK_COMMANDS,
        UPDATE_WORK,
        _updates("plan", "updated", progress="Half"),
        command_id="update",
    )

    item = await held_item(store, "plan")
    assert (item.goal, item.done_when, item.progress) == (
        "Do plan",
        ("Written",),
        "Half",
    )
    await refuse(
        store,
        WORK_COMMANDS,
        UPDATE_WORK,
        _updates("done", "late", progress="More"),
        error=WorkRefusal,
        match="cannot update a terminal WorkItem",
    )
    await store.log.close()


async def test_a_wait_ends_with_what_it_names(tmp_path: Path) -> None:
    call = code_call("fetch", "tool", {})
    store = await open_context_store(
        tmp_path / "domain.db",
        *CONVERSATION_ROWS,
        work_item("plan"),
        work_item("part"),
        call,
    )
    await store.step(lambda tx: write_post(tx, post("question", sender=AGENT)))

    async def declare(target: str, message: str) -> WorkWait | None:
        wait = await store.read(lambda rows: wait_for(rows, target))
        assert wait is not None
        await store.run(
            WORK_COMMANDS,
            UPDATE_WORK,
            _updates("plan", message, waiting_for=wait),
            command_id=message,
        )
        return (await held_item(store, "plan")).waiting_for

    assert await declare("question", "waits-1") == WorkWait(
        kind=WorkWaitKind.MESSAGE, target_id="question"
    )
    await store.step(
        lambda tx: write_post(tx, post("mine", sender=AGENT, reply_to="question"))
    )
    assert (await held_item(store, "plan")).waiting_for is not None
    await store.step(
        lambda tx: write_post(tx, post("answer", sender=PERSON, reply_to="question"))
    )
    assert (await held_item(store, "plan")).waiting_for is None
    assert await store.read(
        lambda rows: wait_ended(
            rows, WorkWait(kind=WorkWaitKind.MESSAGE, target_id="question")
        )
    )

    assert await declare("part", "waits-2") is not None
    await store.run(
        WORK_COMMANDS, COMPLETE_WORK, completes("part", "part-done"), command_id="part"
    )
    assert (await held_item(store, "plan")).waiting_for is None
    # What already ended is not waited for.
    assert await declare("part", "waits-3") is None

    assert await declare("call-fetch", "waits-4") is not None

    def settles(tx: ContextTransaction) -> None:
        tx.put(
            call.model_copy(
                update={
                    "phase": OperationPhase.SETTLED,
                    "outcome": OperationOutcome.CANCELLED,
                    "terminal_message_id": MessageId("fetch:done"),
                    "terminal_at": OccurredAt(4.0),
                }
            )
        )
        end_waits(tx, WorkWaitKind.OPERATION, "call-fetch")

    await store.step(settles)
    assert (await held_item(store, "plan")).waiting_for is None
    assert await store.read(lambda rows: wait_for(rows, "nothing")) is None
    await store.log.close()


async def test_each_delivery_of_a_path_is_its_next_version(tmp_path: Path) -> None:
    first, second = resource("r1", body="one"), resource("r2", body="two")
    store = await open_context_store(
        tmp_path / "domain.db",
        first,
        second,
        work_item("plan"),
        work_item("other"),
    )

    async def complete(name: str, message: str, *files: object) -> tuple[str, ...]:
        return await commit(
            store,
            WORK_COMMANDS,
            COMPLETE_WORK,
            completes(name, message, files=files),
            command_id=message,
        )

    facts = await complete(
        "plan", "plan-1", delivered("a.md", first), delivered("b.md", second)
    )
    assert facts == (
        "result.version_published",
        "result.version_published",
        "work.completed",
    )
    # Another item delivers the same bytes: its own version of the same series.
    await complete("other", "other-1", delivered("a.md", first))
    # The item that delivered them last keeps its version.
    await store.run(
        WORK_COMMANDS, START_WORK, _reopens("other", "again"), command_id="again"
    )
    assert await complete("other", "other-2", delivered("a.md", first)) == (
        "work.completed",
    )
    await store.run(
        WORK_COMMANDS, START_WORK, _reopens("plan", "more"), command_id="more"
    )
    await complete("plan", "plan-2", delivered("a.md", second))

    versions = await store.read(lambda rows: rows.all(RESULT_VERSION))
    assert [
        (row.seq, row.version.file.path, row.version.ref.version) for row in versions
    ] == [(0, "a.md", 1), (1, "b.md", 1), (2, "a.md", 2), (3, "a.md", 3)]
    assert len({row.version.ref.result_id for row in versions}) == 2
    publications = await store.read(lambda rows: rows.all(RESULT_PUBLICATION))
    assert [
        (row.publication.work_item_id, [ref.version for ref in row.publication.refs])
        for row in publications
    ] == [("plan", [1, 1]), ("other", [2]), ("other", [2]), ("plan", [3])]

    await store.run(
        WORK_COMMANDS, START_WORK, _reopens("plan", "last"), command_id="last"
    )
    await refuse(
        store,
        WORK_COMMANDS,
        COMPLETE_WORK,
        completes(
            "plan", "plan-3", files=(delivered("c.md", resource("r9", body="x")),)
        ),
        error=ContextCommandRefused,
        match="Resource is not registered",
    )
    await store.log.close()


async def test_a_handle_shows_what_the_item_cites(tmp_path: Path) -> None:
    store = await open_context_store(tmp_path / "domain.db", *CONVERSATION_ROWS)
    await store.step(lambda tx: write_post(tx, post("asked")))
    await store.run(
        WORK_COMMANDS,
        CREATE_WORK,
        _creates("plan", "created", "asked", "elsewhere"),
        command_id="create",
    )
    plan = WorkItemId("plan")

    created = await store.read(
        lambda rows: work_item_handle_data(rows, require_item(rows, plan))
    )

    assert created["ref_displays"] == [
        "ref asked",
        "ref (not in this Context)",
    ]
    await store.log.close()


async def test_a_handle_reads_typed_message_content_and_omits_response_values(
    tmp_path: Path,
) -> None:
    store = await open_context_store(tmp_path / "domain.db", *CONVERSATION_ROWS)
    try:
        confirm = post("req-confirm", sender=AGENT).model_copy(
            update={
                "content": InteractionRequestContent(
                    kind=MessageContentKind.INTERACTION_REQUEST,
                    context_id=CONTEXT,
                    run_id=None,
                    request=ConfirmationRequest(
                        intent=InteractionIntent.CONFIRMATION,
                        title="Approve production deploy?",
                        body="Long body text that should not shadow the title",
                    ),
                )
            }
        )
        confirm_reply = post("resp-confirm", sender=PERSON).model_copy(
            update={
                "reply_to": MessageId("req-confirm"),
                "content": InteractionResponseContent(
                    kind=MessageContentKind.INTERACTION_RESPONSE,
                    response=ConfirmationResponse(
                        intent=InteractionIntent.CONFIRMATION,
                        confirmed=True,
                        comment="RESPONSE_COMMENT_MUST_NOT_APPEAR",
                    ),
                ),
            }
        )
        secret_req = post("req-secret", sender=AGENT).model_copy(
            update={
                "content": InteractionRequestContent(
                    kind=MessageContentKind.INTERACTION_REQUEST,
                    context_id=CONTEXT,
                    run_id=None,
                    request=CollectSecretRequest(
                        intent=InteractionIntent.COLLECT_SECRET,
                        title="Provide API key",
                        body="Paste the API key",
                        fields=(SecretField(key="api_token", label="API token"),),
                    ),
                )
            }
        )
        secret_reply = post(
            "resp-secret", sender=PERSON
        ).model_copy(
            update={
                "reply_to": MessageId("req-secret"),
                "content": InteractionResponseContent(
                    kind=MessageContentKind.INTERACTION_RESPONSE,
                    response=CollectSecretResponse(
                        intent=InteractionIntent.COLLECT_SECRET,
                        answers=(
                            SecretReferenceAnswer(
                                field_key="api_token",
                                secret_name="prod_secret_token_name",  # pragma: allowlist secret
                                secret_revision="rev-42",  # pragma: allowlist secret
                            ),
                        ),
                        scope=OwnerScopeKind.CONTEXT,
                        comment="DO_NOT_LEAK_SECRET_COMMENT",
                    ),
                ),
            }
        )
        await store.step(
            lambda tx: (
                write_post(tx, confirm),
                write_post(tx, confirm_reply),
                write_post(tx, secret_req),
                write_post(tx, secret_reply),
            )
        )
        await store.run(
            WORK_COMMANDS,
            CREATE_WORK,
            _creates(
                "deploy",
                "created",
                "req-confirm",
                "resp-confirm",
                "resp-secret",
            ),
            command_id="create-deploy",
        )
        deploy = WorkItemId("deploy")

        shown = await store.read(
            lambda rows: work_item_handle_data(rows, require_item(rows, deploy))
        )
        displays = shown["ref_displays"]
        assert displays == [
            "ref Approve production deploy?",
            "ref communication.message_posted",
            "ref communication.message_posted",
        ]
        joined = " ".join(str(line) for line in displays)
        assert "RESPONSE_COMMENT_MUST_NOT_APPEAR" not in joined
        assert "prod_secret_token_name" not in joined
        assert "rev-42" not in joined
        assert "DO_NOT_LEAK_SECRET_COMMENT" not in joined
    finally:
        await store.log.close()


async def test_a_handle_shows_opening_place_and_excerpt(tmp_path: Path) -> None:
    store = await open_context_store(tmp_path / "domain.db", *CONVERSATION_ROWS)
    await store.step(
        lambda tx: tx.put(
            tx.context.model_copy(
                update={
                    "opened_message_id": MessageId("opened"),
                    "instructions": "Summarize the quarterly report",
                }
            )
        )
    )
    await store.run(
        WORK_COMMANDS,
        CREATE_WORK,
        _creates("plan", "created", "opened"),
        command_id="create",
    )
    plan = WorkItemId("plan")

    own = await store.read(
        lambda rows: work_item_handle_data(rows, require_item(rows, plan))
    )
    delegated = await store.read(
        lambda rows: work_item_handle_data(
            rows, require_item(rows, plan), delegated=True
        )
    )

    assert own["ref_displays"] == ["ref@me.context Summarize the quarterly report"]
    assert delegated["ref_displays"] == ["ref Summarize the quarterly report"]
    await store.log.close()


async def test_a_handle_shows_the_last_delivery(
    tmp_path: Path,
) -> None:
    first, second = resource("r1", body="one"), resource("r2", body="two")
    store = await open_context_store(
        tmp_path / "domain.db", first, second, *CONVERSATION_ROWS
    )
    await store.step(lambda tx: write_post(tx, post("asked")))
    await store.run(
        WORK_COMMANDS,
        CREATE_WORK,
        _creates("plan", "created", "asked", "elsewhere"),
        command_id="create",
    )
    plan = WorkItemId("plan")
    created = await store.read(
        lambda rows: work_item_handle_data(rows, require_item(rows, plan))
    )
    assert (created["phase"], created["result"]) == ("active", None)
    for message, at, path, record in (
        ("one", 3.0, "draft.md", first),
        ("two", 5.0, "report.md", second),
    ):
        await store.run(
            WORK_COMMANDS,
            COMPLETE_WORK,
            completes("plan", message, at=at, files=(delivered(path, record),)),
            command_id=message,
        )
        await store.run(
            WORK_COMMANDS,
            START_WORK,
            _reopens("plan", f"after-{message}"),
            command_id=f"after-{message}",
        )

    draft, report = await store.read(lambda rows: rows.all(RESULT_PUBLICATION))
    shown = await store.read(
        lambda rows: work_item_handle_data(rows, require_item(rows, plan))
    )
    assert shown["result"] == {
        "version": 1,
        "title": "Do plan",
        "files": ["report.md"],
        "attachments": [f"result:{report.publication.refs[0].version_id}"],
        "at": 5.0,
    }

    # An earlier end still reads as it was.
    end = WorkTerminal(
        context_id=CONTEXT,
        work_item_id=plan,
        terminal_message_id=MessageId("one"),
        position=LogPosition(1),
        occurred_at=OccurredAt(3.0),
        phase=WorkPhase.COMPLETED,
        publication=draft.publication,
    )
    assert await store.read(
        lambda rows: work_terminal_data(rows, require_item(rows, plan), end)
    ) == {
        "phase": "completed",
        "goal": "Do plan",
        "done_when": [],
        "result": {
            "version": 1,
            "title": "Do plan",
            "files": ["draft.md"],
            "attachments": [f"result:{draft.publication.refs[0].version_id}"],
            "at": 3.0,
        },
        "terminal_message_id": "one",
    }
    await store.log.close()


async def test_a_completion_returns_the_shape_its_delegator_declared(
    tmp_path: Path,
) -> None:
    delegation = WorkDelegation(
        delegation_id=MessageId("delegation"),
        request_message_id=MessageId("request"),
        returns={"type": "object", "required": ["title"]},
    )
    store = await open_context_store(
        tmp_path / "domain.db", work_item("plan", delegation=delegation)
    )

    for returned, match in (
        (None, "lacks the declared result"),
        (WorkReturn(value={"name": "x"}), "does not match the declared returns"),
    ):
        await refuse(
            store,
            WORK_COMMANDS,
            COMPLETE_WORK,
            completes("plan", "wrong", returned=returned),
            error=WorkRefusal,
            match=match,
        )
    await commit(
        store,
        WORK_COMMANDS,
        COMPLETE_WORK,
        completes("plan", "done", returned=WorkReturn(value={"title": "x"})),
        command_id="done",
    )
    item = await held_item(store, "plan")
    assert item.returned == WorkReturn(value={"title": "x"})
    assert item.terminal_message_id == MessageId("done")
    await refuse(
        store,
        WORK_COMMANDS,
        COMPLETE_WORK,
        completes("plan", "twice", returned=WorkReturn(value={"title": "y"})),
        error=WorkRefusal,
        match="illegal WorkItem transition; phase='completed' trigger='complete'",
    )
    await store.log.close()


async def test_a_cancelled_item_says_how_it_ended(tmp_path: Path) -> None:
    store = await open_context_store(
        tmp_path / "domain.db", work_item("plan"), work_item("other")
    )

    await refuse(
        store,
        WORK_COMMANDS,
        CANCEL_WORK,
        _cancels("plan", "long", note="x" * (WORK_CANCELLATION_NOTE_CHARS + 1)),
        error=WorkRefusal,
        match="length=401 bound=400",
    )
    done = await store.run(
        WORK_COMMANDS,
        CANCEL_WORK,
        _cancels(
            "plan", "cancelled", result=WorkCancellationOutcome.FAILED, note="No access"
        ),
        command_id="cancel",
    )

    assert done.transaction is not None
    assert [(fact.meta.name, fact.meta.id) for fact in done.transaction.facts] == [
        ("work.cancelled", "cancelled"),
        (
            "context.changed",
            derive_context_changed_message_id(MessageId("cancelled")),
        ),
    ]
    item = await held_item(store, "plan")
    assert (item.phase, item.cancellation_outcome, item.cancellation_note) == (
        WorkPhase.CANCELLED,
        WorkCancellationOutcome.FAILED,
        "No access",
    )
    await commit(
        store, WORK_COMMANDS, CANCEL_WORK, _cancels("other", "second"), command_id="2"
    )
    await refuse(
        store,
        WORK_COMMANDS,
        CANCEL_WORK,
        _cancels("plan", "twice"),
        error=WorkRefusal,
        match="phase='cancelled' trigger='cancel'",
    )
    await store.log.close()


async def _told(store: ContextStore) -> tuple[int, int, list[int]]:
    """Inputs, waiting callbacks, and how often each subscription fired."""

    return await store.read(
        lambda rows: (
            len(rows.all(INPUT)),
            len(rows.all(PENDING_FIRING)),
            [record.fire_count for record in rows.all(SUBSCRIPTION)],
        )
    )


async def test_an_end_is_told_to_its_subscribers_once(
    tmp_path: Path,
) -> None:
    store = await open_context_store(
        tmp_path / "domain.db",
        work_item("plan"),
        work_item("other"),
        subscribes("tells", "plan"),
        subscribes(
            "calls",
            "plan",
            action=EventFunctionAction(name="f", code="async def f(): 1"),
        ),
        subscribes("elsewhere", "other"),
    )
    data = completes("plan", "done")
    before = await store.everything()

    class Died(BaseException):
        pass

    def dies(tx: ContextTransaction, command: CompleteWorkItem) -> None:
        item_rows.complete_work(tx, command)
        raise Died

    with pytest.raises(Died):
        await store.run(
            {COMPLETE_WORK: row_command(CompleteWorkItem, dies)},
            COMPLETE_WORK,
            data,
            command_id="complete",
        )
    assert await store.everything() == before
    done = await store.run(WORK_COMMANDS, COMPLETE_WORK, data, command_id="complete")
    assert done.transaction is not None
    assert [fact.meta.name for fact in done.transaction.facts] == [
        "work.completed",
        "event.fired",
        "event.fired",
    ]
    assert await _told(store) == (1, 1, [1, 1, 0])

    # The caller never saw the answer and asks again.
    again = await store.run(WORK_COMMANDS, COMPLETE_WORK, data, command_id="complete")
    assert (again.receipt, again.transaction) == (done.receipt, None)
    assert await _told(store) == (1, 1, [1, 1, 0])

    # A reopened item ends again; a subscription sees one end.
    await store.run(
        WORK_COMMANDS, START_WORK, _reopens("plan", "again"), command_id="again"
    )
    await store.run(
        WORK_COMMANDS, CANCEL_WORK, _cancels("plan", "stopped"), command_id="stop"
    )
    assert await _told(store) == (1, 1, [1, 1, 0])
    await store.log.close()


async def test_changed_work_that_a_summary_cites_asks_for_maintenance(
    tmp_path: Path,
) -> None:
    cited = StoredContextEntry(
        segment=ContextSegment.HISTORY,
        order=0,
        entry=ContextEntry(id="h1", kind="history", text="x", sources=("plan",)),
    )
    store = await open_context_store(
        tmp_path / "domain.db", cited, work_item("plan"), work_item("other")
    )

    await store.run(
        WORK_COMMANDS,
        UPDATE_WORK,
        _updates("other", "quiet", progress="x"),
        command_id="quiet",
    )
    await store.run(
        WORK_COMMANDS,
        UPDATE_WORK,
        _updates("plan", "updated", progress="x"),
        command_id="updated",
    )
    await store.run(
        WORK_COMMANDS, COMPLETE_WORK, completes("plan", "done"), command_id="done"
    )

    head = await store.read(sections_head)
    assert [request.request_id for request in head.requests] == [
        "updated:source",
        "done:source",
    ]
    await store.log.close()
