"""Public Context scheduling contracts."""

from perdura.contracts.context_control import (
    ContextControlRequest,
    ContextSchedulingView,
)


class PublicContextControlRequest(ContextControlRequest):
    pass


class PublicContextSchedulingView(ContextSchedulingView):
    pass
