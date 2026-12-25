"""Code on a real Host can use every Tool that is not stated absent.

Each case runs one Tool's public call inside a CodeRun and reads its result
back from a file the code writes. A case that fails names its Tool. The test
answers each card with Allow once and counts which calls asked.
"""

import json
import os
from collections.abc import Awaitable, Callable, Iterator
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx
import pytest
from helpers.codex_marketplace import codex_marketplace_transport
from helpers.conversation_runs import (
    permitted_workspace_context,
    personal_context_id,
    post_directed_message,
)
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, headers, open_lane_host
from helpers.queued_inference import code_tool_turn, scripted_inference
from helpers.streaming_origin import StreamingOrigin
from perdura.abi.execution.syscall import (
    OperationAuthorizationState,
    OperationPhase,
)
from perdura.abi.plugin.interaction_protocol import ApprovalRequest
from perdura.abi.plugin.permission_presentation import permission_request_body
from perdura.infra.persistence.context.layout import context_workspace_root
from perdura.infra.plugin.package_archive import build_canonical_plugin_package
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.communication.models import InteractionRequestContent
from perdura.kernel.context.code_run_state import CodeRunOutcome
from perdura.kernel.context.state import ContextState
from perdura.primitive.identities import ContextId, MessageId

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.execution")]

_SECRET = b"kept-out-of-the-log"
_CASES = {
    "workspaces": {
        "workspace.open": "opened = await workspace.open('Keep the ledger')\nopened.state() is not None",
        "workspace.list": "[one.context_id for one in await workspace.list()] == [opened.context_id]",
        "agent.rename": "(await opened.rename('Ledger'))['title'] == 'Ledger'",
        "agent.revise": "(await opened.revise('Keep both ledgers'))['instructions'] == 'Keep both ledgers'",
        "agent.search": "isinstance(await opened.search('ledger'), list)",
        "agent.history": "isinstance(await opened.history(), dict)",
        "agent.pause": "(await opened.pause())['paused']",
        "agent.resume": "not (await opened.resume())['paused']",
        "agent.cancel": "isinstance(await opened.cancel(), dict)",
        "agent.close": "isinstance((await opened.close())['lifecycle'], str)",
    },
    "settings": {
        "workspace.settings.schema": "bool((await workspace.settings.schema())['fields'])",
        "workspace.settings.read": "isinstance(await workspace.settings.read(), dict)",
        "workspace.secrets.store": "(await workspace.secrets.store('ledger_key', 'kept-' + 'out-of-the-log')).name == 'ledger_key'",
        "workspace.secrets.list": "'ledger_key' in [row['name'] for row in await workspace.secrets.list()]",
    },
    "plugins": {
        "workspace.plugins.list": "library = await workspace.plugins.list()\nbool(library['packages'])",
        "workspace.plugins.dev.new": "draft = await workspace.plugins.dev.new('ledger-tools', '0.1.0')\nisinstance(draft, dict)",
        "workspace.plugins.dev.pack": "isinstance(await workspace.plugins.dev.pack(draft['path']), dict)",
        "workspace.plugins.install": "isinstance(await workspace.plugins.install(draft['path']), dict)",
    },
    "skills": {
        "skill.list": "skills = await skill.list()\nbool(skills)",
        "skill.activate": "chosen = next(row['name'] for row in skills if row['state'] == 'inactive')\n(await skill.activate(chosen))['changed']",
        "skill.list again": "next(row['state'] for row in await skill.list() if row['name'] == chosen) == 'active'",
        "skill.deactivate": "(await skill.deactivate(chosen))['changed']",
    },
    "memory": {
        "wiki.write": "record = await wiki.write('rates/one.md', type='insight', title='Rates', content='The rate is 7.', description='The rate')\nTrue",
        "wiki.search": "hits = await wiki.search('rate')\nany('one.md' in str(hit) for hit in hits)",
        "wiki.read": "'The rate is 7.' in str(await wiki.read(hits[0]))",
    },
    "documentation": {
        "man": "'web.request' in str(await man('web'))",
        "man of own function": "def double(x):\n    'Twice x.'\n    return 2 * x\n'Twice x.' in str(await man('double'))",
        "absent": "'not available to code' in str(await man('suspend'))",
        "me.tools": "'web.request' in me.tools and 'suspend' not in me.tools",
    },
    "web": {
        "web.request": "page = await web.request('GET', URL)\npage['status_code'] == 200",
        "web.request.cancel": "slow = web.request('GET', URL)\nisinstance(await slow.cancel(), dict)",
        "shell.external": "'42' in str(await shell.external(['/bin/echo', '42'], 'Say a number'))",
    },
    "configure": {
        "workspace.settings.configure": "from perdura.abi.execution.context import ExecutionContextSettingsPatch\nisinstance(await workspace.settings.configure(ExecutionContextSettingsPatch(user_timezone='Europe/Oslo'), reason='Local time'), dict)",
    },
    "delete a secret": {
        "workspace.secrets.store": "(await workspace.secrets.store('ledger_key', 'kept-' + 'out-of-the-log')).name == 'ledger_key'",
        "workspace.secrets.delete": "(await workspace.secrets.delete('ledger_key'))['deleted']",
    },
    "disable a plugin": {
        "workspace.plugins.dev.new": "draft = await workspace.plugins.dev.new('ledger-tools', '0.1.0')\nisinstance(draft, dict)",
        "workspace.plugins.dev.pack": "isinstance(await workspace.plugins.dev.pack(draft['path']), dict)",
        "workspace.plugins.install": "isinstance(await workspace.plugins.install(draft['path']), dict)",
        "workspace.plugins.disable": "isinstance(await workspace.plugins.disable('ledger-tools'), dict)",
    },
    "enable a plugin": {
        "workspace.plugins.dev.new": "draft = await workspace.plugins.dev.new('ledger-tools', '0.1.0')\nisinstance(draft, dict)",
        "workspace.plugins.dev.pack": "isinstance(await workspace.plugins.dev.pack(draft['path']), dict)",
        "workspace.plugins.install": "isinstance(await workspace.plugins.install(draft['path']), dict)",
        "workspace.plugins.enable": "isinstance(await workspace.plugins.enable('ledger-tools', '0.1.0'), dict)",
    },
    "search": {
        "web.search": "found = await web.search('rates')\nfound['results'][0]['url'] == 'https://example.test/rates'",
    },
    "outside files": {
        "open for reading": "open(OUTSIDE + '/kept.txt').read() == 'outside'",
        "open for writing": "opened = open(OUTSIDE + '/new.txt', 'w')\nopened.write('written')\nopened.truncate(7)\nopened.close()\nopen(OUTSIDE + '/new.txt').read() == 'written'",
    },
    "instance setting": {
        "instance.settings.write": "(await instance.settings.write('temperature', 0.5))['value'] == 0.5",
    },
    "instance secret": {
        "instance.secrets.delete": "(await instance.secrets.delete('WEATHER_SERVICE_KEY'))['deleted']",
    },
    "instance plugin": {
        "instance.plugins.enable": "(await instance.plugins.enable('weather-board', '1.0.0'))['enabled']",
        "instance.plugins.configure": "isinstance(await instance.plugins.configure('weather-board', '1.0.0', {}), dict)",
        "instance.plugins.disable": "not (await instance.plugins.disable('weather-board'))['enabled']",
        "instance.plugins.remove": "isinstance(await instance.plugins.remove('weather-board', '1.0.0'), dict)",
    },
    "workspace tools": {
        "agents.create": "made = await agents.create('Count the stock')\nbool(made.context_id)",
        "events.source.timer.after": "timer = await events.subscribe(events.source.timer.after(3600))\n(await timer.unsubscribe()) is not None",
        "workspace.plugins.search": "isinstance(await workspace.plugins.search(source='codex'), dict)",
    },
    "install remote": {
        "workspace.plugins.search": "found = await workspace.plugins.search(source='codex')\nready = [row for row in found['candidates'] if row['status'] == 'checked_at_import']\nlen(ready) == 1",
        "workspace.plugins.install_remote": "(await workspace.plugins.install_remote(ready[0]['candidate_id']))['name'] == 'sample-tool'",
    },
    "check out": {
        "workspace.plugins.dev.checkout": "isinstance(await workspace.plugins.dev.checkout('weather-board', '1.0.0'), dict)",
    },
    "configure a plugin": {
        "workspace.plugins.configure": "isinstance(await workspace.plugins.configure('tool-web', params={'providers': ['tavily']}), dict)",
    },
    "search offline": {
        "web.search": "found = await web.search('rates')\nbool(found['results'])",
    },
    "web asks": {
        "web.request": "page = await web.request('GET', URL)\npage['status_code'] == 200",
    },
}
# The operations that ask a person first, in the order they ask. A configured
# search is the Host's own provider call, as for a Step: it asks nothing.
_ASKS: dict[str, list[str]] = {
    "web": ["shell.external"],
    "web asks": ["web.request_start"],
    # The opening asks; what code then does through that file does not.
    "outside files": ["file.python_io"],
    "configure a plugin": ["workspace.plugins.configure"],
    "install remote": ["plugin_search", "plugin_install_remote"],
    "plugins": ["plugin_install", "workspace.plugins.enable"],
    "disable a plugin": [
        "plugin_install",
        "workspace.plugins.enable",
        "workspace.plugins.disable",
    ],
    "enable a plugin": [
        "plugin_install",
        "workspace.plugins.enable",
        "workspace.plugins.enable",
    ],
    "instance plugin": [
        "instance.plugins.enable",
        "instance.plugins.configure",
        "instance.plugins.disable",
        "plugin_remove",
    ],
    "workspace tools": ["plugin_search"],
    "instance setting": ["instance.settings.write"],
    "instance secret": ["instance.secrets.delete"],
}


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The program is fixed cases around one quoted fixture URL and folder.",
)
def _program(cases: dict[str, str], url: str, outside: Path) -> str:
    lines = [
        "import json",
        f"URL = {url!r}",
        f"OUTSIDE = {str(outside)!r}",
        "told = {}",
    ]
    for name, code in cases.items():
        *before, last = code.splitlines()
        lines += [
            "try:",
            *(f"    {line}" for line in before),
            f"    told[{name!r}] = bool({last})",
            "except Exception as failure:",
            f"    told[{name!r}] = f'{{type(failure).__name__}}: {{failure}}'",
            "(me.workspace / 'told.json').write_text(json.dumps(told))",
        ]
    return "\n".join(lines)


