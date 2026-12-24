"""Personal changes the instance behind the person's card; a workspace does not.

Through a real Host and scripted Agents: Personal writes an instance setting,
deletes an instance secret, and enables, configures, disables and removes a
Plugin at instance scope, each after the person approves a card naming the
exact change; a denied card changes nothing, and a setting that decides a
permission is refused before any card. A workspace Agent reaches none of
these, while it still deletes its own secret without a card.
"""

from __future__ import annotations

import json
from pathlib import Path

import anyio
import pytest
from helpers.context_completion import RunOutcomeStatus, run_outcome
from helpers.conversation_runs import personal_context_id, post_directed_message
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import (
    LaneHost,
    headers,
    open_lane_host,
    open_served_lane_host,
)
from helpers.phase_inference import PhaseInferenceServer, start_phase_models
from helpers.queued_inference import (
    ScriptedTurn,
    execute_python_turn,
    return_expression,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.plugin.interaction_protocol import ApprovalRequest
from perdura.abi.plugin.permission import (
    INSTANCE_CREDENTIAL_DELETION_RESOURCE,
    INSTANCE_PLUGIN_CHANGE_RESOURCE,
    INSTANCE_SETTING_CHANGE_RESOURCE,
    RuntimeResourcePermissionObject,
)
from perdura.infra.persistence.context.layout import context_shared_root
from perdura.infra.plugin.package_archive import build_canonical_plugin_package
from perdura.kernel.communication.models import InteractionRequestContent
from perdura.kernel.communication.queries import interaction_response_for
from perdura.kernel.context.inference_reading import inference_read_facts
from perdura.kernel.context.state import ContextState
from perdura.primitive.identities import ContextId, PluginName

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = pytest.mark.contract_family("runtime.context")

_PERSONAL = "You are the user's entry point"
_PACKAGE = "weather-board"
_VERSION = "1.0.0"
_CREDENTIAL = "WEATHER_SERVICE_KEY"  # pragma: allowlist secret


def _write_package(root: Path) -> bytes:
    source = root / _PACKAGE
    (source / "dev.perdura").mkdir(parents=True)
    (source / "plugin.json").write_text(
        json.dumps(
            {
                "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
                "name": _PACKAGE,
                "version": _VERSION,
                "description": "A board the person keeps for the weather.",
                "extensions": {
                    "dev.perdura": {
                        "abi": 1,
                        "entrypoint": "dev.perdura/plugin.py:register",
                    }
                },
            },
            sort_keys=True,
        ),
        encoding="utf-8",
    )
    (source / "dev.perdura" / "plugin.py").write_text(
        "def register(ctx):\n    return None\n", encoding="utf-8"
    )
    return build_canonical_plugin_package(source).content


def _record(name: str, call: str) -> str:
    return (
        "import json\n"
        "try:\n"
        f"    outcome = {call}\n"
        "except Exception as error:\n"
        "    outcome = [type(error).__name__, str(error)]\n"
        f'(me.agentdir / "{name}.json").write_text(json.dumps(outcome))\n'
        + return_expression()
    )


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Only fixed package, secret and setting names are quoted into these Personal programs.",
)
def _personal_turns() -> dict[str, ScriptedTurn]:
    calls = {
        "refused-setting": "await instance.settings.write('sandbox', 'full-access')",
        "setting": "await instance.settings.write('temperature', 0.5)",
        "secret-deny": f"await instance.secrets.delete({_CREDENTIAL!r})",
        "secret": f"await instance.secrets.delete({_CREDENTIAL!r})",
        "enable": f"await instance.plugins.enable({_PACKAGE!r}, {_VERSION!r})",
        "configure": f"await instance.plugins.configure({_PACKAGE!r}, {_VERSION!r}, {{}})",
        "disable": f"await instance.plugins.disable({_PACKAGE!r})",
        "remove": f"await instance.plugins.remove({_PACKAGE!r}, {_VERSION!r})",
    }
    return {
        f"PHASE-{name.upper()}": execute_python_turn(
            f"Phase {name}.", _record(name, call)
        )
        for name, call in calls.items()
    }


