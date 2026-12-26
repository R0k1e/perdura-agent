"""What the running Host cannot give now, said in words a person can read."""


class InstanceRootUnavailableError(RuntimeError):
    """The running Host no longer owns its original Instance directory."""


class DiagnosisUnavailableError(RuntimeError):
    """No diagnosis can be made now; the text says why."""
