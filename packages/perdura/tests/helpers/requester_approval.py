"""Reject unexpected IM requester routes in fixtures without an IM source."""

from perdura.app.prepared_communication_targets import (
    ApprovalAsker,
    PreparedRequesterApprovalRoute,
    RequesterNotice,
)
from perdura.kernel.communication.models import CommunicationEndpoint
from perdura.kernel.context.state import ContextState
from perdura.primitive.identities import MessageId


class UnexpectedRequesterApprovalTargets:
    async def prepare(
        self, state: ContextState, asker: ApprovalAsker, reader: CommunicationEndpoint
    ) -> PreparedRequesterApprovalRoute | None:
        raise AssertionError("This fixture has no authenticated IM requester source")

    async def notices(
        self, state: ContextState, asker: ApprovalAsker, request_message_id: MessageId
    ) -> tuple[RequesterNotice, ...]:
        raise AssertionError("This fixture has no authenticated IM requester source")
