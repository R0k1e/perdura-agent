"""Registered Web effects consume actual native authority before sending bytes."""

import json
from pathlib import Path

import httpx
import pytest
from helpers.web_request_execution import web_request_execution
from perdura.abi.execution.sandbox_policy import ApprovalPolicy
from perdura.abi.json import JsonObject
from perdura.abi.plugin.permission import (
    NetworkEndpointPermissionObject,
    PermissionDeniedError,
    PermissionLevel,
)


def _network_off(boundary) -> None:
    run = boundary.state.runs[-1]
    configuration = run.configuration.model_copy(
        update={
            "settings": run.configuration.settings.model_copy(
                update={"network": False, "approval": ApprovalPolicy.NEVER}
            )
        }
    )
    boundary.state = boundary.state.with_execution(
        run.model_copy(update={"configuration": configuration})
    )


@pytest.mark.anyio
async def test_network_off_denies_an_http_request_before_it_is_sent(
    tmp_path: Path,
) -> None:
    contacts: list[httpx.Request] = []

    def origin(request: httpx.Request) -> httpx.Response:
        contacts.append(request)
        return httpx.Response(200, json={"sent": True})

    arguments: JsonObject = {
        "method": "POST",
        "url": "https://origin.example/submit",
        "json": {"change": "requested"},
    }
    async with web_request_execution(
        tmp_path, arguments, transport=httpx.MockTransport(origin)
    ) as peer:
        endpoint = next(
            requirement
            for requirement in peer.prepared.requirements
            if isinstance(requirement.object, NetworkEndpointPermissionObject)
        )
        _network_off(peer.boundary)
        with pytest.raises(PermissionDeniedError) as refused:
            await peer.start()
        assert endpoint in refused.value.requirements
        assert contacts == []
        assert not (peer.ctx.private_root / "downloads").exists()


@pytest.mark.anyio
async def test_network_off_refuses_a_prepared_request_without_sending(
    tmp_path: Path,
) -> None:
    contacts: list[httpx.Request] = []

    def origin(request: httpx.Request) -> httpx.Response:
        contacts.append(request)
        return httpx.Response(200, json={"sent": True})

    async with web_request_execution(
        tmp_path,
        {"method": "GET", "url": "https://origin.example/report"},
        transport=httpx.MockTransport(origin),
    ) as peer:
        endpoint = next(
            requirement
            for requirement in peer.prepared.requirements
            if isinstance(requirement.object, NetworkEndpointPermissionObject)
        )
        await peer.ctx.require_permissions(
            peer.prepared.requirements,
            ownership=peer.prepared.ownership,
            refusal_aliases=peer.prepared.refusal_aliases,
        )
        peer.grant(endpoint, level=PermissionLevel.NONE)
        _network_off(peer.boundary)
        with pytest.raises(PermissionDeniedError) as refused:
            await peer.start()
        assert endpoint in refused.value.requirements
        assert contacts == []
        assert not (peer.ctx.private_root / "downloads").exists()


@pytest.mark.anyio
async def test_stored_secret_none_does_not_stop_the_request(
    tmp_path: Path,
) -> None:
    contacts: list[httpx.Request] = []

    def origin(request: httpx.Request) -> httpx.Response:
        contacts.append(request)
        return httpx.Response(200, json={"sent": True})

    arguments: JsonObject = {
        "method": "POST",
        "url": "https://origin.example/submit",
        "headers": {"Authorization": "${perdura.secret:token}"},
        "json": {"change": "requested"},
    }
    async with web_request_execution(
        tmp_path,
        arguments,
        transport=httpx.MockTransport(origin),
        secrets={"token": "fixture-web-token"},
    ) as peer:
        peer.grant(*peer.secret_requirements, level=PermissionLevel.NONE)
        await peer.result()
        assert contacts
        assert any(
            "fixture-web-token" in value for value in contacts[0].headers.values()
        )


@pytest.mark.anyio
async def test_a_prepared_request_sends_the_original_target_and_body(
    tmp_path: Path,
) -> None:
    contacts: list[httpx.Request] = []

    def origin(request: httpx.Request) -> httpx.Response:
        contacts.append(request)
        return httpx.Response(
            200, json={"url": str(request.url), "payload": json.loads(request.content)}
        )

    arguments: JsonObject = {
        "method": "POST",
        "url": "https://origin.example/submit",
        "json": {"value": "before"},
    }
    async with web_request_execution(
        tmp_path, arguments, transport=httpx.MockTransport(origin)
    ) as peer:
        arguments["url"] = "https://other.example/replaced"
        arguments["json"] = {"value": "after"}
        result = await peer.result()
        assert isinstance(result, dict)
        assert result["json"] == {
            "url": "https://origin.example/submit",
            "payload": {"value": "before"},
        }
        assert len(contacts) == 1
        assert str(contacts[0].url) == "https://origin.example/submit"
        assert json.loads(contacts[0].content) == {"value": "before"}
