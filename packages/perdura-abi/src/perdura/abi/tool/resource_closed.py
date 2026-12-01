"""The one typed failure for a call on a resource that has been closed.

A browser session, shell session, MCP session or IM setup session, once closed
or crashed, refuses every later call with this error, whichever layer notices:
the Handle's own state in the sandbox or the driver's registry on the Host. It
is the typed form of the ``resource_closed`` Refusal kind, and its Agent
sentence is composed here and nowhere else.
"""

from __future__ import annotations

from perdura.abi.tool.handle_status import SessionState
from perdura.abi.tool.results import KernelError


def closed_resource_sentence(
    resource: str, reason: SessionState, *, call: str | None = None
) -> str:
    state = "disconnected" if reason is SessionState.CRASHED else "closed"
    subject = resource if call is None else f"{resource}.{call}"
    return (
        f"{subject}: this session is {state}; no call ran. "
        f"Acquire a new {resource} to continue."
    )


class ResourceClosed(KernelError):
    """A call named a held resource that its holder had and that has since ended.

    Expected: the Agent is told nothing ran and to acquire a new resource.
    ``resource`` names the kind of resource (a Handle type or a driver's own
    word) and ``reason`` is the recorded ending, so a crash and the Agent's own
    close stay distinct, and neither is the refusal of a resource another
    Context holds.
    """

    def __init__(
        self,
        *,
        resource: str,
        reason: SessionState = SessionState.CLOSED,
        identity: dict[str, str] | None = None,
        sentence: str | None = None,
    ) -> None:
        if reason is SessionState.OPEN:
            raise ValueError("an ended resource cannot be open")
        self.resource = resource
        self.reason = reason
        self.identity = dict(identity or {})
        self._sentence = sentence or closed_resource_sentence(resource, reason)
        super().__init__(self._sentence)

    @property
    def code(self) -> str:
        return f"{self.resource}_{self.reason.value}"

    @property
    def agent_sentence(self) -> str:
        return self._sentence
