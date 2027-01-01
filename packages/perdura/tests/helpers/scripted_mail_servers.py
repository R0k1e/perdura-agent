"""Scripted IMAP and SMTP endpoints whose answers, delays and leaks a test chooses.

Real sockets, real ``imaplib`` and ``smtplib`` on the other end: nothing on the
path under test is replaced. Beyond answering commands, each server reports what
a mail server is the only honest witness of -- how many connections it accepted
and how many of those are still open -- so a test can state "this attempt left
nothing behind" as a relation between two of its own observations rather than as
the absence of a string.

``hold_greeting`` makes a server accept TCP and stay silent, ``response_delay``
makes every reply cost a round trip, and ``refuse_login`` answers the credential
exchange with a refusal. Those are the three server behaviours a connect has to
 survive.

The IMAP server also keeps a mailbox and is the honest witness of a listing: it
answers ``UID FETCH`` for any UID set and any of the items UID, FLAGS, RFC822,
RFC822.SIZE, BODYSTRUCTURE and ``BODY[...]`` / ``BODY.PEEK[...]`` sections, models the
implicit ``\\Seen`` of RFC 3501 6.4.5 (an ``RFC822`` or unsectioned ``BODY[]``
fetch sets it, a ``PEEK`` does not), and logs every command it received with the
bytes it sent back. A handful of switches make its FETCH answer the way a
different server would: in reverse order, with reordered items, with unsolicited
FLAGS updates, with literals inside BODYSTRUCTURE, with some UIDs missing, with no
extension data in BODYSTRUCTURE, or by refusing a FETCH that names more than one UID.
 survive. ``ScriptedSMTPServer.hold_data`` is the fourth, for a send: the server
 takes a message through ``DATA`` and holds the end of that exchange until the
 test releases it.
"""

from __future__ import annotations

import base64
import contextlib
import email
import ipaddress
import re
import socket
import ssl
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from email.message import Message
from functools import partial
from pathlib import Path
from typing import IO
from urllib.parse import quote

import anyio
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS

FOLDERS = ("INBOX", "Archive")
UID = "7"
MESSAGE = (
    b"From: sender@example.test\r\n"
    b"To: agent@example.test\r\n"
    b"Subject: hello\r\n"
    b"\r\n"
    b"body\r\n"
)

__all__ = [
    "FOLDERS",
    "MESSAGE",
    "UID",
    "AcceptedMessage",
    "ImapCommand",
    "ScriptedIMAPServer",
    "ScriptedSMTPServer",
    "TlsMaterial",
    "bodystructure_of",
    "create_tls_material",
]


@dataclass(frozen=True)
class TlsMaterial:
    ca_cert_path: Path
    server_cert_path: Path
    server_key_path: Path

    def server_context(self) -> ssl.SSLContext:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(self.server_cert_path, self.server_key_path)
        return context


def create_tls_material(root: Path, *hosts: str) -> TlsMaterial:
    """Issue a private CA and one server certificate valid for ``hosts``."""

    root.mkdir(parents=True, exist_ok=True)
    now = datetime.now(UTC)
    ca_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    ca_name = x509.Name(
        [x509.NameAttribute(NameOID.COMMON_NAME, "Perdura Test Mail CA")]
    )
    ca_cert = (
        x509.CertificateBuilder()
        .subject_name(ca_name)
        .issuer_name(ca_name)
        .public_key(ca_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=1))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .add_extension(
            x509.SubjectKeyIdentifier.from_public_key(ca_key.public_key()),
            critical=False,
        )
        .add_extension(
            x509.KeyUsage(
                digital_signature=True,
                key_cert_sign=True,
                key_encipherment=False,
                content_commitment=False,
                data_encipherment=False,
                key_agreement=False,
                crl_sign=True,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .sign(ca_key, hashes.SHA256())
    )
    server_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    alt_names: list[x509.GeneralName] = []
    for host in hosts:
        try:
            alt_names.append(x509.IPAddress(ipaddress.ip_address(host)))
        except ValueError:
            alt_names.append(x509.DNSName(host))
    server_cert = (
        x509.CertificateBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, hosts[0])]))
        .issuer_name(ca_cert.subject)
        .public_key(server_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=1))
        .add_extension(x509.SubjectAlternativeName(alt_names), critical=False)
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()),
            critical=False,
        )
        .add_extension(
            x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]),
            critical=False,
        )
        .sign(ca_key, hashes.SHA256())
    )
    ca_path = root / "mail_ca.pem"
    cert_path = root / "mail_server.pem"
    key_path = root / "mail_server.key"
    ca_path.write_bytes(ca_cert.public_bytes(serialization.Encoding.PEM))
    cert_path.write_bytes(server_cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        server_key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.TraditionalOpenSSL,
            serialization.NoEncryption(),
        )
    )
    return TlsMaterial(
        ca_cert_path=ca_path,
        server_cert_path=cert_path,
        server_key_path=key_path,
    )


