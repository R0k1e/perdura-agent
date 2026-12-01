from perdura.abi.plugin.interaction import Interaction
from perdura.primitive.identities import EndpointId


class AcceptingInteractionSupport:
    def require_interaction_supported(
        self,
        *,
        endpoint_id: EndpointId,
        interaction: Interaction,
    ) -> None:
        del endpoint_id, interaction


class RejectingInteractionSupport:
    def __init__(self, error: Exception) -> None:
        self.error = error
        self.calls: list[tuple[EndpointId, Interaction]] = []

    def require_interaction_supported(
        self,
        *,
        endpoint_id: EndpointId,
        interaction: Interaction,
    ) -> None:
        self.calls.append((endpoint_id, interaction))
        raise self.error
