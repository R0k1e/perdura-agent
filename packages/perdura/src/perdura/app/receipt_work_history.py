"""The Work facts a receipt uses without decoding its activity record."""

from __future__ import annotations

import functools
from collections.abc import Iterable

from perdura.abi.notice.message import Message, MessageMeta
from perdura.abi.notice.message_name import MessageName
from perdura.app.context_activity_projection import activity_work_message_names
from perdura.app.context_receipt_projection import RECEIPT_VISIBLE_WORK_EVIDENCE
from perdura.kernel.context.messages import CONTEXT_OPENED, ContextOpened
from perdura.kernel.context.metadata_commands import (
    CONTEXT_METADATA_CHANGED,
    ContextMetadataChanged,
)
from perdura.kernel.context.work.messages import WORK_MESSAGE_PAYLOADS
from perdura.kernel.context.work.models import (
    WorkCancelled,
    WorkCompleted,
    WorkCreated,
    WorkStarted,
    WorkUpdated,
    WorkWaitResolved,
)
from perdura.kernel.messaging.message_log import PositionedMessage
from perdura.kernel.run.admission_wait_facts import admission_wait_messages
from perdura.kernel.run.messages import STEP_STARTED, StepStarted
from perdura.primitive.identities import (
    ContextId,
    LogPosition,
    MessageId,
    OccurredAt,
    SchemaVersion,
    WorkItemId,
)
from pydantic import (
    BaseModel,
    ConfigDict,
    SerializeAsAny,
    ValidationInfo,
    field_validator,
)


class ReceiptActivityPoint(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    meta: MessageMeta
    position: LogPosition
    payload: SerializeAsAny[BaseModel]

    @field_validator("payload", mode="before")
    @classmethod
    def validate_payload(cls, value: object, info: ValidationInfo) -> BaseModel:
        meta = info.data.get("meta")
        if not isinstance(meta, MessageMeta):
            raise ValueError("Receipt activity requires its committed metadata")
        model = dict(WORK_MESSAGE_PAYLOADS).get(meta.name)
        if model is None:
            raise ValueError("Receipt activity requires a Work payload")
        return model.model_validate(value)

    def positioned(self) -> PositionedMessage:
        return (
            self.position,
            SchemaVersion(1),
            Message.model_construct(meta=self.meta, data=self.payload),
        )


class ReceiptWorkItemHistory(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    item_id: WorkItemId
    created_at: OccurredAt | None = None
    terminal_at: OccurredAt | None = None
    updated_at: OccurredAt | None = None
    cancellation_note: str | None = None
    position: LogPosition = LogPosition(0)
    events: tuple[OccurredAt, ...] = ()
    activity: tuple[MessageId, ...] = ()
    recent_activity: tuple[ReceiptActivityPoint, ...] = ()


class ReceiptContextOpening(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    context_id: ContextId
    message_id: MessageId
    occurred_at: OccurredAt


class ReceiptWorkHistory(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    items: tuple[ReceiptWorkItemHistory, ...] = ()
    opening: ReceiptContextOpening | None = None
    metadata_position: LogPosition = LogPosition(0)
    goal_revised: bool = False

    def with_facts(
        self, facts: Iterable[tuple[LogPosition, Message]]
    ) -> ReceiptWorkHistory:
        items = {item.item_id: item for item in self.items}
        opening = self.opening
        metadata_position = self.metadata_position
        goal_revised = self.goal_revised
        for position, message in facts:
            payload = message.data
            if isinstance(payload, ContextOpened):
                opening = ReceiptContextOpening.model_construct(
                    context_id=payload.context_id,
                    message_id=message.meta.id,
                    occurred_at=message.meta.at,
                )
                continue
            if isinstance(payload, ContextMetadataChanged):
                metadata_position = position
                goal_revised |= payload.previous_goal is not None
                continue
            if isinstance(payload, WorkCreated):
                item_id = payload.work_item.work_item_id
            elif isinstance(
                payload, (WorkStarted, WorkUpdated, *RECEIPT_VISIBLE_WORK_EVIDENCE)
            ):
                item_id = payload.work_item_id
            else:
                continue
            item = items.get(item_id)
            if item is None:
                item = ReceiptWorkItemHistory.model_construct(item_id=item_id)
            at = message.meta.at
            updates: dict[str, object] = {"updated_at": at, "position": position}
            if isinstance(payload, WorkCreated):
                updates["created_at"] = at
            if isinstance(
                payload, (WorkCreated, WorkStarted, WorkCompleted, WorkCancelled)
            ):
                updates["events"] = (*item.events, at)
            if isinstance(payload, (WorkCompleted, WorkCancelled)):
                updates["terminal_at"] = at
            if isinstance(payload, WorkCancelled) and payload.note is not None:
                updates["cancellation_note"] = payload.note
            if isinstance(payload, RECEIPT_VISIBLE_WORK_EVIDENCE):
                identities = (message.meta.id,)
                if isinstance(payload, WorkWaitResolved):
                    identities += payload.resolution_ids
                updates["activity"] = (*item.activity, *identities)
                if not isinstance(payload, WorkCompleted) or payload.result is not None:
                    previous = next(
                        (
                            point
                            for point in item.recent_activity
                            if point.meta.name == message.meta.name
                        ),
                        None,
                    )
                    if previous is None or (at, position) >= (
                        previous.meta.at,
                        previous.position,
                    ):
                        updates["recent_activity"] = (
                            *(
                                point
                                for point in item.recent_activity
                                if point is not previous
                            ),
                            ReceiptActivityPoint.model_construct(
                                meta=message.meta,
                                position=position,
                                payload=payload,
                            ),
                        )
            items[item_id] = item.model_copy(update=updates)
        if (
            tuple(items.values()) == self.items
            and opening == self.opening
            and metadata_position == self.metadata_position
            and goal_revised == self.goal_revised
        ):
            return self
        return ReceiptWorkHistory.model_construct(
            items=tuple(items.values()),
            opening=opening,
            metadata_position=metadata_position,
            goal_revised=goal_revised,
        )


@functools.cache
def receipt_work_names() -> tuple[MessageName, ...]:
    return (
        *activity_work_message_names(),
        CONTEXT_OPENED,
        CONTEXT_METADATA_CHANGED,
        STEP_STARTED,
    )


def receipt_work_facts(
    position: LogPosition, message: Message
) -> tuple[tuple[LogPosition, Message], ...]:
    if isinstance(message.data, StepStarted):
        return tuple((position, fact) for fact in admission_wait_messages(message))
    if message.meta.name in receipt_work_names():
        return ((position, message),)
    return ()
