"""Operation authority for the IM Plugin's host-facing surface."""

from enum import StrEnum, unique


@unique
class IMOperation(StrEnum):
    ACTIVATE_FOR_CONTEXT = "im.activate_for_context"
    LIST_CONFIGURED = "im.list_configured"
    LIST_SESSIONS = "im.list_sessions"
    DISCONNECT = "im.disconnect"
    SETUP_BEGIN = "im.setup.begin"
    SETUP_REFRESH = "im.setup.refresh"
    SETUP_SETTLE = "im.setup.settle"
    SETUP_CANCEL = "im.setup.cancel"
    # The Handle operation one pending activation is recorded as, and its stop.
    ACTIVATION = "im.activation"
    ACTIVATION_CANCEL = "im.activation.cancel"


__all__ = ["IMOperation"]
