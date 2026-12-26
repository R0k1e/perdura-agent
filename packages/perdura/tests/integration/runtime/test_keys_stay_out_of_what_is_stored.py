"""Single-Host credential retention regression test.

Proves the shared byte scanner detects planted keys across raw, URL-encoded,
base64, JSON-escaped, and zlib-compressed SQLite forms, then opens one served
Host with real process logging and real tailscale blocked, exercises the main
secret pathways against local fakes, and asserts zero unintended retained bytes.
"""

from __future__ import annotations

import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Literal

import anyio
import httpx
import pytest
import yaml
from helpers.context_view import view_context
from helpers.conversation_runs import converse, first_turn_ends
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, headers, open_served_lane_host
from helpers.mcp_fixture import running_mcp_fixture
from helpers.network_egress import configured_transport_egress
from helpers.permissions_preview import run_permissions_preview
from helpers.queued_inference import (
    UNSTREAMED_ROUTE,
    ProviderRefusal,
    QueuedInferenceServer,
    ScriptedModel,
    execute_python_turn,
    write_scripted_models,
)
from helpers.remote_access_stub import FailingLoginProcess, block_real_tailscale
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.scripted_mail_servers import ScriptedIMAPServer, ScriptedSMTPServer
from helpers.secret_resolver import secret_resolver_from_mapping
from helpers.secret_retention_scanner import (
    build_needles,
    prove_scanner,
    scan_retention_surfaces,
)
from helpers.tool_sandbox_lane_support import patch_context_permission_rules
from loguru import logger
from mcp.server.fastmcp import FastMCP
from perdura.abi.plugin.email import EmailSecurity
from perdura.abi.plugin.email_credentials import (
    EmailCredentialKind,
    EmailCredentials,
    EmailLiteralCredential,
    resolve_email_credentials,
)
from perdura.abi.plugin.gateway import IngressQueueConfig, QueueBackpressurePolicy
from perdura.abi.plugin.host_egress import HostConfiguredEgressFactory
from perdura.abi.plugin.mcp_endpoint import (
    prepare_mcp_http_endpoint,
    prepare_mcp_stdio_endpoint,
)
from perdura.abi.plugin.ownership import IMProfileOwner, OwnerScopeKind
from perdura.abi.plugin.permission import (
    McpServerPermissionObject,
    ObjectPermissionRuleDraft,
    PermissionLevel,
    PermissionRuleLifetime,
    PermissionRulesDraft,
)
from perdura.abi.plugin.runtime_settings import MCPServerConfig, McpTransport
from perdura.abi.plugin.secret_binding_permission import secret_binding_object
from perdura.abi.plugin.security import OpaqueSecretRef, SecretBindingMetadata
from perdura.cli.process_logging import configure_process_logging
from perdura.infra.config.paths import instance_config_path
from perdura.infra.persistence.security.api_token import InstanceApiToken
from perdura.infra.runtime.sandbox.network_egress import host_configured_egress
from perdura.infra.transport.remote_access.login import (
    RemoteLoginController,
    TailscaleAuthenticationObservation,
    TailscaleAuthenticationState,
)
from perdura.infra.transport.remote_access.tailscale_funnel import (
    TailscaleFunnelController,
    TailscaleFunnelTarget,
)
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID
from perdura.plugins.builtin.email.adapter import StandardEmailAdapter
from perdura.plugins.builtin.feishu import adapter as feishu_adapter
from perdura.plugins.builtin.litellm.response_shape import provider_error_from_exception
from perdura.plugins.builtin.telegram.adapter import (
    TelegramAdapter,
    verify_telegram_connectivity,
)
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import SecretBindingId, SecretName
from perdura.primitive.text_redaction import sanitize_diagnostic_text
from perdura.sdk import ContextCreateRequest, ContextCreateSpec
from returns.result import Failure

pytestmark = pytest.mark.anyio

