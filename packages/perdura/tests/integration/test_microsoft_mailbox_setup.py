"""Connect and use a personal Microsoft mailbox through the Agent tools."""

from __future__ import annotations

import base64
import json
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from email import message_from_bytes
from email.policy import default
from functools import partial
from multiprocessing.connection import Connection
from pathlib import Path
from threading import Event
from time import time
from urllib.parse import parse_qs

import anyio
import httpx
import pytest
from helpers.builtin_plugins import builtins_with_edited_source
from helpers.context_completion import RunOutcomeStatus, wait_for_store_outcome
from helpers.context_view import view_context
from helpers.host_context_observation import wait_for_context_state
from helpers.host_crash import hold_host_at_cut, kill_host_at_cut
from helpers.host_state import host_server_state
from helpers.http_app import create_test_http_app, http_app_token
from helpers.network_egress import configured_transport_egress
from helpers.queued_inference import (
    ExecutePythonTurn,
    ProviderRequest,
    QueuedInferenceServer,
    ScriptedTurn,
    configure_local_provider,
    execute_python_turn,
    return_expression,
    written_report_return,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.scripted_mail_servers import ScriptedIMAPServer, ScriptedSMTPServer
from helpers.tool_sandbox_lane_support import (
    create_agent_context,
    patch_context_permission_rules,
    read_written_json_object,
)
from perdura.abi.execution.network import NetworkDestinationRequirement
from perdura.abi.execution.syscall import OperationOutcome
from perdura.abi.plugin.delivery import DeliveryErrorCategory
from perdura.abi.plugin.host_egress import (
    HostConfiguredEgressFactory,
    HostConfiguredEgressPort,
)
from perdura.abi.plugin.messaging_identity import email_account_from_profile
from perdura.abi.plugin.ownership import IMProfileOwner, PluginBinding
from perdura.abi.plugin.permission import (
    MessagingCounterpartKind,
    MessagingCounterpartPermissionObject,
    ObjectPermissionRuleDraft,
    PermissionLevel,
    PermissionRuleLifetime,
    PermissionRulesDraft,
)
from perdura.abi.plugin.secret_binding_permission import secret_binding_object
from perdura.abi.plugin.security import SecretBindingMetadata
from perdura.api.http.deps import HostServerState
from perdura.bootstrap import application_host
from perdura.contracts.dashboard.context_plugins import DashboardContextPluginListView
from perdura.infra.runtime.builtin_plugin_packages import (
    canonical_builtin_plugin_packages,
)
from perdura.infra.runtime.sandbox.network_egress import host_configured_egress
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID
from perdura.plugins.builtin.email.microsoft_oauth import MicrosoftMailConfig
from perdura.primitive.identities import ContextId as RuntimeContextId
from perdura.sdk import (
    ChannelId,
    Client,
    ContextCreated,
    ContextId,
    IdempotencyKey,
    MessageRequest,
)
from returns.result import Success

from .email_test_support import (
    LoopbackMailEgress,
    issue_loopback_mail_tls,
    microsoft_token_scope_error,
)

_MAILBOX_DOMAIN = "outlook.com"
_MAILBOX = f"reader@{_MAILBOX_DOMAIN}"
_PRIMARY_ALIAS = "primary@example.test"
_IMAP_HOST = "outlook.office365.com"
_SMTP_HOST = "smtp.example.test"
_RECIPIENT = "recipient@example.test"
_ACCESS = "mail-fixture-access"
_GRAPH_ACCESS = "graph-fixture-access"
_IMAP_SCOPE = "https://outlook.office.com/IMAP.AccessAsUser.All"
_GRAPH_SCOPE = "https://graph.microsoft.com/Mail.Send"
_OUTLOOK_DEVICE_SCOPE = f"{_IMAP_SCOPE} offline_access openid profile"
_GRAPH_DEVICE_SCOPE = f"{_GRAPH_SCOPE} offline_access"
_CONSENT_CODE = "SEND-5678"
_DECLINE_DESCRIPTION = "The user declined to consent to sending mail."
_SUBJECT = "Microsoft mailbox round trip"

_READ_OUTLOOK_CODE = """setup = comms.email.setup.begin(
    name="outlook", scope="context", email_address="reader" + "@" + "outlook.com",
    imap_host="outlook.office365.com",
)
challenge = await setup
assert challenge["status"] == "waiting_for_user_input", challenge
assert challenge["artifacts"]["user_code"] == "TEST-1234", challenge
"""
_READ_SEND_CODE = """sending = setup.settle()
send_challenge = await sending
assert send_challenge["status"] == "waiting_for_user_input", send_challenge
assert send_challenge["recovery_code"] == "microsoft_mail_send_consent", send_challenge
assert send_challenge["artifacts"]["user_code"] == "SEND-5678", send_challenge
assert send_challenge["session_id"] == challenge["session_id"], send_challenge
"""
_READ_SETUP_OUTCOME = """final = await (sending.settle())
assert final["session_id"] == challenge["session_id"], final
"""
_SETUP = execute_python_turn(
    "Complete Microsoft device-code setup.",
    _READ_OUTLOOK_CODE
    + """final = await (setup.settle())
assert final["status"] == "completed", final
assert final["name"] == "outlook", final""",
)
_SETUP_WITH_CONSENT = execute_python_turn(
    "Complete Outlook sign-in and confirm permission to send.",
    _READ_OUTLOOK_CODE
    + _READ_SEND_CODE
    + _READ_SETUP_OUTCOME
    + 'assert final["status"] == "completed", final',
)
_SETUP_DECLINED = execute_python_turn(
    "Read the outcome after the person declines permission to send.",
    _READ_OUTLOOK_CODE
    + _READ_SEND_CODE
    + _READ_SETUP_OUTCOME
    + "report = final\n"
    + written_report_return(),
)
_CONNECT = execute_python_turn(
    "Connect to the saved Outlook profile, read a message and send an email.",
    """try:
    connecting = comms.email.connect(name="outlook")
    account = await connecting
    messages = await account.list()
    message = await messages[0].read()
    from pathlib import Path
    attachment = Path(me.agentdir) / "sample.bin"
    attachment.write_bytes(bytes(range(256)))
    sent = await account.send(
        subject="Microsoft mailbox round trip",
        to=["recipient@example.test"],
        body="The mailbox works.",
        files=[str(attachment)],
    )
    replied = await messages[0].reply(body="A threaded reply.")
    report = {"body": message["text"].strip(), "sent": sent["status"], "reply": replied["status"]}
except OperationFailed as failure:
    report = {
        "code": str(failure.error.code),
        "summary": failure.error.developer.summary,
    }
"""
    + written_report_return(),
)
_SEND_ONE = execute_python_turn(
    "Connect to Outlook and queue one email.",
    """account = await (comms.email.connect(name="outlook"))
report = await account.send(
    subject="Microsoft mailbox round trip",
    to=["recipient@example.test"],
    body="The mailbox works.",
)
"""
    + written_report_return(),
)
_READ_AND_SEND_ONE = _SEND_ONE.replacing(
    "report = await account.send",
    'assert "INBOX" in await account.list_folders()\nreport = await account.send',
)
_END_SETUP_RUN = execute_python_turn(
    "Finish setup in the current inference.", return_expression("True")
)
_WAIT_AFTER_SETUP = execute_python_turn(
    "Wait for the mailbox request.", return_expression()
)


def _id_token(sign_in_name: str) -> str:
    config = MicrosoftMailConfig()
    tenant = "9188040d-6c67-4c5b-b112-36a304b66dad"
    claims = {
        "aud": config.client_id,
        "iss": f"{config.login_origin}/{tenant}/v2.0",
        "tid": tenant,
        "sub": "personal-fixture",
        "preferred_username": sign_in_name,
        "exp": int(time()) + 3600,
    }
    payload = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    return f"e30.{payload}.ZmFrZQ"


class _MicrosoftLogin:
    def __init__(
        self,
        sign_in_name: str,
        *,
        consent_error: dict[str, object] | None = None,
        decline: bool = False,
        hold_first_graph_refresh: bool = False,
    ) -> None:
        self.sign_in_name = sign_in_name
        self.consent_error = consent_error
        self.decline = decline
        self.hold_first_graph_refresh = hold_first_graph_refresh
        self.graph_refresh_started = anyio.Event()
        self.confirm_send = anyio.Event()
        self.consented = consent_error is None
        self.challenges: dict[str, str] = {}

    async def respond(self, request: httpx.Request) -> httpx.Response:
        fields = parse_qs(request.content.decode("ascii"))
        scope = fields.get("scope", [""])[0]
        if request.url.path.endswith("/devicecode"):
            if microsoft_token_scope_error(scope) is None:
                assert scope in {_OUTLOOK_DEVICE_SCOPE, _GRAPH_DEVICE_SCOPE}
            device_code = f"fixture-device-{len(self.challenges) + 1}"
            self.challenges[device_code] = scope
            return httpx.Response(
                200,
                json={
                    "device_code": device_code,
                    "user_code": _CONSENT_CODE
                    if scope == _GRAPH_DEVICE_SCOPE
                    else "TEST-1234",
                    "verification_uri": "https://www.microsoft.com/link",
                    "expires_in": 600,
                    "interval": 1,
                },
            )
        assert request.url.path.endswith("/token")
        if fields["grant_type"] == ["urn:ietf:params:oauth:grant-type:device_code"]:
            (device_code,) = fields["device_code"]
            issued_scope = self.challenges[device_code]
            if (error := microsoft_token_scope_error(scope, issued_scope)) is not None:
                return error
            assert scope == issued_scope
            if scope == _GRAPH_DEVICE_SCOPE:
                if not self.confirm_send.is_set():
                    return httpx.Response(400, json={"error": "authorization_pending"})
                if self.decline:
                    return httpx.Response(
                        400,
                        json={
                            "error": "authorization_declined",
                            "error_description": _DECLINE_DESCRIPTION,
                        },
                    )
                self.consented = True
                return httpx.Response(
                    200,
                    json={
                        "access_token": _GRAPH_ACCESS,
                        "refresh_token": "consent-fixture-grant",
                        "scope": "Mail.Send",
                        "expires_in": 3600,
                    },
                )
            return httpx.Response(
                200,
                json={
                    "access_token": _ACCESS,
                    "refresh_token": "outlook-fixture-grant",
                    "expires_in": 3600,
                    "id_token": _id_token(self.sign_in_name),
                },
            )
        if (error := microsoft_token_scope_error(scope)) is not None:
            return error
        assert fields["grant_type"] == ["refresh_token"]
        assert scope in {_IMAP_SCOPE, _GRAPH_SCOPE}
        if scope == _GRAPH_SCOPE:
            if (
                self.hold_first_graph_refresh
                and not self.graph_refresh_started.is_set()
            ):
                self.graph_refresh_started.set()
                await anyio.sleep_forever()
            if not self.consented:
                assert self.consent_error is not None
                return httpx.Response(400, json=self.consent_error)
            assert fields["refresh_token"][0] in {
                "outlook-fixture-grant",
                "latest-fixture-grant",
            }
            return httpx.Response(
                200,
                json={
                    "access_token": _GRAPH_ACCESS,
                    "refresh_token": "latest-fixture-grant",
                    "scope": "Mail.Send",
                    "expires_in": 3600,
                },
            )
        assert fields["refresh_token"] == ["latest-fixture-grant"]
        return httpx.Response(
            200,
            json={"access_token": _ACCESS, "scope": _IMAP_SCOPE, "expires_in": 3600},
        )


def _received_graph_mime(request: httpx.Request) -> bytes:
    assert request.method == "POST"
    assert str(request.url) == "https://graph.microsoft.com/v1.0/me/sendMail"
    assert request.headers["authorization"] == f"Bearer {_GRAPH_ACCESS}"
    assert request.headers["content-type"] == "text/plain"
    return base64.b64decode(request.content, validate=True)


def _route_microsoft_egress(
    monkeypatch: pytest.MonkeyPatch,
    *,
    sign_in_name: str,
    imap_port: int,
    graph_response: Callable[[httpx.Request], httpx.Response],
    smtp_port: int | None = None,
    login_response: Callable[[httpx.Request], Awaitable[httpx.Response]] | None = None,
) -> None:
    login = configured_transport_egress(
        httpx.MockTransport(login_response or _MicrosoftLogin(sign_in_name).respond)
    )
    graph = configured_transport_egress(httpx.MockTransport(graph_response))

    def endpoint_for(
        endpoint: NetworkDestinationRequirement,
    ) -> HostConfiguredEgressPort:
        if endpoint.host == "login.microsoftonline.com":
            return login(endpoint)
        if endpoint.host == "graph.microsoft.com":
            return graph(endpoint)
        if endpoint.host == _IMAP_HOST:
            assert endpoint.port == 993
            return LoopbackMailEgress(endpoint=endpoint, loopback_port=imap_port)
        if endpoint.host == _SMTP_HOST and smtp_port is not None:
            assert endpoint.port == 587
            return LoopbackMailEgress(endpoint=endpoint, loopback_port=smtp_port)
        assert endpoint.host == "127.0.0.1", endpoint
        return host_configured_egress(endpoint)

    def fake_egress(_upstream_proxy: object) -> HostConfiguredEgressFactory:
        return endpoint_for

    monkeypatch.setattr(application_host, "bind_host_configured_egress", fake_egress)


def _accepts_oauth(username: str, response: bytes) -> bool:
    return response == f"user={username}\x01auth=Bearer {_ACCESS}\x01\x01".encode()


async def _grant_recipient(
    operator: httpx.AsyncClient,
    context: ContextCreated,
    *,
    include_account: bool = False,
) -> None:
    account = email_account_from_profile(
        instance_id=LOCAL_INSTANCE_ID,
        owner=IMProfileOwner.context(RuntimeContextId(context.context_id)),
        name="outlook",
        profile={
            "email_address": _MAILBOX,
            "imap_host": _IMAP_HOST,
            "imap_port": 993,
            "imap_security": "tls",
            "sign_in_kind": "microsoft",
        },
    )
    recipient = MessagingCounterpartPermissionObject(
        instance_id=LOCAL_INSTANCE_ID,
        account=account,
        counterpart_kind=MessagingCounterpartKind.EMAIL,
        counterpart_id=_RECIPIENT,
    )
    await patch_context_permission_rules(
        operator,
        str(context.context_id),
        PermissionRulesDraft(
            rules=(
                ObjectPermissionRuleDraft(
                    object=target,
                    level=PermissionLevel.READ_WRITE,
                    lifetime=PermissionRuleLifetime.CONTINUING,
                )
                for target in (
                    (recipient, account) if include_account else (recipient,)
                )
            )
        ),
        idempotency_key="allow-test-email-account"
        if include_account
        else "allow-test-email-recipient",
    )


async def _bind_email_locally(
    operator: httpx.AsyncClient, context: ContextCreated
) -> None:
    path = f"/ui-api/v1/contexts/{context.context_id}/plugins"
    response = await operator.get(path)
    assert response.status_code == 200, response.text
    plugins = DashboardContextPluginListView.model_validate_json(response.content)
    inherited = next(item.binding for item in plugins.bindings if item.name == "email")
    assert inherited is not None
    bound = await operator.patch(
        f"{path}/email/binding",
        json={
            "expected_revision": plugins.revision,
            "decision": "bind",
            "version": inherited.version,
        },
        headers={"Idempotency-Key": "bind-local-email"},
    )
    assert bound.status_code == 200, bound.text


async def _complete(root: Path, started: ContextCreated) -> None:
    outcome = await wait_for_store_outcome(
        root, RuntimeContextId(str(started.context_id))
    )
    assert outcome.status is not RunOutcomeStatus.FAILED, outcome.error


async def _connect_in_later_run(
    client: Client,
    root: Path,
    started: ContextCreated,
    inference: QueuedInferenceServer,
    *,
    turn: ExecutePythonTurn = _CONNECT,
) -> None:
    inference.load((turn,))
    sent = await client.channels.send_message(
        ContextId(started.context_id),
        ChannelId(started.channel_id),
        MessageRequest(message="Connect and use the saved Outlook mailbox."),
        idempotency_key=IdempotencyKey("connect-outlook"),
    )
    assert isinstance(sent, Success), sent
    await inference.await_script_consumed()
    await _complete(root, started)


async def _email_pin(
    operator: httpx.AsyncClient, context_id: ContextId
) -> PluginBinding | None:
    response = await operator.get(f"/ui-api/v1/contexts/{context_id.root}/plugins")
    assert response.status_code == 200, response.text
    plugins = DashboardContextPluginListView.model_validate_json(response.content)
    return next(item.local_binding for item in plugins.bindings if item.name == "email")


async def _saved_mailbox(operator: httpx.AsyncClient, context_id: ContextId):
    response = await operator.get(
        f"/ui-api/v1/contexts/{context_id.root}/plugins/email/config"
    )
    assert response.status_code == 200, response.text
    return response.json()["config"]


class _MailboxInference(QueuedInferenceServer):
    """Note each queued send's delivery outcome, which wakes the sender once."""

    def _answer_outside_the_script(
        self, request: ProviderRequest
    ) -> ScriptedTurn | None:
        answered = super()._answer_outside_the_script(request)
        if answered is not None:
            return answered
        messages = (
            request.payload.get("messages")
            if isinstance(request.payload, dict)
            else None
        )
        last = (
            json.dumps(messages[-1]) if isinstance(messages, list) and messages else ""
        )
        if "communication.delivery_" in last and '\\"input\\"' in last:
            return "The delivery is noted."
        return None


class _SetupInference(_MailboxInference):
    """Hold the next model response while the fixture grants send permission."""

    def __init__(self, after_setup: ExecutePythonTurn) -> None:
        super().__init__((_SETUP, after_setup))
        self._after_setup = after_setup
        self._requested = Event()
        self._release = Event()

    def _select_response(self) -> ScriptedTurn:
        turn = super()._select_response()
        if turn is self._after_setup:
            self._requested.set()
            if not self._release.wait(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                raise TimeoutError("The post-setup model response was not released")
        return turn

    async def grant_recipient(
        self, operator: httpx.AsyncClient, context: ContextCreated
    ) -> None:
        try:
            assert await anyio.to_thread.run_sync(
                self._requested.wait, RUNTIME_OBSERVATION_BUDGET_SECONDS
            )
            # A new model request can also follow a failed Step. Require the
            # committed setup before sending or allowing the Run to return.
            saved = await _saved_mailbox(operator, ContextId(context.context_id))
            assert [
                profile["name"] for profile in saved["local_values"]["profiles"]
            ] == ["outlook"]
            await _grant_recipient(operator, context)
        finally:
            self._release.set()


async def _verify_mail_round_trip(
    root: Path,
    context_id: ContextId,
    state: HostServerState,
    graph_messages: list[bytes],
    smtp: ScriptedSMTPServer,
) -> None:
    report = await read_written_json_object(
        root, context_id, context="Microsoft mailbox"
    )
    assert report == {
        "body": "Hello from Outlook.",
        "sent": "queued",
        "reply": "queued",
    }, report
    await wait_for_context_state(
        state,
        context_id=context_id.root,
        predicate=lambda snapshot: len(snapshot.sends) == 2
        and all(delivery.delivered for delivery in snapshot.sends),
        what="Graph to accept the outbound message and reply",
    )
    assert smtp.accepted_connections == 0
    messages = [message_from_bytes(raw, policy=default) for raw in graph_messages]
    sent, reply = sorted(messages, key=lambda message: str(message["Subject"]))
    assert sent["Subject"] == _SUBJECT
    assert sent["From"] == _MAILBOX
    assert sent["To"] == _RECIPIENT
    (attachment,) = sent.iter_attachments()
    assert attachment.get_filename() == "sample.bin"
    assert attachment.get_payload(decode=True) == bytes(range(256))
    assert reply["To"] == _RECIPIENT
    assert reply["In-Reply-To"] == "<inbound@example.test>"
    assert reply["References"] == "<thread@example.test> <inbound@example.test>"


@asynccontextmanager
async def _open_host(
    root: Path,
) -> AsyncIterator[tuple[Client, httpx.AsyncClient, HostServerState]]:
    app = create_test_http_app(root, dashboard_port=49152)
    transport = httpx.ASGITransport(app=app)
    async with app.router.lifespan_context(app):
        token = http_app_token(app)
        async with (
            Client.connect(
                "http://perdura.test", transport=transport, token=token
            ) as client,
            httpx.AsyncClient(
                base_url="http://perdura.test",
                transport=transport,
                headers={"Authorization": f"Bearer {token}"},
            ) as operator,
        ):
            yield client, operator, host_server_state(app)


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("connect_when", "sign_in_name"),
    [
        pytest.param("same-run", _PRIMARY_ALIAS, id="same-run-primary-alias"),
        pytest.param("later-run", _MAILBOX, id="later-run-mailbox-address"),
        pytest.param("after-restart", _PRIMARY_ALIAS, id="after-restart-primary-alias"),
        pytest.param("after-upgrade", _PRIMARY_ALIAS, id="after-builtin-upgrade"),
    ],
)
async def test_a_signed_in_microsoft_mailbox_connects(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    connect_when: str,
    sign_in_name: str,
) -> None:
    root = tmp_path / "instance"
    tls = issue_loopback_mail_tls(tmp_path, dns_names=(_IMAP_HOST, _SMTP_HOST))
    monkeypatch.setenv("SSL_CERT_FILE", str(tls.ca_cert_path))
    server_tls = tls.server_context()
    with (
        ScriptedIMAPServer(
            implicit_tls=server_tls,
            xoauth2=lambda response: any(
                _accepts_oauth(username, response)
                for username in (_MAILBOX, sign_in_name)
            ),
            idle_silent=True,
            mailbox={
                1: f"From: {_RECIPIENT}\r\nTo: {_MAILBOX}\r\n".encode()
                + b"Message-Id: <inbound@example.test>\r\n"
                b"References: <thread@example.test>\r\n"
                + b"Subject: Device sign-in\r\n\r\n"
                b"Hello from Outlook.\r\n"
            },
        ) as imap,
        ScriptedSMTPServer(starttls=server_tls) as smtp,
    ):
        graph_messages: list[bytes] = []

        def post_message(request: httpx.Request) -> httpx.Response:
            graph_messages.append(_received_graph_mime(request))
            return httpx.Response(202)

        _route_microsoft_egress(
            monkeypatch,
            sign_in_name=sign_in_name,
            imap_port=imap.port,
            graph_response=post_message,
            smtp_port=smtp.port,
        )
        setup_end = {
            "same-run": _CONNECT,
            "later-run": _END_SETUP_RUN,
            "after-restart": _END_SETUP_RUN,
            "after-upgrade": _WAIT_AFTER_SETUP,
        }
        inference = _SetupInference(setup_end[connect_when])
        shipped = canonical_builtin_plugin_packages()
        if connect_when == "after-upgrade":
            earlier = builtins_with_edited_source(
                tmp_path / "earlier", shipped, frozenset({"email"})
            )
            monkeypatch.setattr(
                application_host, "shipped_builtin_plugin_packages", lambda: earlier
            )
        with inference:
            await configure_local_provider(root, inference.port, monkeypatch)
            async with _open_host(root) as (client, operator, state):
                started = await create_agent_context(
                    client,
                    "Set up an Outlook mailbox and use it when requested.",
                )
                await inference.grant_recipient(operator, started)
                context_id = ContextId(started.context_id)
                if connect_when == "after-upgrade":
                    await wait_for_context_state(
                        state,
                        context_id=started.context_id,
                        predicate=lambda snapshot: (
                            len(snapshot.code_run_ends) >= 2
                            and snapshot.active_inference is None
                        ),
                        what="the Outlook setup inference to end with its goal pending",
                    )
                else:
                    await _complete(root, started)
                if connect_when == "later-run":
                    await _connect_in_later_run(client, root, started, inference)
                if connect_when in {"same-run", "later-run"}:
                    await _verify_mail_round_trip(
                        root, context_id, state, graph_messages, smtp
                    )
                    return
                if connect_when == "after-upgrade":
                    await _bind_email_locally(operator, started)
                    await _grant_recipient(operator, started, include_account=True)
                    previous = await _email_pin(operator, context_id)
                    assert previous is not None
                    configured = await _saved_mailbox(operator, context_id)
                    assert [p["name"] for p in configured["values"]["profiles"]] == [
                        "outlook"
                    ]
            if connect_when == "after-upgrade":
                monkeypatch.setattr(
                    application_host, "shipped_builtin_plugin_packages", lambda: shipped
                )
            async with _open_host(root) as (client, operator, state):
                if connect_when == "after-upgrade":
                    pin = await _email_pin(operator, context_id)
                    assert pin is not None
                    assert pin.content_digest == next(
                        item.content_digest
                        for item in shipped
                        if item.manifest.name == "email"
                    )
                    assert pin.content_digest != previous.content_digest
                    configured = await _saved_mailbox(operator, context_id)
                    assert [p["name"] for p in configured["values"]["profiles"]] == [
                        "outlook"
                    ]
                await _connect_in_later_run(client, root, started, inference)
                await _verify_mail_round_trip(
                    root, context_id, state, graph_messages, smtp
                )


_CONSENT_REQUIRED: dict[str, object] = {
    "error": "invalid_grant",
    "suberror": "consent_required",
    "error_description": "Consent is required for this resource.",
}
_INTERACTION_REQUIRED: dict[str, object] = {
    "error": "invalid_grant",
    "suberror": "interaction_required",
    "error_description": "The user must interact to grant permission.",
}
_DELEGATION_MISSING: dict[str, object] = {
    "error": "invalid_grant",
    "error_codes": [65001],
    "error_description": "AADSTS65001: The user has not consented.",
}


async def _wait_for_setup_code(
    state: HostServerState, context_id: str, code: str
) -> None:
    def has_code(value: object) -> bool:
        artifacts = value.get("artifacts") if isinstance(value, dict) else None
        return isinstance(artifacts, dict) and artifacts.get("user_code") == code

    await wait_for_context_state(
        state,
        context_id=context_id,
        predicate=lambda snapshot: any(
            operation.result is not None and has_code(operation.result.value)
            for operation in snapshot.operations
        ),
        what=f"the setup Handle to return browser code {code}",
    )


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("consent_error", "decline"),
    [
        pytest.param(_DELEGATION_MISSING, False, id="delegation-missing"),
        pytest.param(_INTERACTION_REQUIRED, False, id="interaction-required"),
        pytest.param(_CONSENT_REQUIRED, True, id="declined"),
    ],
)
async def test_a_microsoft_mailbox_can_require_a_second_browser_confirmation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    consent_error: dict[str, object],
    decline: bool,
) -> None:
    root = tmp_path / "instance"
    tls = issue_loopback_mail_tls(tmp_path, dns_names=(_IMAP_HOST,))
    monkeypatch.setenv("SSL_CERT_FILE", str(tls.ca_cert_path))
    login = _MicrosoftLogin(_MAILBOX, consent_error=consent_error, decline=decline)
    posts: list[bytes] = []

    def post(request: httpx.Request) -> httpx.Response:
        posts.append(_received_graph_mime(request))
        return httpx.Response(202)

    turns = (_SETUP_DECLINED,) if decline else (_SETUP_WITH_CONSENT, _WAIT_AFTER_SETUP)
    with (
        ScriptedIMAPServer(
            implicit_tls=tls.server_context(),
            xoauth2=partial(_accepts_oauth, _MAILBOX),
            idle_silent=True,
        ) as imap,
        _MailboxInference(turns) as inference,
    ):
        _route_microsoft_egress(
            monkeypatch,
            sign_in_name=_MAILBOX,
            imap_port=imap.port,
            graph_response=post,
            login_response=login.respond,
        )
        await configure_local_provider(root, inference.port, monkeypatch)
        async with _open_host(root) as (client, operator, state):
            started = await create_agent_context(
                client,
                "Set up my Outlook mailbox.",
            )
            await _wait_for_setup_code(state, started.context_id, "TEST-1234")
            await _wait_for_setup_code(state, started.context_id, _CONSENT_CODE)
            login.confirm_send.set()
            context_id = ContextId(started.context_id)
            if decline:
                await _complete(root, started)
                report = await read_written_json_object(
                    root, context_id, context="Microsoft sending consent declined"
                )
                assert report["status"] == "failed"
                assert report["recovery_code"] == "authorization_declined"
                message = report["message"]
                assert isinstance(message, str)
                assert _DECLINE_DESCRIPTION in message
                saved = await _saved_mailbox(operator, context_id)
                assert not saved["local_values"].get("profiles")
                assert imap.accepted_connections == 0
                assert not posts
                return

            await wait_for_context_state(
                state,
                context_id=started.context_id,
                predicate=lambda snapshot: len(snapshot.code_run_ends) >= 2
                and snapshot.active_inference is None,
                what="the setup inference to end",
            )
            await _grant_recipient(operator, started)
            await _connect_in_later_run(
                client, root, started, inference, turn=_READ_AND_SEND_ONE
            )
            await wait_for_context_state(
                state,
                context_id=started.context_id,
                predicate=lambda snapshot: any(
                    delivery.delivered for delivery in snapshot.sends
                ),
                what="Graph to accept mail after the second confirmation",
            )
            assert len(posts) == 1


