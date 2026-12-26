"""IMAP and SMTP carried over the owner of an operator-configured endpoint.

``imaplib`` and ``smtplib`` are synchronous clients built on a real socket:
they call ``sendall``, ``makefile`` and — for STARTTLS —
``ssl.SSLContext.wrap_socket``, which needs a kernel socket underneath. A
socketpair gives them one, and its far end is carried to and from the byte
stream the Host egress owner opened, so the endpoint an operator wrote is
dialled by its owner and every stream is framed by the one shared
``NetworkStreamPolicy``. TLS runs inside that carried socket, which keeps the
handshake end to end between this process and the mail server and validates it
against the trust anchor this connection carries.

The sole authority for building an Email IMAP or SMTP client: nothing else in
this plugin constructs a mail socket.
"""

from __future__ import annotations

import contextlib
import imaplib
import re
import smtplib
import socket
import ssl
from base64 import b64decode
from collections.abc import Callable
from importlib.metadata import version

import anyio
from anyio.abc import TaskStatus
from anyio.from_thread import BlockingPortal, start_blocking_portal
from loguru import logger
from perdura.abi.execution.network import (
    DEFAULT_NETWORK_STREAM_POLICY,
    NetworkByteStream,
    NetworkDestinationRequirement,
    NetworkStreamPolicy,
)
from perdura.abi.plugin.email import EmailSecurity
from perdura.abi.plugin.host_egress import (
    HostConfiguredEgressFactory,
    HostConfiguredEgressPort,
)
from perdura.abi.plugin.security import secret_mask
from perdura.abi.plugin.upstream_error import masked_text
from perdura.plugins.builtin.email.mail_worker import finish_mail_cleanup
from perdura.plugins.gateway.common.attachments import MAX_INGRESS_BYTES
from pydantic import BaseModel, ConfigDict, ValidationError

_CARRIED_READ_BYTES = 64 * 1024
"""One read from the local socketpair.

``NetworkStreamPolicy.block_bytes`` is the ceiling on a transport block, not an
allocation size, so a read of the local hop is sized for the local hop.
"""


type SocketOpened = Callable[[Callable[[], None]], None]
"""Takes what closes one socket, before anything waits on that socket."""

_BEARER_VALUE_PATTERN = r"[A-Za-z0-9._~+/=-]+"
_BEARER = re.compile(
    rf"\bbearer(?:[ \t]+|%20|\+){_BEARER_VALUE_PATTERN}", re.IGNORECASE
)
_SASL_DELIMITER = r"(?:\x01|\\x01|%01)"
_XOAUTH2 = re.compile(
    rf"\buser=[^\s\x01]+?{_SASL_DELIMITER}auth={_BEARER.pattern}"
    rf"(?:{_SASL_DELIMITER}){{0,2}}",
    re.IGNORECASE,
)
_TOKEN_FIELD = re.compile(
    rf"""\b(?:access_token|refresh_token|id_token)["']?\s*[:=]\s*["']?{_BEARER_VALUE_PATTERN}""",
    re.IGNORECASE,
)
_JWT = re.compile(r"\beyJ[\w-]+\.[\w-]+\.[\w-]+", re.ASCII)
_BASE64_WORD = re.compile(r"[A-Za-z0-9+/_-]+={0,2}")


def _safe_oauth_reply(text: str, access: str) -> str:
    credentials = list(secret_mask((access,)).forms)
    patterns = (_XOAUTH2, _BEARER, _TOKEN_FIELD, _JWT)
    for pattern in patterns:
        credentials.extend(match[0] for match in pattern.finditer(text))
    for match in _BASE64_WORD.finditer(text):
        word = match[0]
        try:
            decoded = b64decode(
                word + "=" * (-len(word) % 4), altchars=b"-_", validate=True
            ).decode("utf-8")
        except ValueError:
            continue
        if (access and access in decoded) or any(
            pattern.search(decoded) for pattern in patterns
        ):
            credentials.append(word)
    return masked_text(text, sorted(credentials, key=len, reverse=True))


class _OAuthErrorChallenge(BaseModel):
    model_config = ConfigDict(frozen=True, hide_input_in_errors=True)

    status: str | int | None = None
    scope: str | None = None