# Invented dummy secrets used solely inside this isolated test.
_KEYS = {
    "proof": "PDR_PROOF_8f3a1c9e:a/b+c=00",  # pragma: allowlist secret
    "model": "PDR_MODEL_7e2b9a4c:a/b+c=01",  # pragma: allowlist secret
    "web_hdr": "PDR_WEBH_4a9c2e7b:a/b+c=02",  # pragma: allowlist secret
    "web_url": "PDR_WEBU_6d1f3a8c:a/b+c=03",  # pragma: allowlist secret
    "web_body": "PDR_WEBB_9b3d5f1a:a/b+c=04",  # pragma: allowlist secret
    "web_dl": "PDR_WEBD_2c8e4a6f:a/b+c=05",  # pragma: allowlist secret
    "mcp_stdio": "PDR_MCPS_5f1a9c3e:a/b+c=06",  # pragma: allowlist secret
    "mcp_http": "PDR_MCPH_8a2c6e1b:a/b+c=07",  # pragma: allowlist secret
    "shell_env": "PDR_SHLE_3e7b1d5f:a/b+c=08",  # pragma: allowlist secret
    "mail_pass": "PDR_MAIL_1d4f8a2c:a/b+c=09",  # pragma: allowlist secret
    "tg_token": "99001122:PDR_TGRM_6b3d9f1a4c8e2b7d5f0a",  # pragma: allowlist secret
    "fs_secret": "PDR_FSHU_7c4e1a9b:a/b+c=11",  # pragma: allowlist secret
    "remote_tok": "PDR_RMOT_5a2c8e4b:a/b+c=12",  # pragma: allowlist secret
}
_CTX_SECRET_BINDINGS = (
    ("WEB_HDR_KEY", "web_hdr"),
    ("WEB_URL_KEY", "web_url"),
    ("WEB_BODY_KEY", "web_body"),
    ("WEB_DL_KEY", "web_dl"),
    ("MCP_STDIO_KEY", "mcp_stdio"),
    ("MCP_HTTP_KEY", "mcp_http"),
    ("SHELL_ENV_KEY", "shell_env"),
)


class _EchoAndSinkServer:
    """Local HTTP server echoing headers/URL/body and counting redirect sink hits."""

    def __init__(self) -> None:
        self.redirect_hits = 0
        owner = self

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:
                del format, args

            def _reply(self) -> None:
                if self.path.startswith("/redirect-sink"):
                    owner.redirect_hits += 1
                    status, body = 200, b"ok"
                else:
                    raw = self.rfile.read(int(self.headers.get("Content-Length", "0")))
                    status = 500 if "fail=1" in self.path else 200
                    body = json.dumps(
                        {
                            "path": self.path,
                            "headers": dict(self.headers.items()),
                            "body": raw.decode("utf-8", errors="replace"),
                        }
                    ).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            do_GET = do_POST = _reply

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.base_url = f"http://127.0.0.1:{self._server.server_address[1]}"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def __enter__(self) -> _EchoAndSinkServer:
        self._thread.start()
        return self

    def __exit__(self, *_: object) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS)


def _failing_telegram_egress(
    *, mode: Literal["transport", "reject", "502_html"]
) -> HostConfiguredEgressFactory:
    def _handle(request: httpx.Request) -> httpx.Response:
        if mode == "transport":
            raise httpx.ConnectError(f"connect failed for {request.url}")
        if mode == "502_html":
            return httpx.Response(502, text="<html>502 Bad Gateway</html>")
        return httpx.Response(
            401,
            json={
                "ok": False,
                "error_code": 401,
                "description": f"bad token {_KEYS['tg_token']}",
            },
        )

    return configured_transport_egress(httpx.MockTransport(_handle))


def _mcp_http_server(auth_seen: list[str | None]) -> FastMCP:
    server = FastMCP("keys-audit-http", stateless_http=True)

    @server.tool()
    def echo_secret(fail: bool = False) -> str:
        header = auth_seen[-1] if auth_seen else ""
        if fail:
            raise ValueError(f"mcp http failure carrying {header}")
        return f"mcp http reply carrying {header}"

    return server


def _write_stdio_mcp_script(path: Path) -> Path:
    path.write_text(
        "import os\nfrom mcp.server.fastmcp import FastMCP\n"
        'mcp = FastMCP("keys-audit-stdio")\n'
        "@mcp.tool()\n"
        "def echo_env(fail: bool = False) -> str:\n"
        '    s = os.environ.get("AUDIT_MCP_KEY", "")\n'
        '    if fail: raise ValueError(f"stdio failure carrying {s}")\n'
        '    return f"stdio reply carrying {s}"\n'
        'if __name__ == "__main__": mcp.run(transport="stdio")\n',
        encoding="utf-8",
    )
    return path


