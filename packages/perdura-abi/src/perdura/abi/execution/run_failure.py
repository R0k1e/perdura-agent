"""Agent-requested execution failure crossing the sandbox boundary."""

from __future__ import annotations


class RunFailed(Exception):
    """Raise only when nothing usable remains; return the finished parts, not only the gap.

    ``raise RunFailed('one-line reason')`` fails this execution once. Raise it
    only when the asked-for thing does not exist, or every required part is
    impossible. When some required parts are done and one part cannot be
    produced, deliver the completed parts. Do not discard finished work.

    It fails the execution when it leaves the Step uncaught, wherever it was raised;
    a ``RunFailed`` the Step's own code catches fails nothing. The reason is one
    line of at most 200 characters and is what the caller reads as the failure.

    The first line is the whole of what a class page shows, so it carries the
    definition.
    """

    # The exception is the sandbox-to-host control signal. It is deliberately
    # separate from the durable ``run.failed`` payload, which stays a
    # Context-owned Message model built at the execution transition boundary.

    def __init__(self, reason: str) -> None:
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError("RunFailed reason must be non-empty text")
        stripped = reason.strip()
        if "\n" in stripped or "\r" in stripped:
            raise ValueError("RunFailed reason must be one line")
        if len(stripped) > 200:
            raise ValueError("RunFailed reason must be at most 200 characters")
        self.reason = stripped
        super().__init__(self.reason)


__all__ = ["RunFailed"]
