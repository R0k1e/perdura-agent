"""Rows and Commands of WorkItems, for tests of the Commands on them."""

from hashlib import sha256

from perdura.abi.execution.sandbox_policy import RequestFlags
from perdura.abi.plugin.endpoint import context_endpoint_id
from perdura.abi.plugin.events import (
    EventFunctionAction,
    EventSubscriptionOrigin,
    SubscriptionId,
    WorkItemEventSource,
)
from perdura.abi.plugin.resource import MediaType, ResourceDigest
from perdura.abi.resource_attachment import SubmittedResource
from perdura.abi.result_reference import PublicationFile
from perdura.kernel.context.code_run_state import (
    ContextInferenceOrigin,
    InferenceAdmission,
    InferenceLifecycle,
)
from perdura.kernel.context.configuration_reference import RunConfigurationRef
from perdura.kernel.context.events.models import (
    EventSubscriptionRecord,
    HeldSubscription,
    event_action_id,
)
from perdura.kernel.context.rows import WORK_ITEM
from perdura.kernel.context.work.end_rows import last_end
from perdura.kernel.context.work.models import CompleteWorkItem
from perdura.kernel.context.work.records import WorkDelegation, WorkItemRecord
from perdura.kernel.context.work.terminal import WorkTerminal
from perdura.kernel.resource.models import (
    ByteCount,
    ResourceRecord,
    canonical_resource_locator,
)
from perdura.primitive.identities import (
    MessageId,
    OccurredAt,
    OperationId,
    ResourceId,
    WorkItemId,
)

from helpers.context_store import CONTEXT, ContextStore


def queued_inference(name: str, **fields: object) -> InferenceAdmission:
    """An Inference that has not ended."""

    return InferenceAdmission.model_validate(
        {
            "context_id": CONTEXT,
            "origin": ContextInferenceOrigin(
                operation_id=OperationId(name),
                input_message_id=MessageId(f"{name}-input"),
            ),
            "admission_message_id": MessageId(f"{name}-admitted"),
            "admitted_at": OccurredAt(1.0),
            "request_message_id": MessageId(f"{name}-input"),
            "configuration_ref": RunConfigurationRef(sha256="0" * 64, size=1),
            "request_flags": RequestFlags(),
            "permission_goal_epoch": 0,
            "goal_revision": 0,
            "responsible_endpoint_id": context_endpoint_id(CONTEXT),
            "lifecycle": InferenceLifecycle(),
            **fields,
        }
    )


def work_item(
    name: str, *, delegation: WorkDelegation | None = None, **fields: object
) -> WorkItemRecord:
    return WorkItemRecord.model_validate(
        {
            "work_item_id": WorkItemId(name),
            "context_id": CONTEXT,
            "goal": f"Do {name}",
            "delegation": delegation,
            **fields,
        }
    )


def completes(
    name: str, message: str, *, at: float = 3.0, **fields: object
) -> CompleteWorkItem:
    return CompleteWorkItem.model_validate(
        {
            "work_item_id": WorkItemId(name),
            "message_id": MessageId(message),
            "occurred_at": OccurredAt(at),
            **fields,
        }
    )


def resource(name: str, *, body: str) -> ResourceRecord:
    digest = ResourceDigest(sha256(body.encode()).hexdigest())
    return ResourceRecord(
        resource_id=ResourceId(name),
        digest=digest,
        size=ByteCount(len(body)),
        media_type=MediaType("text/plain"),
        locator=canonical_resource_locator(digest),
    )


def delivered(path: str, record: ResourceRecord) -> PublicationFile:
    return PublicationFile(
        path=path,
        resource=SubmittedResource(resource_id=record.resource_id, name=path),
    )


def subscribes(
    name: str, item: str, *, action: EventFunctionAction | None = None
) -> EventSubscriptionRecord:
    """An Agent's rule on the end of one WorkItem."""

    return EventSubscriptionRecord(
        subscription=HeldSubscription(
            subscription_id=SubscriptionId(name),
            owner_context_id=CONTEXT,
            origin=EventSubscriptionOrigin.AGENT,
            source=WorkItemEventSource(work_item_id=WorkItemId(item)),
            filesystem_source=None,
            action=None if action is None else event_action_id(action),
        ),
        registered_message_id=MessageId(f"{name}:registered"),
        registered_at=OccurredAt(1.0),
    )


async def held_end(store: ContextStore, name: str) -> WorkTerminal:
    """How this item ended last."""

    end = await store.read(lambda rows: last_end(rows, WorkItemId(name)))
    assert end is not None
    return end


async def held_item(store: ContextStore, name: str) -> WorkItemRecord:
    item = await store.read(lambda rows: rows.get(WORK_ITEM, name))
    assert item is not None
    return item
