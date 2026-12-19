"""A Task uses a stored secret in a web request without ever holding its value.

One Run against a local origin: the Host puts the value where each reference
stood, the origin answers with a large PDF and echoes what it was sent, and
everything the Task can read back, and everything the instance recorded
outside the secret backend, shows the mask instead.
"""

from __future__ import annotations

import base64
import json
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx
import pytest
from helpers.context_completion import wait_for_context_completion
from helpers.host_context_observation import wait_for_context_state, wait_for_run_phase
from helpers.host_state import host_server_state
from helpers.http_app import create_test_http_app, http_app_token
from helpers.queued_inference import (
    execute_python_turn,
    scripted_inference,
    written_report_return,
)
from helpers.tool_sandbox_lane_support import (
    network_endpoint_rule,
    read_written_json_object,
)
from perdura.abi.context import ContextExecutionStatus
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.plugin.ownership import IMProfileOwner
from perdura.abi.plugin.permission import (
    ObjectPermissionRuleDraft,
    PermissionRuleLifetime,
    PermissionRulesDraft,
    SecretBindingPermissionObject,
)
from perdura.abi.plugin.secret_binding_permission import secret_binding_object
from perdura.abi.plugin.security import (
    CREDENTIAL_MASK,
    SecretBindingMetadata,
    secret_placeholder,
)
from perdura.api.http.deps import HostServerState
from perdura.kernel.actor.state import LOCAL_INSTANCE_ID
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.context.scheduling.status import context_execution_status
from perdura.plugins.builtin.web.http_request import INLINE_BODY_BYTES
from perdura.primitive.identities import ContextId
from perdura.sdk import (
    ChannelId,
    Client,
    IdempotencyKey,
    MessageRequest,
)
from perdura.sdk import (
    ContextId as SdkContextId,
)
from perdura.sdk._generated.models import (
    NetworkNamespace,
    PermissionLevel,
)
from returns.result import Success

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = pytest.mark.contract_family("runtime.web")

# The value the operator stored. The origin must receive it; the Task, its
# records and its files must not hold it in any form the Host sent.
STORED_TOKEN = "wrq-t0ken/9f3a c7"  # pragma: allowlist secret
_SECRET_NAME = "api_token"  # pragma: allowlist secret
_ORIGIN_HOST = "0.0.0.0"
_PDF_BODY = b"%PDF-1.7\n" + b"p" * (INLINE_BODY_BYTES + 1024)


