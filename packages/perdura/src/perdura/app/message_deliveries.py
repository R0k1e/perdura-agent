"""Which Inferences a Message reached, as a Channel shows it beside the Message.

An Inference that takes a Message takes it alone or beside others, and one that
goes on after a failure takes it again. A Message that arrives while another
Inference runs is shown as waiting beside that one until something takes it.
"""

from __future__ import annotations

from collections.abc import Iterator

from perdura.abi.execution.run_inbox_delivery import (
    InputClaim,
    InputClaimKind,
    RunInboxDeliveryPhase,
)
from perdura.abi.plugin.channel import (
    ChannelInferenceInboxDeliveryPhase,
    ChannelInferenceInboxDeliveryView,
)
from perdura.kernel.communication.models import PostedCommunicationMessage
from perdura.kernel.context.code_run_state import (
    INFERENCE_CONTEXT_FULL,
    InferenceAdmission,
    InferencePhase,
    inference_public_id,
)
from perdura.kernel.context.rows import (
    INFERENCE,
    INPUT,
    addressed_inference,
    context_of,
    last_inference,
)
from perdura.kernel.inbox.claims import sound_input
from perdura.kernel.inbox.models import InboxEntry
from perdura.kernel.messaging.message_log import StoredRowInvalid
from perdura.kernel.messaging.rows import RowPage, RowReader, RowSet
from perdura.primitive.identities import (
    ContextId,
    InferenceAddress,
    MessageId,
    OccurredAt,
    RunId,
)

_PAGE = 20


class InferencesAtArrival:
    """The Inferences around the Messages of one page, read once for all of them.

    The rows of a kind are numbered in the order of their times, so the first
    one is found by halving, and the page reads only what ran in its own time.
    """

    def __init__(
        self, rows: RowReader, messages: tuple[PostedCommunicationMessage, ...]
    ) -> None:
        self.received = {
            message.message_id: sound_input(rows, message.message_id)
            for message in messages
        }
        received = [entry for entry in self.received.values() if entry is not None]
        holders = {
            entry.claimed_by.consumer_id
            for entry in received
            if entry.claimed_by is not None
            and entry.claimed_by.kind is InputClaimKind.INFERENCE
        }
        rows.read_ahead(
            RowSet(
                rows=tuple((INFERENCE, holder) for holder in holders),
                lookups=tuple(
                    (INFERENCE, "input", str(input_id))
                    for entry in received
                    for input_id in _input_ids(entry)
                ),
            )
        )
        # The time scan can reuse the holders and readers named above.
        times = tuple(message.occurred_at for message in messages)
        self._ran = (
            tuple(_running_between(rows, min(times), max(times))) if times else ()
        )
        numbers = [
            number
            for holder in holders
            if (number := rows.number(INFERENCE, holder)) is not None
        ]
        self._before: list[tuple[int, InferenceAdmission]] = []
        for number, admission in (
            _admitted_before(rows, max(numbers)) if numbers else ()
        ):
            if admission.admitted_at < min(times):
                break
            self._before.append((number, admission))
        self.handoffs = _handoffs(
            rows,
            (
                *(admission for _, admission in self._before),
                *(
                    admission
                    for holder in holders
                    if (admission := rows.sound_row(INFERENCE, holder)) is not None
                ),
                *(
                    admission
                    for entry in received
                    for input_id in _input_ids(entry)
                    for admission in rows.sound_where(INFERENCE, "input", str(input_id))
                ),
            ),
        )

    def before(self, number: int | None) -> Iterator[InferenceAdmission]:
        """Those admitted before one that took a Message of the page, newest first.

        None was admitted before the first of these Messages arrived.
        """

        return (
            admission
            for earlier, admission in self._before
            if number is not None and earlier < number
        )

    def beside(
        self, arrived: OccurredAt, received: InboxEntry
    ) -> InferenceAdmission | None:
        """The Inference in flight when an input arrived, if one was.

        A Context runs one Inference after another, so it is the first that had
        not ended by then. A later one may carry an earlier admission time, that
        of the fact it answers. One that took the input is its reader, not the
        one it arrived beside.
        """

        for admission in self._ran:
            if admission.lifecycle is None or _ended_before(admission, arrived):
                continue
            if admission.admitted_at >= arrived or _took(admission, received):
                return None
            return admission
        return None


