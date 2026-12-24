"""Reject unexpected IM requester routes in fixtures without an IM source."""

from perdura.app.prepared_communication_targets import PreparedRequesterApprovalRoute
from perdura.kernel.communication.models import CommunicationEndpoint
from perdura.kernel.context.code_run_state import ContextInferenceOrigin
from perdura.kernel.context.state import ContextState


class UnexpectedRequesterApprovalTargets:
    async def prepare(
        self,
        state: ContextState,
        asker: ContextInferenceOrigin,
        reader: CommunicationEndpoint,
    ) -> PreparedRequesterApprovalRoute | None:
        raise AssertionError("This fixture has no authenticated IM requester source")