class _EchoingOrigin:
    """A local origin that records what it was sent and echoes it back."""

    def __init__(self, *, redirect_target: str | None = None) -> None:
        self.received: list[dict[str, object]] = []
        # Where `/back` sends a hop; set once the returning origin exists.
        self.back_target: str | None = None
        outer = self

        class _Handler(BaseHTTPRequestHandler):
            def _record(self, body: bytes) -> dict[str, object]:
                parts = urllib.parse.urlsplit(self.path)
                seen: dict[str, object] = {
                    "method": self.command,
                    "raw_path": parts.path,
                    "query": dict(urllib.parse.parse_qsl(parts.query)),
                    "authorization": self.headers.get("Authorization", ""),
                    "api_key": self.headers.get("X-Api-Key", ""),
                    "cookie": self.headers.get("Cookie", ""),
                    "body": body.decode("utf-8"),
                }
                outer.received.append(seen)
                return seen

            def _redirect(self, location: str) -> None:
                self.send_response(302)
                self.send_header("Location", location)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def do_GET(self) -> None:
                seen = self._record(b"")
                if self.path == "/redirect" and redirect_target is not None:
                    self._redirect(redirect_target + "/final")
                    return
                if self.path == "/bounce" and redirect_target is not None:
                    self._redirect(redirect_target + "/back")
                    return
                if self.path == "/back" and outer.back_target is not None:
                    self._redirect(outer.back_target + "/returned")
                    return
                if self.path == "/returned":
                    returned = json.dumps({"returned": True}).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(returned)))
                    self.end_headers()
                    self.wfile.write(returned)
                    return
                echoed = str(seen["authorization"]).encode()
                payload = _PDF_BODY + b"\nechoed=" + echoed
                self.send_response(200)
                self.send_header("Content-Type", "application/pdf")
                self.send_header(
                    "Content-Disposition", 'attachment; filename="report.pdf"'
                )
                self.send_header("X-Echo", str(seen["authorization"]))
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                seen = self._record(self.rfile.read(length))
                payload = json.dumps(
                    {
                        "authorization": seen["authorization"],
                        "sent": json.loads(str(seen["body"])),
                    }
                ).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, format: str, *args: object) -> None:
                del format, args

        self._server = ThreadingHTTPServer((_ORIGIN_HOST, 0), _Handler)
        self.port = int(self._server.server_address[1])
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    @property
    def base_url(self) -> str:
        return f"http://{_ORIGIN_HOST}:{self.port}"

    def __enter__(self) -> _EchoingOrigin:
        self._thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        del exc
        self._server.shutdown()
        self._server.server_close()


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Emit fixed GET/POST/redirect web requests carrying a repr-quoted secret placeholder and origin URL as request data; no secret value is read by this producer and no package installer is emitted.",
)
def _start_turn(base_url: str):
    return execute_python_turn(
        "Starting requests that carry the stored secret by reference.",
        f"""token = {secret_placeholder(_SECRET_NAME)!r}
base = {base_url!r}
report_handle = web.request(
    "GET",
    f"{{base}}/v1/{{token}}/report",
    params={{"key": token}},
    headers={{"Authorization": f"Bearer {{token}}"}},
    timeout=(5, 30),
)
echo_handle = web.request(
    "POST",
    f"{{base}}/echo",
    json={{"nested": [{{"token": token}}]}},
    auth=("ada", token),
)
redirect_handle = web.request(
    "GET",
    f"{{base}}/redirect",
    headers={{"Authorization": f"Bearer {{token}}", "X-Api-Key": token}},
    cookies={{"session": token}},
)
bounce_handle = web.request(
    "GET",
    f"{{base}}/bounce",
    headers={{"Authorization": f"Bearer {{token}}", "X-Api-Key": token}},
    cookies={{"session": token}},
)""",
    )


_COLLECT_TURN = execute_python_turn(
    "Reading the responses and the saved file.",
    """response = await report_handle
echo = await echo_handle
redirected = await redirect_handle
bounced = await bounce_handle
with open(response["content_path"], "rb") as stream:
    saved = stream.read()
report = {
    "response": response,
    "saved_size": len(saved),
    "saved_head": saved[:8].decode("latin-1"),
    "saved_tail": saved[-24:].decode("latin-1"),
    "echo": echo,
    "redirected": redirected,
    "bounced": bounced,
}
"""
    + written_report_return(return_value=None),
)


async def _configure_secret_owner(
    dashboard: httpx.AsyncClient,
    state: HostServerState,
    *,
    port: int,
    redirect_port: int,
) -> ContextId:
    personal = await dashboard.get("/ui-api/v1/personal-context")
    assert personal.status_code == 200, personal.text
    context_id = ContextId(personal.json()["context_id"])
    context_path = f"/ui-api/v1/contexts/{context_id}"
    settings = await dashboard.get(f"{context_path}/settings")
    assert settings.status_code == 200, settings.text
    stored = await dashboard.patch(
        f"{context_path}/secrets/{_SECRET_NAME}",
        json={
            "expected_revision": settings.json()["revision"],
            "decision": "bind",
            "value": STORED_TOKEN,
        },
        headers={"X-Request-ID": "bind-token", "Idempotency-Key": "bind-token"},
    )
    assert stored.status_code == 200, stored.text
    permissions = await dashboard.get(f"{context_path}/permissions")
    assert permissions.status_code == 200, permissions.text
    current = permissions.json()
    owner_state = await state.services.runtime.snapshot(context_id)
    binding = next(
        item
        for item in owner_state.record.declarations.secret_bindings
        if str(item.name) == _SECRET_NAME
    )
    secret_object = secret_binding_object(
        LOCAL_INSTANCE_ID,
        SecretBindingMetadata(
            name=binding.name,
            owner=IMProfileOwner.context(context_id),
            binding_identity=binding.binding_identity,
        ),
    )
    rules = PermissionRulesDraft(
        rules=[
            network_endpoint_rule(
                instance_id=str(LOCAL_INSTANCE_ID),
                namespace=NetworkNamespace.TASK,
                host=_ORIGIN_HOST,
                port=port,
                level=PermissionLevel.READ_WRITE,
                lifetime=PermissionRuleLifetime.CONTINUING,
            ),
            network_endpoint_rule(
                instance_id=str(LOCAL_INSTANCE_ID),
                namespace=NetworkNamespace.TASK,
                host=_ORIGIN_HOST,
                port=redirect_port,
                # A followed hop is Agent-directed HTTP; no method lowers it.
                level=PermissionLevel.READ_WRITE,
                lifetime=PermissionRuleLifetime.CONTINUING,
            ),
            ObjectPermissionRuleDraft(
                object=SecretBindingPermissionObject.model_validate(
                    secret_object.model_dump(mode="json")
                ),
                level=PermissionLevel.READ,
                lifetime=PermissionRuleLifetime.CONTINUING,
            ),
        ]
    )
    configured = await dashboard.patch(
        f"{context_path}/permissions",
        json={
            "expected_revision": current["revision"],
            "permissions": rules.model_dump(mode="json"),
        },
        headers={
            "X-Request-ID": "grant-web-request",
            "Idempotency-Key": "grant-web-request",
        },
    )
    assert configured.status_code == 200, configured.text
    return context_id


