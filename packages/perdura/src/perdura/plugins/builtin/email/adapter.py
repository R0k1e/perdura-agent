"""IMAP email adapter with SMTP or Microsoft Graph submission."""

import asyncio
import contextlib
import email
import imaplib
import re
import smtplib
import ssl
from base64 import b64decode, b64encode
from collections.abc import AsyncGenerator, Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from email.errors import HeaderParseError
from email.header import decode_header, make_header
from email.message import EmailMessage
from email.policy import SMTP, default
from email.utils import (
    format_datetime,
    formataddr,
    getaddresses,
    make_msgid,
    parseaddr,
    parsedate_to_datetime,
)
from functools import partial
from typing import ParamSpec, TypeVar

import anyio
import anyio.to_thread
from loguru import logger
from perdura.abi.plugin.delivery import (
    DeliveryErrorCategory,
    ProviderDeliveryError,
    ProviderDeliveryFailure,
)
from perdura.abi.plugin.email import (
    EmailAddress,
    EmailAttachmentContent,
    EmailAttachmentMeta,
    EmailEvent,
    EmailMessageDetail,
    EmailMessageSummary,
    EmailOutboundMessage,
    EmailSecurity,
    EmailSendConfirmation,
)
from perdura.abi.plugin.email_credentials import EmailRefreshGrant
from perdura.abi.plugin.gateway import (
    IngressQueueConfig,
    ResolvedMessageAttachment,
)
from perdura.abi.plugin.host_egress import HostConfiguredEgressFactory
from perdura.plugins.builtin.email.imap_fetch import (
    FetchRecord,
    MessagePart,
    decoded_part_bytes,
    decoded_part_text,
    fetch_records,
    fetched_sections,
    readable_text,
    uid_sets,
)
from perdura.plugins.builtin.email.mail_worker import (
    MailConnectAttempt,
    finish_mail_cleanup,
    run_mail_async,
    run_mail_command,
)
from perdura.plugins.builtin.email.microsoft_graph import MicrosoftGraphMail
from perdura.plugins.builtin.email.microsoft_oauth import (
    MicrosoftMailConfig,
    MicrosoftMailResource,
    MicrosoftOAuth,
    MicrosoftTokenSource,
)
from perdura.plugins.builtin.email.transport import (
    MailOAuthAuthenticationRefused,
    close_mail_socket,
    identify_imap_client,
    mail_connect_timeout_seconds,
    mail_egress,
    open_imap_client,
    open_smtp_client,
    set_mail_read_timeout,
)
from perdura.plugins.gateway.common.ingress_acceptance import IngressAcceptance
from perdura.plugins.gateway.common.poll_failures import PollFailureStreak
from perdura.primitive.text import clip_cell

_P = ParamSpec("_P")
_T = TypeVar("_T")

# A sender chooses how long a header is; a mail with a longer one is read this far.
_HEADER_LIMIT = 1024 * 1024
# How much of what cannot be read is quoted.
_UNREADABLE_CHARS = 200
_UNREAD_STRUCTURE = (
    "the mail server described its parts in a way that cannot be read, so its "
    "text and attachments are unknown"
)
# What a listing asks the server for, and all it asks: the flags, the shape of the
# message and the header fields a row is made of. Every body section is a PEEK, so
# reading a row never sets ``\Seen``, and no section names message text.
_LIST_FETCH_ITEMS = (
    "(UID FLAGS BODYSTRUCTURE "
    "BODY.PEEK[HEADER.FIELDS (FROM TO CC SUBJECT DATE MESSAGE-ID)]"
    f"<0.{_HEADER_LIMIT}>)"
)
# What a read or a download asks before any content: the flags, the parts and the
# whole header. The content that follows is fetched by section, one PEEK naming
# only the selected text and HTML parts or the one attachment part.
_DETAIL_FETCH_ITEMS = f"(UID FLAGS BODYSTRUCTURE BODY.PEEK[HEADER]<0.{_HEADER_LIMIT}>)"
# What the watch asks about a new message: the read's structure and header and the
# message's size, so the event can say what is there without fetching any of it.
_WATCH_FETCH_ITEMS = (
    f"(UID FLAGS RFC822.SIZE BODYSTRUCTURE BODY.PEEK[HEADER]<0.{_HEADER_LIMIT}>)"
)
# What is asked again of a message whose whole description cannot be read.
_HEADER_FETCH_ITEMS = f"(UID FLAGS BODY.PEEK[HEADER]<0.{_HEADER_LIMIT}>)"
_IDENTITY_FIELDS = (
    "FROM",
    "TO",
    "CC",
    "BCC",
    "SUBJECT",
    "DATE",
    "MESSAGE-ID",
    "IN-REPLY-TO",
    "REFERENCES",
)
_IDENTITY_FETCH_ITEMS = (
    f"(UID FLAGS BODY.PEEK[HEADER.FIELDS ({' '.join(_IDENTITY_FIELDS)})]"
    f"<0.{_HEADER_LIMIT}>)"
)
# RFC 2683 asks clients to keep a command line short. The set a FETCH names may
# take what is left of this after the tag imaplib writes (four letters and a
# counter, budgeted at sixteen characters), the command, the items and the CRLF.
_MAX_COMMAND_LINE = 1000
_UID_SET_LIMIT = _MAX_COMMAND_LINE - len(
    f"{'T' * 16} UID FETCH  {_LIST_FETCH_ITEMS}\r\n"
)


def _decode_header_value(raw_value: str) -> str:
    """The text of a header field, as written where its encoding cannot be undone."""

    try:
        raw_value = str(make_header(decode_header(raw_value)))
    except (LookupError, ValueError, HeaderParseError):
        pass
    return readable_text(raw_value)


def _parsed_field(name: str, source: str) -> str:
    try:
        return str(default.header_fetch_parse(name, source))
    except Exception:
        # The standard library raises errors of many kinds, OverflowError and
        # RecursionError among them, on a field that anyone can write.
        return "".join(source.splitlines())


def _parse_addresses(
    field: str, raw_value: str
) -> tuple[tuple[EmailAddress, ...], tuple[str, ...]]:
    """The addresses of one field, and what it says that is no address."""

    try:
        pairs = getaddresses([raw_value])
    except RecursionError:
        return (), (f"its {field} header cannot be read",)
    addresses: list[EmailAddress] = []
    unreadable: list[str] = []
    for name, address in pairs:
        if not address:
            continue
        try:
            addresses.append(EmailAddress(address=address, name=readable_text(name)))
        except ValueError:
            unreadable.append(readable_text(address))
    if not unreadable:
        return tuple(addresses), ()
    said = clip_cell(", ".join(unreadable), _UNREADABLE_CHARS)
    return tuple(addresses), (f"its {field} header names what is no address: {said}",)


