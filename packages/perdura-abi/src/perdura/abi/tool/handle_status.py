"""The state vocabularies a Handle's capabilities own, one enum per capability."""

from __future__ import annotations

from enum import StrEnum, unique

from perdura.abi.json import JsonObject
from pydantic import BaseModel, ConfigDict


@unique
class HandleIdentityKind(StrEnum):
    CODE = "code"
    SHELL_INVOCATION = "shell_invocation"
    MCP_CALL = "mcp_call"
    WEB_DOWNLOAD = "web_download"
    RUNTIME_INSTALL = "runtime_install"
    RUNTIME_PACKAGE = "runtime_package"
    WEB_SEARCH = "web_search"
    WEB_REQUEST = "web_request"
    EMAIL_CONNECT = "email_connect"
    IM_SETUP = "im_setup"
    IM_ACTIVATION = "im_activation"
    # Readiness recorded for a creator's goal result before Contexts lost
    # their goal; no Handle produces it now, and recorded facts still decode.
    CONTEXT_GOAL = "context_goal"
    BROWSER_WAIT = "browser_wait"


@unique
class HandleCapability(StrEnum):
    """The lifecycles a Handle can declare, one per state vocabulary below."""

    REFERENCE = "reference"
    SESSION = "session"
    RESULT = "result"


@unique
class ReferenceState(StrEnum):
    """Is this reference still pointing at something? Every Handle answers."""

    PRESENT = "present"
    """The authority answered about this identity -> keep using the name."""

    GONE = "gone"
    """The authority says no such object exists -> stop referring to it."""

    UNKNOWN = "unknown"
    """No authority could be reached -> the reference may still be live.

    Never collapsed into ``GONE``: one says the object is not there, the other
    says nobody could tell us, and treating the second as the first discards a
    live reference.
    """


@unique
class SessionState(StrEnum):
    """Is it still open? Declared by a Handle whose ``close`` ends the reference."""

    OPEN = "open"
    """The session accepts work -> use it."""

    CLOSED = "closed"
    """Its owner ended it -> start no further work through it."""

    CRASHED = "crashed"
    """It died without being asked to -> acquire a new one."""


@unique
class ResultState(StrEnum):
    """Has the result arrived? Declared by a Handle with ``get`` or ``cancel``."""

    PENDING = "pending"
    """No ending is recorded yet -> its row says how long it has run.

    The ending arrives as a handle.ready notice, and the state follows it at
    the next Step.
    """

    COMPLETED = "completed"
    """It ended leaving something to read -> read the result.

    Success and failure alike: a failure the object produced is a result. The
    state says the work ended, not whether the result was read.
    """

    CANCELLED = "cancelled"
    """It was stopped and owes nothing -> ``await`` raises rather than answers."""


class HandleStates(BaseModel):
    """The states one Handle's declared capabilities currently report.

    A capability the Handle does not declare has no state here, which is why the
    session and result members are absent rather than defaulted.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    reference: ReferenceState = ReferenceState.PRESENT
    session: SessionState | None = None
    result: ResultState | None = None

    def capabilities(self) -> frozenset[HandleCapability]:
        declared = {HandleCapability.REFERENCE}
        if self.session is not None:
            declared.add(HandleCapability.SESSION)
        if self.result is not None:
            declared.add(HandleCapability.RESULT)
        return frozenset(declared)

    def projection(self) -> JsonObject:
        """Render only the capabilities this Handle has, for agent-visible JSON.

        A capability the Handle does not declare is absent rather than null:
        a null would name a lifecycle it does not have.
        """

        return self.model_dump(mode="json", exclude_none=True)

    def describe(self) -> str:
        """Render every state this Handle has, in capability declaration order."""

        declared = [self.reference.value]
        if self.session is not None:
            declared.append(self.session.value)
        if self.result is not None:
            declared.append(self.result.value)
        return ",".join(declared)


def handle_state_summary(kind: str, states: HandleStates) -> str:
    """The summary text of one Handle's states.

    The one author of that text: the sandbox calls it for the states a Handle
    carries and the Host for the states it resolved, so an observation the Host
    refreshed equals the one the sandbox reports after applying the same
    states.
    """

    return f"{kind} handle is {states.describe()}"


__all__ = [
    "HandleCapability",
    "HandleIdentityKind",
    "HandleStates",
    "ReferenceState",
    "ResultState",
    "SessionState",
    "handle_state_summary",
]