def _safe_oauth_challenge(data: bytes, access: str) -> _OAuthErrorChallenge | None:
    try:
        challenge = _OAuthErrorChallenge.model_validate_json(data)
    except ValidationError:
        return None
    status = (
        _safe_oauth_reply(challenge.status, access)
        if isinstance(challenge.status, str)
        else challenge.status
    )
    scope = (
        None if challenge.scope is None else _safe_oauth_reply(challenge.scope, access)
    )
    if status is None and scope is None:
        return None
    return _OAuthErrorChallenge(status=status, scope=scope)


class MailOAuthServerReply(BaseModel):
    model_config = ConfigDict(frozen=True)

    code: int | str
    text: str
    challenge: _OAuthErrorChallenge | None = None


class MailOAuthAuthenticationRefused(Exception):
    """An authentication refusal carrying only a sanitized server reply."""

    def __init__(self, summary: str, reply: MailOAuthServerReply | None = None) -> None:
        super().__init__(summary)
        self.reply = reply
        # What the refused attempt presented, for the person reading the refusal.
        self.user: str | None = None
        self.granted_scope: str | None = None


def _xoauth2_response(username: str, access: str) -> str:
    if any(character in username or character in access for character in "\x01\r\n"):
        raise MailOAuthAuthenticationRefused("Invalid Microsoft mail credentials")
    return f"user={username}\x01auth=Bearer {access}\x01\x01"


def identify_imap_client(client: imaplib.IMAP4) -> None:
    _, advertised = client.response("CAPABILITY")
    current = next((data for data in reversed(advertised) if data is not None), None)
    supports_id = (
        "ID" in client.capabilities
        if current is None
        else b"ID" in current.upper().split()
    )
    if supports_id:
        package_version = version("perdura")
        try:
            client.xatom("ID", f'("name" "Perdura" "version" "{package_version}")')
        except imaplib.IMAP4.error:
            raise OSError("IMAP client identification failed") from None


def mail_connect_timeout_seconds(
    policy: NetworkStreamPolicy = DEFAULT_NETWORK_STREAM_POLICY,
) -> float:
    """The one total bound on establishing one mail connection.

    Establishing an endpoint is what ``connect_timeout_seconds`` already
    bounds everywhere else, so a mail connect takes its total deadline from
    the same number rather than inventing a second one. The adapter enforces
    it over the worker thread that opens the clients, and the driver states
    the same number as the durable operation's timeout; the Host binds one
    policy, so both readings are one number.
    """

    return policy.connect_timeout_seconds


def close_mail_socket(client: imaplib.IMAP4 | smtplib.SMTP) -> None:
    """Release the carried socket a blocking mail call is waiting on.

    Closing the carried end delivers end of stream to the blocking client --
    including a client whose socket has since been TLS-wrapped, because the
    wrap took over the far end of the same socketpair -- which is how a
    cancellation ends a call that would otherwise wait for its read timeout.
    """

    carried = getattr(client, "egress_socket", None)
    if isinstance(carried, EmailEgressSocket):
        carried.close()


def set_mail_read_timeout(
    client: imaplib.IMAP4 | smtplib.SMTP,
    seconds: float,
) -> None:
    """Re-bound the blocking reads of a client that has finished connecting.

    Read from the socket the client itself holds rather than the one the
    carrier opened: a TLS handshake detaches the original and hands the client
    an ``ssl.SSLSocket`` over the same descriptor.
    """

    client_socket = getattr(client, "sock", None)
    if isinstance(client_socket, socket.socket):
        client_socket.settimeout(seconds)


def mail_egress(
    egress: HostConfiguredEgressFactory,
    *,
    host: str,
    port: int,
    location: str,
) -> HostConfiguredEgressPort:
    """The owner of one configured mail endpoint, validated where it is read.

    A malformed host or port fails here — where an operator's configuration is
    parsed — rather than at the first connection attempt.
    """

    try:
        endpoint = NetworkDestinationRequirement(
            host=host,
            port=port,
        )
    except ValidationError as error:
        raise ValueError(
            f"transport.py:mail_egress: {location} does not name a reachable "
            f"endpoint; host={host!r} port={port!r} cause={error}"
        ) from error
    return egress(endpoint)


