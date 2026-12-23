from __future__ import annotations

import gzip
import json
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from helpers.context_completion import (
    RunOutcomeStatus,
    run_outcome,
    wait_for_context_completion,
)
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LANE_RESPONSES_MODEL_ID, LaneHost
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    ExecutePythonTurn,
    QueuedInferenceServer,
    execute_python_turn,
    written_report_return,
)
from helpers.tool_sandbox_lane_support import read_written_json_object
from perdura.kernel.context.state import ContextState
from perdura.primitive.identities import ContextId
from perdura.sdk import Client, ContextCreateRequest, ContextCreateSpec, IdempotencyKey
from perdura.sdk import ContextId as SdkContextId
from returns.result import Success

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="This producer builds HTTP observation requests against scripted loopback endpoints and formats their results; it runs no dependency manager.",
)
def _web_success_code(base_url: str) -> ExecutePythonTurn:
    return execute_python_turn(
        "Executing the requested step.",
        f"""page = web.request(
    "GET",
    {base_url + "/data.txt"!r},
)
response_handle = web.request(
    "GET",
    {base_url + "/api"!r},
    params={{"q": "sandbox"}},
)
download = web.download(
    {base_url + "/file.txt"!r},
    filename="fixture.txt",
)""",
    )


def _web_success_collect_code() -> ExecutePythonTurn:
    return execute_python_turn(
        "Reading the web handles the previous step started.",
        """fetched = await page
response = await response_handle
download_path = await download
with open(download_path, "r", encoding="utf-8") as stream:
    downloaded = stream.read()
download_state = await download.state()
state_after_completion = await download.state()
try:
    second_download_path = await download
    reuse_after_completion = {
        "rejected": False,
        "path": str(second_download_path),
    }
except BaseException as exc:
    reuse_after_completion = {
        "rejected": True,
        "type": type(exc).__name__,
        "message": str(exc)[:200],
    }
try:
    await web.request("GET", "http://169.254.169.254/no-dispatch")
    invalid_url = {"rejected": False}
except BaseException as exc:
    invalid_url = {
        "rejected": True,
        "type": type(exc).__name__,
        "message": str(exc)[:200],
    }
report = {
    "fetched": fetched["text"],
    "request_status": response["status_code"],
    "request_value": response["json"]["value"],
    "request_ok": response["ok"],
    "request_url": response["url"],
    "response_keys": sorted(str(key) for key in response),
    "download_path": str(download_path),
    "downloaded": downloaded,
    "download_state": download_state,
    "state_after_completion": state_after_completion,
    "reuse_after_completion": reuse_after_completion,
    "invalid_url": invalid_url,
}
"""
        + written_report_return(),
    )


# The link-local metadata service: the one address class a Task can neither
# reach nor be granted, because reachability to a credential oracle is not an
# authorization a model can express. `127.0.0.1` no longer stands for a private
# Host address here — inside a Task it names the Task's own environment.
#
# The block binds `accepted` only if the guarded request went through, and the
# correction Step below reads whether that name exists. Before the return-block
# rule this file inferred the same fact from the turn count: a reached endpoint
# would have returned `{"accepted": True}` and finished the Run in one turn.
# A block that returns can no longer act, so the acceptance marker is a binding
# the next Step observes instead of a value this one returns.
_UNADDRESSABLE_URL_CODE = execute_python_turn(
    "Executing the requested step.",
    """await web.request("GET", "http://169.254.169.254/latest/meta-data/")
accepted = True""",
)


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The dynamic inputs are loopback endpoints and request data in the fixed request-start probe, not executable or package selections.",
)
def _data_wins_start_code(base_url: str) -> ExecutePythonTurn:
    return execute_python_turn(
        "Starting a request with both data and json.",
        f"""handle = web.request(
    "POST",
    {base_url + "/echo"!r},
    json={{"a": 1}},
    data="body",
)""",
    )