class _Observations:
    """Wakes whoever waits on what a server observed, whenever it changes.

    Every change a test can wait for -- a connection accepted or closed, a
    command received, a message taken through ``DATA`` or acknowledged -- calls
    ``changed``, so a wait re-reads its condition at the moment the server's
    state moves rather than on a timer.
    """

    def __init__(self) -> None:
        self._condition = threading.Condition()
        self._stopped = False

    def changed(self) -> None:
        with self._condition:
            self._condition.notify_all()

    def stop(self) -> None:
        with self._condition:
            self._stopped = True
            self._condition.notify_all()

    def wait_until(self, predicate: Callable[[], bool], timeout: float) -> bool:
        with self._condition:
            self._condition.wait_for(lambda: self._stopped or predicate(), timeout)
        return predicate()

    async def until(self, predicate: Callable[[], bool], *, what: str) -> None:
        observed = await anyio.to_thread.run_sync(
            partial(self.wait_until, predicate, RUNTIME_OBSERVATION_BUDGET_SECONDS),
            abandon_on_cancel=True,
        )
        assert observed, f"never observed: {what}"


class _ConnectionLedger:
    """How many connections this server accepted, and how many are still open."""

    def __init__(self, observations: _Observations) -> None:
        self._lock = threading.Lock()
        self._observations = observations
        self._accepted = 0
        self._closed = 0

    @property
    def accepted(self) -> int:
        with self._lock:
            return self._accepted

    @property
    def closed(self) -> int:
        with self._lock:
            return self._closed

    @property
    def open(self) -> int:
        with self._lock:
            return self._accepted - self._closed

    def accept(self) -> None:
        with self._lock:
            self._accepted += 1
        self._observations.changed()

    def release(self) -> None:
        with self._lock:
            self._closed += 1
        self._observations.changed()


@dataclass
class ImapCommand:
    """One command line the server received, and how many bytes it answered with."""

    line: str
    response_bytes: int = 0

    @property
    def name(self) -> str:
        tokens = self.line.split()
        if len(tokens) > 2 and tokens[1].upper() == "UID":
            return tokens[2].upper()
        return tokens[1].upper() if len(tokens) > 1 else ""


def _uid_set(text: str) -> tuple[int, ...]:
    """Expand ``1:3,7`` into the UIDs it names."""

    uids: list[int] = []
    for token in text.split(","):
        low, _, high = token.partition(":")
        uids.extend(range(int(low), int(high or low) + 1))
    return tuple(uids)


def _header_fields(raw: bytes, names: frozenset[str]) -> bytes:
    """The named header fields of ``raw`` verbatim, folded lines included."""

    block = re.split(rb"\r?\n\r?\n", raw, maxsplit=1)[0]
    kept: list[bytes] = []
    keeping = False
    for line in block.splitlines(keepends=True):
        if line[:1] in (b" ", b"\t"):
            if keeping:
                kept.append(line)
            continue
        keeping = line.split(b":", 1)[0].decode("ascii", "replace").upper() in names
        if keeping:
            kept.append(line)
    return b"".join(kept) + b"\r\n"


def _head_and_body(raw: bytes) -> tuple[bytes, bytes, bytes]:
    """The header block, the blank line ending it, and the body, CRLF or LF alike."""

    split = re.search(rb"\r?\n\r?\n", raw)
    if split is None:
        return raw, b"", b""
    return raw[: split.start()], raw[split.start() : split.end()], raw[split.end() :]


def _section(raw: bytes, section: str) -> bytes:
    """The bytes a ``BODY[<section>]`` fetch of ``raw`` carries."""

    upper = section.upper()
    if not upper:
        return raw
    if upper.startswith("HEADER.FIELDS"):
        listed = upper.partition("(")[2].rstrip(")").split()
        return _header_fields(raw, frozenset(listed))
    head, _, body = _head_and_body(raw)
    if upper == "HEADER":
        return head + b"\r\n\r\n"
    if upper == "TEXT":
        return body
    if re.fullmatch(r"\d+(?:\.\d+)*", upper):
        return _numbered_section(raw, upper)
    raise AssertionError(f"scripted IMAP server has no section {section!r}")


def _numbered_section(raw: bytes, section: str) -> bytes:
    """The octets of a numbered part (RFC 3501 6.4.5), as the message carries them."""

    part = email.message_from_bytes(raw)
    for number in (int(token) for token in section.split(".")):
        if part.get_content_type() == "message/rfc822":
            part = part.get_payload()[0]
        if part.is_multipart():
            part = part.get_payload()[number - 1]
        elif number != 1:
            raise AssertionError(f"scripted IMAP server has no part {section!r}")
    if part.get_content_type() == "message/rfc822":
        return part.get_payload()[0].as_bytes()
    return re.split(rb"\r?\n\r?\n", part.as_bytes(), maxsplit=1)[1]