async def _carry_upstream(stream: NetworkByteStream, carried: socket.socket) -> None:
    """Move what the blocking client wrote into the upstream stream."""

    while True:
        await anyio.wait_readable(carried)
        try:
            block = carried.recv(_CARRIED_READ_BYTES)
        except BlockingIOError:
            continue
        except OSError:
            # The client released its end; there is nothing left to carry.
            return
        if not block:
            await stream.send_eof()
            return
        await stream.send(block)


async def _write_carried(carried: socket.socket, block: bytes) -> None:
    view = memoryview(block)
    written = 0
    while written < len(view):
        try:
            sent = carried.send(view[written:])
        except BlockingIOError:
            await anyio.wait_writable(carried)
            continue
        written += sent


async def _carry_downstream(stream: NetworkByteStream, carried: socket.socket) -> None:
    """Move what the upstream answered to the blocking client."""

    while True:
        try:
            block = await stream.receive()
        except TimeoutError:
            # The policy's idle bound reaches the blocking client as its own
            # socket timeout, where the protocol can act on it: an IMAP IDLE
            # ends with DONE on this same connection. Giving up here as well
            # would close a connection its client is still using.
            continue
        if not block:
            with contextlib.suppress(OSError):
                carried.shutdown(socket.SHUT_WR)
            return
        try:
            await _write_carried(carried, block)
        except OSError:
            # The client released its end; there is nothing left to carry.
            return


async def _carry(
    egress: HostConfiguredEgressPort,
    carried: socket.socket,
    *,
    task_status: TaskStatus[None],
) -> None:
    """Hold one upstream stream open and move bytes in both directions."""

    endpoint = f"{egress.endpoint.host}:{egress.endpoint.port}"
    async with egress.open_tcp(egress.endpoint) as stream:
        task_status.started()
        try:
            async with anyio.create_task_group() as carriers:
                carriers.start_soon(_carry_upstream, stream, carried)
                carriers.start_soon(_carry_downstream, stream, carried)
        except Exception as error:
            logger.opt(exception=error).warning(
                "[email] egress stream ended endpoint={!r} exception_type={!r}",
                endpoint,
                type(error).__qualname__,
            )
        finally:
            # The blocking client waits on a socket, not on this task, so an
            # upstream that ends for any reason must reach it as end of stream.
            with contextlib.suppress(OSError):
                carried.shutdown(socket.SHUT_RDWR)


class EmailEgressSocket:
    """One blocking socket carried by one operator-configured egress stream.

    Owns the event loop that carries it, so releasing this releases the
    upstream stream, both ends of the socketpair and that loop.
    """

    def __init__(
        self,
        egress: HostConfiguredEgressPort,
        *,
        read_timeout_seconds: float | None = None,
        opened: SocketOpened | None = None,
    ) -> None:
        endpoint = egress.endpoint
        port = endpoint.port
        if port is None:
            raise ValueError(
                "transport.py:EmailEgressSocket.__init__: a configured mail "
                "endpoint needs a concrete port; expected 1-65535, got none; "
                f"host={endpoint.host!r}"
            )
        self._endpoint = endpoint
        self._port = port
        self._closed = False
        carried, client = socket.socketpair()
        self._carried = carried
        self._client = client
        self._portal_context = start_blocking_portal(
            name=f"email-egress-{endpoint.host}-{port}"
        )
        self._portal: BlockingPortal = self._portal_context.__enter__()
        if opened is not None:
            # Before the dial and the greeting, which both wait for the server.
            opened(self.close)
        try:
            carried.setblocking(False)
            # Every blocking read and write the mail client makes is bounded by
            # the one policy that frames the stream underneath it. A client
            # still being connected is bounded by what remains of the connect
            # deadline instead, which is never longer.
            client.settimeout(
                egress.policy.idle_timeout_seconds
                if read_timeout_seconds is None
                else read_timeout_seconds
            )
            self._portal.start_task(_carry, egress, carried)
        except Exception as error:
            finish_mail_cleanup(self.close, phase="failed egress acquisition")
            raise OSError(
                "transport.py:EmailEgressSocket.__init__: the configured mail "
                f"endpoint could not be opened; endpoint={endpoint.host}:{port} "
                f"cause={type(error).__qualname__}: {error}"
            ) from error

    @property
    def host(self) -> str:
        """The literal host an operator wrote, never a Run's reading of it."""

        return self._endpoint.host

    @property
    def port(self) -> int:
        return self._port

    @property
    def client_socket(self) -> socket.socket:
        """The end a blocking mail client owns once it has been handed over."""

        return self._client

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        finish_mail_cleanup(
            self._stop_portal,
            phase="egress portal stop",
        )
        finish_mail_cleanup(
            self._release_portal,
            phase="egress portal release",
        )
        finish_mail_cleanup(self._carried.close, phase="egress carried socket close")
        finish_mail_cleanup(self._client.close, phase="egress client socket close")

    def _stop_portal(self) -> None:
        self._portal.call(self._portal.stop, True)

    def _release_portal(self) -> None:
        self._portal_context.__exit__(None, None, None)