def _report(host: LaneHost, context_id: str, name: str) -> object:
    return json.loads(
        (
            context_shared_root(host.store_root, ContextId(context_id)) / f"{name}.json"
        ).read_text()
    )


def _current(host: LaneHost, context_id: str) -> ContextState:
    return host_server_state(host.app).services.runtime.resident_state(
        ContextId(context_id)
    )


def _cards(state: ContextState) -> list[object]:
    return [
        message
        for message in state.communication.all_messages()
        if isinstance(message.content, InteractionRequestContent)
        and isinstance(message.content.request, ApprovalRequest)
    ]


def _unanswered(state: ContextState) -> list[object]:
    return [
        message
        for message in _cards(state)
        if interaction_response_for(state.communication, message.message_id) is None
    ]


def _named(request: ApprovalRequest) -> list[tuple[str, str]]:
    return [
        (requirement.object.resource_kind, requirement.object.resource_identity)
        for permission in request.permissions
        for requirement in permission.requirements
        if isinstance(requirement.object, RuntimeResourcePermissionObject)
    ]


def _settled_after(runs: int):
    return lambda state: len(
        inference_read_facts(state)
    ) > runs and inference_read_facts(state)[-1].phase.value in {
        "succeeded",
        "failed",
    }


async def _phase(
    host: LaneHost, personal_id: str, name: str, decision: str | None
) -> ApprovalRequest | None:
    """Run one phase; answer its card with ``decision``, or expect none."""

    state = host_server_state(host.app)
    runs = len(inference_read_facts(_current(host, personal_id)))
    cards = len(_cards(_current(host, personal_id)))
    await post_directed_message(host, personal_id, f"PHASE-{name.upper()}")
    request = None
    if decision is not None:
        asked = await wait_for_context_state(
            state,
            context_id=personal_id,
            predicate=lambda current: bool(_unanswered(current)),
            what=f"Personal asking for {name}",
        )
        (card,) = _unanswered(asked)
        answered = await host.http.post(
            f"/api/v1/contexts/{personal_id}/channels/messages/respond",
            json={
                "channel_id": str(card.channel_id),
                "reply_to_message_id": str(card.message_id),
                "response": {"intent": "approval", "decision": decision},
            },
            headers=headers(f"answer-{card.message_id}", f"answer-{card.message_id}"),
        )
        assert answered.status_code == 200, answered.text
        request = card.content.request
    ended = await wait_for_context_state(
        state,
        context_id=personal_id,
        predicate=_settled_after(runs),
        what=f"Personal finishing {name}",
    )
    assert inference_read_facts(ended)[-1].error is None, inference_read_facts(ended)[
        -1
    ]
    assert len(_cards(ended)) == cards + (decision is not None)
    return request


