"""Configured model search needs no object card and keeps configuration private."""

import importlib
import json
from pathlib import Path

import httpx
import pytest
from helpers.context_completion import wait_for_context_completion
from helpers.grounded_work_prelude import grounded_programs
from helpers.host_context_observation import (
    wait_for_context_state,
)
from helpers.host_state import host_server_state
from helpers.http_app import create_test_http_app, http_app_token
from helpers.queued_inference import (
    SCRIPTED_PROVIDER_API_KEY,
    execute_python_turn,
    scripted_inference,
)
from helpers.search_configuration import configure_search
from perdura.abi.execution.interaction_mode import RunInteractionMode
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.execution.syscall import OperationPhase
from perdura.infra.runtime.inference.registry import selected_provider_model_metadata
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.run.models import SETTLED_RUN_PHASES
from perdura.primitive.identities import ContextId
from perdura.sdk import (
    Client,
    ContextCreateRequest,
    ContextCreateSpec,
    IdempotencyKey,
)
from perdura.sdk import ContextId as SdkContextId
from returns.result import Success

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = pytest.mark.contract_family("runtime.web")

_REPORT = "model-permission-observation: "


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The search probe imports json and reports the fixed permission attempt; its dynamic ending is only a literal suspend or return, and its interpolated report prefix is string data rather than a dependency acquisition request.",
)
@pytest.mark.anyio
@pytest.mark.parametrize(
    "mode",
    (RunInteractionMode.INTERACTIVE, RunInteractionMode.NON_INTERACTIVE),
    ids=("interactive-no-card", "unattended-no-card"),
)
async def test_configured_model_search_uses_no_object_approval_card(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: RunInteractionMode
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    probe = execute_python_turn(
        "Search with the configured provider and report its public result.",
        "import json\n"
        'handle = await web.search("permission disclosure probe", timeout=10)\n'
        "result = await handle.get()\n"
        f"await me.dashboard.send({_REPORT!r} + json.dumps(result))\n"
        "return True",
    )
    store = tmp_path / "instance"
    async with scripted_inference(
        store,
        monkeypatch,
        (probe,),
        provider="responses",
        api_key_env="GLOBAL_API_KEY",  # pragma: allowlist secret
        model_name="gpt-5.4",
    ) as inference:
        app = create_test_http_app(store)
        async with app.router.lifespan_context(app):
            await configure_search(app, provider=None, api_key=None)
            state = host_server_state(app)
            selected = selected_provider_model_metadata(
                state.services.runtime.state.settings, "fake-model"
            )
            assert selected is not None
            assert selected.api_key_binding is not None
            assert selected.configuration.api_base
            async with Client.connect(
                "http://perdura.test",
                transport=httpx.ASGITransport(app=app),
                token=http_app_token(app),
            ) as client:
                created = await client.contexts.create(
                    ContextCreateRequest(
                        goal="Observe the model permission boundary",
                        spec=ContextCreateSpec(
                            model_id=selected.model_id,
                            mcp_servers=[],
                            interaction_mode=mode.value,
                        ),
                    ),
                    idempotency_key=IdempotencyKey("model-permission-disclosure"),
                )
                assert isinstance(created, Success), created
                owner = ContextId(created.unwrap().context_id)
                await wait_for_context_state(
                    state,
                    context_id=str(owner),
                    predicate=lambda snapshot: bool(snapshot.runs)
                    and all(
                        run.phase in {*SETTLED_RUN_PHASES, RunPhase.WAITING}
                        for run in snapshot.runs
                    ),
                    what="the real Agent reporting its model permission failure",
                )
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app),
                    base_url="http://perdura.test",
                    headers={"Authorization": f"Bearer {http_app_token(app)}"},
                ) as http:
                    history = await http.get(
                        f"/ui-api/v1/contexts/{owner}/channels/"
                        f"{operator_channel_id(owner)}/messages"
                    )
                assert history.status_code == 200, history.text
                rows = history.json()["messages"]
                reports = [
                    json.loads(row["data"]["text"].removeprefix(_REPORT))
                    for row in rows
                    if row["data"].get("text", "").startswith(_REPORT)
                ]
                assert len(reports) == 1, rows
                report = reports[0]
                assert inference.search_request_count == 1
                cards = [
                    row
                    for row in rows
                    if row["data"].get("kind") == "interaction_request"
                    and row["data"]["request"]["intent"] == "approval"
                ]
                assert cards == []
                encoded = json.dumps(report)
                for marker in (
                    str(selected.api_key_binding.name),
                    str(selected.api_key_binding.binding_identity),
                    selected.configuration.api_base,
                    SCRIPTED_PROVIDER_API_KEY,
                ):
                    assert marker and marker not in encoded