def _implicit_tls_context(
    security: EmailSecurity,
    ssl_context: ssl.SSLContext,
) -> ssl.SSLContext | None:
    if security is EmailSecurity.TLS:
        return ssl_context
    return None


class _EgressIMAP4(imaplib.IMAP4):
    """``imaplib`` over one carried socket instead of one it opens itself."""

    def __init__(
        self,
        egress_socket: EmailEgressSocket,
        *,
        implicit_tls: ssl.SSLContext | None,
    ) -> None:
        self._egress_socket = egress_socket
        self._implicit_tls = implicit_tls
        self._oauth_refusal: (
            Callable[[str, bytes], MailOAuthAuthenticationRefused] | None
        ) = None
        super().__init__(host=egress_socket.host, port=egress_socket.port)

    def authenticate_oauth(self, username: str, access: str) -> None:
        response = _xoauth2_response(username, access).encode("utf-8")
        summary = "IMAP refused Microsoft authentication"
        first_continuation = True
        challenge = None

        def answer(data: bytes) -> bytes:
            nonlocal first_continuation, challenge
            initial = first_continuation
            first_continuation = False
            if initial and not data:
                return response
            if data:
                challenge = _safe_oauth_challenge(data, access)
            return b""

        def refusal(code: str, text: bytes) -> MailOAuthAuthenticationRefused:
            return MailOAuthAuthenticationRefused(
                summary,
                MailOAuthServerReply(
                    code=code,
                    text=_safe_oauth_reply(text.decode("utf-8", "replace"), access),
                    challenge=challenge,
                ),
            )

        self._oauth_refusal = refusal
        try:
            self.authenticate("XOAUTH2", answer)
        except imaplib.IMAP4.error:
            raise MailOAuthAuthenticationRefused(summary) from None
        except ValueError:
            raise OSError("IMAP Microsoft authentication exchange failed") from None
        finally:
            self._oauth_refusal = None

    def _get_tagged_response(
        self, tag: bytes, expect_bye: bool = False
    ) -> tuple[str, list[bytes]]:
        # imaplib turns NO into plain text and BAD into a command error.
        # Read the tagged reply before either conversion discards its fields.
        # Type-boundary rationale: imaplib's stubs omit this protocol hook.
        read_tagged_reply: Callable[[bytes, bool], tuple[str, list[bytes]]] | None = (
            getattr(super(), "_get_tagged_response", None)
        )
        if read_tagged_reply is None:
            raise RuntimeError("IMAP client cannot read a tagged response")
        code, data = read_tagged_reply(tag, expect_bye)
        refusal = self._oauth_refusal
        if refusal is not None and code in ("NO", "BAD"):
            raise refusal(code, b" ".join(data))
        return code, data

    @property
    def egress_socket(self) -> EmailEgressSocket:
        return self._egress_socket

    def read(self, size: int) -> bytes:
        if size > MAX_INGRESS_BYTES:
            close_mail_socket(self)
            raise ValueError("Email literal exceeds the ingress byte budget")
        return super().read(size)

    def _create_socket(self, timeout: float | None) -> socket.socket:
        # ``timeout`` is the base class's own transport policy and is refused:
        # the stream underneath is framed by the shared NetworkStreamPolicy.
        del timeout
        carried = self._egress_socket.client_socket
        if self._implicit_tls is None:
            return carried
        return self._implicit_tls.wrap_socket(carried, server_hostname=self.host)

    def shutdown(self) -> None:
        try:
            super().shutdown()
        finally:
            self._egress_socket.close()