_DATA_WINS_GET_CODE = execute_python_turn(
    "Reading the data-wins snapshot.",
    """response = await handle
report = {
    "kind": response["kind"],
    "echo": response["json"],
    "ok": response["ok"],
}
"""
    + written_report_return(),
)

_UNADDRESSABLE_URL_CORRECTION_CODE = execute_python_turn(
    "Correcting the refused request.",
    """try:
    guard_held = not accepted
except NameError:
    guard_held = True
corrected = {"corrected": "unaddressable_url", "guard_held": guard_held}
"""
    + written_report_return("corrected"),
)

_UNCONFIGURED_SEARCH_START_CODE = execute_python_turn(
    "Starting the requested search.",
    """search_handle = web.search("Perdura event driven runtime", num_results=3)
await search_handle""",
)

_UNCONFIGURED_SEARCH_CODE = execute_python_turn(
    "Reading the search the previous step started.",
    """try:
    await search_handle
    search = {"rejected": False}
except BaseException as exc:
    search = {
        "rejected": True,
        "type": type(exc).__name__,
        "message": str(exc)[:400],
    }
report = {"search": search}
"""
    + written_report_return(),
)

_API_KEY_SEARCH_CODE = execute_python_turn(
    "Executing the requested step.",
    """search_handle = web.search("Perdura server-side search", num_results=1)
results = await search_handle
report = {"results": results}
"""
    + written_report_return(),
)


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Only the scripted loopback server origin is inserted into this denied-request observation program.",
)
def _network_deny_probe_code(base_url: str) -> ExecutePythonTurn:
    return execute_python_turn(
        "Executing the requested step.",
        f"""try:
    handle = web.request("GET", {base_url + "/data.txt"!r})
    await handle
    result = {{"reached": True}}
except BaseException as exc:
    # `type(exc).__name__` alone is the generic OperationFailed every
    # syscall failure raises; `error.code` is the specific taxonomy the
    # Agent boundary itself documents (see handle_ready_guide's own
    # "inspect ... failure.error.code" text), and it is what actually
    # distinguishes a policy refusal from an unrelated fetch failure.
    result = {{
        "reached": False,
        "refusal": type(exc).__name__,
        "refusal_code": str(getattr(getattr(exc, "error", None), "code", None)),
    }}
"""
        + written_report_return("result"),
    )


class _LocalHttpFixture:
    """Local origin that negotiates gzip exactly as public HTTP APIs do.

    It binds the unspecified address rather than loopback, because a Task reads
    every loopback spelling as its own network environment: an endpoint the Web
    tool must hold a Network permission for cannot be one of them.
    """

    # Not the Task's own network environment — the unspecified address reaching
    # this host is a kernel behavior, not a property of the address.
    ORIGIN_HOST = "0.0.0.0"

    def __init__(self) -> None:
        self.request_count = 0
        self.compressed_response_count = 0
        outer = self

        class _Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                outer.request_count += 1
                parsed = urllib.parse.urlsplit(self.path)
                if parsed.path == "/data.txt":
                    self._respond(
                        (
                            b"<html><head><title>Fixture Page</title></head><body><main>"
                            b"<h1>Fetch Fixture</h1><p>Local HTTP fixture body for the "
                            b"public web lifecycle behavior test.</p><p>This additional "
                            b"content makes the page structurally meaningful.</p>"
                            b"</main></body></html>"
                        ),
                        "text/html; charset=utf-8",
                    )
                    return
                if parsed.path == "/api":
                    self._respond(
                        json.dumps({"value": "request fixture"}).encode("utf-8"),
                        "application/json",
                    )
                    return
                if parsed.path == "/file.txt":
                    self._respond(
                        b"download fixture\n",
                        "text/plain; charset=utf-8",
                    )
                    return
                self.send_error(404, f"unhandled fixture path: {parsed.path}")

            def do_POST(self) -> None:
                outer.request_count += 1
                parsed = urllib.parse.urlsplit(self.path)
                if parsed.path == "/echo":
                    length = int(self.headers.get("Content-Length", "0"))
                    raw = self.rfile.read(length)
                    try:
                        body = json.loads(raw.decode("utf-8"))
                    except ValueError:
                        body = {"raw": raw.decode("utf-8", errors="replace")}
                    self._respond(
                        json.dumps({"echo": body}).encode("utf-8"),
                        "application/json",
                    )
                    return
                self.send_error(404, f"unhandled fixture path: {parsed.path}")

            def _respond(self, body: bytes, content_type: str) -> None:
                accepted = self.headers.get("Accept-Encoding", "")
                compress = "gzip" in accepted
                payload = gzip.compress(body) if compress else body
                if compress:
                    outer.compressed_response_count += 1
                self.send_response(200)
                self.send_header("Content-Type", content_type)
                if compress:
                    self.send_header("Content-Encoding", "gzip")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, format: str, *args: object) -> None:
                del format, args

        self._server = ThreadingHTTPServer((self.ORIGIN_HOST, 0), _Handler)
        self.port = int(self._server.server_address[1])
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def __enter__(self) -> _LocalHttpFixture:
        self._thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        del exc
        self._server.shutdown()
        self._server.server_close()