class _Structure:
    """Writes the BODYSTRUCTURE of a message the way a server derives it."""

    def __init__(self, *, literals: bool) -> None:
        self._literals = literals

    def of(self, message: Message) -> bytes:
        return self._part(message)

    def _string(self, value: str | None) -> bytes:
        if value is None:
            return b"NIL"
        encoded = value.encode("utf-8")
        if self._literals:
            return b"{%d}\r\n%s" % (len(encoded), encoded)
        escaped = value.replace("\\", "\\\\").replace('"', '\\"')
        return b'"' + escaped.encode("utf-8") + b'"'

    def _params(self, pairs: Sequence[tuple[str, object]]) -> bytes:
        if not pairs:
            return b"NIL"
        inner = b" ".join(
            self._string(key.upper()) + b" " + self._string(text)
            for key, text in (self._param(key, value) for key, value in pairs)
        )
        return b"(" + inner + b")"

    @staticmethod
    def _param(key: str, value: object) -> tuple[str, str]:
        """A parameter as the message spells it: RFC 2231 values keep ``key*``."""

        if isinstance(value, tuple):
            charset, language, text = value
            octets = str(text).encode("latin-1", errors="replace")
            return f"{key}*", f"{charset or ''}'{language or ''}'{quote(octets)}"
        return key, str(value)

    def _disposition(self, part: Message) -> bytes:
        kind = part.get_content_disposition()
        if kind is None:
            return b"NIL"
        pairs = part.get_params(header="content-disposition") or []
        return b"(" + self._string(kind.upper()) + b" " + self._params(pairs[1:]) + b")"

    def _part(self, part: Message) -> bytes:
        if part.is_multipart() and part.get_content_maintype() == "multipart":
            children = b"".join(self._part(child) for child in part.get_payload())
            subtype = self._string(part.get_content_subtype().upper())
            params = self._params((part.get_params() or [])[1:])
            return (
                b"("
                + children
                + b" "
                + b" ".join((subtype, params, self._disposition(part), b"NIL", b"NIL"))
                + b")"
            )
        payload = part.get_payload()
        size = len(payload) if isinstance(payload, str) else 0
        fields = [
            self._string(part.get_content_maintype().upper()),
            self._string(part.get_content_subtype().upper()),
            self._params((part.get_params() or [])[1:]),
            b"NIL",
            self._string(part.get("Content-Description")),
            self._string(str(part.get("Content-Transfer-Encoding", "7BIT")).upper()),
            str(size).encode(),
        ]
        if part.get_content_type() == "message/rfc822":
            inner = part.get_payload()[0]
            fields += [b"(" + b" ".join([b"NIL"] * 10) + b")", self._part(inner)]
            fields.append(b"1")
        elif part.get_content_maintype() == "text":
            fields.append(str(str(payload).count("\n") + 1).encode())
        fields += [b"NIL", self._disposition(part), b"NIL", b"NIL"]
        return b"(" + b" ".join(fields) + b")"


def bodystructure_of(raw: bytes, *, literals: bool = False) -> bytes:
    """The BODYSTRUCTURE a server derives from ``raw``, strings as literals if asked."""

    return _Structure(literals=literals).of(email.message_from_bytes(raw))


