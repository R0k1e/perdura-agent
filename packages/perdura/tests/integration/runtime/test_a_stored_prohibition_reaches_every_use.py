"""A stored rule of level ``none`` forbids every use of what it names.

A real Host holds one workspace with a secret of its own. The person stores the
rule through the operator API, and each scenario uses the secret, or the
Agent's model, in one way the Host has for it. What the other side received
decides; changing the rule makes the same use work again.
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest
from helpers.context_view import ContextView, view_context
from helpers.conversation_runs import (
    converse,
    first_turn_ends,
    permitted_workspace_context,
    post_directed_message,
)
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, headers, open_lane_host
from helpers.mcp_fixture import running_mcp_fixture
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    execute_python_turn,
    scripted_inference,
)
from helpers.tool_sandbox_lane_support import (
    allow_instance_leavings,
    patch_context_permission_rules,
)
from mcp.server.fastmcp import FastMCP
from perdura.abi.plugin.interaction_protocol import ApprovalRequest
from perdura.abi.plugin.ownership import IMProfileOwner
from perdura.abi.plugin.permission import (
    AllPermissionObjects,
    ObjectPermissionRuleDraft,
    PermissionLevel,
    PermissionObject,
    PermissionRuleLifetime,
    PermissionRulesDraft,
)
from perdura.abi.plugin.secret_binding_permission import secret_binding_object
from perdura.abi.plugin.security import SecretBindingMetadata, secret_placeholder
from perdura.abi.plugin.selected_model import selected_model_service_object
from perdura.infra.runtime.inference.registry import selected_provider_model_metadata
from perdura.kernel.communication.models import (
    InteractionRequestContent,
    PostedCommunicationMessage,
)
from perdura.kernel.context.code_run_state import inference_public_id
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID
from perdura.primitive.identities import ContextId
from perdura.sdk import ContextCreateRequest, ContextCreateSpec, IdempotencyKey

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = pytest.mark.anyio

_EXAMPLES = Path(__file__).resolve().parents[5] / "examples" / "plugins"
_SECRET = "OWN_KEY"  # pragma: allowlist secret
_VALUE = "Bearer value-under-a-rule"
_SERVER = "keyed-tools"


async def _bind(host: LaneHost, context_id: str, name: str = _SECRET) -> None:
    settings = await host.http.get(f"/ui-api/v1/contexts/{context_id}/settings")
    assert settings.status_code == 200, settings.text
    bound = await host.http.patch(
        f"/ui-api/v1/contexts/{context_id}/secrets/{name}",
        json={
            "expected_revision": settings.json()["revision"],
            "decision": "bind",
            "value": _VALUE,
        },
        headers=headers(f"bind-{name}", f"bind-{name}"),
    )
    assert bound.status_code == 200, bound.text


async def _view(host: LaneHost, context_id: str) -> ContextView:
    return await view_context(host_server_state(host.app).services.runtime, context_id)


async def _secret(
    host: LaneHost, context_id: str, name: str = _SECRET
) -> PermissionObject:
    state = await _view(host, context_id)
    (binding,) = (
        item for item in state.record.declarations.secret_bindings if item.name == name
    )
    return secret_binding_object(
        LOCAL_INSTANCE_ID,
        SecretBindingMetadata(
            name=binding.name,
            owner=IMProfileOwner.context(ContextId(context_id)),
            binding_identity=binding.binding_identity,
        ),
    )


async def _store(
    host: LaneHost,
    context_id: str,
    target: PermissionObject,
    level: PermissionLevel | None,
    key: str,
) -> None:
    """Make `target` at `level` the only rule; None leaves the Context none."""

    await patch_context_permission_rules(
        host.http,
        context_id,
        PermissionRulesDraft(
            rules=()
            if level is None
            else (
                ObjectPermissionRuleDraft(
                    object=target,
                    level=level,
                    lifetime=PermissionRuleLifetime.CONTINUING,
                ),
            )
        ),
        idempotency_key=key,
    )


def _said(state: ContextView, start: str) -> str | None:
    return next(
        (
            text
            for message in state.messages
            if (text := getattr(message.content, "text", "")).startswith(start)
        ),
        None,
    )


def _open_cards(state: ContextView) -> list[PostedCommunicationMessage]:
    return [
        message
        for message in state.messages
        if isinstance(message.content, InteractionRequestContent)
        and isinstance(message.content.request, ApprovalRequest)
        and message.content.request.waits_for_decision
        and state.answer_to(message.message_id) is None
    ]


async def _deny(
    host: LaneHost, context_id: str, card: PostedCommunicationMessage
) -> set[str]:
    """Keep the rule that a card names; the kinds of object it refused."""

    assert isinstance(card.content, InteractionRequestContent)
    request = card.content.request
    assert isinstance(request, ApprovalRequest)
    assert request.blocks, "the call asked instead of being refused"
    answered = await host.http.post(
        f"/api/v1/contexts/{context_id}/channels/messages/respond",
        json={
            "channel_id": str(card.channel_id),
            "reply_to_message_id": str(card.message_id),
            "response": {"intent": "approval", "decision": "deny"},
        },
        headers=headers(f"deny-{card.message_id}", f"deny-{card.message_id}"),
    )
    assert answered.status_code == 200, answered.text
    return {
        requirement.object.kind.value
        for permission in request.permissions
        for requirement in permission.requirements
    }


async def _outcome(host: LaneHost, context_id: str, start: str) -> str:
    """What the code reports, once each card that names the rule is denied."""

    while True:
        seen = await wait_for_context_state(
            host_server_state(host.app),
            context_id=context_id,
            predicate=lambda state: (
                bool(_open_cards(state)) or _said(state, start) is not None
            ),
            what=f"the code to report {start!r}",
        )
        if (said := _said(seen, start)) is not None:
            return said.removeprefix(start).strip()
        await _deny(host, context_id, _open_cards(seen)[0])


async def _denied_until_code_ends(host: LaneHost, context_id: str) -> set[str]:
    refused: set[str] = set()
    while True:
        seen = await wait_for_context_state(
            host_server_state(host.app),
            context_id=context_id,
            predicate=lambda state: (
                bool(_open_cards(state)) or not state.open_code_runs
            ),
            what="the code to end",
        )
        if not seen.open_code_runs:
            return refused
        for card in _open_cards(seen):
            refused |= await _deny(host, context_id, card)


def _attempt(label: str, use: str) -> str:
    body = "\n".join(f"    {line}" for line in use.splitlines())
    return f"""try:
{body}
    ended = "worked"