@pytest.mark.anyio
async def test_microsoft_mailbox_setup_restarts_between_browser_confirmations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "instance"
    tls = issue_loopback_mail_tls(tmp_path, dns_names=(_IMAP_HOST,))
    monkeypatch.setenv("SSL_CERT_FILE", str(tls.ca_cert_path))
    login = _MicrosoftLogin(
        _MAILBOX, consent_error=_CONSENT_REQUIRED, hold_first_graph_refresh=True
    )
    parked = execute_python_turn(
        "Read the Outlook code before the Host restarts.",
        _READ_OUTLOOK_CODE + return_expression(),
    )
    posts: list[bytes] = []

    def post(request: httpx.Request) -> httpx.Response:
        posts.append(_received_graph_mime(request))
        return httpx.Response(202)

    with (
        ScriptedIMAPServer(
            implicit_tls=tls.server_context(),
            xoauth2=partial(_accepts_oauth, _MAILBOX),
            idle_silent=True,
        ) as imap,
        _MailboxInference((parked,)) as inference,
    ):
        _route_microsoft_egress(
            monkeypatch,
            sign_in_name=_MAILBOX,
            imap_port=imap.port,
            graph_response=post,
            login_response=login.respond,
        )
        await configure_local_provider(root, inference.port, monkeypatch)
        async with _open_host(root) as (client, _, state):
            started = await create_agent_context(
                client,
                "Set up my Outlook mailbox around a Host restart.",
            )
            context_id = ContextId(started.context_id)
            await wait_for_context_state(
                state,
                context_id=started.context_id,
                predicate=lambda snapshot: (
                    len(snapshot.code_run_ends) >= 1
                    and snapshot.active_inference is None
                ),
                what="the setup inference to end after reading the Outlook code",
            )
            await _wait_for_setup_code(state, started.context_id, "TEST-1234")
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await login.graph_refresh_started.wait()
            assert tuple(login.challenges.values()) == (_OUTLOOK_DEVICE_SCOPE,)
        async with _open_host(root) as (client, operator, state):
            saved = await _saved_mailbox(operator, context_id)
            assert not saved["local_values"].get("profiles")
            await _grant_recipient(operator, started)
            inference.load((_SETUP_WITH_CONSENT, _READ_AND_SEND_ONE))
            retry = await client.channels.send_message(
                context_id,
                ChannelId(started.channel_id),
                MessageRequest(message="Start mailbox setup again."),
                idempotency_key=IdempotencyKey("restart-outlook-sign-in"),
            )
            assert isinstance(retry, Success), retry
            await _wait_for_setup_code(state, started.context_id, _CONSENT_CODE)
            assert tuple(login.challenges.values()) == (
                _OUTLOOK_DEVICE_SCOPE,
                _OUTLOOK_DEVICE_SCOPE,
                _GRAPH_DEVICE_SCOPE,
            )
            login.confirm_send.set()
            await _complete(root, started)
            await wait_for_context_state(
                state,
                context_id=started.context_id,
                predicate=lambda snapshot: any(
                    delivery.delivered for delivery in snapshot.sends
                ),
                what="Graph to accept mail after the replacement setup",
            )
            assert len(posts) == 1