async def _settled_context(host: LaneHost, context_id: str) -> ContextState:
    return await wait_for_context_state(
        host_server_state(host.app),
        context_id=context_id,
        predicate=lambda state: run_outcome(state).status
        is not RunOutcomeStatus.PENDING,
        what="the settled Context",
    )


def _approval_cards(state: ContextState) -> list[object]:
    return [
        message
        for message in state.communication.all_messages()
        if message.content.kind.value == "interaction_request"
        and message.content.request.intent.value == "approval"
    ]


async def _run(
    client: Client,
    task: str,
    model_id: str = SCRIPTED_MODEL_ID,
):
    created = await client.contexts.create(
        ContextCreateRequest(
            instructions=task,
            spec=ContextCreateSpec(
                model_id=model_id,
                mcp_servers=(),
            ),
        ),
        idempotency_key=IdempotencyKey(f"run:{task}"),
    )
    assert isinstance(created, Success), created
    result = await wait_for_context_completion(
        client, SdkContextId(created.unwrap().context_id)
    )
    assert isinstance(result, Success)
    return result.unwrap()


@pytest.mark.asyncio(loop_scope="session")
async def test_public_web_lifecycle_and_input_guards(
    host: LaneHost,
    lane_inference: QueuedInferenceServer,
) -> None:
    with _LocalHttpFixture() as http_fixture:
        inference = lane_inference.load(
            (
                _web_success_code(
                    f"http://{_LocalHttpFixture.ORIGIN_HOST}:{http_fixture.port}"
                ),
                _web_success_collect_code(),
                _UNADDRESSABLE_URL_CODE,
                _UNADDRESSABLE_URL_CORRECTION_CODE,
                _data_wins_start_code(
                    f"http://{_LocalHttpFixture.ORIGIN_HOST}:{http_fixture.port}"
                ),
                _DATA_WINS_GET_CODE,
                _UNCONFIGURED_SEARCH_START_CODE,
                _UNCONFIGURED_SEARCH_CODE,
            )
        )

        success = await _run(
            host.sdk,
            "exercise the public web lifecycle",
        )
        unaddressable_url = await _run(
            host.sdk,
            "reject an unaddressable web URL",
        )
        data_wins = await _run(
            host.sdk,
            "data wins when json is also passed",
        )
        # Configured search uses the fixed Host transport; this scripted model
        # still has no search backend.
        unconfigured_search = await _run(
            host.sdk,
            "surface a public web search no backend answers as a recoverable failure",
        )

        assert success.status is RunOutcomeStatus.RETURNED, success.error
        success_output = await host.read(
            read_written_json_object,
            ContextId(success.context_id),
            context="public web lifecycle",
        )
        assert "Fetch Fixture" in str(success_output["fetched"])
        assert success_output["request_status"] == 200
        assert success_output["request_value"] == "request fixture"
        assert success_output["request_ok"] is True
        assert "/api" in str(success_output["request_url"])
        assert success_output["response_keys"] == [
            "body",
            "content_path",
            "content_type",
            "cookies",
            "elapsed",
            "encoding",
            "headers",
            "history",
            "json",
            "kind",
            "markdown",
            "ok",
            "reason",
            "size_bytes",
            "status_code",
            "text",
            "title",
            "url",
        ]
        # 2698a21cf made every Agent-facing file API return an absolute
        # capability path instead of a me.taskdir-relative one; the Task's
        # own private root varies per run, so only the location-independent
        # suffix is checked, not the whole path.
        download_path = Path(str(success_output["download_path"]))
        assert download_path.is_absolute()
        assert str(download_path).endswith("downloads/fixture.txt")
        assert download_path.is_file()
        assert download_path.read_text(encoding="utf-8") == "download fixture\n"
        assert success_output["downloaded"] == "download fixture\n"
        download_state = success_output["download_state"]
        assert isinstance(download_state, dict)
        # A Handle's state also states its Operation's outcome, how long it
        # ran, its deadline and whether the Context read its result.
        assert {
            key: value
            for key, value in download_state.items()
            if key not in {"elapsed_seconds", "deadline_seconds"}
        } == {
            "reference": "present",
            "url": f"http://{_LocalHttpFixture.ORIGIN_HOST}:{http_fixture.port}/file.txt",
            "outcome": "succeeded",
            "read": True,
        }
        assert isinstance(download_state["elapsed_seconds"], int | float)
        assert download_state["deadline_seconds"] is None or isinstance(
            download_state["deadline_seconds"], int | float
        )
        after_completion = success_output["state_after_completion"]
        assert isinstance(after_completion, dict)
        assert {
            key: value
            for key, value in after_completion.items()
            if key != "elapsed_seconds"
        } == {
            key: value
            for key, value in download_state.items()
            if key != "elapsed_seconds"
        }
        reuse = success_output["reuse_after_completion"]
        assert isinstance(reuse, dict)
        assert reuse["rejected"] is False
        assert reuse["path"] == str(download_path)
        invalid_url = success_output["invalid_url"]
        assert isinstance(invalid_url, dict)
        assert invalid_url["rejected"] is True
        assert http_fixture.compressed_response_count >= 3, (
            "the page request, the json request, and the download must each traverse "
            "a gzip-encoded response; "
            f"compressed={http_fixture.compressed_response_count}"
        )
        assert unaddressable_url.status is RunOutcomeStatus.RETURNED
        # `guard_held` is what pins the refusal itself: the probe Step binds
        # `accepted` only when the link-local address was reached, and the
        # correcting Step reports whether that name exists.
        assert await host.read(
            read_written_json_object,
            ContextId(unaddressable_url.context_id),
            context="unaddressable url",
        ) == {
            "corrected": "unaddressable_url",
            "guard_held": True,
        }
        # The refusal is structural: the request failed before any endpoint
        # object could be offered, so the Context holds no approval card.
        unaddressable_state = await host.on_loop(
            _settled_context, host, unaddressable_url.context_id
        )
        assert [
            operation.outcome.value
            for operation in unaddressable_state.operations.operations
            if str(operation.request.name) == "web.request_start"
        ] == ["failed"]
        assert _approval_cards(unaddressable_state) == []
        assert data_wins.status is RunOutcomeStatus.RETURNED
        assert await host.read(
            read_written_json_object,
            ContextId(data_wins.context_id),
            context="data wins",
        ) == {
            "kind": "json",
            "echo": {"echo": {"raw": "body"}},
            "ok": True,
        }
        assert unconfigured_search.status is RunOutcomeStatus.RETURNED
        search_output = await host.read(
            read_written_json_object,
            ContextId(unconfigured_search.context_id),
            context="unconfigured search",
        )
        search = search_output["search"]
        assert isinstance(search, dict)
        assert search["rejected"] is True
        # An unconfigured search never reached a provider, so the Agent is told
        # the effect did not apply rather than that it might have.
        assert search["type"] == "OperationFailed"
        # Eight scripted turns for four inferences: success starts handles then
        # reads them; the unaddressable guard spends a second turn correcting;
        # data-wins starts then reads; search starts then reads its failure.
        # Each inference then reads its written report once more.
        assert inference.request_count == 12
        assert http_fixture.request_count > 0


