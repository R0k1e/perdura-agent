"""Public no-profile IM onboarding regression."""

from __future__ import annotations

import asyncio
import json
import queue
import threading
from base64 import b64encode, urlsafe_b64encode
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from time import time
from urllib.parse import parse_qs

import httpx
import pytest
from helpers.builtin_plugins import builtin_plugin_module
from helpers.context_completion import RunOutcomeStatus, wait_for_store_completion
from helpers.context_view import view_context
from helpers.host_state import host_server_state
from helpers.http_app import create_test_http_app, http_app_token
from helpers.network_egress import configured_transport_egress
from helpers.queued_inference import (
    ExecutePythonTurn,
    execute_python_turn,
    return_expression,
    scripted_inference,
    written_report_return,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.scripted_mail_servers import ScriptedIMAPServer
from helpers.stored_secret import stored_secret
from helpers.tool_sandbox_lane_support import read_written_json_object
from perdura.abi.execution.process_boundary import SandboxMode
from perdura.abi.plugin.email_credentials import (
    MICROSOFT_REFRESH_FIELD,
    MICROSOFT_SIGN_IN_FIELD,
    MicrosoftSignInRecord,
)
from perdura.abi.plugin.permission import (
    PermissionRulesDraft,
)
from perdura.app.secret_operations import SecretBindingKey, SecretBindingOwnerKind
from perdura.bootstrap import application_host
from perdura.infra.config.paths import (
    instance_secrets_dir,
)
from perdura.infra.persistence.security.secrets.backend import LocalSecretBackend
from perdura.infra.persistence.security.secrets.operation_backend import (
    SecretOperationBackend,
)
from perdura.kernel.context.models import ContextDeclarations
from perdura.plugins.builtin.email.microsoft_oauth import MicrosoftMailConfig
from perdura.plugins.builtin.events.events import TimerAtSourceTool
from perdura.plugins.builtin.weixin.adapter import (
    WeixinQRChallenge,
    WeixinQRCredentials,
    WeixinQRLoginClient,
)
from perdura.primitive.identities import ContextId as RuntimeContextId
from perdura.sdk import (
    Client,
    ContextCreateRequest,
    ContextCreateSpec,
    ContextId,
    IdempotencyKey,
)
from returns.result import Success

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

from .email_test_support import (
    LoopbackMailEgress,
    issue_loopback_mail_tls,
    microsoft_token_scope_error,
)


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Joins this module's fixed setup programs into one native turn; no process or installer is generated.",
)
def _joined(*turns: ExecutePythonTurn) -> ExecutePythonTurn:
    """One turn that runs these programs in order, awaiting what each started.

    A Handle's end does not wake the Agent, so the code that starts a setup
    or a connection awaits it itself instead of ending its inference.
    """

    return execute_python_turn(
        turns[-1].summary,
        "".join(turn.code.removesuffix(return_expression()) for turn in turns[:-1])
        + turns[-1].code,
    )


# The code ends after setup.begin; the Handle end wakes the next inference.
_NO_PROFILE_WEIXIN_PROGRAM = execute_python_turn(
    "Starting the requested Weixin setup.",
    """setup_handle = comms.weixin.setup.begin(name="main", scope="context")
"""
    + return_expression(),
)

_OBSERVE_WEIXIN_SETUP_PROGRAM = execute_python_turn(
    "Reading the state the Weixin setup Handle reached.",
    """setup = await setup_handle
weixin_setup_report = {
    "setup": setup,
}
"""
    + written_report_return("weixin_setup_report"),
)

# These owned setup resources are decided by the actual Context resolver.
_OWNED_SETUP_PERMISSIONS = PermissionRulesDraft()


# The code ends after setup.begin; the Handle end wakes the next inference.
@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Interpolate only a dictionary literal of test mailbox fields into a fixed email setup program.",
)
def _email_setup_program(fields: dict[str, object]) -> ExecutePythonTurn:
    return execute_python_turn(
        "Starting the requested Email setup.",
        f"""setup_handle = comms.email.setup.begin(
    name="default", scope="context", **{fields!r},
    **{{"pass" + "word": "agent-passphrase"}})
"""
        + return_expression(),
    )


def _assert_no_email_profile(declarations: ContextDeclarations) -> None:
    assert not any(
        str(item.name) == "email" for item in declarations.plugin_configurations
    )
    assert not any(
        str(item.name).startswith("plugin.email.")
        for item in declarations.secret_bindings
    )


def _mailbox_at(domain: str) -> str:
    """Construct a synthetic mailbox for a real provider domain."""
    return f"email-setup-test@{domain}"


_EMAIL_CUSTOM_SERVERS = {
    "imap_host": "imap.example.test",
    "imap_port": "993",
    "imap_security": "tls",
    "smtp_host": "smtp.example.test",
    "smtp_port": "587",
    "smtp_security": "starttls",
    "ca_cert_path": "/run/private_ca.pem",
}
_EMAIL_GMAIL_SERVERS = {
    "imap_host": "imap.gmail.com",
    "imap_port": "993",
    "imap_security": "tls",
    "smtp_host": "smtp.gmail.com",
    "smtp_port": "587",
    "smtp_security": "starttls",
}