def _asking(state: ContextState) -> dict[MessageId, str]:
    """The unanswered cards of calls of code, with the operation each is for."""

    return {
        card: str(operation.request.name)
        for operation in state.current_operations.operations
        if operation.authorization is not None
        and operation.authorization.state is OperationAuthorizationState.AWAITING
        and operation.phase is OperationPhase.REQUEST_COMMITTED
        for card in operation.authorization.request_message_ids
    }


async def _allow_once(host: LaneHost, context: str, card: MessageId) -> None:
    answered = await host.http.post(
        f"/ui-api/v1/contexts/{context}/channels/messages/respond",
        json={
            "channel_id": str(operator_channel_id(ContextId(context))),
            "reply_to_message_id": str(card),
            "response": {"intent": "approval", "decision": "approve"},
        },
        headers=headers(f"answer-{card}", f"answer-{card}"),
    )
    assert answered.status_code == 200, answered.text


def _card_body(state: ContextState, card: MessageId) -> str:
    content = state.communication.posted_message(card).content
    assert isinstance(content, InteractionRequestContent)
    assert isinstance(content.request, ApprovalRequest)
    return permission_request_body(content.request.permissions)


_IN_A_WORKSPACE = {
    "plugins",
    "disable a plugin",
    "enable a plugin",
    "workspace tools",
    "install remote",
    "check out",
}
# What a card of a group says, beside what it asks.
_SAID = {"outside files": "Allow once covers this file until it is closed."}


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The stand-in CLI is a fixed script that prints an empty Plugin list.",
)
def _install_a_codex_cli(monkeypatch: pytest.MonkeyPatch, folder: Path) -> None:
    """Put a `codex` with no Plugins first on PATH.

    A search of `codex` asks before it runs that CLI, and runs none where no
    CLI is installed, so the machine must not decide which happens.
    """

    executable = folder / "codex"
    executable.write_text("#!/bin/sh\nprintf '{\"installed\": []}'\n")
    executable.chmod(0o755)
    monkeypatch.setenv("PATH", f"{folder}{os.pathsep}{os.environ['PATH']}")


