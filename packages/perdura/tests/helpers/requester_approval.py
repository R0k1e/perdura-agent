"""Reject unexpected IM requester routes in fixtures without an IM source."""

from perdura.app.outside_conversations import RequesterConversation
from perdura.app.prepared_communication_targets import PreparedRequesterApprovalRoute
from perdura.kernel.communication.models import CommunicationEndpoint
from perdura.kernel.context.now import ContextNow


class UnexpectedRequesterApprovalTargets:
    async def prepare(
        self,
        now: ContextNow,
        asked: RequesterConversation,
        reader: CommunicationEndpoint,
    ) -> PreparedRequesterApprovalRoute | None:
        raise AssertionError("This fixture has no authenticated IM requester source")
