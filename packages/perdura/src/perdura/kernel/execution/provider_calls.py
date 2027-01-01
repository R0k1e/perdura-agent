"""The provider calls one open model request has made so far."""

from dataclasses import dataclass, field

from perdura.abi.plugin.provider import ModelCompletion, ProviderAttempt, UsageMetrics
from pydantic import BaseModel, ConfigDict


class InterruptedCall(BaseModel):
    """A call whose request ended before its answer took effect.

    It is unmeasured unless the provider had already answered.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    usage: UsageMetrics | None = None


@dataclass
class ProviderCallLog:
    """Filled while the request runs, so an interruption can state its calls.

    Only the task that makes the request writes it; whoever ends the request
    reads it on the same event loop.
    """

    _ended: list[ProviderAttempt] = field(default_factory=list)
    _unsettled: InterruptedCall | None = None

    @property
    def ended(self) -> tuple[ProviderAttempt, ...]:
        """The calls that ended with a provider error, oldest first."""

        return tuple(self._ended)

    @property
    def interrupted(self) -> InterruptedCall | None:
        """The last call, if the request ended now without its outcome."""

        return self._unsettled

    def start(self) -> None:
        self._unsettled = InterruptedCall()

    def end(self, *calls: ProviderAttempt) -> None:
        self._unsettled = None
        self._ended.extend(calls)

    def answer(self, completion: ModelCompletion) -> None:
        """A call answered; until its turn commits, an interruption drops it."""

        self.end(*completion.prior_attempts)
        self._unsettled = InterruptedCall(usage=completion.usage)


__all__ = ["InterruptedCall", "ProviderCallLog"]