def _answer_searches(monkeypatch: pytest.MonkeyPatch) -> None:
    real_send = httpx.AsyncClient.send
    marketplace = codex_marketplace_transport()

    async def send(
        client: httpx.AsyncClient, request: httpx.Request, **kwargs: object
    ) -> httpx.Response:
        if request.url.host in {"raw.githubusercontent.com", "codeload.github.com"}:
            served = await marketplace.handle_async_request(request)
            served.request = request
            return served
        if request.url.host != "api.tavily.com":
            return await real_send(client, request, **kwargs)
        row = {"url": "https://example.test/rates", "content": "The rate is 7."}
        return httpx.Response(200, request=request, json={"results": [row]})

    monkeypatch.setattr(httpx.AsyncClient, "send", send)


@pytest.fixture
def outside() -> Iterator[Path]:
    """A directory no mode of this Host lets code read or write unasked."""

    with TemporaryDirectory(prefix="perdura-outside-", dir="/var/tmp") as root:
        folder = Path(root).resolve()
        (folder / "kept.txt").write_text("outside")
        yield folder


async def _nothing(host: LaneHost, context: str, root: Path) -> None:
    del host, context, root


async def _patch(host: LaneHost, path: str, body: dict[str, object]) -> None:
    changed = await host.http.patch(
        f"/ui-api/v1/{path}", json=body, headers=headers(path, path)
    )
    assert changed.status_code == 200, changed.text


async def _close_the_network(host: LaneHost, context: str, root: Path) -> None:
    del context, root
    await _patch(host, "settings/instance", {"execution": {"network": False}})


async def _bind_a_secret(host: LaneHost, context: str, root: Path) -> None:
    del context, root
    await _patch(
        host,
        "settings/instance/secrets/WEATHER_SERVICE_KEY",
        {"decision": "bind", "value": "weather-value"},
    )