class ScriptedIMAPServer:
    """A minimal IMAP4rev1 endpoint whose answers the test chooses.

    ``refuse`` names commands to answer ``NO``; ``empty_fetch`` makes FETCH
    answer OK while carrying no message, which happens when a message is
    expunged between SEARCH and FETCH.

    The mailbox is ``mailbox`` (UID to raw message, with ``seen`` naming the ones
    already read) or, in the short form the connect and watch tests use, one
    unread message for each of ``unseen_uids``. ``commands`` is the log of every
    command line received; ``seen_uids`` is what the server holds as read now.
    """

    def __init__(
        self,
        *,
        delimiter: str = ".",
        folders: tuple[str, ...] = FOLDERS,
        refuse: frozenset[str] = frozenset(),
        empty_fetch: bool = False,
        unseen_uids: tuple[str, ...] = (UID,),
        refuse_fetch_of: frozenset[str] = frozenset(),
        message_for: Mapping[str, bytes] | None = None,
        implicit_tls: ssl.SSLContext | None = None,
        starttls: ssl.SSLContext | None = None,
        idle_silent: bool = False,
        hold_greeting: bool = False,
        refuse_login: bool = False,
        response_delay: float = 0.0,
        mailbox: Mapping[int, bytes] | None = None,
        seen: frozenset[int] = frozenset(),
        drop_uids: frozenset[int] = frozenset(),
        refuse_multi_uid_fetch: bool = False,
        reverse_fetch_replies: bool = False,
        reverse_fetch_items: bool = False,
        interleave_flag_updates: bool = False,
        structure_literals: bool = False,
        unreadable_structure_uids: frozenset[int] = frozenset(),
        ignore_partial: bool = False,
        capabilities: tuple[str, ...] = ("IDLE", "MOVE"),
        authenticated_capabilities: tuple[str, ...] | None = None,
        uidvalidity: int = 1,
        disconnect_fetch_once: frozenset[int] = frozenset(),
        refuse_reconnect: bool = False,
        disconnect_move: bool = False,
        xoauth2: Callable[[bytes], bool] | None = None,
        xoauth2_challenge: bytes | None = None,
        xoauth2_refusal: bytes = b"NO authentication failed",
    ) -> None:
        self._delimiter = delimiter
        self._folders = folders
        self._refuse = refuse
        self._empty_fetch = empty_fetch
        self._refuse_fetch_of = refuse_fetch_of
        overrides = dict(message_for or {})
        self._messages: dict[int, bytes] = (
            dict(mailbox)
            if mailbox is not None
            else {int(uid): overrides.get(uid, MESSAGE) for uid in unseen_uids}
        )
        self._seen: set[int] = set(seen)
        self._drop_uids = drop_uids
        self._refuse_multi_uid_fetch = refuse_multi_uid_fetch
        self._reverse_fetch_replies = reverse_fetch_replies
        self._reverse_fetch_items = reverse_fetch_items
        self._interleave_flag_updates = interleave_flag_updates
        self._structure = _Structure(literals=structure_literals)
        self._unreadable_structure_uids = unreadable_structure_uids
        self._ignore_partial = ignore_partial
        self.capabilities = capabilities
        self._authenticated_capabilities = authenticated_capabilities
        self._xoauth2 = xoauth2
        self._xoauth2_challenge = xoauth2_challenge
        self._xoauth2_refusal = xoauth2_refusal
        self.uidvalidity = uidvalidity
        self._disconnect_fetch_once = set(disconnect_fetch_once)
        self.refuse_reconnect = refuse_reconnect
        self._disconnect_move = disconnect_move
        self.moved_uids: list[int] = []
        self.commands: list[ImapCommand] = []
        self._implicit_tls = implicit_tls
        self._starttls = starttls
        self.idle_silent = idle_silent
        self.refuse_login = refuse_login
        self.response_delay = response_delay
        self.stall_commands: frozenset[str] = frozenset()
        self._stalled = threading.Event()
        self._greet = threading.Event()
        if not hold_greeting:
            self._greet.set()
        self._observations = _Observations()
        self._ledger = _ConnectionLedger(self._observations)
        self.fetched_uids: list[str] = []
        self._listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._listener.bind(("127.0.0.1", 0))
        self._listener.listen(8)
        self.port = int(self._listener.getsockname()[1])
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._serve, daemon=True)

    def __enter__(self) -> ScriptedIMAPServer:
        self._thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        del exc
        self._stop.set()
        self._greet.set()
        self._stalled.set()
        self._observations.stop()
        self._listener.close()

    async def until(self, predicate: Callable[[], bool], *, what: str) -> None:
        """Return once ``predicate`` over this server's observations holds.

        The server re-reads ``predicate`` whenever one of its observations
        changes, and `RUNTIME_OBSERVATION_BUDGET_SECONDS` is only the backstop
        that reports ``what`` was never observed.
        """

        await self._observations.until(predicate, what=what)

    def wait_until(self, predicate: Callable[[], bool], timeout: float) -> bool:
        """Block the calling thread until ``predicate`` holds or ``timeout`` ends."""

        return self._observations.wait_until(predicate, timeout)

    @property
    def accepted_connections(self) -> int:
        return self._ledger.accepted

    @property
    def closed_connections(self) -> int:
        return self._ledger.closed

    @property
    def open_connections(self) -> int:
        return self._ledger.open

    @property
    def seen_uids(self) -> frozenset[int]:
        """The UIDs this server holds as read right now."""

        return frozenset(self._seen)

    def commands_named(self, name: str) -> list[ImapCommand]:
        """Every received command of one kind, ``UID FETCH`` counting as ``FETCH``."""

        return [command for command in list(self.commands) if command.name == name]

    def arrives(self, uid: int, mail: bytes) -> None:
        """A new mail lies in the mailbox; the next search finds it."""

        self._messages[uid] = mail

    def release_greeting(self) -> None:
        """Let every waiting connection past the greeting."""

        self._greet.set()

    def release_stall(self) -> None:
        """Answer every command this server was told to hold, and stop holding."""

        self.stall_commands = frozenset()
        self._stalled.set()

    def _serve(self) -> None:
        while not self._stop.is_set():
            try:
                connection, _address = self._listener.accept()
            except OSError:
                return
            self._ledger.accept()
            threading.Thread(
                target=self._converse, args=(connection,), daemon=True
            ).start()

    def _capabilities(self) -> str:
        return " ".join(
            (
                "IMAP4rev1",
                *self.capabilities,
                *(("STARTTLS",) if self._starttls else ()),
            )
        )

    def _converse(self, connection: socket.socket) -> None:
        # A client that refuses this server's certificate hangs up mid
        # handshake, which is the point of one of these tests, not a defect.
        try:
            with connection, contextlib.suppress(OSError):
                self._greet.wait()
                if self._stop.is_set():
                    return
                active = connection
                if self._implicit_tls is not None:
                    active = self._implicit_tls.wrap_socket(
                        connection, server_side=True
                    )
                stream = active.makefile("rwb")
                self._pause()
                stream.write(
                    f"* OK [CAPABILITY {self._capabilities()}] "
                    "scripted ready\r\n".encode()
                )
                stream.flush()
                while True:
                    upgrade_tag = self._exchange(stream)
                    if upgrade_tag is None:
                        return
                    if self._starttls is None:
                        raise AssertionError("STARTTLS requested by a cleartext server")
                    stream.write(f"{upgrade_tag} OK Begin TLS\r\n".encode())
                    stream.flush()
                    stream.close()
                    active = self._starttls.wrap_socket(active, server_side=True)
                    stream = active.makefile("rwb")
        finally:
            self._ledger.release()

    def _pause(self) -> None:
        if self.response_delay > 0.0:
            time.sleep(self.response_delay)

    def _exchange(self, stream: IO[bytes]) -> str | None:
        """Answer commands until the peer leaves; return a STARTTLS tag if asked."""

        idle_tag: str | None = None
        for raw_line in stream:
            line = raw_line.decode("utf-8", errors="replace").strip()
            if not line:
                return None
            if line.upper() == "DONE":
                # IDLE is terminated by an untagged line, so it cannot be
                # parsed like every other command.
                stream.write(b"* OK IDLE terminated\r\n")
                stream.write(f"{idle_tag} OK IDLE completed\r\n".encode())
                stream.flush()
                continue
            tag, _, remainder = line.partition(" ")
            tokens = remainder.split()
            command = tokens[0].upper() if tokens else ""
            if command == "UID" and len(tokens) > 1:
                command = tokens[1].upper()
            if command == "STARTTLS":
                return tag
            record = ImapCommand(line=line)
            self.commands.append(record)
            self._observations.changed()
            if command == "IDLE":
                idle_tag = tag
            if command == "MOVE" and self._disconnect_move:
                self.moved_uids.extend(_uid_set(tokens[2]))
                return None
            if command == "FETCH" and len(tokens) > 2 and tokens[2].isdigit():
                uid = int(tokens[2])
                if uid in self._disconnect_fetch_once:
                    self._disconnect_fetch_once.remove(uid)
                    return None
            if command in self.stall_commands:
                self._stalled.wait()
                if self._stop.is_set():
                    return None
            self._pause()
            if command == "AUTHENTICATE" and tokens == ["AUTHENTICATE", "XOAUTH2"]:
                stream.write(b"+ \r\n")
                stream.flush()
                response = stream.readline().strip()
                handler = self._xoauth2
                accepted = handler is not None and handler(base64.b64decode(response))
                if not accepted and self._xoauth2_challenge is not None:
                    stream.write(
                        b"+ " + base64.b64encode(self._xoauth2_challenge) + b"\r\n"
                    )
                    stream.flush()
                    assert stream.readline() == b"\r\n"
                outcome = b"OK authenticated" if accepted else self._xoauth2_refusal
                stream.write(tag.encode() + b" " + outcome + b"\r\n")
                stream.flush()
                continue
            for reply in self._replies(tag, command, tokens, line):
                stream.write(reply)
                record.response_bytes += len(reply)
            stream.flush()
            if command == "LOGOUT":
                return None
        return None

    def _replies(
        self, tag: str, command: str, tokens: Sequence[str], line: str
    ) -> tuple[bytes, ...]:
        if command == "LOGIN" and (
            self.refuse_login
            or (self.refuse_reconnect and self.accepted_connections > 1)
        ):
            return (f"{tag} NO [AUTHENTICATIONFAILED] refused\r\n".encode(),)
        if command == "LOGIN" and self._authenticated_capabilities is not None:
            capabilities = " ".join(("IMAP4rev1", *self._authenticated_capabilities))
            return (f"{tag} OK [CAPABILITY {capabilities}] authenticated\r\n".encode(),)
        if command in self._refuse:
            return (f"{tag} NO {command} refused\r\n".encode(),)
        if command == "IDLE":
            # The adapter reads the continuation and then one untagged line, so
            # the arrival notice must follow immediately -- unless this server
            # is being silent, which is what an idle mailbox looks like.
            if self.idle_silent:
                return (b"+ idling\r\n",)
            return (b"+ idling\r\n", b"* 2 EXISTS\r\n")
        if command == "CAPABILITY":
            return (
                f"* CAPABILITY {self._capabilities()}\r\n".encode(),
                f"{tag} OK CAPABILITY completed\r\n".encode(),
            )
        if command == "LIST":
            listed = tuple(
                f'* LIST (\\HasNoChildren) "{self._delimiter}" "{folder}"\r\n'.encode()
                for folder in self._folders
            )
            return (*listed, f"{tag} OK LIST completed\r\n".encode())
        if command == "SELECT":
            return (
                f"* {len(self._messages)} EXISTS\r\n".encode(),
                f"* OK [UIDVALIDITY {self.uidvalidity}] UIDs valid\r\n".encode(),
                f"{tag} OK [READ-WRITE] SELECT completed\r\n".encode(),
            )
        if command == "SEARCH":
            if "CHARSET" in {token.upper() for token in tokens}:
                # Microsoft's IMAP accepts only US-ASCII in a search and refuses
                # a search that names another charset.
                return (f"{tag} NO [BADCHARSET (US-ASCII)] SEARCH\r\n".encode(),)
            matching = (
                uid
                for uid in sorted(self._messages)
                if "UNSEEN" not in {token.upper() for token in tokens}
                or uid not in self._seen
            )
            listed = " ".join(str(uid) for uid in matching)
            return (
                f"* SEARCH {listed}\r\n".encode(),
                f"{tag} OK SEARCH completed\r\n".encode(),
            )
        if command == "FETCH":
            return self._fetch_replies(tag, line)
        if command == "MOVE":
            self.moved_uids.extend(_uid_set(tokens[2]))
        if command == "STORE" and "\\Seen" in line and "+FLAGS" in line.upper():
            self._seen.update(_uid_set(tokens[2]))
        if command == "LOGOUT":
            return (b"* BYE signing off\r\n", f"{tag} OK LOGOUT completed\r\n".encode())
        return (f"{tag} OK {command} completed\r\n".encode(),)

    def _fetch_replies(self, tag: str, line: str) -> tuple[bytes, ...]:
        match = re.fullmatch(r"\S+ UID FETCH (\S+) \((.*)\)", line, flags=re.IGNORECASE)
        if match is None:
            return (f"{tag} BAD unsupported FETCH\r\n".encode(),)
        requested = _uid_set(match.group(1))
        items = re.findall(
            r"[A-Za-z0-9.]+(?:\[[^\]]*\](?:<\d+\.\d+>)?)?", match.group(2)
        )
        self.fetched_uids.extend(str(uid) for uid in requested)
        self._observations.changed()
        if self._empty_fetch:
            return (f"{tag} OK FETCH completed\r\n".encode(),)
        if self._refuse_multi_uid_fetch and len(requested) > 1:
            return (f"{tag} NO FETCH refused\r\n".encode(),)
        if any(str(uid) in self._refuse_fetch_of for uid in requested):
            return (f"{tag} NO FETCH refused\r\n".encode(),)
        answered = [
            uid
            for uid in requested
            if uid in self._messages and uid not in self._drop_uids
        ]
        replies = [(uid, self._fetch_reply(uid, items)) for uid in answered]
        self._seen.update(uid for uid in answered if _reads_the_message(items))
        if self._reverse_fetch_replies:
            replies.reverse()
        wire: list[bytes] = []
        for uid, reply in replies:
            if self._interleave_flag_updates:
                # A FLAGS update naming no UID cannot be attributed to a message,
                # and one that repeats the UID restates what the reply says.
                wire.append(b"* 1 FETCH (FLAGS (\\Seen))\r\n")
            wire.append(reply)
            if self._interleave_flag_updates:
                wire.append(
                    f"* {self._sequence(uid)} FETCH (UID {uid} FLAGS ({self._flags(uid)}))\r\n".encode()
                )
        return (*wire, f"{tag} OK FETCH completed\r\n".encode())

    def _sequence(self, uid: int) -> int:
        return sorted(self._messages).index(uid) + 1

    def _flags(self, uid: int) -> str:
        return "\\Seen" if uid in self._seen else ""

    def _fetch_reply(self, uid: int, items: Sequence[str]) -> bytes:
        raw = self._messages[uid]
        parsed = email.message_from_bytes(raw)
        # Like the servers this stands in for, FLAGS is answered ahead of the
        # data items whatever order they were asked in.
        wanted = sorted(
            (item for item in items if item.upper() != "UID"),
            key=lambda item: item.upper() != "FLAGS",
        )
        if self._reverse_fetch_items:
            wanted.reverse()
        pieces: list[bytes] = []
        for item in wanted:
            name = item.upper()
            if name == "FLAGS":
                pieces.append(f"FLAGS ({self._flags(uid)})".encode())
            elif name == "BODYSTRUCTURE":
                # A server that leaves out the extension data of a part gives no
                # disposition slot to read.
                structure = (
                    b'("TEXT" "PLAIN")'
                    if uid in self._unreadable_structure_uids
                    else self._structure.of(parsed)
                )
                pieces.append(b"BODYSTRUCTURE " + structure)
            elif name == "RFC822":
                pieces.append(b"RFC822 " + _literal(raw))
            elif name == "RFC822.SIZE":
                pieces.append(f"RFC822.SIZE {len(raw)}".encode())
            elif name.startswith(("BODY[", "BODY.PEEK[")):
                section, _, partial_range = item.partition("[")[2].partition("]")
                octets, origin = _section(raw, section), ""
                if partial_range and not self._ignore_partial:
                    start, size = map(int, partial_range.strip("<>").split("."))
                    octets, origin = octets[start : start + size], f"<{start}>"
                pieces.append(f"BODY[{section}]{origin} ".encode() + _literal(octets))
            else:
                raise AssertionError(f"scripted IMAP server has no item {item!r}")
        uid_piece = f"UID {uid}".encode()
        ordered = (
            [*pieces, uid_piece] if self._reverse_fetch_items else [uid_piece, *pieces]
        )
        return b"* %d FETCH (%s)\r\n" % (self._sequence(uid), b" ".join(ordered))