_OBSERVE_EMAIL_SETUP_PROGRAM = execute_python_turn(
    "Reading the completed Email setup.",
    """setup = await setup_handle
email_setup_report = {
    "platform": setup["platform"],
    "name": setup["name"],
    "status": setup["status"],
}
"""
    + written_report_return("email_setup_report"),
)

# The code ends after setup.begin; the Handle end wakes the next inference.
_WEIXIN_WIRE_PROGRAM = execute_python_turn(
    "Starting the requested Weixin setup.",
    """setup_handle = comms.weixin.setup.begin(name="main", scope="context")
"""
    + return_expression(),
)

_OBSERVE_WIRE_PROGRAM = execute_python_turn(
    "Reading the state the Weixin setup Handle reached.",
    """setup = await setup_handle
wire_report = {"setup": setup}
"""
    + written_report_return("wire_report"),
)


@dataclass(frozen=True)
class _CapturedWeixinRequest:
    method: str
    path: str
    headers: dict[str, str]
    body: bytes


class _WeixinQROrigin:
    def __init__(self, *, qr_status: int = 200) -> None:
        self.qr_status = qr_status
        self.requests: queue.Queue[_CapturedWeixinRequest] = queue.Queue()
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), self._handler())
        self._server.daemon_threads = True
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def _handler(self) -> type[BaseHTTPRequestHandler]:
        origin = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: object) -> None:
                del format, args

            def do_GET(self) -> None:
                origin._capture(self)
                self._respond(status=412, payload=b"")

            def do_POST(self) -> None:
                origin._capture(self)
                if origin.qr_status != 200:
                    self._respond(status=origin.qr_status, payload=b"")
                    return
                payload = json.dumps(
                    {
                        "ret": 0,
                        "qrcode": "qr-token",
                        "qrcode_img_content": "https://weixin.example.test/qr/qr-token",
                    }
                ).encode("utf-8")
                self._respond(status=origin.qr_status, payload=payload)

            def _respond(self, *, status: int, payload: bytes) -> None:
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
                self.wfile.flush()

        return Handler

    def _capture(self, handler: BaseHTTPRequestHandler) -> None:
        body = bytearray()
        transfer_encoding = (handler.headers.get("Transfer-Encoding") or "").lower()
        if transfer_encoding == "chunked":
            while True:
                size = int(handler.rfile.readline().split(b";", 1)[0], 16)
                if size == 0:
                    handler.rfile.readline()
                    break
                body.extend(handler.rfile.read(size))
                handler.rfile.readline()
        else:
            declared_length = int(handler.headers.get("Content-Length") or 0)
            body.extend(handler.rfile.read(declared_length))
        self.requests.put(
            _CapturedWeixinRequest(
                method=handler.command,
                path=handler.path,
                headers={key.lower(): value for key, value in handler.headers.items()},
                body=bytes(body),
            )
        )

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self._server.server_address[1]}"

    def __enter__(self) -> _WeixinQROrigin:
        self._thread.start()
        return self

    def __exit__(self, *_exc: object) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS)


class _FakeWeixinQRLoginClient:
    def __init__(self, qr_artifact: Path) -> None:
        self._qr_artifact = qr_artifact

    async def start(self) -> WeixinQRChallenge:
        return WeixinQRChallenge(
            qrcode="weixin-qr-token",
            scan_url="https://weixin.example.test/qr/weixin-qr-token",
            qr_artifact=str(self._qr_artifact),
            expires_at=1_751_328_001_000,
        )

    async def wait_confirmed(self, challenge: WeixinQRChallenge) -> None:
        del challenge
        # A QR login waits for a person. Returning here would instead mean the
        # code expired before anyone scanned it, and the setup Handle's
        # challenge round reports the state the session is actually in -- so a
        # double that returns at once never lets the scenario reach the QR
        # stage it exists to observe.
        await asyncio.Event().wait()