@pytest.mark.anyio
@pytest.mark.parametrize("status", (403, 429, 503))
async def test_graph_response_drives_the_recorded_email_outcome(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, status: int
) -> None:
    root = tmp_path / "instance"
    tls = issue_loopback_mail_tls(tmp_path, dns_names=(_IMAP_HOST,))
    monkeypatch.setenv("SSL_CERT_FILE", str(tls.ca_cert_path))
    posts: list[bytes] = []
    code = "ErrorAccessDenied"
    message = "The token lacks the delegated Mail.Send permission."

    def post(request: httpx.Request) -> httpx.Response:
        posts.append(_received_graph_mime(request))
        if status == 429 and len(posts) > 1:
            return httpx.Response(202)
        return httpx.Response(
            status,
            headers={"Retry-After": "3"} if status == 429 else {},
            json={"error": {"code": code, "message": f"{message} {_GRAPH_ACCESS}"}}
            if status == 403
            else {},
        )

    with (
        ScriptedIMAPServer(
            implicit_tls=tls.server_context(),
            xoauth2=partial(_accepts_oauth, _MAILBOX),
            idle_silent=True,
        ) as imap,
        _SetupInference(_SEND_ONE) as inference,
    ):
        _route_microsoft_egress(
            monkeypatch,
            sign_in_name=_MAILBOX,
            imap_port=imap.port,
            graph_response=post,
        )
        await configure_local_provider(root, inference.port, monkeypatch)
        async with _open_host(root) as (client, operator, state):
            started = await create_agent_context(
                client,
                "Set up a Microsoft mailbox and send one message.",
            )
            await inference.grant_recipient(operator, started)
            await _complete(root, started)
            if status == 429:
                retry = await wait_for_context_state(
                    state,
                    context_id=started.context_id,
                    predicate=lambda snapshot: any(
                        item.progress == "retry_wait" for item in snapshot.sends
                    ),
                    what="the Graph throttle to schedule a delivery retry",
                )
                (waiting,) = retry.sends
                assert waiting.error is not None
                assert waiting.error.category is DeliveryErrorCategory.RATE_LIMITED
                assert not waiting.error.possibly_delivered
            finished = await wait_for_context_state(
                state,
                context_id=started.context_id,
                predicate=lambda snapshot: any(item.settled for item in snapshot.sends),
                what="the Graph delivery to settle",
            )
            (record,) = finished.sends
            if status == 429:
                assert record.delivered
                assert len(posts) == record.delivery.attempts == 2
                return
            assert record.error is not None
            assert len(posts) == record.delivery.attempts == 1
            if status == 403:
                assert record.operation.outcome is OperationOutcome.FAILED
                assert record.error.category is DeliveryErrorCategory.AUTHENTICATION
                assert code in record.error.detail
                assert message in record.error.detail
                assert _GRAPH_ACCESS not in record.error.detail
            else:
                assert record.operation.outcome is OperationOutcome.OUTCOME_UNKNOWN
                assert record.error.category is (
                    DeliveryErrorCategory.TRANSPORT_UNAVAILABLE
                )


