"""Microsoft Outlook and Graph use distinct access tokens from the same grant."""

from urllib.parse import parse_qs

import httpx
import pytest
from helpers.network_egress import configured_transport_egress
from helpers.scripted_mail_servers import ScriptedIMAPServer
from perdura.abi.plugin.email import EmailAddress, EmailOutboundMessage, EmailSecurity
from perdura.abi.plugin.email_credentials import EmailRefreshGrant
from perdura.abi.plugin.gateway import IngressQueuesConfig
from perdura.plugins.builtin.email.adapter import StandardEmailAdapter

from .email_test_support import (
    LoopbackMailEgress,
    issue_loopback_mail_tls,
    microsoft_token_scope_error,
)

pytestmark = pytest.mark.contract_family("runtime.gateway")


@pytest.mark.anyio
async def test_imap_can_renew_a_rejected_token_without_replacing_graph_access(tmp_path):
    mailbox = "agent@example.test"
    imap_host = "outlook.office365.com"
    stored = "initial-fixture"
    renewed: list[str] = []
    submitted: list[str] = []

    async def load() -> str:
        return stored

    async def rotate(previous: str, replacement: str) -> None:
        nonlocal stored
        assert previous == stored
        stored = replacement
        renewed.append(replacement)

    async def invalidate(_previous: str) -> None:
        raise AssertionError("A rejected access token does not revoke this grant")

    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.host == "graph.microsoft.com":
            submitted.append(request.headers["authorization"])
            return httpx.Response(202)
        fields = parse_qs(request.content.decode("ascii"))
        assert fields["grant_type"] == ["refresh_token"]
        (scope,) = fields["scope"]
        if (error := microsoft_token_scope_error(scope)) is not None:
            return error
        (refresh,) = fields["refresh_token"]
        match scope, refresh:
            case "https://graph.microsoft.com/Mail.Send", "initial-fixture":
                access, replacement, scope = (
                    "graph-fixture",
                    "graph-renewed",
                    "Mail.Send",
                )
            case "https://outlook.office.com/IMAP.AccessAsUser.All", "graph-renewed":
                access, replacement = "imap-refused", "imap-renewed"
            case "https://outlook.office.com/IMAP.AccessAsUser.All", "imap-renewed":
                access, replacement = "imap-accepted", "final-fixture"
            case _:
                raise AssertionError((scope, refresh))
        return httpx.Response(
            200,
            json={
                "access_token": access,
                "refresh_token": replacement,
                "scope": scope,
                "expires_in": 3600,
            },
        )

    microsoft = configured_transport_egress(httpx.MockTransport(respond))
    tls = issue_loopback_mail_tls(tmp_path, dns_names=(imap_host,))

    def accepts(response: bytes) -> bool:
        return (
            response == f"user={mailbox}\x01auth=Bearer imap-accepted\x01\x01".encode()
        )

    with ScriptedIMAPServer(implicit_tls=tls.server_context(), xoauth2=accepts) as imap:

        def egress(endpoint):
            if endpoint.host in {"login.microsoftonline.com", "graph.microsoft.com"}:
                return microsoft(endpoint)
            assert (endpoint.host, endpoint.port) == (imap_host, 993)
            return LoopbackMailEgress(endpoint=endpoint, loopback_port=imap.port)

        adapter = StandardEmailAdapter(
            email_address=mailbox,
            username=mailbox,
            password="",
            imap_host=imap_host,
            imap_port=993,
            imap_security=EmailSecurity.TLS,
            smtp_host=None,
            smtp_port=None,
            smtp_security=None,
            ca_certificate_data=tls.ca_cert_path.read_text(),
            queue_config=IngressQueuesConfig().email,
            watch_folders=lambda: ("INBOX",),
            egress=egress,
            refresh_grant=EmailRefreshGrant(load, rotate, invalidate),
        )
        try:
            await adapter.connect()
            assert "INBOX" in await adapter.list_folders()
            assert submitted == []
            confirmation = await adapter.send(
                EmailOutboundMessage(
                    subject="Microsoft submission",
                    text="Sent from the mailbox.",
                    to=(EmailAddress(address="recipient@example.test"),),
                )
            )
            assert confirmation.accepted_recipients == ("recipient@example.test",)
            assert submitted == ["Bearer graph-fixture"]
            assert len(imap.commands_named("AUTHENTICATE")) == 3
            assert renewed == ["graph-renewed", "imap-renewed", "final-fixture"]
        finally:
            await adapter.disconnect()
