"""Deleting a Context asks the other Contexts' rows who still reads its files."""

from collections.abc import Callable

import pytest
from helpers.held_contexts import HeldContext, HeldContexts
from helpers.instance_rows import InstanceDesk, instance_receipt, instance_rows
from helpers.plugin_removal import context_directory, dashboard_call, held_context
from helpers.work_rows import queued_inference
from perdura.abi.context import ContextLifecycle
from perdura.abi.context_reference import ReferenceMode, ReferenceRecord
from perdura.abi.notice.message import Message
from perdura.app.application_boundary import (
    BoundaryCallContext,
    authorize_operator_call,
)
from perdura.app.context_actor_access import ContextRuntimeUnavailableError
from perdura.app.context_admission import ContextAdmissionCoordinator
from perdura.app.context_deletion_use_cases import ContextDeletionUseCases
from perdura.kernel.context.now import ContextNow
from perdura.kernel.context.reads import ContextRows
from perdura.kernel.instance.context_provisioning import ContextDirectory
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.message_log import AppendReceipt, CommandCommitReceipt
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    ExportId,
    MessageId,
    OccurredAt,
)
from returns.result import Failure, Success

pytestmark = pytest.mark.anyio
ROOT, SOURCE, READER = ContextId("root"), ContextId("source"), ContextId("reader")


class _Deletions(HeldContexts):
    """An Instance whose directory names these Contexts.

    The owner of a `failed` one is lost; the rows of an `unreadable` one do not
    answer.
    """

    def __init__(
        self,
        *contexts: HeldContext,
        failed: frozenset[ContextId],
        unreadable: frozenset[ContextId],
    ) -> None:
        super().__init__(contexts)
        self._unreadable = unreadable
        self._desk = InstanceDesk(
            instance_rows(
                contexts=context_directory(tuple(item.context_id for item in contexts))
            )
        )
        self._failed = failed
        self._coordinator = ContextAdmissionCoordinator()
        self.hold = self._coordinator.hold
        self.removed: list[ContextId] = []
        self.backed_up: list[tuple[ContextId, ...]] = []

    def authorize_operator_call(self, call: BoundaryCallContext) -> None:
        authorize_operator_call(call)

    def directory(self) -> ContextDirectory:
        return self._desk.rows.contexts

    async def read[AnswerT](
        self, context_id: ContextId, question: Callable[[ContextRows], AnswerT]
    ) -> AnswerT:
        if context_id in self._unreadable:
            raise ContextRuntimeUnavailableError(context_id)
        return await super().read(context_id, question)

    async def snapshot(self, context_id: ContextId) -> ContextNow:
        return await self.now(context_id)

    async def require_owner(self, context_id: ContextId) -> None:
        if context_id in self._failed:
            raise ContextRuntimeUnavailableError(context_id)

    async def submit_instance(self, command: Command) -> AppendReceipt:
        facts = self._desk.run(command.data)
        return instance_receipt(self._desk.rows, facts)

    async def read_instance_command_receipt(
        self, command_id: CommandId
    ) -> CommandCommitReceipt | None:
        raise AssertionError(f"No deletion is repeated here: {command_id}")

    async def read_instance_message(self, message_id: MessageId) -> Message | None:
        raise AssertionError(f"No deletion is repeated here: {message_id}")

    async def retire(self, context_id: ContextId) -> None:
        del context_id

    async def remove_store(self, context_id: ContextId) -> None:
        self.removed.append(context_id)

    async def quiesce(self, context_id: ContextId) -> None:
        del context_id

    async def backup(self, subtree: tuple[ContextId, ...]) -> None:
        self.backed_up.append(subtree)

    async def backup_location(self, subtree: tuple[ContextId, ...]) -> str:
        return f"backup of {subtree[0]}"

    def command_time(self) -> OccurredAt:
        return OccurredAt(5.0)