def _parse_received_at(raw_value: str) -> str:
    if not raw_value:
        return ""
    try:
        parsed = parsedate_to_datetime(raw_value)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=UTC)
        return parsed.astimezone(UTC).isoformat()
    except (TypeError, ValueError, IndexError, OverflowError):
        return ""


@dataclass(frozen=True)
class _HeaderFacts:
    """The facts a summary, a detail and an event each read from a message's headers."""

    rfc_message_id: str
    subject: str
    sender: EmailAddress | None
    to: tuple[EmailAddress, ...]
    cc: tuple[EmailAddress, ...]
    bcc: tuple[EmailAddress, ...]
    received_at: str
    in_reply_to: str
    references: tuple[str, ...]
    raw_headers: dict[str, str]
    unreadable: tuple[str, ...]
    """What the header says that cannot be read, a sender it does not name included."""


def _header_facts(imap_client: imaplib.IMAP4, record: FetchRecord) -> _HeaderFacts:
    """The one place a message's header fields are read, each by itself.

    A field that cannot be read is named and takes no other field with it.
    """

    header = record.header
    fields = (
        [] if header is None else list(email.message_from_bytes(header).raw_items())
    )
    truncated = (
        header is not None
        and len(header) >= _HEADER_LIMIT
        and not header.endswith((b"\r\n\r\n", b"\n\n"))
    )
    if truncated:
        # An unrelated field may have filled the first read. Ask for the
        # message's own fields in full, including one cut through its value.
        status, data = imap_client.uid("FETCH", record.uid, _IDENTITY_FETCH_ITEMS)
        if status == "OK":
            identity = fetch_records(_imap_items(data)).get(record.uid)
            if identity is not None and identity.header is not None:
                fields = [
                    (name, value)
                    for name, value in fields
                    if name.upper() not in _IDENTITY_FIELDS
                ]
                fields.extend(email.message_from_bytes(identity.header).raw_items())
    parsed: dict[str, str] = {}
    for name, source in fields:
        parsed.setdefault(name.lower(), _parsed_field(name, str(source)))
    senders, unread_from = _parse_addresses("From", parsed.get("from", ""))
    to, unread_to = _parse_addresses("To", parsed.get("to", ""))
    cc, unread_cc = _parse_addresses("Cc", parsed.get("cc", ""))
    bcc, unread_bcc = _parse_addresses("Bcc", parsed.get("bcc", ""))
    unreadable = (*unread_from, *unread_to, *unread_cc, *unread_bcc)
    if header is None:
        unreadable = ("the mail server described it in a way that cannot be read",)
    elif not senders and not unread_from:
        unreadable = ("its From header names no sender", *unreadable)
    if truncated:
        unreadable = (*unreadable, "its header is too long to be read to its end")
    received_at = _parse_received_at(parsed.get("date", ""))
    if parsed.get("date") and not received_at:
        said = clip_cell(readable_text(parsed["date"]), _UNREADABLE_CHARS)
        unreadable = (*unreadable, f"its Date header names what is no date: {said}")
    return _HeaderFacts(
        rfc_message_id=readable_text(parsed.get("message-id", "")),
        subject=_decode_header_value(parsed.get("subject", ""))
        or ("(unknown subject)" if header is None else "(no subject)"),
        sender=senders[0] if senders else None,
        to=to,
        cc=cc,
        bcc=bcc,
        received_at=received_at,
        in_reply_to=readable_text(parsed.get("in-reply-to", "")),
        references=tuple(readable_text(parsed.get("references", "")).split()),
        raw_headers={
            name: _decode_header_value(_parsed_field(name, str(source)))
            for name, source in fields
        },
        unreadable=unreadable,
    )


def _decode_mailbox_name(name: str) -> str:
    """Read an IMAP mailbox name as the person wrote it.

    RFC 3501 section 5.1.3 carries non-ASCII mailbox names in modified UTF-7:
    ``&`` opens a base64 run of UTF-16BE that ``-`` closes, with ``,`` standing
    for ``/`` and ``&-`` for a literal ampersand. A name that is not valid
    modified UTF-7 is returned as the server sent it.
    """

    parts: list[str] = []
    position = 0
    while position < len(name):
        opening = name.find("&", position)
        if opening == -1:
            parts.append(name[position:])
            break
        parts.append(name[position:opening])
        closing = name.find("-", opening)
        if closing == -1:
            return name
        run = name[opening + 1 : closing]
        if run == "":
            parts.append("&")
        else:
            try:
                padded = run.replace(",", "/") + "=" * (-len(run) % 4)
                parts.append(b64decode(padded, validate=True).decode("utf-16-be"))
            except ValueError:
                return name
        position = closing + 1
    return "".join(parts)


def _encode_mailbox_name(name: str) -> str:
    """Write a mailbox name in the modified UTF-7 the server stores it under."""

    parts: list[str] = []
    run: list[str] = []

    def close_run() -> None:
        if run:
            encoded = b64encode("".join(run).encode("utf-16-be")).decode("ascii")
            parts.append("&" + encoded.rstrip("=").replace("/", ",") + "-")
            run.clear()

    for character in name:
        if 0x20 <= ord(character) <= 0x7E:
            close_run()
            parts.append("&-" if character == "&" else character)
        else:
            run.append(character)
    close_run()
    return "".join(parts)


def _folder_name_from_list_line(raw_line: bytes) -> str:
    """Return the mailbox name from one LIST response line.

    RFC 3501 gives the form ``(flags) <delimiter> <name>`` and lets the server
    pick the delimiter it reports — "/" on Gmail, "." on Dovecot and GreenMail —
    so the name is read as the final token rather than by assuming one of them.
    """

    decoded = raw_line.decode("utf-8", errors="replace").strip()
    if decoded.endswith('"'):
        opening = decoded.rfind('"', 0, len(decoded) - 1)
        if opening != -1:
            return _decode_mailbox_name(decoded[opening + 1 : -1])
    return _decode_mailbox_name(decoded.rsplit(" ", 1)[-1])


def _imap_items(fetch_data: object) -> list[object]:
    if not isinstance(fetch_data, list):
        return []
    return list(fetch_data)


def _validated_imap_uid(imap_uid: str, *, caller: str) -> str:
    normalized = imap_uid.strip()
    if re.fullmatch(r"\d+", normalized):
        return normalized
    raise ValueError(
        f"{caller}: imap_uid must be the IMAP UID returned by handle.list(folder='INBOX'), "
        f"got {imap_uid!r}. Do not pass the RFC Message-Id header; refresh the "
        "folder with handle.list(folder='INBOX') and use row['imap_uid']."
    )