def message_deliveries(
    rows: RowReader,
    message: PostedCommunicationMessage,
    arrivals: InferencesAtArrival,
) -> list[ChannelInferenceInboxDeliveryView]:
    """Each Inference the Message reached, in the order they were admitted."""

    received = arrivals.received[message.message_id]
    if received is None:
        return []
    context_id = context_of(rows).context_id
    # A Run's read is its delivery's phase, not a claim of the input.
    claim = (
        None
        if received.claimed_by is None or received.claimed_by.kind is InputClaimKind.RUN
        else received.claimed_by
    )
    holder = (
        rows.sound_row(INFERENCE, claim.consumer_id)
        if claim is not None and claim.kind is InputClaimKind.INFERENCE
        else None
    )
    shown = _recorded(rows, context_id, message.message_id, received, claim)
    beside = (
        None
        if received.run_deliveries
        else arrivals.beside(message.occurred_at, received)
    )
    if beside is not None:
        shown.append(
            ChannelInferenceInboxDeliveryView(
                context_id=context_id,
                inference_id=inference_public_id(beside.origin),
                phase=ChannelInferenceInboxDeliveryPhase.PENDING
                if claim is None
                else ChannelInferenceInboxDeliveryPhase.CONSUMED,
                read_by_inference_id=None
                if holder is None
                else inference_public_id(holder.origin),
                claimed_by=None if holder is not None else claim,
                inference_failed=_failed(beside),
            )
        )
    known = {delivery.inference_id for delivery in shown}
    for admission in _readers(rows, message, received, holder, arrivals):
        address = inference_public_id(admission.origin)
        if admission.lifecycle is None or address in known:
            continue
        known.add(address)
        shown.append(
            ChannelInferenceInboxDeliveryView(
                context_id=context_id,
                inference_id=address,
                phase=ChannelInferenceInboxDeliveryPhase.CONSUMED,
                read_by_inference_id=address,
                inference_failed=_failed(admission),
            )
        )
    return shown


def _recorded(
    rows: RowReader,
    context_id: ContextId,
    message_id: MessageId,
    received: InboxEntry,
    claim: InputClaim | None,
) -> list[ChannelInferenceInboxDeliveryView]:
    """What was recorded per Run, before an Inference took its input itself."""

    inferences = tuple(
        (delivery, admission)
        for delivery in received.run_deliveries
        if (admission := _recorded_inference(rows, delivery.run_id)) is not None
    )
    # The Inference opened for the Message read it for every other one.
    reading = next(
        (
            inference_public_id(admission.origin)
            for delivery, admission in inferences
            if delivery.read
            and admission.lifecycle is not None
            and admission.lifecycle.phase is InferencePhase.SUCCEEDED
            and message_id
            == (
                admission.origin.input_message_id
                if admission.communication_origin is None
                else admission.communication_origin.message_id
            )
        ),
        None,
    )
    shown = []
    for delivery, admission in inferences:
        # A claim consumes the Message without an Inference, so the delivery one
        # ended without reading stays recorded as pending.
        taken = claim if delivery.phase is RunInboxDeliveryPhase.PENDING else None
        address = InferenceAddress(str(delivery.run_id))
        shown.append(
            ChannelInferenceInboxDeliveryView(
                context_id=context_id,
                inference_id=address,
                phase=ChannelInferenceInboxDeliveryPhase(delivery.phase.value)
                if taken is None
                else ChannelInferenceInboxDeliveryPhase.CONSUMED,
                read_by_inference_id=(reading or address) if delivery.read else None,
                claimed_by=taken,
                inference_failed=_failed(admission),
            )
        )
    return shown


def _recorded_inference(rows: RowReader, run_id: RunId) -> InferenceAdmission | None:
    try:
        admission = addressed_inference(rows, run_id)
    except StoredRowInvalid:
        return None
    if admission is None:
        raise ValueError(f"A Message was delivered to an unknown Run; {run_id=!r}")
    return admission


def _handoffs(
    rows: RowReader, admissions: tuple[InferenceAdmission, ...]
) -> dict[MessageId, tuple[InferenceAdmission, ...]]:
    """Read the continuations of the whole page, one level at a time."""

    following: dict[MessageId, tuple[InferenceAdmission, ...]] = {}
    while admissions:
        ends = {
            admission.lifecycle.terminal_message_id
            for admission in admissions
            if admission.lifecycle is not None
            and admission.lifecycle.terminal_message_id is not None
        } - following.keys()
        if not ends:
            break
        rows.read_ahead(RowSet(rows=tuple((INPUT, str(end)) for end in ends)))
        continued = {
            end
            for end in ends
            if (entry := rows.sound_row(INPUT, str(end))) is not None
            and entry.name == INFERENCE_CONTEXT_FULL
        }
        rows.read_ahead(
            RowSet(lookups=tuple((INFERENCE, "input", str(end)) for end in continued))
        )
        for end in ends:
            following[end] = (
                rows.sound_where(INFERENCE, "input", str(end))
                if end in continued
                else ()
            )
        admissions = tuple(item for end in continued for item in following[end])
    return following


