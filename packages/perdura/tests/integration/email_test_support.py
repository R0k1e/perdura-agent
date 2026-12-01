from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
import imaplib
import ipaddress
import os
import ssl
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

import httpx
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.execution.network import (
    DEFAULT_NETWORK_STREAM_POLICY,
    NetworkDestinationRequirement,
    NetworkStreamPolicy,
)
from perdura.abi.plugin.email import (
    EmailAddress,
    EmailMessageDetail,
    EmailMessageSummary,
    EmailSecurity,
)
from perdura.abi.plugin.gateway import IngressQueuesConfig
from perdura.infra.runtime.sandbox.network_egress import (
    HostConfiguredEgress,
    host_configured_egress,
)
from perdura.plugins.builtin.email.adapter import StandardEmailAdapter


def microsoft_token_scope_error(*scopes: str) -> httpx.Response | None:
    resources = {
        scope.rsplit("/", 1)[0]
        for scope_list in scopes
        for scope in scope_list.split()
        if scope.startswith("https://")
    }
    if len(resources) > 1:
        return httpx.Response(
            400,
            json={
                "error": "invalid_scope",
                "error_description": "AADSTS70011: The scopes are incompatible.",
            },
        )
    return None


class LoopbackMailEgress(HostConfiguredEgress):
    """Dial a fixture socket while keeping the requested service's TLS name."""

    def __init__(
        self, *, endpoint: NetworkDestinationRequirement, loopback_port: int
    ) -> None:
        super().__init__(endpoint=endpoint)
        self._loopback = NetworkDestinationRequirement(
            host="127.0.0.1", port=loopback_port
        )

    def open_tcp(self, destination):
        assert destination == self.endpoint
        return host_configured_egress(self._loopback).open_tcp(self._loopback)


@dataclass(frozen=True)
class EmailLiveConfig:
    smtp_host: str
    smtp_port: int
    imap_host: str
    imap_port: int
    username: str
    password: str
    email_address: str
    archive_folder: str


def require_email_live_config() -> EmailLiveConfig:
    enabled = str(os.environ.get("PERDURA_EMAIL_TEST_ENABLED") or "").strip().lower()
    if enabled not in {"1", "true", "yes"}:
        pytest.skip("email live integration disabled; set PERDURA_EMAIL_TEST_ENABLED=1")
    values = {
        "smtp_host": os.environ.get("PERDURA_EMAIL_TEST_SMTP_HOST"),
        "smtp_port": os.environ.get("PERDURA_EMAIL_TEST_SMTP_PORT"),
        "imap_host": os.environ.get("PERDURA_EMAIL_TEST_IMAP_HOST"),
        "imap_port": os.environ.get("PERDURA_EMAIL_TEST_IMAP_PORT"),
        "username": os.environ.get("PERDURA_EMAIL_TEST_USERNAME"),
        "password": os.environ.get("PERDURA_EMAIL_TEST_PASSWORD"),
        "email_address": os.environ.get("PERDURA_EMAIL_TEST_ADDRESS"),
    }
    missing = [key for key, value in values.items() if not str(value or "").strip()]
    if missing:
        pytest.skip("email live integration missing env: " + ", ".join(sorted(missing)))
    return EmailLiveConfig(
        smtp_host=str(values["smtp_host"]),
        smtp_port=int(str(values["smtp_port"])),
        imap_host=str(values["imap_host"]),
        imap_port=int(str(values["imap_port"])),
        username=str(values["username"]),
        password=str(values["password"]),
        email_address=str(values["email_address"]),
        archive_folder=str(
            os.environ.get("PERDURA_EMAIL_TEST_ARCHIVE_FOLDER") or "Archive"
        ),
    )


def make_standard_email_adapter(
    config: EmailLiveConfig,
    *,
    watch_folders: tuple[str, ...] = ("INBOX",),
) -> StandardEmailAdapter:
    return StandardEmailAdapter(
        egress=host_configured_egress,
        email_address=config.email_address,
        smtp_host=config.smtp_host,
        smtp_port=config.smtp_port,
        imap_host=config.imap_host,
        imap_port=config.imap_port,
        username=config.username,
        password=config.password,
        smtp_security=EmailSecurity.NONE,
        imap_security=EmailSecurity.NONE,
        watch_folders=lambda: watch_folders,
        queue_config=IngressQueuesConfig().email,
    )


def loopback_adapter_for(
    port: int,
    *,
    smtp_port: int | None = None,
    watch_folders: tuple[str, ...] = ("INBOX", "Archive"),
    imap_security: EmailSecurity = EmailSecurity.NONE,
    ca_cert_path: str = "",
    policy: NetworkStreamPolicy = DEFAULT_NETWORK_STREAM_POLICY,
) -> StandardEmailAdapter:
    """The production adapter pointed at a scripted loopback mail server."""

    def _egress(endpoint: NetworkDestinationRequirement) -> HostConfiguredEgress:
        return HostConfiguredEgress(endpoint=endpoint, policy=policy)

    return StandardEmailAdapter(
        egress=_egress,
        email_address="agent@example.test",
        smtp_host="127.0.0.1",
        smtp_port=smtp_port if smtp_port is not None else port,
        imap_host="127.0.0.1",
        imap_port=port,
        username="agent",
        password="scripted-server-accepts-anything",  # pragma: allowlist secret
        smtp_security=EmailSecurity.NONE,
        imap_security=imap_security,
        ca_certificate_data=Path(ca_cert_path).read_text() if ca_cert_path else None,
        watch_folders=lambda: watch_folders,
        queue_config=IngressQueuesConfig().email,
    )


