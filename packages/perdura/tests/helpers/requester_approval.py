"""Reject unexpected IM requester routes in fixtures without an IM source."""

from perdura.app.prepared_communication_targets import PreparedRequesterApprovalRoute
from perdura.kernel.communication.models import CommunicationEndpoint
from perdura.kernel.context.state import ContextState
from perdura.primitive.identities import RunId


class UnexpectedRequesterApprovalTargets:
    async def prepare(
        self, state: ContextState, run_id: RunId, reader: CommunicationEndpoint
    ) -> PreparedRequesterApprovalRoute | None:
        raise AssertionError("This fixture has no authenticated IM requester source")