def _readers(
    rows: RowReader,
    message: PostedCommunicationMessage,
    received: InboxEntry,
    holder: InferenceAdmission | None,
    arrivals: InferencesAtArrival,
) -> tuple[InferenceAdmission, ...]:
    """Every Inference that took the input, in the order they were admitted.

    Those it started are found by it. One that took it beside its own input
    was admitted after it arrived, and none after the one that holds it now.
    """

    took = {
        str(admission.origin.operation_id): admission
        for input_id in _input_ids(received)
        for admission in rows.sound_where(INFERENCE, "input", str(input_id))
    }
    if holder is not None:
        identity = str(holder.origin.operation_id)
        took[identity] = holder
        for admission in arrivals.before(rows.number(INFERENCE, identity)):
            if admission.admitted_at < message.occurred_at:
                break
            if _took(admission, received):
                took[str(admission.origin.operation_id)] = admission
    pending = list(took.values())
    while pending:
        current = pending.pop()
        if current.lifecycle is None or current.lifecycle.terminal_message_id is None:
            continue
        for following in arrivals.handoffs[current.lifecycle.terminal_message_id]:
            key = str(following.origin.operation_id)
            if key not in took:
                took[key] = following
                pending.append(following)
    return tuple(sorted(took.values(), key=lambda admission: admission.admitted_at))


def _took(admission: InferenceAdmission, received: InboxEntry) -> bool:
    return not _input_ids(received).isdisjoint(
        (admission.origin.input_message_id, *admission.additional_input_ids)
    )


def _input_ids(received: InboxEntry) -> frozenset[MessageId]:
    """The id of an input, and the one it was sent under."""

    return frozenset((received.message_id, received.source_message_id))


def _failed(admission: InferenceAdmission) -> bool:
    return (
        admission.lifecycle is not None
        and admission.lifecycle.phase is InferencePhase.FAILED
    )


def _ended_before(admission: InferenceAdmission, at: OccurredAt) -> bool:
    settled = None if admission.lifecycle is None else admission.lifecycle.settled_at
    return settled is not None and settled < at


def _admitted_before(
    rows: RowReader, number: int | None
) -> Iterator[tuple[int, InferenceAdmission]]:
    """The Inferences before a row's number, or all of them, newest first."""

    while True:
        page = rows.sound(
            INFERENCE, RowPage(before=number, limit=_PAGE, newest_first=True)
        )
        yield from page
        if len(page) < _PAGE:
            return
        number = page[-1][0]


def _running_between(
    rows: RowReader, since: OccurredAt, until: OccurredAt
) -> Iterator[InferenceAdmission]:
    """The Agent's own Inferences from the one in flight at `since` to `until`."""

    first = _first_admitted_at(rows, since)
    before: list[InferenceAdmission] = []
    for _number, item in _admitted_before(rows, first):
        if item.maintenance:
            continue
        if item.lifecycle is None or _ended_before(item, since):
            break
        before.append(item)
    yield from reversed(before)
    if first is None:
        return
    after = first - 1
    while True:
        page = rows.sound(INFERENCE, RowPage(after=after, limit=_PAGE))
        for _number, admission in page:
            if admission.admitted_at >= until:
                return
            if not admission.maintenance:
                yield admission
        if len(page) < _PAGE:
            return
        after = page[-1][0]


def _first_admitted_at(rows: RowReader, at: OccurredAt) -> int | None:
    """The number of the first Inference admitted at this time or later."""

    newest = last_inference(rows)
    if newest is None or newest.admitted_at < at:
        return None
    found = rows.number(INFERENCE, str(newest.origin.operation_id))
    if found is None:
        raise LookupError("The newest Inference has no row")
    earlier = 0
    # Every row up to `earlier` was admitted before `at`, and `found` was not.
    while earlier + 1 < found:
        middle = (earlier + found) // 2
        page = rows.sound(
            INFERENCE,
            RowPage(after=earlier, before=middle + 1, limit=1, newest_first=True),
        )
        if page and page[0][1].admitted_at >= at:
            found = page[0][0]
        else:
            earlier = middle
    return found


__all__ = ["InferencesAtArrival", "message_deliveries"]