class _EgressSMTP(smtplib.SMTP):
    """``smtplib`` over one carried socket instead of one it opens itself."""

    def __init__(
        self,
        egress_socket: EmailEgressSocket,
        *,
        implicit_tls: ssl.SSLContext | None,
        local_hostname: str,
    ) -> None:
        self._egress_socket = egress_socket
        self._implicit_tls = implicit_tls
        super().__init__(
            host=egress_socket.host,
            port=egress_socket.port,
            local_hostname=local_hostname,
        )

    @property
    def egress_socket(self) -> EmailEgressSocket:
        return self._egress_socket

    def _get_socket(
        self,
        host: str,
        port: int,
        timeout: float | None,
    ) -> socket.socket:
        # ``port`` and ``timeout`` belong to the connection the base class would
        # have opened; this one was opened by the endpoint's owner.
        del port, timeout
        carried = self._egress_socket.client_socket
        if self._implicit_tls is None:
            return carried
        return self._implicit_tls.wrap_socket(carried, server_hostname=host)

    def close(self) -> None:
        try:
            super().close()
        finally:
            self._egress_socket.close()


def open_imap_client(
    egress: HostConfiguredEgressPort,
    *,
    security: EmailSecurity,
    ssl_context: ssl.SSLContext,
    read_timeout_seconds: float | None = None,
    opened: SocketOpened | None = None,
) -> _EgressIMAP4:
    """One live IMAP client for the single endpoint ``egress`` owns.

    ``EmailSecurity.NONE`` is cleartext and reachable only because an operator
    named it.
    """

    egress_socket = EmailEgressSocket(
        egress, read_timeout_seconds=read_timeout_seconds, opened=opened
    )
    try:
        client = _EgressIMAP4(
            egress_socket,
            implicit_tls=_implicit_tls_context(security, ssl_context),
        )
    except Exception:
        finish_mail_cleanup(egress_socket.close, phase="failed IMAP acquisition")
        raise
    if security is not EmailSecurity.STARTTLS:
        return client
    try:
        client.starttls(ssl_context=ssl_context)
    except Exception:
        finish_mail_cleanup(client.shutdown, phase="failed IMAP STARTTLS")
        raise
    return client


def open_smtp_client(
    egress: HostConfiguredEgressPort,
    *,
    security: EmailSecurity,
    ssl_context: ssl.SSLContext,
    local_hostname: str,
    read_timeout_seconds: float | None = None,
    opened: SocketOpened | None = None,
) -> smtplib.SMTP:
    """One live SMTP client for the single endpoint ``egress`` owns.

    ``EmailSecurity.NONE`` is cleartext and reachable only because an operator
    named it.
    """

    egress_socket = EmailEgressSocket(
        egress, read_timeout_seconds=read_timeout_seconds, opened=opened
    )
    try:
        client = _EgressSMTP(
            egress_socket,
            implicit_tls=_implicit_tls_context(security, ssl_context),
            local_hostname=local_hostname,
        )
    except Exception:
        finish_mail_cleanup(egress_socket.close, phase="failed SMTP acquisition")
        raise
    if security is not EmailSecurity.STARTTLS:
        return client
    try:
        client.starttls(context=ssl_context)
    except Exception:
        finish_mail_cleanup(client.close, phase="failed SMTP STARTTLS")
        raise
    return client


__all__ = [
    "EmailEgressSocket",
    "close_mail_socket",
    "mail_connect_timeout_seconds",
    "mail_egress",
    "open_imap_client",
    "open_smtp_client",
    "set_mail_read_timeout",
]
