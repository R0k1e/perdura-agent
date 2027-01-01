"""What the running Host cannot give now, said in words a person can read."""


class HostUnavailableError(RuntimeError):
    """The running Host cannot give what was asked; the text says why."""


class InstanceRootUnavailableError(HostUnavailableError):
    """The running Host no longer owns its original Instance directory."""


class DiagnosisUnavailableError(HostUnavailableError):
    """No diagnosis can be made now."""