def unique_email_subject(prefix: str) -> str:
    return f"[email-live:{prefix}:{uuid.uuid4().hex}]"


async def wait_for_message_by_subject(
    adapter: StandardEmailAdapter,
    *,
    folder: str,
    subject: str,
    unread_only: bool = False,
    timeout_s: float = RUNTIME_OBSERVATION_BUDGET_SECONDS,
) -> EmailMessageSummary:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        rows, _not_listed = await adapter.list_messages(
            folder=folder,
            limit=50,
            unread_only=unread_only,
        )
        for row in rows:
            if row.subject == subject:
                return row
        await asyncio.sleep(0.5)
    raise AssertionError(
        f"email message not observed before timeout folder={folder!r} subject={subject!r}"
    )


async def get_message_by_subject(
    adapter: StandardEmailAdapter,
    *,
    folder: str,
    subject: str,
    unread_only: bool = False,
    timeout_s: float = RUNTIME_OBSERVATION_BUDGET_SECONDS,
) -> EmailMessageDetail:
    summary = await wait_for_message_by_subject(
        adapter,
        folder=folder,
        subject=subject,
        unread_only=unread_only,
        timeout_s=timeout_s,
    )
    return await adapter.get_message(folder=folder, imap_uid=summary.imap_uid)


def ensure_folder_exists(config: EmailLiveConfig, folder: str) -> None:
    imap_client = imaplib.IMAP4(config.imap_host, config.imap_port)
    try:
        imap_client.login(config.username, config.password)
        status, _ = imap_client.create(folder)
        if status not in {"OK", "NO"}:
            raise RuntimeError(
                f"ensure_folder_exists: unexpected CREATE status for folder={folder!r}: {status!r}"
            )
    finally:
        with contextlib.suppress(Exception):
            imap_client.logout()


def make_recipient(config: EmailLiveConfig) -> tuple[EmailAddress, ...]:
    return (EmailAddress(address=config.email_address, name="Email Live"),)


_LOOPBACK = "127.0.0.1"


@dataclass(frozen=True)
class LoopbackMailTls:
    """A private authority and the loopback server certificate it signed.

    ``ca_cert_path`` is what an operator writes into an email profile: the
    anchor that connection is verified against, and nothing else on this host
    trusts it.
    """

    ca_cert_path: Path
    server_certificate_path: Path
    server_key_path: Path

    def server_context(self) -> ssl.SSLContext:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(
            certfile=str(self.server_certificate_path),
            keyfile=str(self.server_key_path),
        )
        return context


def issue_loopback_mail_tls(
    directory: Path, *, dns_names: tuple[str, ...] = ()
) -> LoopbackMailTls:
    """Mint a private CA and a ``127.0.0.1`` server certificate under it."""

    now = dt.datetime.now(dt.UTC)
    authority_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    authority_name = x509.Name(
        [x509.NameAttribute(NameOID.COMMON_NAME, "perdura email test authority")]
    )
    authority = (
        x509.CertificateBuilder()
        .subject_name(authority_name)
        .issuer_name(authority_name)
        .public_key(authority_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(minutes=5))
        .not_valid_after(now + dt.timedelta(days=1))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .add_extension(
            x509.SubjectKeyIdentifier.from_public_key(authority_key.public_key()),
            critical=False,
        )
        .add_extension(
            x509.KeyUsage(
                digital_signature=True,
                content_commitment=False,
                key_encipherment=False,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=True,
                crl_sign=True,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .sign(authority_key, hashes.SHA256())
    )
    server_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    server = (
        x509.CertificateBuilder()
        .subject_name(
            x509.Name(
                [x509.NameAttribute(NameOID.COMMON_NAME, "perdura email test mail")]
            )
        )
        .issuer_name(authority_name)
        .public_key(server_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(minutes=5))
        .not_valid_after(now + dt.timedelta(days=1))
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(
            x509.SubjectAlternativeName(
                [
                    x509.IPAddress(ipaddress.ip_address(_LOOPBACK)),
                    *(x509.DNSName(name) for name in dns_names),
                ]
            ),
            critical=False,
        )
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(
                authority_key.public_key()
            ),
            critical=False,
        )
        .sign(authority_key, hashes.SHA256())
    )
    ca_cert_path = directory / "mail-ca.pem"
    server_certificate_path = directory / "mail-server.pem"
    server_key_path = directory / "mail-server-key.pem"
    ca_cert_path.write_bytes(authority.public_bytes(serialization.Encoding.PEM))
    server_certificate_path.write_bytes(server.public_bytes(serialization.Encoding.PEM))
    server_key_path.write_bytes(
        server_key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        )
    )
    return LoopbackMailTls(
        ca_cert_path=ca_cert_path,
        server_certificate_path=server_certificate_path,
        server_key_path=server_key_path,
    )