@pytest.mark.asyncio(loop_scope="session")
async def test_network_off_never_refuses_before_the_endpoint_is_reached(
    host: LaneHost,
    lane_inference: QueuedInferenceServer,
) -> None:
    """Turning network off makes the real request a refused sandbox leaving."""
    changed = await host.http.patch(
        "/ui-api/v1/settings/instance",
        json={"execution": {"network": False, "approval": "never"}},
        headers={"Idempotency-Key": "web-network-off"},
    )
    assert changed.status_code == 200, changed.text
    try:
        with _LocalHttpFixture() as http_fixture:
            base_url = f"http://{_LocalHttpFixture.ORIGIN_HOST}:{http_fixture.port}"
            lane_inference.load((_network_deny_probe_code(base_url),))
            result = await _run(host.sdk, "refuse the network leaving")
            assert result.status is RunOutcomeStatus.RETURNED, result.error
            assert await host.read(
                read_written_json_object,
                ContextId(result.context_id),
                context="network disabled",
            ) == {
                "reached": False,
                "refusal": "OperationFailed",
                "refusal_code": "object_permission_denied",
            }
            assert http_fixture.request_count == 0
    finally:
        restored = await host.http.patch(
            "/ui-api/v1/settings/instance",
            json={"execution": {"network": True, "approval": "on-request"}},
            headers={"Idempotency-Key": "web-network-restore"},
        )
        assert restored.status_code == 200, restored.text