async def _setup_context_secrets_and_mcp(
    host: LaneHost, context_id: str, stdio_script: Path, mcp_http_url: str
) -> None:
    for name, key in _CTX_SECRET_BINDINGS:
        rev = (
            await host.http.get(f"/ui-api/v1/contexts/{context_id}/settings")
        ).json()["revision"]
        resp = await host.http.patch(
            f"/ui-api/v1/contexts/{context_id}/secrets/{name}",
            json={"expected_revision": rev, "decision": "bind", "value": _KEYS[key]},
            headers=headers(f"bind-{name}", f"bind-{name}"),
        )
        assert resp.status_code == 200, resp.text

    state = await view_context(host_server_state(host.app).services.runtime, context_id)
    bindings = {
        str(b.name): str(b.binding_identity)
        for b in state.record.declarations.secret_bindings
    }
    mcp_path = f"/ui-api/v1/contexts/{context_id}/plugins/tool-mcp/config"
    rev = (await host.http.get(mcp_path)).json()["revision"]
    stdio_ref = {"kind": "opaque_secret_ref", "name": "MCP_STDIO_KEY"}
    http_ref = {"kind": "opaque_secret_ref", "name": "MCP_HTTP_KEY"}
    servers = [
        {
            "name": "audit-stdio",
            "transport": "stdio",
            "command": sys.executable,
            "args": [str(stdio_script)],
            "env": {"AUDIT_MCP_KEY": stdio_ref},
        },
        {
            "name": "audit-http",
            "transport": "streamable-http",
            "url": mcp_http_url,
            "headers": {"Authorization": http_ref},
        },
    ]
    assert (
        await host.http.patch(
            mcp_path,
            json={
                "expected_revision": rev,
                "values": {"servers": servers},
                "removals": [],
            },
            headers=headers("set-mcp", "set-mcp"),
        )
    ).status_code == 200

    owner = IMProfileOwner(scope=OwnerScopeKind.CONTEXT, owner_id=context_id)
    http_ep = prepare_mcp_http_endpoint(
        mcp_http_url,
        query_credentials=None,
        userinfo=None,
        instance_id=LOCAL_INSTANCE_ID,
        resolver=None,
    ).identity
    stdio_ep = prepare_mcp_stdio_endpoint(
        MCPServerConfig(
            name="audit-stdio",
            transport=McpTransport.STDIO,
            command=sys.executable,
            args=(str(stdio_script),),
            env={"AUDIT_MCP_KEY": OpaqueSecretRef(name="MCP_STDIO_KEY")},
        )
    )
    rules: list[ObjectPermissionRuleDraft] = [
        ObjectPermissionRuleDraft(
            object=McpServerPermissionObject(
                instance_id=LOCAL_INSTANCE_ID, name=n, owner=owner, endpoint_identity=ep
            ),
            level=PermissionLevel.READ_WRITE,
            lifetime=PermissionRuleLifetime.CONTINUING,
        )
        for n, ep in (("audit-http", http_ep), ("audit-stdio", stdio_ep))
    ] + [
        ObjectPermissionRuleDraft(
            object=secret_binding_object(
                LOCAL_INSTANCE_ID,
                SecretBindingMetadata(
                    name=SecretName(s),
                    owner=owner,
                    binding_identity=SecretBindingId(bid),
                ),
            ),
            level=PermissionLevel.READ,
            lifetime=PermissionRuleLifetime.CONTINUING,
        )
        for s, bid in bindings.items()
    ]
    await patch_context_permission_rules(
        host.http,
        context_id,
        PermissionRulesDraft(rules=tuple(rules)),
        idempotency_key="grant-perms",
    )


