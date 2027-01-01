from __future__ import annotations

import asyncio
import smtplib
import threading
import time
from email.message import EmailMessage

import pytest
from helpers.scripted_mail_servers import bodystructure_of
from perdura.abi.plugin.delivery import DeliveryErrorCategory, ProviderDeliveryError
from perdura.abi.plugin.email import (
    EmailAddress,
    EmailOutboundMessage,
    EmailSecurity,
)
from perdura.abi.plugin.gateway import IngressQueuesConfig
from perdura.infra.runtime.gateway.email_operation_port import EmailAdapterPort
from perdura.infra.runtime.sandbox.network_egress import host_configured_egress
from perdura.plugins.builtin.email.adapter import (
    StandardEmailAdapter,
)


def test_standard_adapter_implements_every_email_adapter_port_method() -> None:
    declared = tuple(
        name for name in vars(EmailAdapterPort) if not name.startswith("_")
    )
    assert declared
    for method_name in declared:
        assert callable(getattr(StandardEmailAdapter, method_name, None)), method_name
    # poll_events alias must be gone — events() is the single inbound entry point.
    assert not hasattr(StandardEmailAdapter, "poll_events")


@pytest.mark.parametrize(
    ("smtp_host", "imap_host", "named"),
    (
        ("not a host", "imap.example.com", "smtp_host"),
        ("smtp.example.com", "not a host", "imap_host"),
    ),
)
def test_an_unusable_configured_host_fails_where_it_is_written(
    smtp_host: str, imap_host: str, named: str
) -> None:
    """A malformed endpoint must fail at configuration, not at first connect."""

    with pytest.raises(ValueError) as failure:
        StandardEmailAdapter(
            egress=host_configured_egress,
            email_address="sender@example.com",
            smtp_host=smtp_host,
            smtp_port=3025,
            imap_host=imap_host,
            imap_port=3143,
            username="sender@example.com",
            password="test-password",  # pragma: allowlist secret
            smtp_security=EmailSecurity.NONE,
            imap_security=EmailSecurity.NONE,
            watch_folders=lambda: (),
            queue_config=IngressQueuesConfig().email,
        )

    message = str(failure.value)
    assert named in message


class _ConcurrentDetectingSMTP:
    def __init__(self) -> None:
        self._active = threading.Lock()
        self.reentered = False
        self.sent_subjects: list[str] = []

    def login(self, username: str, password: str) -> None:
        del username, password

    def quit(self) -> None:
        pass

    def close(self) -> None:
        pass

    def send_message(self, message: EmailMessage, *, to_addrs: list[str]) -> None:
        del to_addrs
        entered = self._active.acquire(blocking=False)
        if not entered:
            self.reentered = True
            raise RuntimeError("SMTP send_message reentered")
        try:
            self.sent_subjects.append(str(message["Subject"]))
            time.sleep(0.02)
        finally:
            self._active.release()


class _DisconnectingSMTP:
    def __init__(self) -> None:
        self.login_count = 0
        self.closed = False
        self.sent_subjects: list[str] = []

    def login(self, username: str, password: str) -> None:
        del username, password
        self.login_count += 1

    def quit(self) -> None:
        self.closed = True

    def close(self) -> None:
        self.closed = True

    def send_message(self, message: EmailMessage, *, to_addrs: list[str]) -> None:
        del to_addrs
        self.sent_subjects.append(str(message["Subject"]))


class _PartiallyRefusingSMTP:
    def login(self, username: str, password: str) -> None:
        del username, password

    def send_message(
        self,
        message: EmailMessage,
        *,
        to_addrs: list[str],
    ) -> dict[str, tuple[int, bytes]]:
        del message
        return {to_addrs[-1]: (550, b"mailbox unavailable")}


class _FailingSMTP:
    def __init__(self) -> None:
        self.send_count = 0

    def login(self, username: str, password: str) -> None:
        del username, password

    def send_message(self, message: EmailMessage, *, to_addrs: list[str]) -> None:
        del message, to_addrs
        self.send_count += 1
        raise smtplib.SMTPServerDisconnected("lost")

    def quit(self) -> None:
        pass

    def close(self) -> None:
        pass


def _fetch_answer(raw: bytes, uid: str, items: str) -> list[object]:
    """How a server answers one UID FETCH of a single-part message."""

    head, _, body = raw.partition(b"\n\n")
    if "BODYSTRUCTURE" in items:
        header = head + b"\n\n"
        return [
            (
                b"1 (UID %s FLAGS (\\Seen) BODYSTRUCTURE %s BODY[HEADER] {%d}"
                % (uid.encode(), bodystructure_of(raw), len(header)),
                header,
            ),
            b")",
        ]
    assert items == "(BODY.PEEK[1])", items
    return [(b"1 (UID %s BODY[1] {%d}" % (uid.encode(), len(body)), body), b")"]


