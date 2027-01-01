"""State the inputs a Context could not take or answer, when no sender can be told."""

from __future__ import annotations

from collections.abc import Callable
from enum import StrEnum
from time import time
from typing import Protocol

from perdura.abi.runtime_diagnostics import (
    RuntimeDiagnosticCode,
    RuntimeDiagnosticDraft,
    RuntimeDiagnosticSeverity,
)
from perdura.app.context_actor_access import ContextRuntimeUnavailableError
from perdura.primitive.identities import ContextId


class RefusedInputKind(StrEnum):
    TIMER = "timer"
    FILE = "file"
    MESSAGE = "message"
    WEBHOOK = "webhook"
    WAITING = "waiting"


class RefusedInputSink(Protocol):
    def publish(self, diagnostic: RuntimeDiagnosticDraft) -> None: ...


class RefusedInputs:
    """One diagnostic for each kind of input, until the Context works again."""

    def __init__(
        self, diagnostics: RefusedInputSink, *, clock: Callable[[], float] = time
    ) -> None:
        self._diagnostics = diagnostics
        self._clock = clock
        self._stated: dict[ContextId, set[RefusedInputKind]] = {}

    def refused(
        self,
        context_id: ContextId,
        kind: RefusedInputKind,
        what: str,
        error: ContextRuntimeUnavailableError,
    ) -> None:
        """State ``what`` happened and why, never what the input says."""

        stated = self._stated.setdefault(context_id, set())
        if kind in stated:
            return
        stated.add(kind)
        self._diagnostics.publish(
            RuntimeDiagnosticDraft(
                severity=RuntimeDiagnosticSeverity.ERROR,
                code=RuntimeDiagnosticCode.CONTEXT_RESIDENCY_FAILED,
                occurred_at=self._clock(),
                context_id=context_id,
                summary=f"{what} {error.agent_sentence}",
            )
        )

    def works(self, context_id: ContextId) -> None:
        """An input can be answered again, so the next refusal is news."""

        self._stated.pop(context_id, None)


__all__ = ["RefusedInputKind", "RefusedInputSink", "RefusedInputs"]