class _AcceptedGraphResponse(httpx.AsyncByteStream):
    def __init__(self, cut: Callable[[], Awaitable[None]]) -> None:
        self._cut = cut

    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield b""

    async def aclose(self) -> None:
        await self._cut()


def _send_until_graph_accepts(
    root: Path,
    connection: Connection,
    _cut: str,
    *,
    imap_port: int,
    ca_cert_path: Path,
) -> None:
    async def run() -> None:
        with pytest.MonkeyPatch.context() as monkeypatch:
            monkeypatch.setenv("SSL_CERT_FILE", str(ca_cert_path))
            contexts: list[str] = []
            states: list[HostServerState] = []

            async def hold(evidence: bytes) -> None:
                # The code that sent the mail and its Inference end first, so the
                # next Host has only the delivery to tell of.
                await wait_for_context_state(
                    states[0],
                    context_id=contexts[0],
                    predicate=lambda snapshot: snapshot.active_inference is None,
                    what="the Inference that sent the mail to end",
                )
                hold_host_at_cut(connection, evidence)

            def accepted(request: httpx.Request) -> httpx.Response:
                mime = _received_graph_mime(request)
                (context_id,) = contexts
                evidence = json.dumps(
                    {"context_id": context_id, "mime": base64.b64encode(mime).decode()}
                ).encode()
                return httpx.Response(
                    202,
                    stream=_AcceptedGraphResponse(partial(hold, evidence)),
                )

            _route_microsoft_egress(
                monkeypatch,
                sign_in_name=_MAILBOX,
                imap_port=imap_port,
                graph_response=accepted,
            )
            with _SetupInference(_SEND_ONE) as inference:
                await configure_local_provider(root, inference.port, monkeypatch)
                async with _open_host(root) as (client, operator, state):
                    states.append(state)
                    created = await create_agent_context(
                        client,
                        "Set up a Microsoft mailbox and send one message.",
                    )
                    contexts.append(str(created.context_id))
                    await inference.grant_recipient(operator, created)
                    await anyio.sleep_forever()

    anyio.run(run)