def _imap_tag_text(raw_tag: object) -> str:
    if isinstance(raw_tag, bytes):
        return raw_tag.decode("ascii")
    if isinstance(raw_tag, str):
        return raw_tag
    raise TypeError(
        "StandardEmailAdapter.events: IMAP client returned unsupported IDLE tag "
        f"type={type(raw_tag).__name__}"
    )


def _imap_uid_int(uid: str) -> int:
    """Parse an IMAP UID string to int for high-water comparison; 0 when malformed."""
    try:
        return int(uid)
    except (TypeError, ValueError):
        return 0


def _smtp_refused_payload(raw_value: object) -> dict[str, str]:
    if not isinstance(raw_value, Mapping):
        return {}
    refused: dict[str, str] = {}
    for raw_recipient, raw_response in raw_value.items():
        recipient = str(raw_recipient)
        if isinstance(raw_response, tuple) and len(raw_response) >= 2:
            code = str(raw_response[0])
            message = raw_response[1]
            if isinstance(message, bytes):
                refused[recipient] = (
                    f"{code} {message.decode('utf-8', errors='replace')}"
                )
                continue
            refused[recipient] = f"{code} {message}"
            continue
        refused[recipient] = str(raw_response)
    return refused


def _smtp_refusal(codes: tuple[int, ...], detail: str) -> ProviderDeliveryError:
    if any(400 <= code < 500 for code in codes):
        category = DeliveryErrorCategory.TRANSPORT_UNAVAILABLE
    elif any(code in (530, 532, 534, 535, 538) for code in codes):
        category = DeliveryErrorCategory.AUTHENTICATION
    else:
        category = DeliveryErrorCategory.PROVIDER_REJECTION
    return ProviderDeliveryError(
        ProviderDeliveryFailure(
            category=category,
            detail=detail,
            possibly_delivered=False,
        )
    )


def _attachment_metadata(record: FetchRecord) -> tuple[EmailAttachmentMeta, ...]:
    return tuple(
        EmailAttachmentMeta(
            index=index,
            name=part.filename,
            content_type=part.content_type,
            encoded_size_bytes=part.encoded_size,
        )
        for index, part in enumerate(record.attachments)
    )


def _body_text(
    part: MessagePart | None, sections: Mapping[str, bytes]
) -> tuple[str, tuple[str, ...]]:
    """A body, and what cannot be read of it."""

    if part is None:
        return "", ()
    payload = sections.get(part.section, b"")
    try:
        return readable_text(decoded_part_text(part, payload)), ()
    except (LookupError, ValueError):
        charset = clip_cell(readable_text(part.charset), _UNREADABLE_CHARS)
        return decoded_part_bytes(part, payload).decode("utf-8", "replace"), (
            f"its {part.content_type} body names the unknown character set "
            f"{charset!r} and is shown as UTF-8",
        )


def _parse_detail(
    record: FetchRecord,
    sections: Mapping[str, bytes],
    *,
    facts: _HeaderFacts,
    folder: str,
    imap_uid: str,
) -> EmailMessageDetail:
    text_part, html_part = record.body_parts()
    text_body, unread_text = _body_text(text_part, sections)
    html_body, unread_html = _body_text(html_part, sections)
    return EmailMessageDetail(
        imap_uid=imap_uid,
        rfc_message_id=facts.rfc_message_id,
        folder=folder,
        subject=facts.subject,
        sender=facts.sender,
        to=facts.to,
        cc=facts.cc,
        bcc=facts.bcc,
        text=text_body,
        html=html_body,
        attachments=_attachment_metadata(record),
        received_at=facts.received_at,
        unread=record.unread,
        in_reply_to=facts.in_reply_to,
        references=facts.references,
        raw_headers=facts.raw_headers,
        unreadable=(
            *facts.unreadable,
            *(() if record.parts is not None else (_UNREAD_STRUCTURE,)),
            *unread_text,
            *unread_html,
        ),
    )


class _TransientFetchFailure(RuntimeError):
    """One watched message could not be read now and must keep its place.

    It is deliberately private and never reaches an Agent: the watch loop is
    the only caller, and its job is to try again rather than to report.
    """


def _resume_reads_after_timeout(imap_client: imaplib.IMAP4) -> None:
    """Let a client read again after its quiet IDLE read hit the idle bound.

    A socket file whose read timed out refuses every later read, although the
    connection itself is intact. DONE and its completion travel on that same
    connection, so the client reads through a fresh file over its socket.
    """

    stale = imap_client.file
    imap_client.file = imap_client.sock.makefile("rb")
    stale.close()