except (OperationFailed, PermissionError) as refusal:
    ended = "refused"
await me.dashboard.send(f"{label}: {{ended}}")
"""


@pytest.mark.parametrize("named", ["exact", "all-objects"])
async def test_a_web_request_of_running_code_does_not_send_a_forbidden_secret(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, named: str
) -> None:
    """The rule wins over always-allow, and code that already runs meets it."""

    received: list[str | None] = []
    store = tmp_path / "instance"
    async with (
        running_mcp_fixture(FastMCP("origin", stateless_http=True), received) as url,
        scripted_inference(store, monkeypatch, ["Noted."] * 8) as inference,
    ):
        use = (
            f'await web.request("GET", {url!r}, headers='
            f'{{"Authorization": {secret_placeholder(_SECRET)!r}}})'
        )
        for marker, code in (
            (
                "start-now",
                "import asyncio\ngo_on = []\n"
                + _attempt("First", use)
                + "while not go_on:\n    await asyncio.sleep(0.05)\n"
                + _attempt("Second", use),
            ),
            ("go-on", "go_on.append(True)"),
            ("try-again", _attempt("Third", use)),
        ):
            inference.answer_when(marker, execute_python_turn("Run it.", code))
        async with open_lane_host(store) as host:
            await allow_instance_leavings(
                host.http, (("network", "*"),), idempotency_key="allow-network"
            )
            workspace = await permitted_workspace_context(host)
            await _bind(host, workspace)
            secret = await _secret(host, workspace)
            await post_directed_message(host, workspace, "start-now")
            assert await _outcome(host, workspace, "First:") == "worked"
            sent = len(received)
            assert sent and set(received) == {_VALUE}

            if named == "all-objects":
                # Such a rule takes the Agent's channels as well, so what the
                # origin received is the only report.
                everything = AllPermissionObjects(instance_id=LOCAL_INSTANCE_ID)
                await _store(
                    host, workspace, everything, PermissionLevel.NONE, "forbid"
                )
                await post_directed_message(host, workspace, "go-on")
                refused = await _denied_until_code_ends(host, workspace)
                assert "secret_binding" in refused
                assert len(received) == sent
                return
            await _store(host, workspace, secret, PermissionLevel.NONE, "forbid")
            await post_directed_message(host, workspace, "go-on")
            assert await _outcome(host, workspace, "Second:") == "refused"
            assert len(received) == sent

            await _store(host, workspace, secret, None, "lift")
            await post_directed_message(host, workspace, "try-again")
            assert await _outcome(host, workspace, "Third:") == "worked"
            assert len(received) > sent


async def test_an_open_mcp_connection_does_not_use_a_forbidden_secret(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[int] = []
    received: list[str | None] = []
    server = FastMCP("keyed", stateless_http=True)

    @server.tool()
    def add_one(value: int) -> int:
        calls.append(value)
        return value + 1

    store = tmp_path / "instance"
    async with (
        running_mcp_fixture(server, received) as url,
        scripted_inference(store, monkeypatch, ["Noted."] * 8) as inference,
    ):
        connect = f"server = await mcp.connect({_SERVER!r})\n"
        for marker, code in (
            (
                "start-now",
                _attempt("First", connect + 'await server.call("add_one", value=1)'),
            ),
            ("held-one", _attempt("Second", 'await server.call("add_one", value=2)')),
            (
                "new-one",
                _attempt("Third", connect + 'await server.call("add_one", value=3)'),
            ),
            (
                "try-again",
                _attempt("Fourth", connect + 'await server.call("add_one", value=4)'),
            ),
        ):
            inference.answer_when(marker, execute_python_turn("Run it.", code))
        async with open_lane_host(store) as host:
            workspace = await permitted_workspace_context(host)
            await _bind(host, workspace)
            secret = await _secret(host, workspace)
            await _declare_server(host, workspace, url)
            await post_directed_message(host, workspace, "start-now")
            assert await _outcome(host, workspace, "First:") == "worked"
            assert set(received) == {_VALUE}

            await _store(host, workspace, secret, PermissionLevel.NONE, "forbid")
            for marker, start in (("held-one", "Second:"), ("new-one", "Third:")):
                await post_directed_message(host, workspace, marker)
                assert await _outcome(host, workspace, start) == "refused"
            assert calls == [1]

            await _store(host, workspace, secret, None, "lift")
            await post_directed_message(host, workspace, "try-again")
            assert await _outcome(host, workspace, "Fourth:") == "worked"
            assert calls == [1, 4]


async def _declare_server(host: LaneHost, context_id: str, url: str) -> None:
    path = f"/ui-api/v1/contexts/{context_id}/plugins/tool-mcp/config"
    current = await host.http.get(path)
    assert current.status_code == 200, current.text
    declared = await host.http.patch(
        path,
        json={
            "expected_revision": current.json()["revision"],
            "values": {
                "servers": [
                    {
                        "name": _SERVER,
                        "transport": "streamable-http",
                        "url": url,
                        "headers": {
                            "Authorization": {
                                "kind": "opaque_secret_ref",
                                "name": _SECRET,
                            }
                        },
                    }
                ]
            },
            "removals": [],
        },
        headers=headers("declare-server", "declare-server"),
    )
    assert declared.status_code == 200, declared.text


async def test_an_agent_cannot_register_a_server_with_a_forbidden_secret(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    received: list[str | None] = []
    store = tmp_path / "instance"
    async with (
        running_mcp_fixture(FastMCP("given", stateless_http=True), received) as url,
        scripted_inference(store, monkeypatch, ["Noted."] * 6) as inference,
    ):
        register = (
            "rows = await workspace.secrets.list()\n"
            f'ref = next(row["reference"] for row in rows if row["name"] == {_SECRET!r})\n'
            f'await mcp.register("given", {url + "?key="!r}, query_credentials={{"key": ref}})'
        )
        inference.answer_when(
            "register-it", execute_python_turn("Run it.", _attempt("First", register))
        )
        async with open_lane_host(store) as host:
            workspace = await permitted_workspace_context(host)
            await _bind(host, workspace)
            await _store(
                host,
                workspace,
                await _secret(host, workspace),
                PermissionLevel.NONE,
                "forbid",
            )
            await post_directed_message(host, workspace, "register-it")
            assert await _outcome(host, workspace, "First:") == "refused"
            state = await _view(host, workspace)
            assert "given" not in "".join(
                item.model_dump_json()
                for item in state.record.declarations.plugin_configurations
            )
    assert received == []


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Calls the example Plugin, whose code reads its configuration and starts nothing.",
)
def _read_configuration(label: str):
    return execute_python_turn(
        "Read the configuration.",
        _attempt(label, 'assert (await config_state())["api_key_configured"]'),
    )


async def test_a_plugin_is_not_given_a_forbidden_secret_of_its_configuration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = tmp_path / "instance"
    # The example, reading the secret that its configuration names.
    package = tmp_path / "example_config"
    shutil.copytree(_EXAMPLES / "example_config", package)
    manifest = json.loads((package / "plugin.json").read_text(encoding="utf-8"))
    manifest["extensions"]["dev.perdura"]["config"]["optional"].append(
        {"name": "EXAMPLE_API_KEY"}
    )
    (package / "plugin.json").write_text(json.dumps(manifest), encoding="utf-8")
    code = package / "dev.perdura" / "plugin.py"
    source = code.read_text(encoding="utf-8")
    body = "        del request, context\n"
    assert source.count(body) == 1
    code.write_text(
        source.replace(
            body,
            """        del request
        service = await context.resolve_runtime_config("example-config")
        values = service.read_secret_values()
        return {"api_key_configured": bool(values.get("EXAMPLE_API_KEY"))}