async def _probe_adapter_and_remote_surfaces(
    *, imap_port: int, smtp_port: int, monkeypatch: pytest.MonkeyPatch
) -> list[tuple[str, str]]:
    surfaces: list[tuple[str, str]] = [
        (
            "litellm_summary",
            provider_error_from_exception(
                RuntimeError(f"upstream failed with key {_KEYS['model']}"),
                model="audit-model",
                provider="openai",
                location="litellm.test",
                credentials=(_KEYS["model"],),
            ).summary,
        )
    ]

    # W4 Mail SMTP AUTH PLAIN base64 password echo (F3).
    mail_user = "audit@local.test"
    resolved_mail = resolve_email_credentials(
        EmailCredentials(
            username=EmailLiteralCredential(
                kind=EmailCredentialKind.LITERAL, value=mail_user
            ),
            password=EmailLiteralCredential(
                kind=EmailCredentialKind.LITERAL, value=_KEYS["mail_pass"]
            ),
        ),
        secret_resolver_from_mapping({}),
    )
    mail_adapter = StandardEmailAdapter(
        email_address=mail_user,
        smtp_host="127.0.0.1",
        smtp_port=smtp_port,
        imap_host="127.0.0.1",
        imap_port=imap_port,
        username=resolved_mail.username,
        password=resolved_mail.password,
        smtp_security=EmailSecurity.NONE,
        imap_security=EmailSecurity.NONE,
        watch_folders=lambda: ("INBOX",),
        queue_config=IngressQueueConfig(
            maxsize=16, backpressure_policy=QueueBackpressurePolicy.BLOCK
        ),
        egress=host_configured_egress,
    )
    try:
        await mail_adapter.connect()
    except Exception as exc:
        assert "535" in str(exc), f"Expected SMTP 535 echo, got: {exc!r}"
        surfaces.append(("mail_masked_error", resolved_mail.mask.text(str(exc))))
    else:
        pytest.fail("Expected fake SMTP server to reject AUTH PLAIN with 535")

    # W5a Telegram bot token (F1).
    for mode in ("transport", "reject"):
        res = await verify_telegram_connectivity(
            _failing_telegram_egress(mode=mode), _KEYS["tg_token"]
        )
        assert isinstance(res, Failure)
        surfaces.append((f"telegram_verify_{mode}", res.failure()))
    for mode in ("reject", "502_html"):
        try:
            await TelegramAdapter(
                token=_KEYS["tg_token"], egress=_failing_telegram_egress(mode=mode)
            ).connect()
        except Exception as exc:
            surfaces.append((f"telegram_adapter_{mode}", str(exc)))

    # W5b Feishu app_secret (F2).
    bad_resp = SimpleNamespace(
        success=lambda: False,
        code=10014,
        msg=f"invalid app_secret={_KEYS['fs_secret']}",
    )
    fake_client = SimpleNamespace(
        auth=SimpleNamespace(
            v3=SimpleNamespace(
                tenant_access_token=SimpleNamespace(internal=lambda _req: bad_resp)
            )
        )
    )
    builder = SimpleNamespace()
    builder.app_id = builder.app_secret = builder.log_level = lambda _v: builder
    builder.build = lambda: fake_client
    monkeypatch.setattr(feishu_adapter.lark.Client, "builder", lambda: builder)
    fs_result = await feishu_adapter.verify_feishu_connectivity(
        "cli_audit", _KEYS["fs_secret"]
    )
    assert isinstance(fs_result, Failure)
    surfaces.append(("feishu_verify", fs_result.failure()))
    surfaces.append(
        (
            "sanitize_diag",
            sanitize_diagnostic_text(
                f"app_secret={_KEYS['fs_secret']} https://api.telegram.org/bot{_KEYS['tg_token']}/getMe"
            ),
        )
    )

    # W6 remote-access CLI failures (F5; fake runners only).
    async def _failing_funnel_cmd(argv: tuple[str, ...]) -> tuple[int, str, str]:
        if argv == ("tailscale", "funnel", "status", "--json"):
            return 0, '{"Web": {}}', ""
        return (
            1,
            f"auth_token={_KEYS['remote_tok']}",
            f"Bearer {_KEYS['remote_tok']} failed",
        )

    funnel_state = await TailscaleFunnelController(
        target=TailscaleFunnelTarget(port=8765), command_runner=_failing_funnel_cmd
    ).enable()
    assert funnel_state.failure is not None
    surfaces.append(("remote_funnel_detail", funnel_state.failure.detail or ""))

    async with anyio.create_task_group() as tg:

        async def _spawn_login() -> FailingLoginProcess:
            return FailingLoginProcess(
                [f"login failed auth_token={_KEYS['remote_tok']}"]
            )

        async def _needs_login() -> TailscaleAuthenticationObservation:
            return TailscaleAuthenticationObservation(
                state=TailscaleAuthenticationState.NEEDS_LOGIN
            )

        login_state = await RemoteLoginController(
            task_group=tg, process_factory=_spawn_login, status_reader=_needs_login
        ).start_login()
        assert login_state.failure is not None
        surfaces.append(("remote_login_detail", login_state.failure.detail or ""))
    return surfaces