async def _select_a_search_backend(host: LaneHost, context: str, root: Path) -> None:
    del root
    settings = await host.http.get(f"/ui-api/v1/contexts/{context}/settings")
    await _patch(
        host,
        f"contexts/{context}/secrets/TAVILY_API_KEY",
        {
            "expected_revision": settings.json()["revision"],
            "decision": "bind",
            "value": "search-value",
        },
    )
    path = f"contexts/{context}/plugins/tool-web/config"
    current = await host.http.get(f"/ui-api/v1/{path}")
    await _patch(
        host,
        path,
        {
            "expected_revision": current.json()["revision"],
            "values": {"providers": ["tavily"]},
            "removals": [],
        },
    )


async def _search_without_the_network(host: LaneHost, context: str, root: Path) -> None:
    await _select_a_search_backend(host, context, root)
    await _close_the_network(host, context, root)


async def _admit_a_package(host: LaneHost, context: str, root: Path) -> None:
    del context
    source = root / "package" / "weather-board"
    (source / "dev.perdura").mkdir(parents=True)
    (source / "plugin.json").write_text(
        json.dumps(
            {
                "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
                "name": "weather-board",
                "version": "1.0.0",
                "description": "A board the person keeps for the weather.",
                "extensions": {
                    "dev.perdura": {
                        "abi": 1,
                        "entrypoint": "dev.perdura/plugin.py:register",
                    }
                },
            },
            sort_keys=True,
        )
    )
    (source / "dev.perdura" / "plugin.py").write_text(
        "def register(ctx):\n    return None\n"
    )
    admitted = await host.http.post(
        "/ui-api/v1/plugins/package",
        files={
            "file": (
                "package.zip",
                build_canonical_plugin_package(source).content,
                "application/zip",
            )
        },
        headers=headers("admit-package", "admit-package"),
    )
    assert admitted.status_code == 200, admitted.text


_PREPARED: dict[str, Callable[[LaneHost, str, Path], Awaitable[None]]] = {
    "web asks": _close_the_network,
    "search": _select_a_search_backend,
    "search offline": _search_without_the_network,
    "instance secret": _bind_a_secret,
    "instance plugin": _admit_a_package,
    "check out": _admit_a_package,
}


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The program is fixed cases around one quoted fixture URL and folder.",
)
@pytest.mark.parametrize("group", _CASES)
async def test_code_uses_every_open_tool(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path_factory: pytest.TempPathFactory,
    outside: Path,
    group: str,
) -> None:
    """Each call succeeds once; one that needs a person asks once."""

    _answer_searches(monkeypatch)
    _install_a_codex_cli(monkeypatch, tmp_path_factory.mktemp("cli"))
    asked: dict[MessageId, str] = {}
    with StreamingOrigin() as origin:
        turns = (
            code_tool_turn(
                "Use them.", _program(_CASES[group], origin.url("/hello"), outside)
            ),
            *["Used."] * 12,
        )
        async with scripted_inference(tmp_path, monkeypatch, turns):
            async with open_lane_host(tmp_path) as host:
                context = await (
                    permitted_workspace_context(host)
                    if group in _IN_A_WORKSPACE
                    else personal_context_id(host)
                )
                await _PREPARED.get(group, _nothing)(host, context, tmp_path)
                await post_directed_message(host, context, "Use them")
                while True:
                    state = await wait_for_context_state(
                        host_server_state(host.app),
                        context_id=context,
                        predicate=lambda current: bool(current.code_runs.settled)
                        or bool(_asking(current).keys() - asked.keys()),
                        what="the code to ask or to settle",
                    )
                    if state.code_runs.settled:
                        break
                    for card, operation in _asking(state).items():
                        if card not in asked:
                            asked[card] = operation
                            await _allow_once(host, context, card)
    settled = state.code_runs.settled[0]
    told = context_workspace_root(tmp_path, ContextId(context)) / "told.json"
    results = json.loads(told.read_text()) if told.exists() else {}
    assert settled.outcome is CodeRunOutcome.SUCCEEDED, (settled.detail, results)
    failed = [item for item in results.items() if item[1] is not True]
    why = [
        (str(operation.request.name), operation.error.developer.summary)
        for operation in state.operations.operations
        if operation.error is not None
    ]
    assert not failed, "\n".join(map(str, (*failed, *why)))
    assert results.keys() == _CASES[group].keys()
    assert list(asked.values()) == _ASKS.get(group, [])
    if group in _SAID:
        assert all(_SAID[group] in _card_body(state, card) for card in asked), [
            _card_body(state, card) for card in asked
        ]
    assert [
        path
        for path in tmp_path.rglob("*")
        if path.is_file()
        and path.name != "secrets.json"
        and _SECRET in path.read_bytes()
    ] == []