def _reads_the_message(items: Sequence[str]) -> bool:
    """Whether a FETCH of these items sets ``\\Seen`` (RFC 3501 6.4.5): not a PEEK."""

    return any(
        item.upper() == "RFC822" or item.upper().startswith("BODY[") for item in items
    )


def _literal(body: bytes) -> bytes:
    return f"{{{len(body)}}}\r\n".encode() + body


@dataclass(frozen=True)
class AcceptedMessage:
    """One message the SMTP server took through ``DATA`` and acknowledged."""

    sender: str
    recipients: tuple[str, ...]
    raw: bytes

    @property
    def parsed(self) -> Message:
        return email.message_from_bytes(self.raw)

    @property
    def subject(self) -> str:
        return str(self.parsed.get("Subject", ""))


class ScriptedSMTPServer:
    """Just enough SMTP for ``connect()`` to reach its IMAP half, and to take a send.

    ``StandardEmailAdapter.connect`` opens SMTP and IMAP together, so a test of
    the inbound watch loop cannot reach the loop without one. It answers a
    greeting, an EHLO and an AUTH, and it accepts a message through ``DATA``.

    ``hold_data`` makes the server begin a ``DATA`` exchange -- it answers ``354``
    and reads the message -- and then stay silent until ``release_data``: the
    state of a mail server that has the message and has not yet said it accepted
    it. ``data_exchanges_begun`` counts the exchanges that reached that point and
    ``accepted_messages`` the messages the server acknowledged, so a test can say
    "the server is mid-exchange and has accepted nothing" as a relation between
    two of the server's own observations.
    """

    def __init__(
        self,
        *,
        implicit_tls: ssl.SSLContext | None = None,
        starttls: ssl.SSLContext | None = None,
        hold_greeting: bool = False,
        refuse_login: bool = False,
        echo_auth_on_refusal: bool = False,
        response_delay: float = 0.0,
        hold_data: bool = False,
        reject_first_data: bool = False,
        data_refusal: bytes | None = None,
        recipient_refusals: dict[str, bytes] | None = None,
        xoauth2: Callable[[bytes], bool] | None = None,
        xoauth2_challenge: bytes | None = None,
        xoauth2_refusal: bytes = b"535 5.7.8 authentication failed",
    ) -> None:
        self._implicit_tls = implicit_tls
        self._starttls = starttls
        self.refuse_login = refuse_login
        self._echo_auth_on_refusal = echo_auth_on_refusal
        self._xoauth2 = xoauth2
        self._xoauth2_challenge = xoauth2_challenge
        self._xoauth2_refusal = xoauth2_refusal
        self._reject_first_data = reject_first_data
        self._data_refusal = data_refusal
        self._recipient_refusals = recipient_refusals or {}
        self.response_delay = response_delay
        self._greet = threading.Event()
        if not hold_greeting:
            self._greet.set()
        self._data_released = threading.Event()
        if not hold_data:
            self._data_released.set()
        self._data_lock = threading.Lock()
        self._data_begun = 0
        self._accepted: list[AcceptedMessage] = []
        self._greetings: list[str] = []
        self._observations = _Observations()
        self._ledger = _ConnectionLedger(self._observations)
        self._listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._listener.bind(("127.0.0.1", 0))
        self._listener.listen(8)
        self.port = int(self._listener.getsockname()[1])
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._serve, daemon=True)

    def __enter__(self) -> ScriptedSMTPServer:
        self._thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        del exc
        self._stop.set()
        self._greet.set()
        self._data_released.set()
        self._observations.stop()
        self._listener.close()

    async def until(self, predicate: Callable[[], bool], *, what: str) -> None:
        """Return once ``predicate`` over this server's observations holds.

        The server re-reads ``predicate`` whenever one of its observations
        changes, and `RUNTIME_OBSERVATION_BUDGET_SECONDS` is only the backstop
        that reports ``what`` was never observed.
        """

        await self._observations.until(predicate, what=what)

    def wait_until(self, predicate: Callable[[], bool], timeout: float) -> bool:
        """Block the calling thread until ``predicate`` holds or ``timeout`` ends."""

        return self._observations.wait_until(predicate, timeout)

    @property
    def accepted_connections(self) -> int:
        return self._ledger.accepted

    @property
    def closed_connections(self) -> int:
        return self._ledger.closed

    @property
    def open_connections(self) -> int:
        return self._ledger.open

    @property
    def data_exchanges_begun(self) -> int:
        """How many messages the server took through ``DATA``, acknowledged or not."""

        with self._data_lock:
            return self._data_begun

    @property
    def accepted_messages(self) -> tuple[AcceptedMessage, ...]:
        """The messages the server acknowledged, in the order it did."""

        with self._data_lock:
            return tuple(self._accepted)

    @property
    def greetings(self) -> tuple[str, ...]:
        """The identities supplied by clients in EHLO commands."""

        with self._data_lock:
            return tuple(self._greetings)

    def release_greeting(self) -> None:
        self._greet.set()

    def release_data(self) -> None:
        """Acknowledge every message the server is holding, and stop holding."""

        self._data_released.set()

    def _serve(self) -> None:
        while not self._stop.is_set():
            try:
                connection, _address = self._listener.accept()
            except OSError:
                return
            self._ledger.accept()
            threading.Thread(
                target=self._converse, args=(connection,), daemon=True
            ).start()

    def _pause(self) -> None:
        if self.response_delay > 0.0:
            time.sleep(self.response_delay)

    def _converse(self, connection: socket.socket) -> None:
        try:
            with connection, contextlib.ExitStack() as resources:
                active = connection
                if self._implicit_tls is not None:
                    active = self._implicit_tls.wrap_socket(
                        connection, server_side=True
                    )
                    resources.callback(active.close)
                stream = resources.enter_context(active.makefile("rwb"))
                self._greet.wait()
                if self._stop.is_set():
                    return
                self._pause()
                stream.write(b"220 scripted smtp ready\r\n")
                stream.flush()
                sender = ""
                recipients: list[str] = []
                greeted = False
                secured = self._implicit_tls is not None
                while raw_line := stream.readline():
                    line = raw_line.decode("utf-8", errors="replace").strip()
                    upper = line.split(" ")[0].upper()
                    self._pause()
                    if upper == "EHLO":
                        greeted = True
                        with self._data_lock:
                            self._greetings.append(line.partition(" ")[2])
                        stream.write(b"250-scripted\r\n")
                        if self._starttls is not None:
                            stream.write(b"250-STARTTLS\r\n")
                        stream.write(b"250 AUTH PLAIN LOGIN XOAUTH2\r\n")
                    elif upper == "STARTTLS":
                        if self._starttls is None:
                            stream.write(b"454 TLS unavailable\r\n")
                        else:
                            stream.write(b"220 Begin TLS\r\n")
                            stream.flush()
                            stream.close()
                            active = self._starttls.wrap_socket(
                                active, server_side=True
                            )
                            resources.callback(active.close)
                            stream = resources.enter_context(active.makefile("rwb"))
                            greeted = False
                            secured = True
                    elif upper == "AUTH":
                        _, _, authentication = line.partition(" ")
                        mechanism, _, encoded = authentication.partition(" ")
                        accepted = not self.refuse_login
                        if mechanism.upper() == "XOAUTH2":
                            assert greeted and secured and encoded
                            handler = self._xoauth2
                            accepted = (
                                accepted
                                and handler is not None
                                and handler(base64.b64decode(encoded))
                            )
                            if not accepted:
                                if self._xoauth2_challenge is not None:
                                    stream.write(
                                        b"334 "
                                        + base64.b64encode(self._xoauth2_challenge)
                                        + b"\r\n"
                                    )
                                    stream.flush()
                                    assert stream.readline() == b"\r\n"
                                stream.write(self._xoauth2_refusal + b"\r\n")
                                stream.flush()
                                continue
                        if not accepted:
                            if self._echo_auth_on_refusal:
                                stream.write(
                                    f"535 5.7.8 Auth rejected payload={line}\r\n".encode()
                                )
                            else:
                                stream.write(b"535 5.7.8 authentication failed\r\n")
                        else:
                            stream.write(b"235 authenticated\r\n")
                    elif upper == "MAIL":
                        sender = _path_of(line)
                        recipients = []
                        stream.write(b"250 ok\r\n")
                    elif upper == "RCPT":
                        recipient = _path_of(line)
                        refusal = self._recipient_refusals.get(recipient)
                        if refusal is None:
                            recipients.append(recipient)
                        stream.write((refusal or b"250 ok") + b"\r\n")
                    elif upper == "DATA":
                        stream.write(b"354 end data with <CR><LF>.<CR><LF>\r\n")
                        stream.flush()
                        raw = _read_data(stream)
                        with self._data_lock:
                            self._data_begun += 1
                        self._observations.changed()
                        self._data_released.wait()
                        if self._stop.is_set():
                            return
                        with self._data_lock:
                            reject = self._reject_first_data
                            self._reject_first_data = False
                        refusal = (
                            b"451 4.3.0 temporary delivery failure"
                            if reject
                            else self._data_refusal
                        )
                        if refusal is not None:
                            stream.write(refusal + b"\r\n")
                            stream.flush()
                            continue
                        with self._data_lock:
                            self._accepted.append(
                                AcceptedMessage(sender, tuple(recipients), raw)
                            )
                        self._observations.changed()
                        stream.write(b"250 ok queued\r\n")
                    elif upper == "QUIT":
                        stream.write(b"221 bye\r\n")
                        stream.flush()
                        return
                    else:
                        stream.write(b"250 ok\r\n")
                    stream.flush()
        except OSError:
            return
        finally:
            self._ledger.release()


def _path_of(command: str) -> str:
    """The address inside the ``<...>`` of a ``MAIL FROM`` or ``RCPT TO`` line."""

    return command.partition("<")[2].partition(">")[0]


def _read_data(stream: IO[bytes]) -> bytes:
    """The message up to, and not including, the lone-dot terminator."""

    lines: list[bytes] = []
    for raw_line in stream:
        if raw_line.rstrip(b"\r\n") == b".":
            break
        # Undo the dot-stuffing the client applied to a line that began with one.
        lines.append(raw_line[1:] if raw_line.startswith(b"..") else raw_line)
    return b"".join(lines)