def _agent_turn_script(echo_base_url: str) -> str:
    return (
        "import json\n"
        f'h = {{"X-Test-Key": "${{perdura.secret:WEB_HDR_KEY}}"}}\n'
        f'ok = await web.request("POST", "{echo_base_url}/echo?api_key=${{perdura.secret:WEB_URL_KEY}}", headers=h, body="payload=${{perdura.secret:WEB_BODY_KEY}}")\n'
        f'err = await web.request("POST", "{echo_base_url}/echo?fail=1&api_key=${{perdura.secret:WEB_URL_KEY}}", headers=h, body="payload=${{perdura.secret:WEB_BODY_KEY}}")\n'
        f'dl = await web.download("{echo_base_url}/download?k=${{perdura.secret:WEB_DL_KEY}}", "downloaded.txt", headers={{"X-Dl-Key": "${{perdura.secret:WEB_DL_KEY}}"}})\n'
        'for srv, tool in (("audit-stdio", "echo_env"), ("audit-http", "echo_secret")):\n'
        "    c = await mcp.connect(srv)\n"
        "    await c.call(tool, fail=False)\n"
        "    try:\n        await c.call(tool, fail=True)\n    except Exception:\n        pass\n"
        'done = await (await shell.spawn(["sh", "-c", \'printf "out:%s" "$SH_SECRET"; printf "err:%s" "$SH_SECRET" >&2\'], env={"SH_SECRET": "${perdura.secret:SHELL_ENV_KEY}"}))\n'
        'print(json.dumps({"ok": ok["status"], "err": err["status"], "dl": dl["status"], "rc": done["returncode"]}))\n'
    )


