"""Host-wide loss of durable runtime authority."""


class InstanceRootUnavailableError(RuntimeError):
    """The running Host no longer owns its original Instance directory."""
