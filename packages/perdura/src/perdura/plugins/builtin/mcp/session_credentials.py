"""The credentials one live MCP session sends, and the mask over them."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping

from perdura.abi.plugin.security import SecretMask, secret_mask

type TokenRenewal = Callable[[str, bool], Awaitable[str | None]]
"""Takes the sent token and whether the server refused it."""


class SessionCredentials:
    """Every value a session has sent stays masked, also after its renewal.

    `token` is the Bearer token of a server that has a renewal, else None.
    """

    def __init__(
        self,
        sent: tuple[str, ...] = (),
        derived: tuple[str, ...] = (),
        *,
        token: str | None = None,
        renew: TokenRenewal | None = None,
    ) -> None:
        self.sent = sent
        self.derived = derived
        self.token = token if renew is not None else None
        self._renew = renew
        self.ended = False
        # Set by the session's worker, which ends itself with the error.
        self.end_session: Callable[[Exception], None] = lambda error: None

    @property
    def mask(self) -> SecretMask:
        return secret_mask(self.sent, derived=self.derived)

    def end(self, error: Exception) -> None:
        """The server accepts no token of this session any more."""

        self.ended = True
        self.end_session(error)

    async def renew(self, *, refused: bool) -> None:
        """Take the Host's newer token, when there is one."""

        if self._renew is None or self.token is None:
            return
        token = await self._renew(self.token, refused)
        if token is not None:
            self.sent = tuple(dict.fromkeys((*self.sent, token)))
            self.token = token


def bearer_token(headers: Mapping[str, str]) -> str | None:
    for name, value in headers.items():
        scheme, _, token = value.strip().partition(" ")
        if name.casefold() == "authorization" and scheme.casefold() == "bearer":
            return token.strip() or None
    return None


__all__ = ["SessionCredentials", "TokenRenewal", "bearer_token"]
