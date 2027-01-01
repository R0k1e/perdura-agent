"""When a Context's reader was sent something and answered, and results came."""

from typing import NamedTuple

from perdura.kernel.communication.models import (
    ContextEndpointDescriptor,
    ImEndpointDescriptor,
    MessageFigures,
)
from perdura.kernel.context.reads import ContextRows
from perdura.kernel.context.rows import (
    ENDPOINT,
    MEMBERSHIP,
    MESSAGE,
    RESULT_VERSION,
)
from perdura.kernel.context.work.publications import ResultFigures
from perdura.primitive.identities import OccurredAt


class ExchangeTimes(NamedTuple):
    """When the Agent sent a reader text or media, and when the reader answered."""

    received: tuple[OccurredAt, ...]
    answered: tuple[OccurredAt, ...]


def exchange_times(rows: ContextRows) -> ExchangeTimes:
    """What the Agent sent its Dashboard reader, and what that reader answered."""

    owner = rows.context.context_id
    agents, readers = set[str](), set[str]()
    for row in rows.all(ENDPOINT):
        match row.endpoint.descriptor:
            case ContextEndpointDescriptor(context_id=context_id):
                if context_id == owner:
                    agents.add(row.endpoint.endpoint_id)
            case ImEndpointDescriptor(platform="dashboard") as descriptor:
                if descriptor.owner_context_id == owner:
                    readers.add(row.endpoint.endpoint_id)
            case _:
                pass
    messages = rows.figures(MESSAGE, MessageFigures)
    channels = {
        channel
        for channel in {message.channel_id for message in messages}
        if any(rows.get(MEMBERSHIP, channel, reader) for reader in readers)
    }
    seen = [
        message
        for message in messages
        if message.channel_id in channels
        and message.sender_endpoint_id in (readers if message.answers else agents)
    ]
    return ExchangeTimes(
        *(
            tuple(sorted(m.occurred_at for m in seen if m.answers is answers))
            for answers in (False, True)
        )
    )


def result_times(rows: ContextRows) -> tuple[float, ...]:
    """When each version of a result was published."""

    return tuple(
        sorted(
            result.occurred_at for result in rows.figures(RESULT_VERSION, ResultFigures)
        )
    )


__all__ = ["exchange_times", "result_times"]