@pytest.mark.asyncio(loop_scope="session")
async def test_enabled_network_admits_an_arbitrary_web_request_without_endpoint_rules(
    host: LaneHost,
    lane_inference: QueuedInferenceServer,
) -> None:
    with _LocalHttpFixture() as http_fixture:
        base_url = f"http://{_LocalHttpFixture.ORIGIN_HOST}:{http_fixture.port}"
        lane_inference.load((_network_deny_probe_code(base_url),))
        result = await _run(host.sdk, "reach the enabled network")
        assert result.status is RunOutcomeStatus.RETURNED, result.error
        assert await host.read(
            read_written_json_object,
            ContextId(result.context_id),
            context="enabled network",
        ) == {"reached": True}
        assert http_fixture.request_count == 1


@pytest.mark.asyncio(loop_scope="session")
async def test_public_web_search_uses_api_key_responses_capability(
    host: LaneHost,
    lane_inference: QueuedInferenceServer,
) -> None:
    inference = lane_inference.load((_API_KEY_SEARCH_CODE,))
    result = await _run(
        host.sdk,
        "use API-key Responses server-side web search",
        model_id=LANE_RESPONSES_MODEL_ID,
    )

    assert result.status is RunOutcomeStatus.RETURNED, result.error
    assert await host.read(
        read_written_json_object, ContextId(result.context_id), context="api-key search"
    ) == {
        "results": {
            "results": [
                {
                    "rank": 1,
                    "title": "Fixture Search",
                    "url": "https://search.example/result",
                    "snippet": None,
                }
            ],
            "query": "Perdura server-side search",
        }
    }
    assert inference.search_request_count == 1
    assert inference.search_authorizations == ["Bearer local-test-key"]
    assert inference.search_requests[0]["model"] == "gpt-5.4"
    assert inference.search_requests[0]["tools"] == [{"type": "web_search"}]
    # The program's request and the one that reads its written report.
    assert inference.request_count == 2


pytestmark = pytest.mark.contract_family("runtime.web")
