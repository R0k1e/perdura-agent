"""An Instance Plugin configuration is the default a Context resolves from."""

from __future__ import annotations

from pathlib import Path

import pytest
from helpers.context_completion import (
    wait_for_store_completion,
)
from helpers.conversation_runs import (
    converse,
    permitted_workspace_context,
    run_steps,
)
from helpers.http_sdk_lane_app import LaneHost, open_lane_host
from helpers.mcp_fixture import running_unauthorized_http_server
from helpers.queued_inference import (
    execute_python_turn,
    return_expression,
    scripted_inference,
)
from perdura.infra.persistence.security.secrets.operation_backend import (
    SecretOperationBackend,
)
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import ContextId
from perdura.sdk import ContextCreateRequest, ContextCreateSpec
from perdura.sdk import ContextId as SDKContextId
from returns.result import Success

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("public.api")]

_PLUGIN = "tool-mcp"
_SHARED = "shared"
_OWN_URL = "http://127.0.0.1:10/mcp"
_OPEN_CONTEXT = execute_python_turn(
    "Open a Context with a complete server set.",
    return_expression('{"opened": True}'),
)


def _server(name: str, url: str) -> dict[str, object]:
    return {"name": name, "transport": "streamable-http", "url": url}


async def _open_workspace(host: LaneHost, key: str) -> ContextId:
    """A workspace states no server set, as the Dashboard and an Agent create it."""

    created = await host.http.post(
        "/ui-api/v1/contexts",
        json={"name": key},
        headers={"X-Request-ID": key, "Idempotency-Key": key},
    )
    assert created.status_code == 200, created.text
    return ContextId(str(created.json()["context_id"]))


async def _open_exact_context(host: LaneHost, key: str) -> ContextId:
    created = await host.sdk.contexts.create(
        ContextCreateRequest(
            instructions="Open a Context with a complete server set.",
            spec=ContextCreateSpec(model_id="fake-model", mcp_servers=()),
        ),
        idempotency_key=IdempotencyKey(key),
    )
    assert isinstance(created, Success), created
    context_id = str(created.unwrap().context_id)
    completed = await wait_for_store_completion(
        host.store_root, SDKContextId(context_id)
    )
    assert isinstance(completed, Success), completed
    return ContextId(context_id)


async def _configure_instance(
    host: LaneHost,
    server: dict[str, object] | None = None,
) -> None:
    catalog = await host.http.get("/ui-api/v1/plugins/catalog")
    assert catalog.status_code == 200, catalog.text
    package = next(
        item for item in catalog.json()["packages"] if item["name"] == _PLUGIN
    )
    written = await host.http.post(
        f"/ui-api/v1/plugins/{_PLUGIN}/{package['versions'][0]['version']}/config",
        json={
            "values": {
                "servers": [server or _server(_SHARED, "http://127.0.0.1:9/mcp")]
            }
        },
        headers={"Idempotency-Key": "instance-mcp-default"},
    )
    assert written.status_code == 200, written.text


async def _context_config(host: LaneHost, context_id: ContextId) -> dict[str, object]:
    response = await host.http.get(
        f"/ui-api/v1/contexts/{context_id}/plugins/{_PLUGIN}/config"
    )
    assert response.status_code == 200, response.text
    return response.json()


def _names(view: dict[str, object]) -> list[str]:
    config = view["config"]
    assert isinstance(config, dict)
    return [str(server["name"]) for server in config["values"]["servers"]]


async def _patch(
    host: LaneHost,
    context_id: ContextId,
    key: str,
    *,
    servers: list[dict[str, object]],
    removals: list[dict[str, str]],
) -> dict[str, object]:
    current = await _context_config(host, context_id)
    response = await host.http.patch(
        f"/ui-api/v1/contexts/{context_id}/plugins/{_PLUGIN}/config",
        json={
            "expected_revision": current["revision"],
            "values": {"servers": servers},
            "removals": removals,
        },
        headers={"X-Request-ID": key, "Idempotency-Key": key},
    )
    assert response.status_code == 200, response.text
    return response.json()


