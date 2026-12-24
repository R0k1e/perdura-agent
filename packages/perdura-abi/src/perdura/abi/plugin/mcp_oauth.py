"""Credential contract shared by MCP transports and the OAuth application.

The transport adapter that opens an HTTP/SSE MCP session and the application
service that owns operator grants answer the same question — whether a remote
MCP request carries the credential its server owes — so the question has one
home neither of them owns.

A server owes a credential when its origin says it does, or when its
configuration states an `Authorization` header. Any other HTTP server needs
none as far as this boundary knows, and what it answers decides.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Protocol

from perdura.abi.execution.agent_failure import OperationRefused
from perdura.abi.plugin.runtime_settings import McpTransport
from perdura.abi.tool.results import KernelError
from perdura.primitive.identities import ContextId


class McpOAuthAuthorizationRequired(KernelError):
    """A remote MCP request has no usable operator grant."""

    def __init__(self, connect_id: str) -> None:
        self.connect_id = connect_id
        super().__init__(
            "MCP server requires operator authorization; "
            f"connect_id={connect_id!r} status='needs_authorization'; "
            "the operator authorizes it from the server's entry in Dashboard "
            "Plugins, or adds its credential to the server's headers"
        )


class McpOAuthRenewalUnavailable(OperationRefused):
    """The sign-in still stands, but its token could not be renewed just now."""

    def __init__(self, connect_id: str) -> None:
        super().__init__(
            "mcp: the sign-in token of this server ended, and its authorization "
            "server did not renew it just now; no call ran. Connect again later. If this "
            "stays, the operator signs in again from the server's entry in "
            "Dashboard Plugins.",
            details={"connect_id": connect_id},
        )


class McpSignIn(Protocol):
    """The Host's owner of the tokens that an operator's sign-in obtained."""

    async def renewed(
        self,
        *,
        connect_id: str,
        context_id: ContextId,
        secret_names: frozenset[str],
        token: str,
        refused: bool,
    ) -> str | None:
        """The token this Context sends in place of `token`, or None to keep it.

        `secret_names` are the references the server's configuration resolved;
        a sign-in that stored its token under another name answers None. Without
        `refused` the Host renews only a token that is about to end.
        """
        ...


class McpOAuthTransportAuthorization:
    """Normalize the credential boundary used by remote MCP transports."""

    @staticmethod
    def require_bearer_header(
        *,
        connect_id: str,
        transport: McpTransport,
        headers: Mapping[str, str],
        credential_required: bool,
    ) -> None:
        if transport is McpTransport.STDIO:
            return
        authorization = next(
            (
                value
                for name, value in headers.items()
                if name.casefold() == "authorization"
            ),
            None,
        )
        if authorization is None and not credential_required:
            return
        scheme, separator, token = (
            authorization.strip().partition(" ")
            if authorization is not None
            else ("", "", "")
        )
        if scheme.casefold() != "bearer" or not separator or not token.strip():
            raise McpOAuthAuthorizationRequired(connect_id)

    @staticmethod
    def is_authorized(
        *,
        connect_id: str,
        transport: McpTransport,
        headers: Mapping[str, str],
        credential_required: bool,
    ) -> bool:
        """Whether a request to this server carries the credential it owes now.

        The one predicate for whether a server can currently be called:
        `require_bearer_header` is the check, this is its answer as a value.
        """

        try:
            McpOAuthTransportAuthorization.require_bearer_header(
                connect_id=connect_id,
                transport=transport,
                headers=headers,
                credential_required=credential_required,
            )
        except McpOAuthAuthorizationRequired:
            return False
        return True

    @staticmethod
    def raise_for_status(*, connect_id: str, status_code: int) -> None:
        if status_code == 401:
            raise McpOAuthAuthorizationRequired(connect_id)


__all__ = [
    "McpOAuthAuthorizationRequired",
    "McpOAuthRenewalUnavailable",
    "McpOAuthTransportAuthorization",
    "McpSignIn",
]
