"""The one marker of a Command refused before anything was written."""


class CommandRefusal(Exception):
    """One request was refused by the pure decision phase.

    Authorization, decision and pre-reduction run before the log append, so a
    refusal leaves the owner's state untouched: it fails its request and never
    faults the owning Actor. Domain refusal types inherit this marker; the
    domain Command pipeline wraps an untyped decision-phase ``ValueError`` or
    ``LookupError`` in :class:`CommandDecisionRefused`.
    """


class CommandDecisionRefused(CommandRefusal, ValueError):
    """An untyped domain error raised by the pure decision phase.

    The original exception is the ``__cause__``.
    """


__all__ = ["CommandDecisionRefused", "CommandRefusal"]
