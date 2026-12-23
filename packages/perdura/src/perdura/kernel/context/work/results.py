"""Validate a WorkItem version against its immutable completion Message."""

from perdura.abi.notice.message import Message
from perdura.abi.result_reference import ResultVersionRef
from perdura.kernel.context.state import ContextState
from perdura.kernel.context.work.models import WorkCompleted, WorkResultVersion
from perdura.kernel.context.work.publications import (
    PublicationFile,
    PublishedResult,
    ResultPublication,
)
from perdura.kernel.context.work.records import WorkResultHead
from perdura.kernel.context.work.result_reads import work_results
from perdura.kernel.context.work.runtime_message import WORK_COMPLETED
from perdura.kernel.messaging.idempotency import derive_message_id
from perdura.primitive.identities import (
    CommandId,
    MessageId,
    OccurredAt,
    RunId,
    WorkItemId,
)


def result_from_completion(
    message: Message, *, work_item_id: WorkItemId, head: WorkResultHead
) -> WorkResultVersion:
    payload = message.data
    if (
        message.meta.name != WORK_COMPLETED
        or not isinstance(payload, WorkCompleted)
        or payload.result is None
    ):
        raise ValueError("A result requires an immutable completion with files")
    result = payload.result
    if (
        message.meta.id,
        message.meta.at,
        payload.work_item_id,
        result.version,
        result.title,
        len(result.resources),
        tuple(resource.name for resource in result.resources),
    ) != (
        head.message_id,
        head.completed_at,
        work_item_id,
        head.version,
        head.title,
        head.file_count,
        head.files,
    ):
        raise ValueError("Completion disagrees with its recorded WorkItem version")
    return result


def publish_files(
    state: ContextState,
    files: tuple[PublicationFile, ...],
    *,
    message_id: MessageId,
    occurred_at: OccurredAt,
    run_id: RunId | None,
    title: str | None = None,
    work_item_id: WorkItemId | None = None,
) -> tuple[ResultPublication, tuple[PublishedResult, ...]]:
    results = work_results(state)
    heads = {item.file.path: item for item in results.current()}
    refs = []
    versions = []
    for index, item in enumerate({file.path: file for file in files}.values()):
        head = heads.get(item.path)
        digest = state.resources.require(item.resource.resource_id).digest
        # The bytes are stored once, but each WorkItem records its own delivery.
        if (
            head is not None
            and work_item_id in (None, head.work_item_id)
            and state.resources.require(head.file.resource.resource_id).digest == digest
        ):
            refs.append(head.ref)
            continue
        completion = results.latest_publication(head.ref.result_id) if head else None
        version_id = derive_message_id(CommandId(f"result:{message_id}"), index)
        ref = ResultVersionRef(
            context_id=state.record.context_id,
            result_id=head.ref.result_id if head else version_id,
            version_id=version_id,
            version=head.ref.version + 1 if head else 1,
            name=item.resource.name,
        )
        refs.append(ref)
        versions.append(
            PublishedResult(
                ref=ref,
                file=item,
                occurred_at=occurred_at,
                run_id=run_id,
                title=title or (completion.title if completion else None),
                work_item_id=work_item_id
                or (completion.work_item_id if completion else None),
            )
        )
    return (
        ResultPublication(refs=tuple(refs), title=title, work_item_id=work_item_id),
        tuple(versions),
    )