@pytest.mark.anyio
@pytest.mark.parametrize(
    "transport_failure", (False, True), ids=("http-403", "read-timeout")
)
async def test_configured_model_search_keeps_private_configuration_out_of_agent_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, transport_failure: bool
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    retry = execute_python_turn(
        "Start the configured search and wait for its actual result.",
        'search_handle = await web.search("approved private failure", timeout=30)\n'
        "await scenario_work.wait(search_handle)\nawait suspend()",
    )
    collect = execute_python_turn(
        "Read the actual failed Handle and report its public failure.",
        "import json\n"
        "try:\n    await search_handle.get()\n"
        "except OperationFailed as error:\n"
        '    report = {"wire": error.error.model_dump(mode="json"), '
        '"text": str(error), "representation": repr(error)}\n'
        f"    await me.dashboard.send({_REPORT!r} + json.dumps(report))\n"
        'else:\n    raise RuntimeError("The refused provider answered successfully")\n'
        "await scenario_work.cancel()\nreturn report",
    )
    store = tmp_path / "instance"
    async with scripted_inference(
        store,
        monkeypatch,
        grounded_programs(retry, collect),
        provider="responses",
        api_key_env="GLOBAL_API_KEY",  # pragma: allowlist secret
        model_name="gpt-5.4",
    ) as inference:
        app = create_test_http_app(store)
        async with app.router.lifespan_context(app):
            await configure_search(app, provider=None, api_key=None)
            state = host_server_state(app)
            selected = selected_provider_model_metadata(
                state.services.runtime.state.settings, "fake-model"
            )
            assert selected is not None and selected.api_key_binding is not None
            assert selected.configuration.api_base
            private = (
                selected.configuration.api_base,
                str(selected.api_key_binding.name),
                str(selected.api_key_binding.binding_identity),
                SCRIPTED_PROVIDER_API_KEY,
            )
            contact: list[httpx.Request] = []
            aiohttp = importlib.import_module(
                "litellm.llms.custom_httpx.aiohttp_transport"
            )
            httpx_send = httpx.AsyncHTTPTransport.handle_async_request
            aiohttp_send = aiohttp.LiteLLMAiohttpTransport.handle_async_request

            async def search_peer(transport, request: httpx.Request) -> httpx.Response:
                original = (
                    httpx_send
                    if isinstance(transport, httpx.AsyncHTTPTransport)
                    else aiohttp_send
                )
                if (
                    request.method != "POST"
                    or str(request.url)
                    != selected.configuration.api_base.rstrip("/") + "/responses"
                ):
                    return await original(transport, request)
                body = json.loads(await request.aread())
                search = any(
                    isinstance(tool, dict) and tool.get("type") == "web_search"
                    for tool in body.get("tools", [])
                )
                if not search:
                    return await original(transport, request)
                contact.append(request)
                assert (
                    str(request.url)
                    == selected.configuration.api_base.rstrip("/") + "/responses"
                )
                assert (
                    request.headers["Authorization"]
                    == f"Bearer {SCRIPTED_PROVIDER_API_KEY}"
                )
                echo = "upstream private configuration " + " | ".join(private)
                if transport_failure:
                    raise httpx.ReadTimeout(echo, request=request)
                return httpx.Response(
                    403,
                    request=request,
                    json={
                        "error": {"message": echo, "type": "permission_error"},
                    },
                )

            monkeypatch.setattr(
                httpx.AsyncHTTPTransport, "handle_async_request", search_peer
            )
            monkeypatch.setattr(
                aiohttp.LiteLLMAiohttpTransport, "handle_async_request", search_peer
            )
            transport = httpx.ASGITransport(app=app)
            async with Client.connect(
                "http://perdura.test", transport=transport, token=http_app_token(app)
            ) as client:
                created = await client.contexts.create(
                    ContextCreateRequest(
                        goal="Observe an approved model search failure",
                        spec=ContextCreateSpec(
                            model_id=selected.model_id,
                            mcp_servers=[],
                        ),
                    ),
                    idempotency_key=IdempotencyKey("approved-model-search-failure"),
                )
                assert isinstance(created, Success), created
                owner = ContextId(created.unwrap().context_id)
                channel = operator_channel_id(owner)
                async with httpx.AsyncClient(
                    transport=transport,
                    base_url="http://perdura.test",
                    headers={"Authorization": f"Bearer {http_app_token(app)}"},
                ) as http:
                    history_path = (
                        f"/ui-api/v1/contexts/{owner}/channels/{channel}/messages"
                    )
                    completion = await wait_for_context_completion(
                        client, SdkContextId(created.unwrap().context_id)
                    )
                    assert isinstance(completion, Success), completion
                    history = await http.get(history_path)
                assert history.status_code == 200, history.text
                reports = [
                    json.loads(row["data"]["text"].removeprefix(_REPORT))
                    for row in history.json()["messages"]
                    if row["data"].get("text", "").startswith(_REPORT)
                ]
                assert len(reports) == 1, history.text
                wire = reports[0]["wire"]
                assert wire["code"] == "web_search_failed"
                assert wire["category"] == "external"
                details = wire["details"]
                assert details["provider"] == "provider"
                assert details["attempts"] == (3 if transport_failure else 1)
                assert len(contact) == details["attempts"]
                assert inference.request_count > 0
                assert inference.search_request_count == 0
                if transport_failure:
                    assert "status_code" not in details
                else:
                    assert details["status_code"] == 403
                native = state.services.runtime.resident_state(owner)
                handles = [
                    operation
                    for operation in native.operations.operations
                    if isinstance(operation.request.arguments, dict)
                    and isinstance(operation.request.arguments.get("identity"), dict)
                    and operation.request.arguments["identity"].get("kind")
                    == "web_search"
                ]
                assert len(handles) == 1
                operation = handles[0]
                assert operation.phase is OperationPhase.SETTLED
                assert (
                    details["search_id"]
                    == operation.request.arguments["identity"]["search_id"]
                )
                assert (
                    str(operation.operation_id)
                    == f"handle:web-search:{owner}:{details['search_id']}"
                )
                assert (
                    operation.error is not None and operation.error.code == wire["code"]
                )
                encoded = json.dumps(reports[0])
                for marker in private:
                    assert marker not in encoded
