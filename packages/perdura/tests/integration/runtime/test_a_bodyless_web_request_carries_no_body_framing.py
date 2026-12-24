"""A Web call that sends no body reaches its origin declaring none.

The origin here answers 411 to a GET, HEAD or DELETE that declares a body,
which is what the origin in the reported run did. The assertions read what the
origin's socket received, because the framing headers are written below every
client stack a double could stand in for.
"""

from __future__ import annotations

import pytest
from helpers.context_completion import (
    RunOutcomeStatus,
    wait_for_store_completion,
)
from helpers.http_sdk_lane_app import LaneHost
from helpers.queued_inference import (
    QueuedInferenceServer,
    execute_python_turn,
    return_expression,
    written_report_return,
)
from helpers.tool_sandbox_lane_support import (
    network_endpoint_rule,
    read_written_json_object,
)
from helpers.wire_recording_origin import WireRecordingOrigin
from perdura.abi.plugin.permission import (
    PermissionRulesDraft,
)
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID
from perdura.sdk import (
    ContextCreateRequest,
    ContextCreateSpec,
    ContextId,
    IdempotencyKey,
)
from perdura.sdk import ContextId as RemoteContextId
from perdura.sdk._generated.models import (
    NetworkNamespace,
    PermissionLevel,
)
from returns.result import Success

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

_BODYLESS_ROUTES = ("/get", "/page", "/head", "/delete", "/file")
_HANDLES = ("got", "page", "headed", "deleted", "posted_json", "posted_empty")


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Emit a fixed web GET whose sole interpolation is the repr-quoted scripted loopback origin URL; no process or package operations are generated.",
)
def _get_turn(origin: WireRecordingOrigin):
    return execute_python_turn(
        "Start a read-only request.",
        f'got = web.request("GET", {origin.url("/get")!r})',
    )


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The scripts issue only a fixed loopback GET and read its response; they do not start processes or install packages.",
)
@pytest.mark.asyncio(loop_scope="session")
async def test_get_reaches_an_authorized_origin_without_tool_approval(
    host: LaneHost, lane_inference: QueuedInferenceServer
) -> None:
    with WireRecordingOrigin() as origin:
        lane_inference.load(
            (
                _get_turn(origin),
                execute_python_turn(
                    "Read the owned result.",
                    'response = await got\nassert response["status_code"] == 200\n'
                    + return_expression("True"),
                ),
            )
        )
        created = await host.sdk.contexts.create(
            ContextCreateRequest(
                instructions="Read a public origin.",
                spec=ContextCreateSpec(
                    model_id="fake-model",
                    mcp_servers=(),
                    # A permission-rule draft is not a creation field. A stored rule does not grant or deny.
                ),
            ),
            idempotency_key=IdempotencyKey("owned-get"),
        )
        assert isinstance(created, Success), created
        result = await wait_for_store_completion(
            host.store_root, RemoteContextId(created.unwrap().context_id)
        )
        assert result.unwrap().output is True


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Emit only loopback web request/download calls with repr-quoted origin URLs and literal payloads; downloads are scenario data files, not dependencies.",
)
def _start_turn(origin: WireRecordingOrigin):
    return execute_python_turn(
        "Starting every request.",
        f"""got = web.request("GET", {origin.url("/get")!r})
page = web.request(
    "GET",
    {origin.url("/page")!r},
    timeout=60,
)
headed = web.request("HEAD", {origin.url("/head")!r})
deleted = web.request("DELETE", {origin.url("/delete")!r})
posted_json = web.request("POST", {origin.url("/post-json")!r}, json={{"a": 1}})
posted_empty = web.request("POST", {origin.url("/post-empty")!r})
download = web.download({origin.url("/file")!r}, filename="framing.json")""",
    )


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Emit only result-handle reads, exception names and a JSON report of fixed request handles; no shell or package operation is generated.",
)
def _collect_turn():
    return execute_python_turn(
        "Reading every request the previous step started.",
        f"""report = {{}}
for name, handle in zip({_HANDLES!r}, (got, page, headed, deleted, posted_json, posted_empty)):
    try:
        snapshot = await handle
        report[name] = {{"raised": None, "status_code": snapshot["status_code"]}}
    except BaseException as exc:
        report[name] = {{"raised": type(exc).__name__, "status_code": None}}
try:
    await download
    report["download"] = {{"raised": None}}
except BaseException as exc:
    report["download"] = {{"raised": type(exc).__name__}}
"""
        + written_report_return(),
    )


_COLLECT_TURN = _collect_turn()


def _origin_permission(
    origin: WireRecordingOrigin, *, level: PermissionLevel = PermissionLevel.READ_WRITE
) -> PermissionRulesDraft:
    return PermissionRulesDraft(
        rules=[
            network_endpoint_rule(
                instance_id=str(LOCAL_INSTANCE_ID),
                namespace=NetworkNamespace.TASK,
                host=origin.host,
                port=origin.port,
                level=level,
            )
        ]
    )


@pytest.mark.asyncio(loop_scope="session")
async def test_a_request_without_a_body_declares_none_and_one_with_a_body_keeps_its_framing(
    host: LaneHost,
    lane_inference: QueuedInferenceServer,
) -> None:
    with WireRecordingOrigin() as origin:
        lane_inference.load((_start_turn(origin), _COLLECT_TURN))
        executed = await host.sdk.contexts.create(
            ContextCreateRequest(
                instructions="send every web request shape to one origin",
                spec=ContextCreateSpec(
                    model_id="fake-model",
                    mcp_servers=(),
                    # A permission-rule draft is not a creation field. A stored rule does not grant or deny.
                ),
            ),
            idempotency_key=IdempotencyKey("run:bodyless-web-request"),
        )
        assert isinstance(executed, Success), executed
        executed = await wait_for_store_completion(
            host.store_root, RemoteContextId(executed.unwrap().context_id)
        )

        assert isinstance(executed, Success)

        run = executed.unwrap()

        assert run.status is RunOutcomeStatus.RETURNED, run.error

        report = await host.read(
            read_written_json_object,
            ContextId(run.context_id),
            context="bodyless web request",
        )

        framing = {
            route: (
                origin.only_request_for(route).framing_headers,
                origin.only_request_for(route).body_wire_bytes,
            )
            for route in _BODYLESS_ROUTES
        }

        posted_json = origin.only_request_for("/post-json")

        posted_empty = origin.only_request_for("/post-empty")

        assert framing == {route: ((), 0) for route in _BODYLESS_ROUTES}

        assert posted_json.payload == b'{"a":1}'

        assert posted_json.framing_headers == (
            ("content-length", str(len(posted_json.payload))),
        )

        assert posted_json.body_wire_bytes == len(posted_json.payload)

        assert posted_empty.framing_headers == (("content-length", "0"),)

        assert posted_empty.body_wire_bytes == 0

        assert report == {
            **{name: {"raised": None, "status_code": 200} for name in _HANDLES},
            "download": {"raised": None},
        }


pytestmark = pytest.mark.contract_family("runtime.web")