@pytest.mark.anyio
async def test_personal_changes_the_instance_on_the_persons_card(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store_root = tmp_path / "instance"
    package = _write_package(tmp_path / "package")
    server = PhaseInferenceServer({_PERSONAL: _personal_turns()})
    with server:
        await start_phase_models(store_root, server, monkeypatch)
        async with open_lane_host(store_root) as host:
            runtime = host_server_state(host.app).services.runtime
            personal_id = await personal_context_id(host)
            bound = await host.http.patch(
                f"/ui-api/v1/settings/instance/secrets/{_CREDENTIAL}",
                json={"decision": "bind", "value": "weather-value"},
                headers=headers("bind-secret", "bind-secret"),
            )
            assert bound.status_code == 200, bound.text
            admitted = await host.http.post(
                "/ui-api/v1/plugins/package",
                files={"file": ("package.zip", package, "application/zip")},
                headers=headers("admit-package", "admit-package"),
            )
            assert admitted.status_code == 200, admitted.text

            await _phase(host, personal_id, "refused-setting", None)
            refused = _report(host, personal_id, "refused-setting")
            assert isinstance(refused, list) and "temperature" in refused[1], refused
            assert runtime.state.settings.sandbox.value != "full-access"

            card = await _phase(host, personal_id, "setting", "approve")
            assert card is not None
            assert _named(card) == [
                (INSTANCE_SETTING_CHANGE_RESOURCE, "temperature=0.5")
            ]
            assert runtime.state.settings.temperature == 0.5

            card = await _phase(host, personal_id, "secret-deny", "deny")
            assert card is not None
            assert _named(card) == [
                (INSTANCE_CREDENTIAL_DELETION_RESOURCE, _CREDENTIAL)
            ]
            assert isinstance(_report(host, personal_id, "secret-deny"), list)
            assert _CREDENTIAL in {
                str(binding.name) for binding in runtime.state.settings.secret_bindings
            }

            card = await _phase(host, personal_id, "secret", "approve")
            assert card is not None
            assert _named(card) == [
                (INSTANCE_CREDENTIAL_DELETION_RESOURCE, _CREDENTIAL)
            ]
            assert _CREDENTIAL not in {
                str(binding.name) for binding in runtime.state.settings.secret_bindings
            }

            card = await _phase(host, personal_id, "enable", "approve")
            assert card is not None
            assert _named(card) == [
                (INSTANCE_PLUGIN_CHANGE_RESOURCE, f"enable {_PACKAGE}@{_VERSION}")
            ]
            assert runtime.state.plugins.binding(PluginName(_PACKAGE)) is not None

            card = await _phase(host, personal_id, "configure", "approve")
            assert card is not None
            [(kind, identity)] = _named(card)
            assert kind == INSTANCE_PLUGIN_CHANGE_RESOURCE
            assert identity.startswith(f"configure {_PACKAGE}@{_VERSION}")
            configured = _report(host, personal_id, "configure")
            assert isinstance(configured, dict), configured

            card = await _phase(host, personal_id, "disable", "approve")
            assert card is not None
            assert _named(card) == [
                (INSTANCE_PLUGIN_CHANGE_RESOURCE, f"disable {_PACKAGE}")
            ]
            assert runtime.state.plugins.binding(PluginName(_PACKAGE)) is None

            card = await _phase(host, personal_id, "remove", "approve")
            assert card is not None
            assert (
                INSTANCE_PLUGIN_CHANGE_RESOURCE,
                f"remove {_PACKAGE}@{_VERSION}",
            ) in _named(card)
            removed = _report(host, personal_id, "remove")
            assert isinstance(removed, dict), removed
            catalog = await host.http.get("/ui-api/v1/plugins/catalog")
            assert catalog.status_code == 200, catalog.text
            assert _PACKAGE not in catalog.text


def _setting(document: object, key: str) -> object:
    """The effective value the Dashboard settings document states for ``key``."""

    if isinstance(document, dict):
        if document.get("key") == key and "effective_value" in document:
            return document["effective_value"]
        children = document.values()
    elif isinstance(document, list):
        children = document
    else:
        return None
    for child in children:
        found = _setting(child, key)
        if found is not None:
            return found
    return None


@pytest.mark.anyio
async def test_an_open_dashboard_reads_the_setting_personal_wrote(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store_root = tmp_path / "instance"
    server = PhaseInferenceServer({_PERSONAL: _personal_turns()})
    with server:
        await start_phase_models(store_root, server, monkeypatch)
        async with open_served_lane_host(store_root) as host:
            personal_id = await personal_context_id(host)
            backend_refreshed = anyio.Event()

            async def watch_the_dashboard(
                *, task_status: anyio.abc.TaskStatus[None]
            ) -> None:
                async with host.http.stream(
                    "GET", "/ui-api/v1/projections/events"
                ) as stream:
                    lines = stream.aiter_lines()
                    async for line in lines:
                        if line.startswith("data: "):
                            break
                    task_status.started()
                    async for line in lines:
                        if line.startswith("data: ") and "backend" in json.loads(
                            line.removeprefix("data: ")
                        ).get("families", ()):
                            backend_refreshed.set()
                            return

            async with anyio.create_task_group() as tasks:
                await tasks.start(watch_the_dashboard)
                await _phase(host, personal_id, "setting", "approve")
                with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    await backend_refreshed.wait()
            document = await host.http.get("/ui-api/v1/settings/instance")
            assert document.status_code == 200, document.text
            assert _setting(document.json(), "execution.temperature") == 0.5


_WORKSPACE = "Q3-keeper"


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Only fixed package, secret and setting names are quoted into this refusal program.",
)
def _workspace_turn() -> ScriptedTurn:
    attempts = {
        "setting": "await instance.settings.write('temperature', 0.9)",
        "secret": f"await instance.secrets.delete({_CREDENTIAL!r})",
        "enable": f"await instance.plugins.enable({_PACKAGE!r}, {_VERSION!r})",
        "disable": f"await instance.plugins.disable({_PACKAGE!r})",
        "configure": f"await instance.plugins.configure({_PACKAGE!r}, {_VERSION!r}, {{}})",
        "remove": f"await instance.plugins.remove({_PACKAGE!r}, {_VERSION!r})",
        "remove_here": f"await workspace.plugins.remove({_PACKAGE!r}, {_VERSION!r})",
    }
    code = (
        "outcomes = {}\n"
        + "".join(
            f"try:\n    {call}\n    outcomes[{name!r}] = 'done'\n"
            "except Exception as error:\n"
            f"    outcomes[{name!r}] = type(error).__name__\n"
            for name, call in attempts.items()
        )
        + "await workspace.secrets.store('OWN_TOKEN', 'own-value')\n"
        + "outcomes['own'] = (await workspace.secrets.delete('OWN_TOKEN'))['deleted']\n"
        + "outcomes['left'] = [item['name'] for item in await workspace.secrets.list()]\n"
        + "import json\n"
        + '(me.agentdir / "attempts.json").write_text(json.dumps(outcomes))\n'
        + return_expression()
    )
    return execute_python_turn("Reach the instance.", code)


@pytest.mark.anyio
async def test_a_workspace_agent_keeps_its_own_scope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store_root = tmp_path / "instance"
    package = _write_package(tmp_path / "package")
    server = PhaseInferenceServer({_WORKSPACE: {_WORKSPACE: _workspace_turn()}})
    with server:
        await start_phase_models(store_root, server, monkeypatch)
        async with open_lane_host(store_root) as host:
            runtime = host_server_state(host.app).services.runtime
            bound = await host.http.patch(
                f"/ui-api/v1/settings/instance/secrets/{_CREDENTIAL}",
                json={"decision": "bind", "value": "weather-value"},
                headers=headers("bind-secret", "bind-secret"),
            )
            assert bound.status_code == 200, bound.text
            admitted = await host.http.post(
                "/ui-api/v1/plugins/package",
                files={"file": ("package.zip", package, "application/zip")},
                headers=headers("admit-package", "admit-package"),
            )
            assert admitted.status_code == 200, admitted.text
            temperature = runtime.state.settings.temperature
            created = await host.http.post(
                "/ui-api/v1/contexts",
                json={"instructions": f"Keep the notes ({_WORKSPACE})."},
                headers=headers("keeper", "keeper"),
            )
            assert created.status_code == 200, created.text
            workspace_id = str(created.json()["context_id"])
            ended = await wait_for_context_state(
                host_server_state(host.app),
                context_id=workspace_id,
                predicate=lambda state: run_outcome(state).status
                is not RunOutcomeStatus.PENDING
                or any(run.error is not None for run in inference_read_facts(state)),
                what="the workspace reaching for the instance",
            )
            assert all(run.error is None for run in inference_read_facts(ended)), (
                inference_read_facts(ended)
            )
            outcomes = _report(host, workspace_id, "attempts")
            assert isinstance(outcomes, dict)
            refused = {
                name: outcome
                for name, outcome in outcomes.items()
                if name not in {"own", "left"}
            }
            assert "done" not in refused.values(), outcomes
            assert outcomes["own"] is True
            assert "OWN_TOKEN" not in outcomes["left"]
            assert _cards(ended) == []
            assert runtime.state.settings.temperature == temperature
            assert _CREDENTIAL in {
                str(binding.name) for binding in runtime.state.settings.secret_bindings
            }
            assert runtime.state.plugins.binding(PluginName(_PACKAGE)) is None
            catalog = await host.http.get("/ui-api/v1/plugins/catalog")
            assert _PACKAGE in catalog.text