class _PlainIMAPCapabilities:
    capabilities = ("IMAP4REV1",)

    def response(self, code: str) -> tuple[str, list[None]]:
        return code, [None]


class _ConcurrentDetectingIMAP(_PlainIMAPCapabilities):
    def __init__(self, raw_message: bytes) -> None:
        self.raw_message = raw_message
        self._active = threading.Lock()
        self.reentered = False
        self.closed = False
        self.selected_folders: list[str] = []
        self.uid_calls: list[tuple[str, tuple[str, ...]]] = []

    def login(self, username: str, password: str) -> None:
        del username, password

    def logout(self) -> None:
        self.closed = True

    def select(self, folder: str) -> tuple[str, list[bytes]]:
        self.selected_folders.append(folder)
        return "OK", []

    def uid(self, command: str, *args: str) -> tuple[str, list[object]]:
        entered = self._active.acquire(blocking=False)
        if not entered:
            self.reentered = True
            raise RuntimeError("IMAP uid reentered")
        try:
            self.uid_calls.append((command, args))
            time.sleep(0.02)
            if command == "FETCH":
                return "OK", _fetch_answer(self.raw_message, *args)
            raise AssertionError(command)
        finally:
            self._active.release()


class _ReconnectableIMAP(_PlainIMAPCapabilities):
    def __init__(self, raw_message: bytes, *, fail_fetch: bool) -> None:
        self.raw_message = raw_message
        self.login_count = 0
        self.logout_count = 0
        self.fetch_count = 0
        self.fail_fetch = fail_fetch

    def login(self, username: str, password: str) -> None:
        del username, password
        self.login_count += 1

    def logout(self) -> None:
        self.logout_count += 1

    def select(self, folder: str) -> tuple[str, list[bytes]]:
        assert folder == "INBOX"
        return "OK", []

    def uid(self, command: str, *args: str) -> tuple[str, list[object]]:
        if command != "FETCH":
            raise AssertionError(command)
        self.fetch_count += 1
        if self.fail_fetch and self.fetch_count == 1:
            raise OSError("imap link dropped")
        return "OK", _fetch_answer(self.raw_message, *args)