class StandardEmailAdapter:
    def __init__(
        self,
        *,
        email_address: str,
        smtp_host: str | None,
        smtp_port: int | None,
        imap_host: str,
        imap_port: int,
        username: str,
        password: str,
        smtp_security: EmailSecurity | None,
        imap_security: EmailSecurity,
        ca_certificate_data: str | None = None,
        watch_folders: Callable[[], tuple[str, ...]],
        queue_config: IngressQueueConfig,
        egress: HostConfiguredEgressFactory,
        refresh_grant: EmailRefreshGrant | None = None,
        microsoft_config: MicrosoftMailConfig | None = None,
    ) -> None:
        self._queue_config = queue_config
        self._email_address = email_address
        sender_mailbox = parseaddr(email_address)[1]
        _, separator, sender_domain = sender_mailbox.rpartition("@")
        if not separator or not sender_domain:
            raise ValueError("Email sender address must contain a mailbox domain")
        self._sender_domain = sender_domain.lower()
        self._imap_egress = mail_egress(
            egress,
            host=imap_host,
            port=imap_port,
            location="email configuration 'imap_host'/'imap_port'",
        )
        self._tokens = None
        self._graph = None
        self._smtp_egress = None
        if refresh_grant is None:
            if smtp_host is None or smtp_port is None or smtp_security is None:
                raise ValueError("Password-based email requires SMTP configuration")
            self._smtp_egress = mail_egress(
                egress,
                host=smtp_host,
                port=smtp_port,
                location="email configuration 'smtp_host'/'smtp_port'",
            )
        else:
            if imap_security is EmailSecurity.NONE:
                raise ValueError("Microsoft mail sign-in requires TLS")
            config = microsoft_config or MicrosoftMailConfig()
            if imap_port != config.imap_port or not config.allows_imap_host(imap_host):
                raise ValueError(
                    "Microsoft mail sign-in requires a Microsoft IMAP server"
                )
            self._tokens = MicrosoftTokenSource(
                MicrosoftOAuth(config, egress),
                refresh_grant,
                timeout_seconds=self.connect_timeout_seconds,
            )
            self._graph = MicrosoftGraphMail(egress, self._tokens)
        self._username = username
        self._password = password
        self._smtp_security = smtp_security
        self._imap_security = imap_security
        self._ca_certificate_data = ca_certificate_data
        self._watch_folders = watch_folders
        self._smtp_client: smtplib.SMTP | None = None
        self._imap_client: imaplib.IMAP4 | None = None
        self._imap_watch_clients: dict[str, imaplib.IMAP4] = {}
        self._folder_high_water: dict[str, tuple[str, int]] = {}
        self._acceptance = IngressAcceptance[EmailEvent]()
        self._send_lock = asyncio.Lock()
        self._imap_lock = asyncio.Lock()
        self._closed = True

    @property
    def smtp_security(self) -> EmailSecurity | None:
        return self._smtp_security

    @property
    def imap_security(self) -> EmailSecurity:
        return self._imap_security

    @property
    def connect_timeout_seconds(self) -> float:
        """The one total bound this adapter enforces over a connect."""

        return mail_connect_timeout_seconds(self._imap_egress.policy)

    async def connect(self) -> None:
        """Open this account's clients, entirely or not at all, under one deadline.

        The worker thread is abandoned on cancellation and on the deadline, so
        neither waits for a socket read timeout; ``attempt`` closes what the
        thread had built and refuses to hand over a late result, so nothing the
        caller no longer wants is ever assigned here.
        """

        async with self._send_lock:
            async with self._imap_lock:
                attempt = MailConnectAttempt(
                    deadline_seconds=self.connect_timeout_seconds
                )
                try:
                    with anyio.fail_after(self.connect_timeout_seconds):
                        if self._graph is not None:
                            await self._graph.verify_permission()
                        stale = self._take_clients()
                        smtp_client, watch_clients = await run_mail_command(
                            partial(self._connect_blocking, stale, attempt),
                            unblock=attempt.cancel,
                            reset=lambda: None,
                        )
                except BaseException:
                    attempt.cancel()
                    raise
                attempt.hand_over()
                self._smtp_client = smtp_client
                self._imap_watch_clients = watch_clients
                self._closed = False

    def _take_clients(
        self,
    ) -> tuple[smtplib.SMTP | None, imaplib.IMAP4 | None, dict[str, imaplib.IMAP4]]:
        """Remove every live client from this adapter and hand them to the caller.

        A connect worker that is later abandoned must touch no adapter state,
        so the clients a previous connect left are taken here, on the event
        loop, and closed by the worker as its own locals.
        """

        smtp_client = self._smtp_client
        imap_client = self._imap_client
        watch_clients = self._imap_watch_clients
        self._smtp_client = None
        self._imap_client = None
        self._imap_watch_clients = {}
        return smtp_client, imap_client, watch_clients

    def _ssl_context(self) -> ssl.SSLContext:
        if self._ca_certificate_data is not None:
            return ssl.create_default_context(cadata=self._ca_certificate_data)
        return ssl.create_default_context()

    def _connect_blocking(
        self,
        stale: tuple[
            smtplib.SMTP | None, imaplib.IMAP4 | None, dict[str, imaplib.IMAP4]
        ],
        attempt: MailConnectAttempt,
    ) -> tuple[smtplib.SMTP | None, dict[str, imaplib.IMAP4]]:
        stale_smtp, stale_imap, stale_watch = stale
        if stale_smtp is not None:
            self._close_smtp_client(stale_smtp)
        for client in (stale_imap, *stale_watch.values()):
            if client is not None:
                self._close_imap_client(client)
        try:
            smtp_client = (
                None
                if self._smtp_egress is None
                else self._connect_smtp_client(attempt=attempt)
            )
            watch_clients: dict[str, imaplib.IMAP4] = {}
            for folder in self._watch_folders():
                watch_client = self._connect_imap_client(attempt=attempt)
                # The IDLE read is the one place a long silence is correct, so
                # a client that has finished connecting leaves the connect
                # deadline behind and takes the policy's idle bound.
                set_mail_read_timeout(
                    watch_client, self._imap_egress.policy.idle_timeout_seconds
                )
                watch_clients[folder] = watch_client
        except BaseException:
            attempt.close_everything_built()
            raise
        attempt.checkpoint()
        return smtp_client, watch_clients

    def _connect_smtp_client(
        self,
        *,
        attempt: MailConnectAttempt | None = None,
    ) -> smtplib.SMTP:
        if self._smtp_egress is None or self._smtp_security is None:
            raise ValueError("SMTP is unavailable for this mailbox")
        smtp_client = open_smtp_client(
            self._smtp_egress,
            security=self._smtp_security,
            ssl_context=self._ssl_context(),
            local_hostname=self._sender_domain,
            read_timeout_seconds=(
                None if attempt is None else attempt.remaining_seconds()
            ),
            opened=None if attempt is None else attempt.opened,
        )
        try:
            smtp_client.login(self._username, self._password)
        except BaseException:
            # A refused AUTH leaves a live socket and its carrier thread; the
            # client is closed where it was opened rather than by whoever
            # happens to catch the failure.
            self._close_smtp_client(smtp_client)
            raise
        return smtp_client

    def _connect_imap_client(
        self,
        *,
        attempt: MailConnectAttempt | None = None,
    ) -> imaplib.IMAP4:
        source = self._tokens
        if source is None:
            return self._open_imap_client(attempt, None)
        resource = MicrosoftMailResource.OUTLOOK
        access = run_mail_async(partial(source.access, resource))
        try:
            return self._open_imap_client(attempt, access)
        except MailOAuthAuthenticationRefused:
            renewed = run_mail_async(partial(source.access, resource, access))
        try:
            return self._open_imap_client(attempt, renewed)
        except MailOAuthAuthenticationRefused as refusal:
            refusal.user = self._username
            refusal.granted_scope = source.granted_scope(resource)
            raise

    def _open_imap_client(
        self, attempt: MailConnectAttempt | None, access: str | None
    ) -> imaplib.IMAP4:
        imap_client = open_imap_client(
            self._imap_egress,
            security=self._imap_security,
            ssl_context=self._ssl_context(),
            read_timeout_seconds=(
                None if attempt is None else attempt.remaining_seconds()
            ),
            opened=None if attempt is None else attempt.opened,
        )
        try:
            if access is None:
                imap_client.login(self._username, self._password)
            else:
                imap_client.authenticate_oauth(self._username, access)
            identify_imap_client(imap_client)
        except BaseException:
            # A refused LOGIN leaves a live socket and its carrier thread.
            self._close_imap_client(imap_client)
            raise
        return imap_client

    def _ensure_imap_client(self) -> imaplib.IMAP4:
        imap_client = self._imap_client
        if imap_client is not None:
            return imap_client
        new_imap_client = self._connect_imap_client()
        self._imap_client = new_imap_client
        return new_imap_client

    def _ensure_smtp_client(self) -> smtplib.SMTP:
        smtp_client = self._smtp_client
        if smtp_client is not None:
            return smtp_client
        new_smtp_client = self._connect_smtp_client()
        self._smtp_client = new_smtp_client
        return new_smtp_client

    async def _run_imap_operation(
        self,
        operation: Callable[_P, _T],
        *args: _P.args,
        **kwargs: _P.kwargs,
    ) -> _T:
        call = partial(operation, *args, **kwargs)
        async with self._imap_lock:
            try:
                return await self._run_imap_call(call)
            except (imaplib.IMAP4.abort, OSError, ssl.SSLError):
                self._reset_imap_client()
                return await self._run_imap_call(call)

    async def _run_imap_call[ResultT](self, call: Callable[[], ResultT]) -> ResultT:
        return await run_mail_command(
            call,
            unblock=self._unblock_imap_client,
            reset=self._reset_imap_client,
        )

    def _unblock_imap_client(self) -> None:
        imap_client = self._imap_client
        if imap_client is not None:
            close_mail_socket(imap_client)

    def _unblock_smtp_client(self) -> None:
        smtp_client = self._smtp_client
        if smtp_client is not None:
            close_mail_socket(smtp_client)

    def _unblock_every_client(self) -> None:
        self._unblock_smtp_client()
        self._unblock_imap_client()
        for watch_client in tuple(self._imap_watch_clients.values()):
            close_mail_socket(watch_client)

    def _reset_imap_client(self) -> None:
        imap_client = self._imap_client
        self._imap_client = None
        if imap_client is not None:
            close_mail_socket(imap_client)

    def _reset_smtp_client(self) -> None:
        smtp_client = self._smtp_client
        self._smtp_client = None
        if smtp_client is not None:
            close_mail_socket(smtp_client)

    async def disconnect(self) -> None:
        async with self._send_lock:
            async with self._imap_lock:
                self._closed = True
                await run_mail_command(
                    self._disconnect_blocking,
                    unblock=self._unblock_every_client,
                    reset=self._forget_clients,
                )

    def _forget_clients(self) -> None:
        """Drop every client reference after a goodbye that did not finish."""

        self._take_clients()

    def _forget_watch_client(self, folder: str) -> None:
        """Drop one watch client whose IDLE was ended by a cancellation."""

        self._imap_watch_clients.pop(folder, None)

    def _disconnect_blocking(self) -> None:
        smtp_client = self._smtp_client
        self._smtp_client = None
        if smtp_client is not None:
            self._close_smtp_client(smtp_client)
        imap_client = self._imap_client
        self._imap_client = None
        if imap_client is not None:
            self._close_imap_client(imap_client)
        imap_watch_clients = self._imap_watch_clients
        self._imap_watch_clients = {}
        for imap_client in imap_watch_clients.values():
            self._close_imap_client(imap_client)

    def _close_imap_client(
        self,
        imap_client: imaplib.IMAP4,
    ) -> None:
        try:
            imap_client.logout()
        except Exception as error:
            logger.debug(
                "[email] IMAP logout failed; exception_type={}",
                type(error).__qualname__,
            )
            finish_mail_cleanup(imap_client.shutdown, phase="IMAP shutdown")

    def _close_smtp_client(
        self,
        smtp_client: smtplib.SMTP,
    ) -> None:
        try:
            smtp_client.quit()
        except Exception as error:
            logger.debug(
                "[email] SMTP quit failed; exception_type={}", type(error).__qualname__
            )
            finish_mail_cleanup(smtp_client.close, phase="SMTP close")

    async def send(
        self,
        message: EmailOutboundMessage,
        *,
        attachments: list[ResolvedMessageAttachment] | None = None,
    ) -> EmailSendConfirmation:
        async with self._send_lock:
            pending_attachments = list(attachments or ())
            recipients = [
                address.address for address in (*message.to, *message.cc, *message.bcc)
            ]
            if self._graph is None:
                message_id, refused = await run_mail_command(
                    partial(self._send_smtp, message, pending_attachments, recipients),
                    unblock=self._unblock_smtp_client,
                    reset=self._reset_smtp_client,
                )
            else:
                message_id, mime = await anyio.to_thread.run_sync(
                    self._graph_mime,
                    message,
                    pending_attachments,
                    abandon_on_cancel=True,
                )
                await self._graph.send(mime)
                refused = {}
        accepted_recipients = tuple(
            recipient for recipient in recipients if recipient not in refused
        )
        if not accepted_recipients:
            raise RuntimeError(
                "StandardEmailAdapter.send: no recipients accepted; "
                f"subject={message.subject!r}; recipients={recipients!r}; "
                f"smtp_response={refused!r}"
            )
        return EmailSendConfirmation(
            rfc_message_id=message_id,
            accepted_recipients=accepted_recipients,
            refused_recipients=tuple(refused),
            smtp_response=refused,
            subject=message.subject,
            to=message.to,
            cc=message.cc,
            bcc=message.bcc,
        )

    def _compose_message(
        self,
        message: EmailOutboundMessage,
        attachments: list[ResolvedMessageAttachment],
    ) -> EmailMessage:
        email_message = EmailMessage()
        email_message["From"] = self._email_address
        email_message["To"] = ", ".join(
            formataddr((address.name, address.address)) for address in message.to
        )
        if message.cc:
            email_message["Cc"] = ", ".join(
                formataddr((address.name, address.address)) for address in message.cc
            )
        if message.reply_to:
            email_message["Reply-To"] = ", ".join(
                formataddr((address.name, address.address))
                for address in message.reply_to
            )
        email_message["Subject"] = message.subject
        email_message["Date"] = format_datetime(datetime.now(UTC))
        email_message["Message-Id"] = make_msgid(domain=self._sender_domain)
        if message.in_reply_to:
            email_message["In-Reply-To"] = message.in_reply_to
        if message.references:
            email_message["References"] = " ".join(message.references)
        if message.text:
            email_message.set_content(message.text)
        if message.html:
            if not message.text:
                email_message.set_content("HTML message")
            email_message.add_alternative(message.html, subtype="html")
        for attachment in attachments:
            payload = attachment.content
            content_type = str(attachment.content_type)
            maintype, subtype = content_type.split("/", 1)
            email_message.add_attachment(
                payload,
                maintype=maintype,
                subtype=subtype,
                filename=attachment.name,
            )
        return email_message

    def _send_smtp(
        self,
        message: EmailOutboundMessage,
        attachments: list[ResolvedMessageAttachment],
        recipients: list[str],
    ) -> tuple[str, dict[str, str]]:
        try:
            smtp_client = self._ensure_smtp_client()
            email_message = self._compose_message(message, attachments)
            refused_raw = smtp_client.send_message(email_message, to_addrs=recipients)
        except smtplib.SMTPRecipientsRefused as exc:
            refused = _smtp_refused_payload(exc.recipients)
            # Every recipient was refused. Retry if any can still be accepted
            # on a later attempt, including when other recipients failed permanently.
            codes = tuple(code for code, _ in exc.recipients.values())
            raise _smtp_refusal(
                codes, f"SMTP refused all recipients: {refused}"
            ) from exc
        except smtplib.SMTPResponseException as exc:
            response = exc.smtp_error
            reply = (
                response.decode("utf-8", errors="replace")
                if isinstance(response, bytes)
                else response
            )
            raise _smtp_refusal(
                (exc.smtp_code,), f"SMTP {exc.smtp_code} {reply}"
            ) from exc
        return str(email_message["Message-Id"]), _smtp_refused_payload(refused_raw)

    def _graph_mime(
        self,
        message: EmailOutboundMessage,
        attachments: list[ResolvedMessageAttachment],
    ) -> tuple[str, bytes]:
        email_message = self._compose_message(message, attachments)
        if message.bcc:
            email_message["Bcc"] = ", ".join(
                formataddr((address.name, address.address)) for address in message.bcc
            )
        return str(email_message["Message-Id"]), email_message.as_bytes(policy=SMTP)

    async def list_folders(self) -> list[str]:
        return await self._run_imap_operation(self._list_folders_blocking)

    def _list_folders_blocking(self) -> list[str]:
        imap_client = self._ensure_imap_client()
        status, data = imap_client.list()
        if status != "OK":
            raise RuntimeError(
                "StandardEmailAdapter.list_folders: IMAP refused LIST; "
                f"status={status!r}"
            )
        if not data:
            return []
        return [
            _folder_name_from_list_line(item)
            for item in data
            if isinstance(item, bytes)
        ]

    async def list_messages(
        self,
        *,
        folder: str,
        limit: int,
        unread_only: bool,
    ) -> tuple[list[EmailMessageSummary], int]:
        return await self._run_imap_operation(
            self._list_messages_blocking,
            folder,
            limit,
            unread_only,
        )

    def _list_messages_blocking(
        self,
        folder: str,
        limit: int,
        unread_only: bool,
    ) -> tuple[list[EmailMessageSummary], int]:
        imap_client = self._ensure_imap_client()
        self._select_folder(imap_client, folder)
        criteria = "UNSEEN" if unread_only else "ALL"
        # Both criteria are plain ASCII keywords. Naming a charset makes servers
        # that accept only US-ASCII there, Microsoft's among them, refuse the search.
        status, data = imap_client.uid("SEARCH", criteria)
        if status != "OK":
            said = b" ".join(part for part in data or () if isinstance(part, bytes))
            raise RuntimeError(
                "StandardEmailAdapter.list_messages: IMAP refused SEARCH; "
                f"folder={folder!r} criteria={criteria!r} status={status!r} "
                f"reply={said.decode('utf-8', 'replace')[:300]!r}"
            )
        if not data or not data[0]:
            return [], 0
        raw_uids = data[0].decode("utf-8").split()
        try:
            selected = [int(uid) for uid in reversed(raw_uids[-max(limit, 1) :])]
        except ValueError as error:
            raise RuntimeError(
                "StandardEmailAdapter.list_messages: IMAP SEARCH answered a UID "
                f"that is not a number; folder={folder!r}"
            ) from error
        # One FETCH names every UID of a bounded set, so the number of commands
        # follows the length of the set's command line and never the page's size.
        reply_pieces: list[object] = []
        for uid_set in uid_sets(selected, max_length=_UID_SET_LIMIT):
            status, fetch_data = imap_client.uid("FETCH", uid_set, _LIST_FETCH_ITEMS)
            if status != "OK":
                raise RuntimeError(
                    "StandardEmailAdapter.list_messages: IMAP refused FETCH; "
                    f"folder={folder!r} imap_uid={uid_set!r} status={status!r}"
                )
            reply_pieces.extend(_imap_items(fetch_data))
        records = fetch_records(reply_pieces)
        if not any(str(uid) in records for uid in selected):
            raise RuntimeError(
                "StandardEmailAdapter.list_messages: FETCH carried no message; "
                f"folder={folder!r}"
            )
        rows: list[EmailMessageSummary] = []
        for uid in selected:
            record = records.get(str(uid))
            if record is None:
                # Expunged between SEARCH and FETCH: the server answers only for
                # the UIDs that still exist.
                continue
            if record.header is None:
                record = self._header_record(imap_client, record)
            facts = _header_facts(imap_client, record)
            rows.append(
                EmailMessageSummary(
                    imap_uid=record.uid,
                    rfc_message_id=facts.rfc_message_id,
                    folder=folder,
                    subject=facts.subject,
                    sender=facts.sender,
                    to=facts.to,
                    cc=facts.cc,
                    received_at=facts.received_at,
                    unread=record.unread,
                    has_attachments=record.has_attachments,
                    unreadable=(
                        facts.unreadable
                        if record.parts is not None
                        else (*facts.unreadable, _UNREAD_STRUCTURE)
                    ),
                )
            )
        return rows, max(0, len(raw_uids) - len(selected))

    async def get_message(
        self,
        *,
        folder: str,
        imap_uid: str,
    ) -> EmailMessageDetail:
        return await self._run_imap_operation(
            self._get_message_blocking,
            folder,
            imap_uid,
        )

    def _get_message_blocking(self, folder: str, imap_uid: str) -> EmailMessageDetail:
        caller = "StandardEmailAdapter.get_message"
        imap_client = self._ensure_imap_client()
        record = self._message_structure(imap_client, folder, imap_uid, caller=caller)
        selected = tuple(part for part in record.body_parts() if part is not None)
        sections = self._fetch_sections(
            imap_client, record.uid, selected, caller=caller
        )
        return _parse_detail(
            record,
            sections,
            facts=_header_facts(imap_client, record),
            folder=folder,
            imap_uid=imap_uid,
        )

    async def fetch_attachment(
        self,
        *,
        folder: str,
        imap_uid: str,
        index: int,
        max_bytes: int | None,
    ) -> EmailAttachmentContent:
        return await self._run_imap_operation(
            self._fetch_attachment_blocking, folder, imap_uid, index, max_bytes
        )

    def _fetch_attachment_blocking(
        self, folder: str, imap_uid: str, index: int, max_bytes: int | None
    ) -> EmailAttachmentContent:
        caller = "StandardEmailAdapter.fetch_attachment"
        imap_client = self._ensure_imap_client()
        record = self._message_structure(imap_client, folder, imap_uid, caller=caller)
        if record.parts is None:
            raise ValueError(f"{caller}: imap_uid={imap_uid!r}: {_UNREAD_STRUCTURE}")
        attachments = record.attachments
        if not 0 <= index < len(attachments):
            raise ValueError(
                f"{caller}: index={index} is not an attachment of imap_uid="
                f"{imap_uid!r}; it has {len(attachments)} attachments, indexed from 0"
            )
        part = attachments[index]
        if max_bytes is not None and part.decoded_size_floor() > max_bytes:
            raise ValueError(
                f"{caller}: attachment index={index} decodes to more than "
                f"max_bytes={max_bytes}; encoded_size_bytes={part.encoded_size}"
            )
        sections = self._fetch_sections(imap_client, record.uid, (part,), caller=caller)
        content = decoded_part_bytes(part, sections[part.section])
        if max_bytes is not None and len(content) > max_bytes:
            raise ValueError(
                f"{caller}: attachment index={index} size_bytes={len(content)} "
                f"exceeds max_bytes={max_bytes}"
            )
        return EmailAttachmentContent(
            index=index,
            name=part.filename,
            content_type=part.content_type,
            content=content,
        )

    def _message_structure(
        self, imap_client: imaplib.IMAP4, folder: str, imap_uid: str, *, caller: str
    ) -> FetchRecord:
        """The flags, header and parts of one message, and none of its content."""

        self._select_folder(imap_client, folder)
        uid = _validated_imap_uid(imap_uid, caller=caller)
        status, fetch_data = imap_client.uid("FETCH", uid, _DETAIL_FETCH_ITEMS)
        if status != "OK":
            raise KeyError(f"{caller}: imap_uid={imap_uid!r} not found")
        record = fetch_records(_imap_items(fetch_data)).get(str(int(uid)))
        if record is None:
            raise KeyError(f"{caller}: imap_uid={imap_uid!r} not found")
        return (
            self._header_record(imap_client, record)
            if record.header is None
            else record
        )

    @staticmethod
    def _header_record(imap_client: imaplib.IMAP4, record: FetchRecord) -> FetchRecord:
        """The flags and the header of a message whose description cannot be read."""

        status, fetch_data = imap_client.uid("FETCH", record.uid, _HEADER_FETCH_ITEMS)
        if status != "OK":
            return record
        return fetch_records(_imap_items(fetch_data)).get(record.uid, record)

    def _fetch_sections(
        self,
        imap_client: imaplib.IMAP4,
        uid: str,
        parts: tuple[MessagePart, ...],
        *,
        caller: str,
    ) -> dict[str, bytes]:
        """One PEEK FETCH of exactly these parts' sections, flags left as they are."""

        if not parts:
            return {}
        items = " ".join(f"BODY.PEEK[{part.section}]" for part in parts)
        status, fetch_data = imap_client.uid("FETCH", uid, f"({items})")
        if status != "OK":
            raise RuntimeError(
                f"{caller}: IMAP refused FETCH; imap_uid={uid!r} status={status!r}"
            )
        sections = fetched_sections(_imap_items(fetch_data), uid)
        missing = [part.section for part in parts if part.section not in sections]
        if missing:
            raise RuntimeError(
                f"{caller}: FETCH carried no section {missing!r} for imap_uid={uid!r}"
            )
        return sections

    async def mark_read(self, *, folder: str, imap_uid: str) -> None:
        await self._run_imap_operation(self._mark_read_blocking, folder, imap_uid)

    def _mark_read_blocking(self, folder: str, imap_uid: str) -> None:
        imap_client = self._ensure_imap_client()
        self._select_folder(imap_client, folder)
        uid = _validated_imap_uid(
            imap_uid,
            caller="StandardEmailAdapter.mark_read",
        )
        status, _ = imap_client.uid("STORE", uid, "+FLAGS", "(\\Seen)")
        if status != "OK":
            raise RuntimeError(
                f"StandardEmailAdapter.mark_read: failed for imap_uid={imap_uid!r}"
            )

    async def move(
        self,
        *,
        folder: str,
        imap_uid: str,
        target_folder: str,
    ) -> None:
        async with self._imap_lock:
            try:
                await self._run_imap_call(
                    partial(self._move_blocking, folder, imap_uid, target_folder)
                )
            except (imaplib.IMAP4.abort, OSError, ssl.SSLError):
                self._reset_imap_client()
                raise

    def _move_blocking(self, folder: str, imap_uid: str, target_folder: str) -> None:
        imap_client = self._ensure_imap_client()
        if "MOVE" not in imap_client.capabilities:
            raise RuntimeError(
                "StandardEmailAdapter.move: server does not support UID MOVE"
            )
        self._select_folder(imap_client, folder)
        uid = _validated_imap_uid(
            imap_uid,
            caller="StandardEmailAdapter.move",
        )
        status, _ = imap_client.uid("MOVE", uid, _encode_mailbox_name(target_folder))
        if status != "OK":
            raise RuntimeError(
                "StandardEmailAdapter.move: "
                f"failed to move imap_uid={imap_uid!r} to target_folder={target_folder!r}"
            )

    def _select_folder(
        self,
        imap_client: imaplib.IMAP4,
        folder: str,
    ) -> None:
        status, _ = imap_client.select(_encode_mailbox_name(folder))
        if status != "OK":
            raise RuntimeError(
                f"StandardEmailAdapter: failed to select folder {folder!r}"
            )

    async def acknowledge(self, event: EmailEvent) -> None:
        await self._acceptance.acknowledge(event)

    async def events(self) -> AsyncGenerator[EmailEvent]:
        queue: asyncio.Queue[EmailEvent] = asyncio.Queue(
            maxsize=self._queue_config.maxsize
        )
        workers = [
            asyncio.create_task(
                self._folder_worker(folder, client, queue),
                name=f"email-folder:{folder}",
            )
            for folder, client in self._imap_watch_clients.items()
        ]
        pending: asyncio.Task[EmailEvent] | None = None
        try:
            while not self._closed and workers:
                pending = asyncio.create_task(queue.get())
                completed, _ = await asyncio.wait(
                    {pending, *workers}, return_when=asyncio.FIRST_COMPLETED
                )
                for worker in workers:
                    if worker in completed:
                        await worker
                        raise RuntimeError(
                            "Email folder worker ended before disconnect"
                        )
                yield await pending
                pending = None
        finally:
            if pending is not None:
                pending.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await pending
            for worker in workers:
                worker.cancel()
            await asyncio.gather(*workers, return_exceptions=True)

    async def _folder_worker(
        self,
        folder: str,
        imap_client: imaplib.IMAP4,
        queue: asyncio.Queue[EmailEvent],
    ) -> None:
        failures = 0
        streak = PollFailureStreak("email", secret=self._password, source=folder)
        while not self._closed:
            try:
                event = await run_mail_command(
                    partial(self._next_event_blocking, folder, imap_client),
                    unblock=partial(close_mail_socket, imap_client),
                    reset=partial(self._forget_watch_client, folder),
                )
                if event is not None:
                    await self._acceptance.submit(event, queue.put)
                    self._folder_high_water[folder] = (
                        event.uidvalidity,
                        _imap_uid_int(event.imap_uid),
                    )
                elif "IDLE" in imap_client.capabilities:
                    await run_mail_command(
                        partial(self._idle_blocking, imap_client),
                        unblock=partial(close_mail_socket, imap_client),
                        reset=partial(self._forget_watch_client, folder),
                    )
                else:
                    await anyio.sleep(
                        min(self._imap_egress.policy.idle_timeout_seconds, 30)
                    )
                    await run_mail_command(
                        imap_client.noop,
                        unblock=partial(close_mail_socket, imap_client),
                        reset=partial(self._forget_watch_client, folder),
                    )
                streak.recovered()
                failures = 0
            except (imaplib.IMAP4.error, OSError, _TransientFetchFailure) as error:
                streak.failed(
                    error,
                    retry_in=float(failures) if failures < 3 else None,
                    permanent=failures >= 3,
                )
                close_mail_socket(imap_client)
                self._forget_watch_client(folder)
                for retry in range(failures, 3):
                    if retry:
                        await anyio.sleep(retry)
                    try:
                        imap_client = await self._reconnect_watch_client()
                    except (imaplib.IMAP4.error, OSError) as error:
                        failures = retry + 1
                        streak.failed(
                            error,
                            retry_in=float(failures) if failures < 3 else None,
                            permanent=failures == 3,
                        )
                        if failures == 3:
                            raise
                    else:
                        self._imap_watch_clients[folder] = imap_client
                        failures = retry + 1
                        break
                else:
                    raise

    async def _reconnect_watch_client(self) -> imaplib.IMAP4:
        attempt = MailConnectAttempt(deadline_seconds=self.connect_timeout_seconds)
        with anyio.fail_after(self.connect_timeout_seconds):
            client = await run_mail_command(
                partial(self._connect_watch_client_blocking, attempt),
                unblock=attempt.cancel,
                reset=lambda: None,
            )
        attempt.hand_over()
        return client

    def _connect_watch_client_blocking(
        self, attempt: MailConnectAttempt
    ) -> imaplib.IMAP4:
        client = self._connect_imap_client(attempt=attempt)
        set_mail_read_timeout(client, self._imap_egress.policy.idle_timeout_seconds)
        attempt.checkpoint()
        return client

    def _idle_blocking(self, imap_client: imaplib.IMAP4) -> None:
        idle_tag = _imap_tag_text(imap_client._new_tag())
        imap_client.send(f"{idle_tag} IDLE\r\n".encode("ascii"))
        notified = False
        while True:
            line = imap_client.readline()
            if not line or line.startswith(b"* BYE"):
                raise imaplib.IMAP4.abort("Email IDLE ended before continuation")
            notified = notified or b"EXISTS" in line or b"RECENT" in line
            if line.startswith(b"+"):
                break
            if line.startswith(idle_tag.encode() + b" "):
                raise imaplib.IMAP4.error("Email server refused IDLE")
        try:
            while not notified:
                line = imap_client.readline()
                if not line or line.startswith(b"* BYE"):
                    raise imaplib.IMAP4.abort("Email IDLE connection ended")
                notified = b"EXISTS" in line or b"RECENT" in line
        except TimeoutError:
            _resume_reads_after_timeout(imap_client)
        imap_client.send(b"DONE\r\n")
        while True:
            line = imap_client.readline()
            if not line or line.startswith(b"* BYE"):
                raise imaplib.IMAP4.abort("Email IDLE ended before completion")
            if line.startswith(idle_tag.encode() + b" "):
                imap_client.tagged_commands.pop(idle_tag.encode(), None)
                if not line.startswith(idle_tag.encode() + b" OK"):
                    raise imaplib.IMAP4.error("Email IDLE completion was refused")
                return

    def _next_event_blocking(
        self, folder: str, imap_client: imaplib.IMAP4
    ) -> EmailEvent | None:
        self._select_folder(imap_client, folder)
        _kind, generations = imap_client.response("UIDVALIDITY")
        if not generations or not isinstance(generations[0], bytes):
            raise ValueError("Email mailbox SELECT did not state UIDVALIDITY")
        generation = generations[0].decode("ascii")
        if not generation.isdecimal() or int(generation) <= 0:
            raise ValueError("Email mailbox UIDVALIDITY is invalid")
        previous_generation, high_water = self._folder_high_water.get(
            folder, (generation, 0)
        )
        if generation != previous_generation:
            high_water = 0
        status, data = imap_client.uid("SEARCH", "UNSEEN")
        if status != "OK":
            raise _TransientFetchFailure(f"IMAP refused SEARCH; status={status!r}")
        if not data or not isinstance(data[0], bytes):
            return None
        unseen = sorted(data[0].decode("ascii").split(), key=_imap_uid_int)
        for uid in unseen:
            if _imap_uid_int(uid) <= high_water:
                continue
            return self._fetch_email_event(folder, imap_client, uid, generation)
        return None

    def _fetch_email_event(
        self,
        folder: str,
        imap_client: imaplib.IMAP4,
        uid: str,
        uidvalidity: str,
    ) -> EmailEvent:
        """Fetch one unit's header and structure, separating failures from refusal.

        The event carries what deciding whether to read needs; the bodies and
        attachments stay on the server for ``get_message`` and
        ``fetch_attachment`` to read by section.
        """

        status, fetch_data = imap_client.uid("FETCH", uid, _WATCH_FETCH_ITEMS)
        if status != "OK":
            raise _TransientFetchFailure(f"IMAP refused FETCH; status={status!r}")
        record = fetch_records(_imap_items(fetch_data)).get(str(int(uid)))
        if record is None:
            raise _TransientFetchFailure("FETCH carried no message")
        if record.header is None:
            record = self._header_record(imap_client, record)
        facts = _header_facts(imap_client, record)
        refusal = "" if facts.sender is not None else "; ".join(facts.unreadable)
        if record.parts is None:
            refusal = _UNREAD_STRUCTURE
        return EmailEvent(
            uidvalidity=uidvalidity,
            imap_uid=uid,
            folder=folder,
            subject=facts.subject,
            sender=None if refusal else facts.sender,
            refusal=refusal,
            to=facts.to,
            cc=facts.cc,
            received_at=facts.received_at,
            size_bytes=record.size,
            attachments=_attachment_metadata(record),
            rfc_message_id=facts.rfc_message_id,
            in_reply_to=facts.in_reply_to,
            references=facts.references,
            raw_headers=facts.raw_headers,
            unreadable=facts.unreadable,
        )