def _sent_forms(value: str) -> tuple[bytes, ...]:
    """Every form in which the Host put the value on the wire."""

    return (
        value.encode(),
        urllib.parse.quote(value, safe="").encode(),
        urllib.parse.quote_plus(value).encode(),
        base64.b64encode(f"ada:{value}".encode()),
    )


def _files_holding(root: Path, forms: tuple[bytes, ...]) -> set[Path]:
    holders: set[Path] = set()
    for path in root.rglob("*"):
        if not path.is_file():
            continue
        content = path.read_bytes()
        if any(form in content for form in forms):
            holders.add(path.relative_to(root))
    return holders


@pytest.mark.anyio
async def test_a_stored_secret_is_sent_by_the_host_and_never_read_back(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store_root = tmp_path / "instance"
    with (
        _EchoingOrigin() as elsewhere,
        _EchoingOrigin(redirect_target=elsewhere.base_url) as origin,
    ):
        elsewhere.back_target = origin.base_url
        async with scripted_inference(
            store_root,
            monkeypatch,
            (_start_turn(origin.base_url), _COLLECT_TURN),
        ):
            app = create_test_http_app(store_root)
            async with app.router.lifespan_context(app):
                transport = httpx.ASGITransport(app=app)
                state = host_server_state(app)
                async with (
                    httpx.AsyncClient(
                        base_url="http://perdura.test",
                        transport=transport,
                        headers={"Authorization": f"Bearer {http_app_token(app)}"},
                    ) as dashboard,
                    Client.connect(
                        "http://perdura.test",
                        transport=transport,
                        token=http_app_token(app),
                    ) as client,
                ):
                    context_id = await _configure_secret_owner(
                        dashboard, state, port=origin.port, redirect_port=elsewhere.port
                    )
                    sent = await client.channels.send_message(
                        SdkContextId(context_id),
                        ChannelId(str(operator_channel_id(context_id))),
                        MessageRequest(
                            message="fetch the report with the stored token"
                        ),
                        idempotency_key=IdempotencyKey(
                            "message:stored-secret-web-request"
                        ),
                    )
                    assert isinstance(sent, Success), sent
                    query_message_id = str(sent.unwrap().message_id)
                    admitted = await wait_for_context_state(
                        state,
                        context_id=context_id,
                        predicate=lambda snapshot: any(
                            run.invocation.communication_origin is not None
                            and str(run.invocation.communication_origin.message_id)
                            == query_message_id
                            for run in snapshot.runs
                        ),
                        what="the stored-secret Conversation Run to be admitted",
                    )
                    (admitted_run,) = (
                        run
                        for run in admitted.runs
                        if run.invocation.communication_origin is not None
                        and str(run.invocation.communication_origin.message_id)
                        == query_message_id
                    )
                    run_id = admitted_run.invocation.run_id
                    await wait_for_run_phase(
                        state,
                        context_id=context_id,
                        run_id=run_id,
                        phase=RunPhase.SUCCEEDED,
                    )
                    result = await wait_for_context_completion(
                        client, SdkContextId(context_id)
                    )
                    assert isinstance(result, Success), result
                    run = result.unwrap()
                    assert (
                        context_execution_status(run.state)
                        is ContextExecutionStatus.IDLE
                    ), run.error
                    report = await read_written_json_object(
                        store_root,
                        context_id,
                        context="stored secret request",
                    )

    by_method = {
        str(seen["method"]): seen
        for seen in origin.received
        if seen["raw_path"] not in {"/redirect", "/bounce", "/returned"}
    }
    by_path = {str(seen["raw_path"]): seen for seen in origin.received}
    by_elsewhere = {str(seen["raw_path"]): seen for seen in elsewhere.received}
    assert len(origin.received) == 5
    assert set(by_elsewhere) == {"/final", "/back"}
    assert len(elsewhere.received) == 2
    credentials = ("authorization", "api_key", "cookie")
    stripped = {"authorization": "", "api_key": "", "cookie": ""}
    # Same-origin first hops carry the credentials the Task referenced.
    for first_hop in ("/redirect", "/bounce"):
        assert by_path[first_hop]["authorization"] == f"Bearer {STORED_TOKEN}"
        assert by_path[first_hop]["api_key"] == STORED_TOKEN
    # Every hop after the first cross-origin one is stripped, including the
    # hop that returns to the original origin.
    for hop in (by_elsewhere["/final"], by_elsewhere["/back"], by_path["/returned"]):
        assert {name: hop[name] for name in credentials} == stripped
    redirected = report["redirected"]
    assert isinstance(redirected, dict)
    assert redirected["status_code"] == 200
    bounced = report["bounced"]
    assert isinstance(bounced, dict)
    assert bounced["status_code"] == 200
    assert bounced["json"] == {"returned": True}
    got, posted = by_method["GET"], by_method["POST"]
    quoted = urllib.parse.quote(STORED_TOKEN, safe="")
    assert got["raw_path"] == f"/v1/{quoted}/report"
    assert got["query"] == {"key": STORED_TOKEN}
    assert got["authorization"] == f"Bearer {STORED_TOKEN}"
    assert json.loads(str(posted["body"])) == {"nested": [{"token": STORED_TOKEN}]}
    assert posted["authorization"] == (
        "Basic " + base64.b64encode(f"ada:{STORED_TOKEN}".encode()).decode()
    )

    response = report["response"]
    assert isinstance(response, dict)
    assert (response["status_code"], response["kind"], response["body"]) == (
        200,
        "binary",
        "file",
    )
    sent_body_size = len(_PDF_BODY) + len(b"\nechoed=Bearer ") + len(STORED_TOKEN)
    assert response["size_bytes"] == sent_body_size
    saved_path = Path(str(response["content_path"]))
    assert saved_path.is_absolute()
    assert saved_path.parts[-2:] == ("downloads", "report.pdf")
    assert report["saved_head"] == "%PDF-1.7"
    assert str(report["saved_tail"]).endswith(f"echoed=Bearer {CREDENTIAL_MASK}")
    assert report["saved_size"] == (
        sent_body_size - len(STORED_TOKEN) + len(CREDENTIAL_MASK)
    )
    assert response["url"] == (
        f"{origin.base_url}/v1/{CREDENTIAL_MASK}/report?key={CREDENTIAL_MASK}"
    )
    headers = response["headers"]
    assert isinstance(headers, dict)
    assert headers["x-echo"] == f"Bearer {CREDENTIAL_MASK}"
    echo = report["echo"]
    assert isinstance(echo, dict)
    assert echo["json"] == {
        "authorization": f"Basic {CREDENTIAL_MASK}",
        "sent": {"nested": [{"token": CREDENTIAL_MASK}]},
    }

    holders = _files_holding(store_root, _sent_forms(STORED_TOKEN))
    assert holders, "the secret backend itself must hold the stored value"
    assert all("secrets" in holder.parts for holder in holders), sorted(holders)