@pytest.mark.asyncio
async def test_standard_email_adapter_serializes_concurrent_smtp_sends(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    smtp = _ConcurrentDetectingSMTP()
    monkeypatch.setattr(
        "perdura.plugins.builtin.email.adapter.open_smtp_client",
        lambda *args, **kwargs: smtp,
    )
    adapter = StandardEmailAdapter(
        egress=host_configured_egress,
        email_address="sender@example.com",
        smtp_host="localhost",
        smtp_port=3025,
        imap_host="localhost",
        imap_port=3143,
        username="sender@example.com",
        password="test-password",  # pragma: allowlist secret
        smtp_security=EmailSecurity.NONE,
        imap_security=EmailSecurity.NONE,
        watch_folders=lambda: (),
        queue_config=IngressQueuesConfig().email,
    )
    await adapter.connect()

    first = EmailOutboundMessage(
        subject="first",
        to=(EmailAddress(address="a@example.com"),),
        text="hello",
    )
    second = EmailOutboundMessage(
        subject="second",
        to=(EmailAddress(address="b@example.com"),),
        text="hello",
    )

    confirmations = await asyncio.gather(adapter.send(first), adapter.send(second))

    assert smtp.reentered is False
    assert smtp.sent_subjects == ["first", "second"]
    assert [item.subject for item in confirmations] == ["first", "second"]


@pytest.mark.asyncio
async def test_standard_email_adapter_reports_partially_refused_recipients(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    smtp = _PartiallyRefusingSMTP()
    monkeypatch.setattr(
        "perdura.plugins.builtin.email.adapter.open_smtp_client",
        lambda *args, **kwargs: smtp,
    )
    adapter = StandardEmailAdapter(
        egress=host_configured_egress,
        email_address="sender@example.com",
        smtp_host="localhost",
        smtp_port=3025,
        imap_host="localhost",
        imap_port=3143,
        username="sender@example.com",
        password="test-password",  # pragma: allowlist secret
        smtp_security=EmailSecurity.NONE,
        imap_security=EmailSecurity.NONE,
        watch_folders=lambda: (),
        queue_config=IngressQueuesConfig().email,
    )
    await adapter.connect()

    confirmation = await adapter.send(
        EmailOutboundMessage(
            subject="partial",
            to=(
                EmailAddress(address="accepted@example.com"),
                EmailAddress(address="refused@example.com"),
            ),
            text="hello",
        )
    )

    assert confirmation.accepted_recipients == ("accepted@example.com",)
    assert confirmation.refused_recipients == ("refused@example.com",)
    assert confirmation.smtp_response == {
        "refused@example.com": "550 mailbox unavailable"
    }


class _WhollyRefusingSMTP:
    def login(self, username: str, password: str) -> None:
        del username, password

    def send_message(
        self,
        message: EmailMessage,
        *,
        to_addrs: list[str],
    ) -> dict[str, tuple[int, bytes]]:
        del message
        raise smtplib.SMTPRecipientsRefused(
            {address: (550, b"mailbox unavailable") for address in to_addrs}
        )


@pytest.mark.asyncio
async def test_standard_email_adapter_reports_wholly_refused_recipients_as_typed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    smtp = _WhollyRefusingSMTP()
    monkeypatch.setattr(
        "perdura.plugins.builtin.email.adapter.open_smtp_client",
        lambda *args, **kwargs: smtp,
    )
    adapter = StandardEmailAdapter(
        egress=host_configured_egress,
        email_address="sender@example.com",
        smtp_host="localhost",
        smtp_port=3025,
        imap_host="localhost",
        imap_port=3143,
        username="sender@example.com",
        password="test-password",  # pragma: allowlist secret
        smtp_security=EmailSecurity.NONE,
        imap_security=EmailSecurity.NONE,
        watch_folders=lambda: (),
        queue_config=IngressQueuesConfig().email,
    )
    await adapter.connect()

    with pytest.raises(ProviderDeliveryError) as refusal:
        await adapter.send(
            EmailOutboundMessage(
                subject="refused",
                to=(EmailAddress(address="refused@example.com"),),
                text="hello",
            )
        )
    assert refusal.value.failure.category is DeliveryErrorCategory.PROVIDER_REJECTION
    assert refusal.value.failure.possibly_delivered is False


@pytest.mark.asyncio
async def test_standard_email_adapter_reconnects_smtp_before_send(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    smtp_clients: list[_DisconnectingSMTP] = []

    def _create_smtp(*args: object, **kwargs: object) -> _DisconnectingSMTP:
        del args, kwargs
        client = _DisconnectingSMTP()
        smtp_clients.append(client)
        return client

    monkeypatch.setattr(
        "perdura.plugins.builtin.email.adapter.open_smtp_client",
        _create_smtp,
    )
    adapter = StandardEmailAdapter(
        egress=host_configured_egress,
        email_address="sender@example.com",
        smtp_host="localhost",
        smtp_port=3025,
        imap_host="localhost",
        imap_port=3143,
        username="sender@example.com",
        password="test-password",  # pragma: allowlist secret
        smtp_security=EmailSecurity.NONE,
        imap_security=EmailSecurity.NONE,
        watch_folders=lambda: (),
        queue_config=IngressQueuesConfig().email,
    )
    await adapter.connect()
    await adapter.disconnect()

    confirmation = await adapter.send(
        EmailOutboundMessage(
            subject="reconnect smtp",
            to=(EmailAddress(address="recipient@example.com"),),
            text="hello",
        )
    )

    assert confirmation.subject == "reconnect smtp"
    assert len(smtp_clients) == 2
    assert smtp_clients[-1].sent_subjects == ["reconnect smtp"]
    assert smtp_clients[-1].login_count == 1


@pytest.mark.asyncio
async def test_standard_email_adapter_makes_one_smtp_call_per_attempt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    smtp = _FailingSMTP()
    monkeypatch.setattr(
        "perdura.plugins.builtin.email.adapter.open_smtp_client",
        lambda *args, **kwargs: smtp,
    )
    adapter = StandardEmailAdapter(
        egress=host_configured_egress,
        email_address="sender@example.com",
        smtp_host="localhost",
        smtp_port=3025,
        imap_host="localhost",
        imap_port=3143,
        username="sender@example.com",
        password="test-password",  # pragma: allowlist secret
        smtp_security=EmailSecurity.NONE,
        imap_security=EmailSecurity.NONE,
        watch_folders=lambda: (),
        queue_config=IngressQueuesConfig().email,
    )
    await adapter.connect()

    with pytest.raises(smtplib.SMTPServerDisconnected):
        await adapter.send(
            EmailOutboundMessage(
                subject="one attempt",
                to=(EmailAddress(address="recipient@example.com"),),
                text="hello",
            )
        )

    assert smtp.send_count == 1


@pytest.mark.asyncio
async def test_standard_email_adapter_retries_imap_operation_after_disconnect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    message = EmailMessage()
    message["From"] = "sender@example.com"
    message["To"] = "recipient@example.com"
    message["Subject"] = "Recoverable IMAP"
    message["Message-Id"] = "<recoverable-imap@example.com>"
    message.set_content("body")
    created_clients: list[_ReconnectableIMAP] = []
    fail_once = {"remaining": 1}

    def _create_imap_client(*args: object, **kwargs: object) -> _ReconnectableIMAP:
        del args, kwargs
        client = _ReconnectableIMAP(
            message.as_bytes(),
            fail_fetch=bool(fail_once["remaining"]),
        )
        fail_once["remaining"] = 0
        created_clients.append(client)
        return client

    monkeypatch.setattr(
        "perdura.plugins.builtin.email.adapter.open_imap_client",
        _create_imap_client,
    )
    monkeypatch.setattr(
        "perdura.plugins.builtin.email.adapter.open_smtp_client",
        lambda *args, **kwargs: _ConcurrentDetectingSMTP(),
    )
    adapter = StandardEmailAdapter(
        egress=host_configured_egress,
        email_address="sender@example.com",
        smtp_host="localhost",
        smtp_port=3025,
        imap_host="localhost",
        imap_port=3143,
        username="sender@example.com",
        password="secret",  # pragma: allowlist secret
        smtp_security=EmailSecurity.NONE,
        imap_security=EmailSecurity.TLS,
        watch_folders=lambda: (),
        queue_config=IngressQueuesConfig().email,
    )
    await adapter.connect()

    detail = await adapter.get_message(folder="INBOX", imap_uid="101")

    assert detail.imap_uid == "101"
    assert len(created_clients) == 2
    assert created_clients[1].fetch_count == 2


@pytest.mark.asyncio
async def test_standard_email_adapter_reuses_serialized_imap_client(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    message = EmailMessage()
    message["From"] = "sender@example.com"
    message["To"] = "recipient@example.com"
    message["Subject"] = "Reusable IMAP"
    message["Message-Id"] = "<reusable-imap@example.com>"
    message.set_content("body")
    imap_client = _ConcurrentDetectingIMAP(message.as_bytes())
    created_clients: list[_ConcurrentDetectingIMAP] = []

    def _create_imap_client(
        *args: object, **kwargs: object
    ) -> _ConcurrentDetectingIMAP:
        del args, kwargs
        created_clients.append(imap_client)
        return imap_client

    monkeypatch.setattr(
        "perdura.plugins.builtin.email.adapter.open_imap_client",
        _create_imap_client,
    )
    monkeypatch.setattr(
        "perdura.plugins.builtin.email.adapter.open_smtp_client",
        lambda *args, **kwargs: _ConcurrentDetectingSMTP(),
    )
    adapter = StandardEmailAdapter(
        egress=host_configured_egress,
        email_address="sender@example.com",
        smtp_host="localhost",
        smtp_port=3025,
        imap_host="localhost",
        imap_port=3143,
        username="sender@example.com",
        password="secret",  # pragma: allowlist secret
        smtp_security=EmailSecurity.NONE,
        imap_security=EmailSecurity.NONE,
        watch_folders=lambda: (),
        queue_config=IngressQueuesConfig().email,
    )
    await adapter.connect()

    messages = await asyncio.gather(
        adapter.get_message(folder="INBOX", imap_uid="101"),
        adapter.get_message(folder="INBOX", imap_uid="102"),
    )

    assert len(created_clients) == 1
    assert imap_client.reentered is False
    assert [item.imap_uid for item in messages] == ["101", "102"]
    assert imap_client.selected_folders == ["INBOX", "INBOX"]
    assert imap_client.uid_calls == [
        ("FETCH", ("101", "(UID FLAGS BODYSTRUCTURE BODY.PEEK[HEADER]<0.1048576>)")),
        ("FETCH", ("101", "(BODY.PEEK[1])")),
        ("FETCH", ("102", "(UID FLAGS BODYSTRUCTURE BODY.PEEK[HEADER]<0.1048576>)")),
        ("FETCH", ("102", "(BODY.PEEK[1])")),
    ]

    await adapter.disconnect()

    assert imap_client.closed is True