async def test_an_instance_server_reaches_contexts_until_a_context_says_otherwise(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store_root = tmp_path / "instance"
    # Its own Host: an Instance configuration is what every Context here reads.
    async with scripted_inference(store_root, monkeypatch, (_OPEN_CONTEXT,)):
        async with open_lane_host(store_root) as host:
            existing = await _open_workspace(host, "instance-default-existing")
            assert _names(await _context_config(host, existing)) == []

            await _configure_instance(host)

            # One that existed before the operator configured it, and a later one.
            view = await _context_config(host, existing)
            assert _names(view) == [_SHARED]
            assert view["config"]["local_values"] == {}
            assert [
                (source["entry_key"], source["owner_kind"], source["context_origin"])
                for source in view["config"]["inherited_sources"]
                if source["field_name"] == "servers"
            ] == [(_SHARED, "instance", None)]
            fresh = await _open_workspace(host, "instance-default-fresh")
            assert _names(await _context_config(host, fresh)) == [_SHARED]

            # A Context's entry of the same name wins over the default.
            replaced = await _patch(
                host,
                fresh,
                "instance-default-replace",
                servers=[_server(_SHARED, _OWN_URL)],
                removals=[],
            )
            assert [
                server["url"] for server in replaced["config"]["values"]["servers"]
            ] == [_OWN_URL]

            # A Context's removal wins over the default, and only for that Context.
            removed = await _patch(
                host,
                existing,
                "instance-default-remove",
                servers=[],
                removals=[{"field_name": "servers", "entry_key": _SHARED}],
            )
            assert _names(removed) == []
            other = await _open_workspace(host, "instance-default-other")
            assert _names(await _context_config(host, other)) == [_SHARED]

            # An explicit server set stays the complete set.
            exact = await _open_exact_context(host, "instance-default-exact")
            assert _names(await _context_config(host, exact)) == []


async def test_an_instance_server_whose_secret_is_unbound_refuses_the_connect(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store_root = tmp_path / "instance"
    value_reads = []
    original_resolve = SecretOperationBackend.resolve

    def resolve(backend, binding, revision):
        if binding.name == "NOBODY_BOUND_THIS":
            value_reads.append(binding)
        return original_resolve(backend, binding, revision)

    monkeypatch.setattr(SecretOperationBackend, "resolve", resolve)
    responses = (
        execute_python_turn(
            "Connect to the shared server.",
            f"""
listed = await mcp.list()
status = [entry["status"] for entry in listed if entry["connect_id"] == {_SHARED!r}]
assert status == ["needs_authorization"], status
try:
    await mcp.connect({_SHARED!r})
except OperationFailure as failure:
    assert failure.error.code == "kernel_operation_refused", failure.error
    assert failure.error.details["exception_type"] == "SecretNotBoundError", failure.error
else:
    raise AssertionError("connected")
""",
        ),
        execute_python_turn("Finish.", return_expression()),
    )
    received: list[str | None] = []
    async with running_unauthorized_http_server(received) as url:
        async with scripted_inference(store_root, monkeypatch, responses):
            async with open_lane_host(store_root) as host:
                await _configure_instance(
                    host,
                    {
                        **_server(_SHARED, url),
                        "headers": {
                            "Authorization": {
                                "kind": "opaque_secret_ref",
                                "name": "NOBODY_BOUND_THIS",
                            }
                        },
                    },
                )
                workspace = await permitted_workspace_context(host)
                run_id = await converse(host, workspace, "Use the shared server.")
                steps = await run_steps(host, workspace, run_id)

    # The Agent's own code held the assertions; a failed one fails that Step.
    assert steps[0].error is None, steps[0]
    assert value_reads == []
    assert received == []
