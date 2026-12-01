"""Dashboard Context scheduling contracts."""

from perdura.contracts.context_control import (
    ContextControlRequest,
    ContextSchedulingView,
)


class DashboardContextControlRequest(ContextControlRequest):
    pass


class DashboardContextSchedulingView(ContextSchedulingView):
    pass