def _deletions(
    *,
    source: ContextLifecycle = ContextLifecycle.CLOSED,
    reader: ContextLifecycle = ContextLifecycle.OPEN,
    reads_from: ContextId = SOURCE,
    running: bool = False,
    failed: frozenset[ContextId] = frozenset(),
    unreadable: frozenset[ContextId] = frozenset(),
) -> _Deletions:
    reading = held_context(READER, lifecycle=reader, parent_context_id=ROOT)
    reading.write(
        lambda tx: tx.put(
            ReferenceRecord(
                reference_id=MessageId("link"),
                owner_context_id=READER,
                source_context_id=reads_from,
                export_id=ExportId("export"),
                mode=ReferenceMode.LIVE,
                version=None,
                label="Report",
            )
        )
    )
    if running:
        reading.write(lambda tx: tx.put(queued_inference("turn", context_id=READER)))
    return _Deletions(
        held_context(ROOT),
        held_context(SOURCE, lifecycle=source, parent_context_id=ROOT),
        reading,
        failed=failed,
        unreadable=unreadable,
    )


@pytest.mark.parametrize("running", [False, True])
async def test_a_reference_of_a_live_context_blocks_and_names_who_reads(
    running: bool,
) -> None:
    contexts = _deletions(running=running)

    refused = await ContextDeletionUseCases(contexts).delete(
        dashboard_call("delete"), SOURCE
    )

    assert isinstance(refused, Failure)
    detail = refused.failure().problem.detail
    assert detail is not None
    assert detail["reason"] == "live_reference"
    blockers = detail["blockers"]
    assert isinstance(blockers, list)
    assert [item.get("run_id") for item in blockers if isinstance(item, dict)] == (
        [None, "turn"] if running else [None]
    )
    assert contexts.removed == []


@pytest.mark.parametrize(
    ("reader", "reads_from"),
    [(ContextLifecycle.CLOSED, SOURCE), (ContextLifecycle.OPEN, ROOT)],
)
async def test_a_closed_reader_or_one_of_another_source_does_not_block(
    reader: ContextLifecycle, reads_from: ContextId
) -> None:
    contexts = _deletions(reader=reader, reads_from=reads_from)

    deleted = await ContextDeletionUseCases(contexts).delete(
        dashboard_call("delete"), SOURCE
    )

    assert isinstance(deleted, Success)
    assert contexts.removed == [SOURCE]
    assert contexts.directory().tombstone(SOURCE) is not None


async def test_a_context_whose_owner_failed_is_damaged_though_its_rows_answer() -> None:
    contexts = _deletions(
        source=ContextLifecycle.OPEN,
        reads_from=ROOT,
        failed=frozenset({SOURCE}),
    )
    assert (await contexts.now(SOURCE)).record.context_id == SOURCE

    deleted = await ContextDeletionUseCases(contexts).delete_damaged(
        dashboard_call("delete"), SOURCE, SOURCE, True
    )

    assert isinstance(deleted, Success)
    assert contexts.backed_up == [(SOURCE,)]
    assert contexts.removed == [SOURCE]


async def test_a_context_that_still_works_is_not_deleted_as_damaged() -> None:
    contexts = _deletions(source=ContextLifecycle.OPEN, reads_from=ROOT)

    refused = await ContextDeletionUseCases(contexts).delete_damaged(
        dashboard_call("delete"), SOURCE, SOURCE, True
    )

    assert isinstance(refused, Failure)
    assert contexts.backed_up == []
    assert contexts.removed == []


async def test_a_reader_that_does_not_answer_blocks_a_damaged_deletion() -> None:
    contexts = _deletions(
        source=ContextLifecycle.OPEN,
        reads_from=ROOT,
        failed=frozenset({SOURCE}),
        unreadable=frozenset({READER}),
    )

    refused = await ContextDeletionUseCases(contexts).delete_damaged(
        dashboard_call("delete"), SOURCE, SOURCE, True
    )

    assert isinstance(refused, Failure)
    assert contexts.backed_up == []
    assert contexts.removed == []


async def test_a_reader_whose_owner_failed_still_answers_and_does_not_block() -> None:
    contexts = _deletions(
        source=ContextLifecycle.OPEN,
        reads_from=ROOT,
        failed=frozenset({SOURCE, READER}),
    )

    deleted = await ContextDeletionUseCases(contexts).delete_damaged(
        dashboard_call("delete"), SOURCE, SOURCE, True
    )

    assert isinstance(deleted, Success)
    assert contexts.removed == [SOURCE]