@pytest.mark.anyio
async def test_empty_profile_request_reaches_weixin_qr_stage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    qr_artifact = tmp_path / "weixin-qr.txt"
    qr_artifact.write_text("weixin qr artifact", encoding="utf-8")
    monkeypatch.setattr(
        builtin_plugin_module("weixin", "adapter"),
        "build_weixin_qr_login_client",
        lambda **_kwargs: _FakeWeixinQRLoginClient(qr_artifact),
    )
    store_root = tmp_path / "instance"

    async with scripted_inference(
        store_root,
        monkeypatch,
        (_joined(_NO_PROFILE_WEIXIN_PROGRAM, _OBSERVE_WEIXIN_SETUP_PROGRAM),),
    ):
        app = create_test_http_app(store_root)
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with Client.connect(
                "http://perdura.test", transport=transport, token=http_app_token(app)
            ) as client:
                started_result = await client.contexts.create(
                    ContextCreateRequest(
                        instructions="Connect my Weixin account",
                        spec=ContextCreateSpec(
                            model_id="fake-model",
                            mcp_servers=(),
                            sandbox=SandboxMode.WORKSPACE_WRITE,
                        ),
                    ),
                    idempotency_key=IdempotencyKey("run:weixin-no-profile-qr"),
                )
                assert isinstance(started_result, Success), started_result
                started = started_result.unwrap()

                result_page = await wait_for_store_completion(
                    store_root, ContextId(started.context_id)
                )
                assert isinstance(result_page, Success), result_page
                assert result_page.unwrap().status is RunOutcomeStatus.RETURNED, (
                    result_page
                )

            output = await read_written_json_object(
                store_root,
                ContextId(started.context_id),
                context="weixin no-profile setup",
            )

            setup = output["setup"]

            assert isinstance(setup, dict)

            assert setup["platform"] == "weixin"

            assert setup["name"] == "main"

            assert setup["status"] == "waiting_for_scan"

            assert setup["recovery_code"] == "scan_qr_with_wechat"

            assert setup["expire_at"] == 1751328001.0

            assert TimerAtSourceTool()(setup["expire_at"]).fire_at == 1751328001.0

            session_id = setup["session_id"]

            assert isinstance(session_id, str)

            assert session_id.startswith("weixin:main:")

            artifacts = setup["artifacts"]

            assert isinstance(artifacts, dict)

            assert (
                artifacts["qr_content"]
                == "https://weixin.example.test/qr/weixin-qr-token"
            )

            materialized_qr = artifacts["qr_artifact"]

            assert isinstance(materialized_qr, str)

            materialized_qr_path = Path(materialized_qr)

            assert materialized_qr_path.name == "weixin-qr.txt"

            assert (
                materialized_qr_path.read_text(encoding="utf-8") == "weixin qr artifact"
            )
        # The Agent-visible expiry is epoch seconds -- the provider's
        # milliseconds divided by 1000 -- so the absolute timer source admits
        # it as that same instant; the ABI and Dashboard statuses keep the
        # milliseconds.


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("qr_status", "expected_setup_status"), ((200, "waiting_for_scan"), (412, "failed"))
)
async def test_weixin_qr_setup_uses_the_real_canonical_http_request(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    qr_status: int,
    expected_setup_status: str,
) -> None:
    async def finish_confirmation(
        _client: WeixinQRLoginClient, _challenge: WeixinQRChallenge
    ) -> WeixinQRCredentials | None:
        # Nobody scans in this scenario: the subject is the outbound QR request,
        # so the login stays open rather than reporting an immediate expiry the
        # setup Handle would then hand back instead of the QR state.
        await asyncio.Event().wait()
        return None

    monkeypatch.setattr(WeixinQRLoginClient, "wait_confirmed", finish_confirmation)
    store_root = tmp_path / "instance"

    with _WeixinQROrigin(qr_status=qr_status) as origin:
        monkeypatch.setattr(
            builtin_plugin_module("weixin", "adapter"),
            "build_weixin_qr_login_client",
            lambda *, egress, args, checkpoint_dir: WeixinQRLoginClient(
                state_dir=checkpoint_dir, egress=egress, base_url=origin.base_url
            ),
        )
        async with scripted_inference(
            store_root,
            monkeypatch,
            (_joined(_WEIXIN_WIRE_PROGRAM, _OBSERVE_WIRE_PROGRAM),),
        ):
            app = create_test_http_app(store_root)
            async with app.router.lifespan_context(app):
                transport = httpx.ASGITransport(app=app)
                async with Client.connect(
                    "http://perdura.test",
                    transport=transport,
                    token=http_app_token(app),
                ) as client:
                    started_result = await asyncio.wait_for(
                        client.contexts.create(
                            ContextCreateRequest(
                                instructions="Connect my Weixin account",
                                spec=ContextCreateSpec(
                                    model_id="fake-model",
                                    mcp_servers=(),
                                    sandbox=SandboxMode.WORKSPACE_WRITE,
                                ),
                            ),
                            idempotency_key=IdempotencyKey(
                                "run:weixin-qr-wire-contract"
                            ),
                        ),
                        timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS,
                    )
                    assert isinstance(started_result, Success), started_result
                    started = started_result.unwrap()
                    # This waits for the started run's own background step
                    # execution to reach the outbound QR call, not for a
                    # response the origin sends immediately -- under a full
                    # 12-way parallel shard on real disk that scheduling can
                    # take several seconds, and this test failed exactly this
                    # way (a `queue.Empty` from this wait) twice across
                    # otherwise-clean `just final` runs once the gate stopped
                    # running on ramdisk-speed I/O.
                    request = await asyncio.to_thread(
                        origin.requests.get, timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS
                    )

                    result_page = await wait_for_store_completion(
                        store_root, ContextId(started.context_id)
                    )

                assert isinstance(result_page, Success), result_page
                assert result_page.unwrap().status is RunOutcomeStatus.RETURNED, (
                    result_page
                )

                run_result = result_page.unwrap()

                assert run_result.error is None, run_result

                output = await read_written_json_object(
                    store_root,
                    ContextId(started.context_id),
                    context="weixin qr wire setup",
                )

                setup = output["setup"]

                assert isinstance(setup, dict)

                assert setup["platform"] == "weixin"

                assert setup["status"] == expected_setup_status

                if expected_setup_status == "waiting_for_scan":
                    assert setup["recovery_code"] == "scan_qr_with_wechat"

                if expected_setup_status == "failed":
                    assert setup["recovery_code"] == "retry_weixin_qr_login"

                assert request.method == "POST"

                assert request.path == "/ilink/bot/get_bot_qrcode?bot_type=3"

                assert json.loads(request.body.decode("utf-8")) == {
                    "local_token_list": []
                }

                assert request.headers["content-type"] == "application/json"


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("address", "fields", "expected_servers", "expected_username"),
    [
        pytest.param(
            "agent@example.test",
            {**_EMAIL_CUSTOM_SERVERS, "username": "agent@example.test"},
            _EMAIL_CUSTOM_SERVERS,
            "agent@example.test",
            id="custom",
        ),
        pytest.param(
            _mailbox_at("GMAIL.com"),
            {},
            _EMAIL_GMAIL_SERVERS,
            _mailbox_at("GMAIL.com"),
            id="defaults",
        ),
        pytest.param(
            _mailbox_at("gmail.com"),
            {
                "smtp_host": "relay.example.test",
                "smtp_port": 465,
                "smtp_security": "tls",
                "username": "relay-user",
            },
            {
                **_EMAIL_GMAIL_SERVERS,
                "smtp_host": "relay.example.test",
                "smtp_port": "465",
                "smtp_security": "tls",
            },
            "relay-user",
            id="overrides",
        ),
        pytest.param(
            _mailbox_at("WEB.de"),
            {},
            {
                "imap_host": "imap.web.de",
                "imap_port": "993",
                "imap_security": "tls",
                "smtp_host": "smtp.web.de",
                "smtp_port": "465",
                "smtp_security": "tls",
            },
            "email-setup-test",
            id="snapshot-defaults",
        ),
        pytest.param(
            _mailbox_at("qq.com"),
            {},
            {
                "imap_host": "imap.qq.com",
                "imap_port": "993",
                "imap_security": "tls",
                "smtp_host": "smtp.qq.com",
                "smtp_port": "587",
                "smtp_security": "starttls",
            },
            _mailbox_at("qq.com"),
            id="hand-written-defaults-win",
        ),
        pytest.param(
            "agent@example.test",
            {"username": "agent@example.test"},
            None,
            None,
            id="servers-required",
        ),
    ],
)
async def test_empty_profile_email_setup_accepts_direct_descriptor_fields(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    address: str,
    fields: dict[str, object],
    expected_servers: dict[str, str] | None,
    expected_username: str | None,
) -> None:
    store_root = tmp_path / "instance"

    async with scripted_inference(
        store_root,
        monkeypatch,
        (
            _joined(
                _email_setup_program({"email_address": address, **fields}),
                _OBSERVE_EMAIL_SETUP_PROGRAM,
            ),
        ),
    ):
        app = create_test_http_app(store_root)
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with Client.connect(
                "http://perdura.test", transport=transport, token=http_app_token(app)
            ) as client:
                started_result = await client.contexts.create(
                    ContextCreateRequest(
                        instructions="Configure my mailbox",
                        spec=ContextCreateSpec(
                            model_id="fake-model",
                            mcp_servers=(),
                            sandbox=SandboxMode.WORKSPACE_WRITE,
                        ),
                    ),
                    idempotency_key=IdempotencyKey("run:email-direct-setup"),
                )
                assert isinstance(started_result, Success), started_result
                started = started_result.unwrap()

                result_page = await wait_for_store_completion(
                    store_root, ContextId(started.context_id)
                )
                assert isinstance(result_page, Success), result_page
                assert result_page.unwrap().status is RunOutcomeStatus.RETURNED, (
                    result_page
                )
                assert result_page.unwrap().error is None, result_page.unwrap()
                output = await read_written_json_object(
                    store_root,
                    ContextId(started.context_id),
                    context="email no-profile setup",
                )
                setup = output
                assert isinstance(setup, dict)
                assert setup["platform"] == "email"
                assert setup["name"] == "default"
                runtime = host_server_state(app).services.runtime
                snapshot = await view_context(
                    runtime, RuntimeContextId(started.context_id)
                )
                declarations = snapshot.record.declarations
                if expected_servers is None:
                    assert setup["status"] == "failed"
                    _assert_no_email_profile(declarations)
                    return
                assert setup["status"] == "completed"
                (email_configuration,) = (
                    item
                    for item in declarations.plugin_configurations
                    if str(item.name) == "email"
                )
                profiles = email_configuration.config.values["profiles"]
                assert isinstance(profiles, list) and len(profiles) == 1
                profile = profiles[0]
                assert isinstance(profile, dict)
                assert profile["name"] == "default"
                stored_fields = profile["fields"]
                assert isinstance(stored_fields, dict)
                assert {
                    key: stored_fields[key] for key in expected_servers
                } == expected_servers
                assert "agent-passphrase" not in json.dumps(profile)
                secrets = SecretOperationBackend(
                    LocalSecretBackend(
                        instance_secrets_dir(store_root) / "secrets.json"
                    ),
                )
                for field, expected in (
                    ("username", expected_username),
                    ("password", "agent-passphrase"),
                ):
                    name = f"plugin.email.context.default.{field}"
                    (binding,) = (
                        item
                        for item in declarations.secret_bindings
                        if str(item.name) == name
                    )
                    assert (
                        await stored_secret(
                            secrets,
                            SecretBindingKey(
                                owner_kind=SecretBindingOwnerKind.CONTEXT,
                                owner_id=started.context_id,
                                name=name,
                            ),
                            binding.revision,
                        )
                    ) == expected
                parent_id = snapshot.record.parent_context_id
                assert parent_id is not None
                parent = await view_context(runtime, parent_id)
                for item in parent.record.declarations.plugin_configurations:
                    if str(item.name) != "email":
                        continue
                    parent_profiles = item.config.values.get("profiles", [])
                    assert isinstance(parent_profiles, list)
                    assert not any(
                        isinstance(profile, dict) and profile.get("name") == "default"
                        for profile in parent_profiles
                    )
                assert not any(
                    str(item.name).startswith("plugin.email.context.default.")
                    for item in parent.record.declarations.secret_bindings
                )