@pytest.mark.anyio
async def test_graph_acceptance_before_host_kill_is_never_resent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "instance"
    tls = issue_loopback_mail_tls(tmp_path, dns_names=(_IMAP_HOST,))
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("SSL_CERT_FILE", str(tls.ca_cert_path))
    with ScriptedIMAPServer(
        implicit_tls=tls.server_context(),
        xoauth2=partial(_accepts_oauth, _MAILBOX),
        idle_silent=True,
    ) as imap:
        evidence = json.loads(
            await kill_host_at_cut(
                partial(
                    _send_until_graph_accepts,
                    imap_port=imap.port,
                    ca_cert_path=tls.ca_cert_path,
                ),
                root,
                "Graph accepted the submitted MIME",
            )
        )
        seen = [base64.b64decode(evidence["mime"])]
        message = message_from_bytes(seen[0], policy=default)
        assert message["Subject"] == _SUBJECT
        assert message["To"] == _RECIPIENT

        def record_unexpected_resend(request: httpx.Request) -> httpx.Response:
            seen.append(_received_graph_mime(request))
            return httpx.Response(202)

        _route_microsoft_egress(
            monkeypatch,
            sign_in_name=_MAILBOX,
            imap_port=imap.port,
            graph_response=record_unexpected_resend,
        )
        with _MailboxInference(()) as inference:
            await configure_local_provider(root, inference.port, monkeypatch)
            async with _open_host(root) as (_, operator, state):
                # The new Host tells the Agent that the outcome is unknown. Only
                # once it was told can nothing more send the message again.
                recovered = await wait_for_context_state(
                    state,
                    context_id=evidence["context_id"],
                    predicate=lambda snapshot: (
                        any(item.progress == "abandoned" for item in snapshot.sends)
                        and len(snapshot.inferences) == 2
                        and snapshot.active_inference is None
                    ),
                    what="the Agent to be told of the uncertain Graph delivery",
                )
                (told,) = inference.received_payloads
                assert "communication.delivery_abandoned" in json.dumps(told)
                saved = await _saved_mailbox(
                    operator, ContextId(evidence["context_id"])
                )
                assert [
                    profile["name"] for profile in saved["local_values"]["profiles"]
                ] == ["outlook"]
                (record,) = recovered.sends
                assert record.error is not None
                assert record.error.possibly_delivered
                assert record.operation.outcome is OperationOutcome.OUTCOME_UNKNOWN
                assert len(seen) == record.delivery.attempts == 1


