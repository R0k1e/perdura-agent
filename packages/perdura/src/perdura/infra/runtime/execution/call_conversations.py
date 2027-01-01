"""The Channels and the people one call may reach."""

from dataclasses import dataclass

from perdura.app.prepared_communication_targets import RequesterApprovalTargets
from perdura.infra.runtime.execution.recorded_call import RecordedCall
from perdura.infra.runtime.execution.run_communication_operations import (
    RunCommunicationOperations,
    RunIMAdmission,
)
from perdura.infra.runtime.execution.run_interaction_operations import (
    InteractionSupportPort,
    RunInteractionOperations,
)
from perdura.kernel.context.filesystem import ContextFilesystemProjection


@dataclass(frozen=True)
class CallConversations:
    filesystem: ContextFilesystemProjection
    im_admission: RunIMAdmission
    interaction_support: InteractionSupportPort
    requester_targets: RequesterApprovalTargets

    def communication(
        self, call: RecordedCall, goal_epoch: int | None = None
    ) -> RunCommunicationOperations:
        return RunCommunicationOperations(
            call, self.filesystem, self.im_admission, call.source(goal_epoch)
        )

    def interactions(
        self, call: RecordedCall, goal_epoch: int | None = None
    ) -> RunInteractionOperations:
        """What asks a person for this call, its permissions included."""

        return RunInteractionOperations(
            call,
            call.source(goal_epoch),
            self.communication(call, goal_epoch),
            self.interaction_support,
            call.live_permissions,
            self.requester_targets,
        )