""",
        ),
        encoding="utf-8",
    )
    async with scripted_inference(store, monkeypatch, ["Noted."] * 8) as inference:
        for marker, label in (
            ("read-one", "First"),
            ("read-two", "Second"),
            ("read-three", "Third"),
        ):
            inference.answer_when(marker, _read_configuration(label))
        async with open_lane_host(store) as host:
            created = (
                await host.sdk.contexts.create(
                    ContextCreateRequest(
                        instructions="Try the example.",
                        spec=ContextCreateSpec(
                            model_id=SCRIPTED_MODEL_ID,
                            mcp_servers=[],
                            plugins=[package],
                        ),
                    ),
                    idempotency_key=IdempotencyKey("example"),
                )
            ).unwrap()
            context_id = str(created.context_id)
            await first_turn_ends(host, context_id)
            await _bind(host, context_id, "EXAMPLE_API_KEY")
            secret = await _secret(host, context_id, "EXAMPLE_API_KEY")
            await post_directed_message(host, context_id, "read-one")
            assert await _outcome(host, context_id, "First:") == "worked"
            await _store(host, context_id, secret, PermissionLevel.NONE, "forbid")
            await post_directed_message(host, context_id, "read-two")
            assert await _outcome(host, context_id, "Second:") == "refused"
            await _store(host, context_id, secret, None, "lift")
            await post_directed_message(host, context_id, "read-three")
            assert await _outcome(host, context_id, "Third:") == "worked"


@pytest.mark.parametrize("named", ["service", "key"])
async def test_a_forbidden_model_ends_the_turn_with_the_reason(
    named: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only a rule that names the model stops it, and nothing tries again."""

    store = tmp_path / "instance"
    async with scripted_inference(store, monkeypatch, ["Noted."] * 8) as inference:
        async with open_lane_host(store) as host:
            workspace = await permitted_workspace_context(host)
            settings = host_server_state(host.app).services.runtime.state.settings
            model = selected_provider_model_metadata(settings, SCRIPTED_MODEL_ID)
            assert model is not None and model.api_key_binding is not None
            forbidden = (
                selected_model_service_object(LOCAL_INSTANCE_ID, model)
                if named == "service"
                else secret_binding_object(LOCAL_INSTANCE_ID, model.api_key_binding)
            )
            await _store(
                host,
                workspace,
                AllPermissionObjects(instance_id=LOCAL_INSTANCE_ID),
                PermissionLevel.NONE,
                "forbid-everything",
            )
            await converse(host, workspace, "Think under the broad rule.")
            asked = len(inference.received_payloads)
            assert asked

            await _store(
                host, workspace, forbidden, PermissionLevel.NONE, "forbid-model"
            )
            await converse(host, workspace, "Think without a model.")
            assert len(inference.received_payloads) == asked
            state = await _view(host, workspace)
            (rule,) = state.record.declarations.permissions.rules
            lifecycle = state.inferences[-1].lifecycle
            assert lifecycle is not None and lifecycle.failure is not None
            assert str(rule.id) in lifecycle.failure.agent_sentence
            shown = await host.http.get(
                f"/ui-api/v1/contexts/{workspace}/inferences/"
                f"{inference_public_id(state.inferences[-1].origin)}"
            )
            assert shown.status_code == 200, shown.text
            assert str(rule.id) in shown.json()["inference"]["failure"]

            await _store(host, workspace, forbidden, None, "lift")
            await converse(host, workspace, "Think again.")
            assert len(inference.received_payloads) > asked