_TRY_MAILBOX = execute_python_turn(
    "Try to read the mailbox.",
    """try:
    account = await comms.email.connect(name="outlook")
    await account.list()
    report = {"ended": "read"}
except (OperationFailed, PermissionError):
    report = {"ended": "refused"}
"""
    + written_report_return(),
)


@pytest.mark.anyio
async def test_a_forbidden_sign_in_gets_no_new_mail_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The Host does not renew a token from a grant that a stored rule forbids."""

    root = tmp_path / "instance"
    tls = issue_loopback_mail_tls(tmp_path, dns_names=(_IMAP_HOST,))
    monkeypatch.setenv("SSL_CERT_FILE", str(tls.ca_cert_path))
    login = _MicrosoftLogin(_MAILBOX)
    renewals: list[str] = []

    async def respond(request: httpx.Request) -> httpx.Response:
        if b"grant_type=refresh_token" in request.content:
            renewals.append(request.url.path)
        return await login.respond(request)

    with (
        ScriptedIMAPServer(
            implicit_tls=tls.server_context(),
            xoauth2=lambda response: _accepts_oauth(_MAILBOX, response),
            idle_silent=True,
            mailbox={},
        ) as imap,
        _SetupInference(_END_SETUP_RUN) as inference,
    ):
        _route_microsoft_egress(
            monkeypatch,
            sign_in_name=_MAILBOX,
            imap_port=imap.port,
            graph_response=lambda request: httpx.Response(202),
            login_response=respond,
        )
        await configure_local_provider(root, inference.port, monkeypatch)
        async with _open_host(root) as (client, operator, _state):
            started = await create_agent_context(client, "Set up an Outlook mailbox.")
            await inference.grant_recipient(operator, started)
            await _complete(root, started)
            await _grant_recipient(operator, started, include_account=True)
        # A new Host holds no token, so each use of the mailbox needs a renewal.
        async with _open_host(root) as (client, operator, state):
            context_id = RuntimeContextId(started.context_id)
            view = await view_context(state.services.runtime, context_id)
            path = f"/ui-api/v1/contexts/{context_id}/permissions"
            granted = (await operator.get(path)).json()["local_permissions"]["rules"]
            forbidden = tuple(
                ObjectPermissionRuleDraft(
                    object=secret_binding_object(
                        LOCAL_INSTANCE_ID,
                        SecretBindingMetadata(
                            name=item.name,
                            owner=IMProfileOwner.context(context_id),
                            binding_identity=item.binding_identity,
                        ),
                    ),
                    level=PermissionLevel.NONE,
                    lifetime=PermissionRuleLifetime.CONTINUING,
                )
                for item in view.record.declarations.secret_bindings
            )
            assert forbidden
            kept = tuple(
                ObjectPermissionRuleDraft(
                    object=rule["object"],
                    level=rule["level"],
                    lifetime=rule["lifetime"],
                )
                for rule in granted
            )
            renewals.clear()
            for rules, key, ended in (
                (kept + forbidden, "forbid-sign-in", "refused"),
                (kept, "lift-sign-in", "read"),
            ):
                await patch_context_permission_rules(
                    operator,
                    str(context_id),
                    PermissionRulesDraft(rules=rules),
                    idempotency_key=key,
                )
                inference.load((_TRY_MAILBOX,))
                sent = await client.channels.send_message(
                    ContextId(started.context_id),
                    ChannelId(started.channel_id),
                    MessageRequest(message=f"Read the mailbox: {key}"),
                    idempotency_key=IdempotencyKey(key),
                )
                assert isinstance(sent, Success), sent
                await inference.await_script_consumed()
                await _complete(root, started)
                report = await read_written_json_object(
                    root, context_id, context="mailbox under a rule"
                )
                assert report == {"ended": ended}
                assert bool(renewals) is (ended == "read")