_PERSONAL_TENANT = "9188040d-6c67-4c5b-b112-36a304b66dad"
_ORGANIZATIONAL_TENANT = "12345678-9abc-4def-8123-456789abcdef"


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("fields", "terminal", "tenant", "preferred_username"),
    [
        pytest.param(
            {"email_address": _mailbox_at("outlook.com")},
            "completed",
            _PERSONAL_TENANT,
            _mailbox_at("outlook.com"),
            id="outlook",
        ),
        pytest.param(
            {
                "email_address": "mail@example.test",
                "imap_host": "outlook.office365.com",
            },
            "completed",
            _PERSONAL_TENANT,
            "primary@example.test",
            id="custom-domain-personal",
        ),
        pytest.param(
            {"email_address": _mailbox_at("outlook.com")},
            "completed",
            _ORGANIZATIONAL_TENANT,
            None,
            id="organizational-on-outlook-domain",
        ),
        pytest.param(
            {
                "email_address": "mail@example.test",
                "imap_host": "imap-mail.outlook.com",
            },
            "completed",
            _ORGANIZATIONAL_TENANT,
            None,
            id="explicit-microsoft-imap-host",
        ),
        pytest.param(
            {"email_address": _mailbox_at("hotmail.com")},
            "completed",
            _PERSONAL_TENANT,
            "display name <not-an-address>",
            id="hotmail",
        ),
        pytest.param(
            {"email_address": _mailbox_at("live.com")},
            "completed",
            _PERSONAL_TENANT,
            42,
            id="live",
        ),
        pytest.param(
            {"email_address": _mailbox_at("msn.com")},
            "completed",
            _PERSONAL_TENANT,
            "wrong@example.test\x01auth=Bearer injected",
            id="msn",
        ),
        pytest.param(
            {"email_address": _mailbox_at("hotmail.com")},
            "authorization_declined",
            _PERSONAL_TENANT,
            None,
            id="declined",
        ),
        pytest.param(
            {"email_address": _mailbox_at("live.com")},
            "expired_token",
            _PERSONAL_TENANT,
            None,
            id="expired",
        ),
        pytest.param(
            {"email_address": _mailbox_at("msn.com")},
            "invalid_grant",
            _PERSONAL_TENANT,
            None,
            id="revoked",
        ),
        pytest.param(
            {"email_address": _mailbox_at("outlook.com")},
            "graph_refresh_failed",
            _PERSONAL_TENANT,
            None,
            id="graph-refresh-failed",
        ),
        pytest.param(
            {"email_address": _mailbox_at("outlook.com")},
            "graph_consent_refused",
            _PERSONAL_TENANT,
            None,
            id="graph-consent-refused",
        ),
        pytest.param(
            {"email_address": _mailbox_at("outlook.com")},
            "graph_scope_missing",
            _PERSONAL_TENANT,
            None,
            id="graph-scope-missing",
        ),
        pytest.param(
            {"email_address": _mailbox_at("outlook.com")},
            "refused_imap_no",
            _PERSONAL_TENANT,
            None,
            id="imap-no",
        ),
        pytest.param(
            {"email_address": _mailbox_at("outlook.com")},
            "refused_imap_bad",
            _PERSONAL_TENANT,
            None,
            id="imap-bad",
        ),
        pytest.param(
            {"email_address": _mailbox_at("outlook.com")},
            "missing_id_token",
            _PERSONAL_TENANT,
            None,
            id="missing-id-token",
        ),
        pytest.param(
            {"email_address": _mailbox_at("outlook.com")},
            "malformed_id_token",
            _PERSONAL_TENANT,
            None,
            id="malformed-id-token",
        ),
        pytest.param(
            {"email_address": _mailbox_at("outlook.com")},
            "legacy_sign_in",
            _ORGANIZATIONAL_TENANT,
            None,
            id="legacy-sign-in-replaced",
        ),
    ],
)
@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Interpolate only fixture mailbox fields into the fixed email setup program.",
)
async def test_microsoft_mailbox_setup_uses_a_browser_challenge(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fields: dict[str, str],
    terminal: str,
    tenant: str,
    preferred_username: str | int | None,
) -> None:
    mailbox = fields["email_address"]
    config = MicrosoftMailConfig()
    imap_host = fields.get("imap_host", config.imap_host)
    tls = issue_loopback_mail_tls(tmp_path, dns_names=(imap_host,))
    monkeypatch.setenv("SSL_CERT_FILE", str(tls.ca_cert_path))
    store_root = tmp_path / "instance"
    requests: list[str] = []
    original = "fixture-private-renewal"
    rotated = "fixture-rotated-renewal"
    browser_code = "TEST-1234"
    browser_page = "https://www.microsoft.com/link"
    device_code = "fixture-private-device"
    access = "fixture-private-access"
    imap_scope = "https://outlook.office.com/IMAP.AccessAsUser.All"
    graph_scope = "https://graph.microsoft.com/Mail.Send"
    device_scope = f"{imap_scope} offline_access openid profile"
    issued_scope = ""
    issued_id_tokens: list[str] = []
    refused = terminal.startswith("refused_")
    invalid_id_token = terminal in {"missing_id_token", "malformed_id_token"}
    legacy = terminal == "legacy_sign_in"
    graph_denied = terminal in {"graph_consent_refused", "graph_scope_missing"}
    graph_refresh_failed = terminal == "graph_refresh_failed"
    graph_refresh_description = "AADSTS700082: The refresh token has expired."
    setup_succeeds = (
        terminal in {"completed", "invalid_grant"} or refused or legacy or graph_denied
    )
    malformed_token = "header.invalid-base64!.signature"

    record_without_username = (
        tenant == _ORGANIZATIONAL_TENANT and terminal == "completed"
    )
    if legacy or record_without_username:
        dump_record = MicrosoftSignInRecord.model_dump_json

        def dump_legacy_record(record: MicrosoftSignInRecord) -> str:
            if legacy and requests.count("poll") == 1:
                return dump_record(record, exclude={"requested_mail_send"})
            if record_without_username:
                return dump_record(record, exclude={"sign_in_name"})
            return dump_record(record)

        monkeypatch.setattr(
            MicrosoftSignInRecord, "model_dump_json", dump_legacy_record
        )

    def respond(request: httpx.Request) -> httpx.Response:
        nonlocal issued_scope
        form = parse_qs(request.content.decode("ascii"))
        scope = form.get("scope", [""])[0]
        assert form["client_id"] == [config.client_id]
        if request.url.path.endswith("/devicecode"):
            requests.append("challenge")
            issued_scope = scope
            if microsoft_token_scope_error(scope) is None:
                assert scope == device_scope
            return httpx.Response(
                200,
                json={
                    "device_code": device_code,
                    "user_code": browser_code,
                    "verification_uri": browser_page,
                    "expires_in": 60,
                    "interval": 1,
                },
            )
        if form["grant_type"] == ["refresh_token"]:
            if (error := microsoft_token_scope_error(scope)) is not None:
                return error
            if scope == graph_scope:
                fresh_sign_in = requests[-1] == "poll"
                requests.append("graph")
                assert form["refresh_token"] == [original if fresh_sign_in else rotated]
                if graph_refresh_failed:
                    return httpx.Response(
                        400,
                        json={
                            "error": "invalid_grant",
                            "suberror": "bad_token",
                            "error_description": graph_refresh_description,
                        },
                    )
                if terminal == "graph_consent_refused" and not fresh_sign_in:
                    return httpx.Response(400, json={"error": "consent_required"})
                return httpx.Response(
                    200,
                    json={
                        "access_token": "graph-fixture",
                        "scope": "User.Read"
                        if terminal == "graph_scope_missing" and not fresh_sign_in
                        else "Mail.Send",
                        "expires_in": 3600,
                    },
                )
            assert scope == imap_scope
            fresh_sign_in = requests[-2:] == ["poll", "graph"]
            requests.append("outlook")
            assert form["refresh_token"] == [original if fresh_sign_in else rotated]
            if terminal == "invalid_grant" and not fresh_sign_in:
                return httpx.Response(
                    400, json={"error": terminal, "error_description": original}
                )
            return httpx.Response(
                200,
                json={
                    "access_token": access,
                    "refresh_token": rotated,
                    "scope": imap_scope,
                    "expires_in": 3600,
                },
            )
        requests.append("poll")
        assert form["device_code"] == [device_code]
        if (error := microsoft_token_scope_error(scope, issued_scope)) is not None:
            return error
        assert scope == issued_scope
        if legacy and requests.count("poll") == 2:
            return httpx.Response(400, json={"error": "expired_token"})
        if not (setup_succeeds or invalid_id_token or graph_refresh_failed):
            return httpx.Response(
                400, json={"error": terminal, "error_description": device_code}
            )
        token_tenant = (
            _PERSONAL_TENANT if legacy and requests.count("poll") == 1 else tenant
        )
        claims = (
            urlsafe_b64encode(
                json.dumps(
                    {
                        "aud": config.client_id,
                        "iss": f"{config.login_origin}/{token_tenant}/v2.0",
                        "tid": token_tenant,
                        "sub": "signed-in-test-account",
                        **(
                            {"preferred_username": preferred_username}
                            if preferred_username is not None
                            else {}
                        ),
                        "exp": int(time()) + 600,
                    }
                ).encode()
            )
            .decode()
            .rstrip("=")
        )
        token_response: dict[str, str | int] = {
            "access_token": access,
            "refresh_token": original,
            "expires_in": 3600,
        }
        if terminal != "missing_id_token":
            id_token = (
                malformed_token
                if terminal == "malformed_id_token"
                else f"eyJhbGciOiJub25lIn0.{claims}."
            )
            issued_id_tokens.append(id_token)
            token_response["id_token"] = id_token
        return httpx.Response(200, json=token_response)

    username = (
        preferred_username if preferred_username == "primary@example.test" else mailbox
    )
    xoauth2 = f"user={username}\x01auth=Bearer {access}\x01\x01".encode()
    bearer = "other-fixture-bearer"
    encoded_echo = b64encode(xoauth2.replace(access.encode(), bearer.encode()))
    echoed_credentials = b" ".join(
        (access.encode(), xoauth2, b"Bearer " + bearer.encode(), encoded_echo)
    )
    imap_status = b"[AUTHENTICATIONFAILED] Authentication refused"
    imap_code = b"BAD" if terminal == "refused_imap_bad" else b"NO"
    imap_challenge = {
        "status": "401",
        "scope": "https://outlook.office.com/IMAP.AccessAsUser.All",
    }

    def accept_imap(response: bytes) -> bool:
        return response == xoauth2 and not (refused and requests.count("graph") > 1)

    begin = execute_python_turn(
        "Starting mailbox setup.",
        f"""setup_handle = comms.email.setup.begin(
    name="default", scope="context", **{fields!r})
"""
        + return_expression(),
    )
    settle = execute_python_turn(
        "Reading the browser challenge and waiting for sign-in.",
        """challenge = await setup_handle
settling = setup_handle.settle()
"""
        + return_expression(),
    )
    read_connection_failure = """try:
    await connecting
except Exception as error:
    outcome = {
        "code": str(error.error.code), "expected": error.error.expected,
        "category": error.error.category, "details": error.error.details,
        "summary": str(error),
    }
else:
    outcome = {}
"""
    connected_program = (
        read_connection_failure
        + 'report = {"challenge": challenge, "setup": setup, "connection": outcome}\n'
        if terminal == "invalid_grant" or refused or graph_denied
        else """account = await connecting
report = {"challenge": challenge, "setup": setup, "folders": await account.list_folders()}
"""
    )
    if terminal == "invalid_grant":
        connected_program += """try:
    await (comms.email.connect(name="default"))
except OperationFailed as failure:
    report["unavailable_sign_in"] = {
        "code": str(failure.error.code),
        "expected": failure.error.expected,
        "category": failure.error.category.value,
    }
"""
    result_program = (
        (
            execute_python_turn(
                "Connecting the configured mailbox.",
                """setup = await settling
connecting = comms.email.connect(name="default")
"""
                + return_expression(),
            ),
            execute_python_turn(
                "Reading the connected mailbox.",
                connected_program + written_report_return("report"),
            ),
        )
        if setup_succeeds
        else (
            execute_python_turn(
                "Reading the sign-in outcome.",
                'report = {"challenge": challenge, "setup": await settling}\n'
                + written_report_return("report"),
            ),
        )
    )
    if legacy:
        result_program = (
            result_program[0],
            _joined(
                execute_python_turn(
                    "Starting a new sign-in for the same mailbox.",
                    read_connection_failure
                    + f"""legacy_connection = outcome
setup_handle = comms.email.setup.begin(
    name="default", scope="context", force_new_login=True, **{fields!r})
"""
                    + return_expression(),
                ),
                settle,
            ),
            _joined(
                execute_python_turn(
                    "Refreshing the expired sign-in for the same mailbox.",
                    """expired_setup = await settling
setup_handle = comms.email.setup.refresh(setup_handle.session_id)
"""
                    + return_expression(),
                ),
                settle,
            ),
            result_program[0],
            execute_python_turn(
                "Reading the mailbox after signing in again.",
                connected_program
                + 'report["legacy_connection"] = legacy_connection\n'
                + 'report["expired_setup"] = expired_setup\n'
                + written_report_return("report"),
            ),
        )
    with (
        ScriptedIMAPServer(
            implicit_tls=tls.server_context(),
            xoauth2=accept_imap,
            xoauth2_challenge=json.dumps(imap_challenge).encode(),
            xoauth2_refusal=b" ".join((imap_code, imap_status, echoed_credentials)),
        ) as imap,
    ):
        login = configured_transport_egress(httpx.MockTransport(respond))

        def egress(endpoint):
            if endpoint.host in {"login.microsoftonline.com", "graph.microsoft.com"}:
                return login(endpoint)
            target = (endpoint.host, endpoint.port)
            assert target == (imap_host, 993), target
            return LoopbackMailEgress(endpoint=endpoint, loopback_port=imap.port)

        monkeypatch.setattr(
            application_host, "bind_host_configured_egress", lambda _proxy: egress
        )
        async with scripted_inference(
            store_root, monkeypatch, (_joined(begin, settle, *result_program),)
        ):
            app = create_test_http_app(store_root, dashboard_port=33119)
            async with app.router.lifespan_context(app):
                async with Client.connect(
                    "http://perdura.test",
                    transport=httpx.ASGITransport(app=app),
                    token=http_app_token(app),
                ) as client:
                    started = await client.contexts.create(
                        ContextCreateRequest(
                            instructions="Configure my mailbox",
                            spec=ContextCreateSpec(
                                model_id="fake-model",
                                mcp_servers=(),
                                sandbox=SandboxMode.WORKSPACE_WRITE,
                            ),
                        ),
                        idempotency_key=IdempotencyKey("run:email-microsoft-setup"),
                    )
                    assert isinstance(started, Success), started
                    context_id = started.unwrap().context_id
                    result = await wait_for_store_completion(
                        store_root, ContextId(context_id)
                    )
                    assert isinstance(result, Success), result
                    assert result.unwrap().error is None, result
                output = await read_written_json_object(
                    store_root, ContextId(context_id), context="Microsoft email sign-in"
                )
                snapshot = await view_context(
                    host_server_state(app).services.runtime,
                    RuntimeContextId(context_id),
                )
        declarations = snapshot.record.declarations
        challenge = output["challenge"]
        assert isinstance(challenge, dict)
        assert challenge["status"] == "waiting_for_user_input"
        assert challenge["artifacts"] == {
            "verification_uri": browser_page,
            "user_code": browser_code,
        }
        setup = output["setup"]
        assert isinstance(setup, dict)
        assert not any(
            value in json.dumps(output)
            for value in (
                device_code,
                access,
                original,
                rotated,
                bearer,
                encoded_echo.decode(),
                *issued_id_tokens,
            )
        )
        if not setup_succeeds:
            assert requests == ["challenge", "poll"] + (
                ["graph"] if graph_refresh_failed else []
            )
            assert setup["status"] == (
                "expired" if terminal == "expired_token" else "failed"
            )
            assert setup["recovery_code"] == (
                "microsoft_sign_in_failed"
                if invalid_id_token
                else "invalid_grant"
                if graph_refresh_failed
                else terminal
            )
            if graph_refresh_failed:
                message = setup["message"]
                assert isinstance(message, str)
                assert graph_refresh_description in message
            _assert_no_email_profile(declarations)
            assert imap.accepted_connections == 0
            return
        assert setup["status"] == "completed"
        expected_setup = ["challenge", "poll", "graph", "outlook"]
        expected_connect = ["graph"] if graph_denied else ["graph", "outlook"]
        assert requests == (
            ([*expected_setup, "challenge", "poll"] if legacy else [])
            + expected_setup
            + expected_connect
            + (["outlook"] if refused else [])
        )
        if graph_denied:
            connection = output["connection"]
            assert isinstance(connection, dict)
            assert connection["code"] == "microsoft_sign_in_required"
            assert connection["expected"] is True
            assert connection["details"]["missing_permission"] == "Mail.Send"
            assert len(imap.commands_named("AUTHENTICATE")) == 1
            return
        if terminal == "invalid_grant":
            connection = output["connection"]
            assert isinstance(connection, dict)
            assert connection["code"] == "microsoft_sign_in_required"
            assert connection["expected"] is True
            assert output["unavailable_sign_in"] == {
                "code": connection["code"],
                "expected": connection["expected"],
                "category": connection["category"],
            }
            assert len(imap.commands_named("AUTHENTICATE")) == 1
            assert any(
                ".microsoft_sign_in." in name for name in declarations.disabled_secrets
            )
            return
        if refused:
            connection = output["connection"]
            assert isinstance(connection, dict)
            assert connection["code"] == "email_connect_failed"
            assert connection["category"] == "external"
            details = connection["details"]
            assert isinstance(details, dict)
            reply = details["server_reply"]
            assert isinstance(reply, dict)
            assert isinstance(reply["text"], str)
            stated = json.dumps(
                {key: value for key, value in connection.items() if key != "details"}
            )
            assert str(reply["code"]) in stated
            assert reply["code"] == imap_code.decode()
            assert imap_status.decode() in reply["text"]
            assert reply["challenge"] == imap_challenge
            summary = connection["summary"]
            assert isinstance(summary, str)
            assert username in summary
            assert imap_scope in summary
        else:
            folders = output["folders"]
            assert isinstance(folders, list) and "INBOX" in folders
            assert len(imap.commands_named("AUTHENTICATE")) == (4 if legacy else 3)
        if legacy:
            expired_setup = output["expired_setup"]
            assert isinstance(expired_setup, dict)
            assert expired_setup["status"] == "expired"
            assert expired_setup["recovery_code"] == "expired_token"
            connection = output["legacy_connection"]
            assert isinstance(connection, dict)
            assert connection["code"] == "microsoft_sign_in_required"
            assert connection["expected"] is True
            assert connection["category"] == "external"
            details = connection["details"]
            assert isinstance(details, dict)
            assert details["name"] == "default"
            assert details["missing_permission"] == "Mail.Send"

    (configuration,) = (
        item for item in declarations.plugin_configurations if item.name == "email"
    )
    (profile,) = configuration.config.values["profiles"]
    assert profile["fields"]["imap_host"] == imap_host
    assert profile["fields"]["imap_port"] == "993"
    assert profile["fields"]["imap_security"] == "tls"
    (admission,) = configuration.credential_admissions
    assert admission.authenticated_credential_fields == (MICROSOFT_SIGN_IN_FIELD,)
    assert {item.field_name for item in admission.credentials} == {
        MICROSOFT_SIGN_IN_FIELD,
        MICROSOFT_REFRESH_FIELD,
    }
    secrets = SecretOperationBackend(
        LocalSecretBackend(instance_secrets_dir(store_root) / "secrets.json"),
    )

    async def resolve(field: str) -> str:
        (reference,) = (
            item.binding for item in admission.credentials if item.field_name == field
        )
        (binding,) = (
            item for item in declarations.secret_bindings if item.name == reference.name
        )
        value = await stored_secret(
            secrets,
            SecretBindingKey(
                owner_kind=SecretBindingOwnerKind.CONTEXT,
                owner_id=context_id,
                name=reference.name,
            ),
            binding.revision,
        )
        assert value is not None
        return value

    assert await resolve(MICROSOFT_REFRESH_FIELD) == rotated
    record = MicrosoftSignInRecord.model_validate_json(
        await resolve(MICROSOFT_SIGN_IN_FIELD)
    )
    assert str(record.tenant_id) == tenant