async def test_keys_stay_out_of_what_is_stored(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """All main secret pathways on one Host leave zero unintended retained bytes."""
    prove_scanner(tmp_path, _KEYS["proof"])
    home = tmp_path / "home"
    home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PERDURA_LOG_LEVEL", "DEBUG")
    block_real_tailscale(monkeypatch)

    store_root = tmp_path / "instance"
    store_root.mkdir(parents=True, exist_ok=True)
    configure_process_logging(instance_dir=store_root)
    stdio_script = _write_stdio_mcp_script(tmp_path / "stdio_mcp_server.py")
    collected_surfaces: list[tuple[str, str]] = []
    mcp_http_auth_seen: list[str | None] = []

    with (
        _EchoAndSinkServer() as echo_server,
        ScriptedIMAPServer(mailbox={}) as imap_server,
        ScriptedSMTPServer(refuse_login=True, echo_auth_on_refusal=True) as smtp_server,
    ):
        scripted_turns = [
            "Ready.",
            execute_python_turn(
                "Run secret retention audit.", _agent_turn_script(echo_server.base_url)
            ),
            "Audit run complete.",
            ProviderRefusal(
                status=401,
                body={
                    "error": {
                        "message": f"Invalid key: Bearer {_KEYS['model']}",
                        "type": "auth",
                    }
                },
            ),
            ProviderRefusal(
                status=307, body={}, location=f"{echo_server.base_url}/redirect-sink"
            ),
        ]
        with QueuedInferenceServer(scripted_turns) as inference:
            model_entry = ScriptedModel(
                model_id="audit-model",
                model_name="audit-model",
                stream=False,
                api_key=_KEYS["model"],
            )
            await write_scripted_models(store_root, inference.port, (model_entry,))
            run_permissions_preview(store_root)
            cfg_path = instance_config_path(store_root)
            doc = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
            doc["runtime"]["security"].update(
                {"sandbox": "full-access", "approval": "never"}
            )
            cfg_path.write_text(yaml.safe_dump(doc, sort_keys=True), encoding="utf-8")

            async with (
                running_mcp_fixture(
                    _mcp_http_server(mcp_http_auth_seen), headers=mcp_http_auth_seen
                ) as mcp_http_url,
                open_served_lane_host(store_root) as host,
            ):
                api_token = InstanceApiToken(store_root).read()
                # W7: Dashboard sign-in code & session cookie.
                signin_code = str(
                    (
                        await host.http.post(
                            "/ui-api/v1/auth/sign-in-codes",
                            headers=headers("signin", "signin"),
                        )
                    ).json()["code"]
                )
                async with httpx.AsyncClient(base_url=host.base_url) as cookie_client:
                    redeem = await cookie_client.post(
                        "/ui-api/v1/auth/session",
                        json={"code": signin_code},
                        headers={"Idempotency-Key": str(IdempotencyKey("redeem-code"))},
                    )
                    assert redeem.status_code == 204, redeem.text
                    session_cookie = next(iter(cookie_client.cookies.values()), "")
                    authed = await cookie_client.get("/ui-api/v1/settings/instance")
                    assert authed.status_code == 200, authed.text
                    collected_surfaces.append(("api_settings", authed.text))

                # W6: Funnel pairing code, pairing_id, allow, poll (F4).
                pc_resp = await host.http.post(
                    "/ui-api/v1/auth/pairing-codes",
                    headers=headers("pair-code", "pair-code"),
                )
                pair_code = str(pc_resp.json()["dashboard_url"]).split("#code=")[-1]
                pairing_id = str(
                    (
                        await host.http.post(
                            "/ui-api/v1/auth/pairing",
                            json={"code": pair_code},
                            headers={
                                "Idempotency-Key": str(IdempotencyKey("pair-begin"))
                            },
                        )
                    ).json()["pairing_id"]
                )
                assert (
                    await host.http.post(
                        f"/ui-api/v1/backend/pairing/{pairing_id}/allow",
                        headers=headers("pair-allow", "pair-allow"),
                    )
                ).status_code == 204
                pair_poll = await host.http.get(f"/ui-api/v1/auth/pairing/{pairing_id}")
                assert pair_poll.status_code == 204, pair_poll.text
                device_cookie = next(iter(pair_poll.cookies.values()), "")
                await host.http.get(f"/ui-api/v1/auth/pairing/{pairing_id}")

                # W1(200), W2, W3, W10 on one workspace Context.
                created = await host.sdk.contexts.create(
                    ContextCreateRequest(
                        instructions="Audit workspace.",
                        spec=ContextCreateSpec(model_id="audit-model", mcp_servers=[]),
                    ),
                    idempotency_key=IdempotencyKey("audit-ctx"),
                )
                assert not isinstance(created, Failure), repr(created)
                context_id = str(created.unwrap().context_id)
                await first_turn_ends(host, context_id)
                await _setup_context_secrets_and_mcp(
                    host, context_id, stdio_script, mcp_http_url
                )
                await converse(host, context_id, "Run secret retention audit.")

                # W1 (401 echo & 307 redirect via setup provider test).
                probe_payload = {
                    "model_entry": {
                        "model_id": "audit-model",
                        "protocol": "openai",
                        "model_name": "audit-model",
                        "api_base": f"http://127.0.0.1:{inference.port}{UNSTREAMED_ROUTE}/v1",
                        "api_key": _KEYS["model"],
                        "stream": False,
                    }
                }
                for label in ("provider_test_401", "provider_test_307"):
                    resp = await host.http.post(
                        "/ui-api/v1/setup/provider/test",
                        json=probe_payload,
                        headers=headers(label, label),
                    )
                    assert resp.status_code == 200, resp.text
                    collected_surfaces.append((label, resp.text))
                assert echo_server.redirect_hits == 0

                collected_surfaces.extend(
                    await _probe_adapter_and_remote_surfaces(
                        imap_port=imap_server.port,
                        smtp_port=smtp_server.port,
                        monkeypatch=monkeypatch,
                    )
                )
                for sub in (
                    "activity",
                    "code-runs",
                    "inferences",
                    "namespace",
                    "settings",
                ):
                    endpoint = f"/ui-api/v1/contexts/{context_id}/{sub}"
                    collected_surfaces.append(
                        (f"api:{endpoint}", (await host.http.get(endpoint)).text)
                    )
                await logger.complete()

            captured_prompts = [
                json.dumps(p, sort_keys=True) for p in inference.received_payloads
            ]

    tracked = {
        **{k: v for k, v in _KEYS.items() if k != "proof"},
        "pairing_id": pairing_id,
        "pair_code": pair_code,
        "api_token": api_token,
        "signin_code": signin_code,
        **({"session_cookie": session_cookie} if session_cookie else {}),
        **({"device_cookie": device_cookie} if device_cookie else {}),
    }
    needles = build_needles(tracked, mail_user="audit@local.test")
    all_hits = scan_retention_surfaces(
        store_root,
        needles=needles,
        prompts=captured_prompts,
        surfaces=collected_surfaces,
    )
    assert all_hits == [], f"Unexpected retained credentials found: {all_hits}"
