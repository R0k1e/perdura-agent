"""A release that changes a Builtin keeps what a person configured for it."""

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import anyio
import pytest
from helpers.builtin_plugins import (
    builtins_with_edited_source,
    shipped_package_module,
)
from helpers.conversation_runs import (
    converse,
    permitted_personal_context,
    post_directed_message,
)
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, headers, open_lane_host
from helpers.queued_inference import execute_python_turn, scripted_inference
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.scripted_feishu_transport import ScriptedFeishuTransport
from perdura.abi.execution.run_phase import RunPhase
from perdura.bootstrap import application_host
from perdura.infra.plugin.package_archive import (
    CanonicalPluginPackage,
    build_canonical_plugin_package,
)
from perdura.infra.runtime.builtin_plugin_packages import (
    canonical_builtin_plugin_packages,
)
from perdura.kernel.actor.state import InstanceState
from perdura.kernel.run.models import SETTLED_RUN_PHASES
from perdura.primitive.identities import ContextId

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.plugins")]


def _account(enabled: bool, **fields: str) -> dict[str, object]:
    return {"profiles": [{"name": "main", "enabled": enabled, "fields": fields}]}


_FEISHU = {
    "profiles": [
        {
            "name": "main",
            "enabled": True,
            "fields": {
                "app_id": ScriptedFeishuTransport.app_id,
                "app_secret": "synthetic-app-secret",  # pragma: allowlist secret
            },
            "account_identity": {
                "principal": ScriptedFeishuTransport.app_id,
                "service": "https://open.feishu.cn",
            },
        }
    ]
}
# Every Builtin that holds an Instance configuration. Only Feishu has a local
# transport here, so the other accounts are saved without being connected.
_CONFIGURED: dict[str, dict[str, object]] = {
    "feishu": _FEISHU,
    "telegram": _account(False, token="123456:ABCDEF", poll_timeout="30"),
    "weixin": _account(False, account_id="account", token="synthetic-token"),
    "email": _account(
        True,
        email_address="main@example.test",
        imap_host="imap.example.test",
        imap_port="993",
        smtp_host="smtp.example.test",
        smtp_port="587",
        username="main",
        password="opaque-password",  # pragma: allowlist secret
    ),
    "tool-web": {"providers": ["tavily"]},
    "tool-mcp": {
        "servers": [
            {
                "name": "shared",
                "transport": "streamable-http",
                "url": "http://127.0.0.1:9/mcp",
            }
        ]
    },
    "tool-browser": {"headless": True, "has_touch": True},
    "llm-wiki": {"recall_score_threshold": 0.4},
}
_REFUSAL = "verification_token is required"
# Reads the subscription the Agent held when the Host stopped.
_WOKEN = execute_python_turn(
    "The time has come.", "fired = await tick.state()\nawait suspend()"
)
_WAIT = execute_python_turn("Wait for the next request.", "await suspend()")


class _Releases:
    """The Builtin content each Host start ships, and the Feishu service it reaches."""

    def __init__(self, root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self._root = root
        self._monkeypatch = monkeypatch
        self.shipped = canonical_builtin_plugin_packages()
        self.feishu = ScriptedFeishuTransport(monkeypatch)

    def edited(
        self, label: str, replacements: dict[str, dict[str, tuple[bytes, bytes]]]
    ) -> tuple[CanonicalPluginPackage, ...]:
        packages = builtins_with_edited_source(
            self._root / label,
            self.shipped,
            frozenset({*_CONFIGURED, "im"}),
            replacements=replacements,
        )
        feishu = next(item for item in packages if item.manifest.name == "feishu")
        self.feishu.serve(self._monkeypatch, shipped_package_module(feishu, "adapter"))
        return packages

    @asynccontextmanager
    async def open(
        self, store: Path, packages: tuple[CanonicalPluginPackage, ...]
    ) -> AsyncIterator[LaneHost]:
        self._monkeypatch.setattr(
            application_host, "shipped_builtin_plugin_packages", lambda: packages
        )
        # A start that connected no account left its end marker unread.
        while not self.feishu.incoming.empty():
            self.feishu.incoming.get_nowait()
        async with open_lane_host(store) as host:
            try:
                yield host
            finally:
                self.feishu.close()


def _instance(host: LaneHost) -> InstanceState:
    return host_server_state(host.app).services.runtime.state


async def _catalog(host: LaneHost) -> dict[str, object]:
    catalog = await host.http.get("/ui-api/v1/plugins/catalog")
    assert catalog.status_code == 200, catalog.text
    return catalog.json()


async def _version(host: LaneHost, name: str) -> str:
    catalog = await _catalog(host)
    return next(
        item["latest_version"] for item in catalog["packages"] if item["name"] == name
    )


async def _binding(host: LaneHost, name: str) -> dict[str, object]:
    catalog = await _catalog(host)
    return next(
        item for item in catalog["bindings"]["instance"] if item["name"] == name
    )


async def _view(host: LaneHost, name: str) -> dict[str, object]:
    path = f"/ui-api/v1/plugins/{name}/{await _version(host, name)}/config"
    response = await host.http.get(path)
    assert response.status_code == 200, response.text
    view = response.json()
    # What the running Host reports about a connection is not configuration.
    view.pop("runtime_view")
    return view


async def _configure(
    host: LaneHost, name: str, values: dict[str, object], key: str
) -> None:
    written = await host.http.post(
        f"/ui-api/v1/plugins/{name}/{await _version(host, name)}/config",
        json={"values": values},
        headers=headers(key, key),
    )
    assert written.status_code == 200, written.text


async def _receives(releases: _Releases, host: LaneHost, message: str) -> None:
    """The account takes one inbound message as a conversation to connect."""

    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        await releases.feishu.message(message, "Discover this conversation")
    (discovered,) = _instance(host).gateways.im_discoveries
    assert discovered.header.account.account_identity == releases.feishu.app_id


async def _answers(host: LaneHost, context_id: str, text: str) -> None:
    """The waiting Context takes the message and goes on to wait again."""

    services = host_server_state(host.app)
    before = await services.services.runtime.snapshot(ContextId(context_id))
    await post_directed_message(host, context_id, text)
    after = await wait_for_context_state(
        services,
        context_id=context_id,
        predicate=lambda state: (
            len(state.steps) > len(before.steps)
            and state.steps[-1].terminal is not None
            and state.runs[-1].phase in SETTLED_RUN_PHASES
        ),
        what="the Context to take the message",
    )
    assert after.runs[-1].phase is RunPhase.WAITING, after.runs[-1].error
    assert after.steps[-1].terminal.error is None


async def _wakes(host: LaneHost, context_id: str) -> None:
    """The work that was waiting when the Host stopped goes on with what it held."""

    services = host_server_state(host.app)
    await services.services.runtime.snapshot(ContextId(context_id))
    after = await wait_for_context_state(
        services,
        context_id=context_id,
        predicate=lambda state: (
            len(state.steps) == 2 and state.steps[-1].terminal is not None
        )
        or state.runs[0].phase in SETTLED_RUN_PHASES - {RunPhase.WAITING},
        what="the waiting work to go on",
    )
    assert len(after.steps) == 2, after.runs[0].error
    assert after.steps[-1].terminal.error is None


async def _waiting_workspace(host: LaneHost) -> str:
    personal = await permitted_personal_context(host)
    await converse(host, personal, "Start the project.")
    (workspace_id,) = [
        str(entry.intent.context_id)
        for entry in _instance(host).contexts.entries
        if entry.intent.parent_context_id == ContextId(personal)
    ]
    await wait_for_context_state(
        host_server_state(host.app),
        context_id=workspace_id,
        predicate=lambda state: (
            bool(state.runs) and state.runs[-1].phase is RunPhase.WAITING
        ),
        what="the workspace to wait for its next request",
    )
    return workspace_id


# A discovered conversation starts a Personal Run too, which takes a spare turn.
_OPEN_WORKSPACE = (
    execute_python_turn(
        "Give the project its own workspace.",
        'await workspace.open("Keep this project going.")\nreturn',
    ),
    execute_python_turn(
        "Look again in a while.",
        # Long enough for the first Host to stop before the waiting Run is woken.
        "tick = await events.subscribe("
        "source=events.source.timer.every(20.0, max_fires=1), "
        "action=events.action.msg(text='wake'))\n"
        "await suspend()",
    ),
)


async def test_a_changed_builtin_goes_on_with_its_configuration_and_account(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = tmp_path / "instance"
    releases = _Releases(tmp_path, monkeypatch)
    earlier = releases.edited("earlier", {})
    async with scripted_inference(
        store, monkeypatch, (*_OPEN_WORKSPACE, _WOKEN, *(_WAIT,) * 3)
    ):
        async with releases.open(store, earlier) as host:
            for name, values in _CONFIGURED.items():
                await _configure(host, name, values, f"configure-{name}")
            saved = {name: await _view(host, name) for name in _CONFIGURED}
            workspace = await _waiting_workspace(host)
            before = _instance(host)

        async with releases.open(store, releases.shipped) as host:
            assert {name: await _view(host, name) for name in _CONFIGURED} == saved
            after = _instance(host)
            assert {
                item.name: (
                    item.config.values,
                    item.credential_admissions,
                    item.configuration_message_id,
                )
                for item in after.plugins.configurations
            } == {
                item.name: (
                    item.config.values,
                    item.credential_admissions,
                    item.configuration_message_id,
                )
                for item in before.plugins.configurations
            }
            assert after.settings.secret_bindings == before.settings.secret_bindings
            assert after.gateways.profiles == before.gateways.profiles
            await _wakes(host, workspace)
            await _receives(releases, host, "after-upgrade")
            await _answers(host, workspace, "Go on after the upgrade.")

        # Going back to content this Instance already ran binds it again.
        async with releases.open(store, earlier) as host:
            assert {name: await _view(host, name) for name in _CONFIGURED} == saved
            assert (await _binding(host, "feishu"))["content_digest"] == next(
                str(item.content_digest)
                for item in earlier
                if item.manifest.name == "feishu"
            )
            await _answers(host, workspace, "Go on after going back.")
        async with releases.open(store, releases.shipped) as host:
            assert {name: await _view(host, name) for name in _CONFIGURED} == saved


async def test_a_refused_configuration_is_kept_with_its_cause_until_it_is_accepted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = tmp_path / "instance"
    releases = _Releases(tmp_path, monkeypatch)
    shape = b"patch = IMPluginConfig.model_validate(dict(values))\n"
    refuse = (
        shape
        + b'        if manifest.name == "feishu" and patch.profiles:\n'
        + b'            raise ValueError("'
        + _REFUSAL.encode()
        + b'")\n'
    )
    refusing = releases.edited(
        "refusing", {"im": {"config_provider.py": (shape, refuse)}}
    )
    async with scripted_inference(
        store, monkeypatch, (*_OPEN_WORKSPACE, _WOKEN, *(_WAIT,) * 2)
    ):
        async with releases.open(store, releases.shipped) as host:
            await _configure(host, "feishu", _FEISHU, "configure-feishu")
            await _configure(host, "tool-mcp", _CONFIGURED["tool-mcp"], "configure-mcp")
            saved = {name: await _view(host, name) for name in ("feishu", "tool-mcp")}
            workspace = await _waiting_workspace(host)

        for _start in range(2):
            async with releases.open(store, refusing) as host:
                binding = await _binding(host, "feishu")
                assert binding["config_state"] == "required"
                assert binding["config_refusal"] == _REFUSAL
                view = await _view(host, "feishu")
                assert view["config_state"] == "required"
                assert view["refused_configuration"] == {
                    "refusal": _REFUSAL,
                    "values": saved["feishu"]["local_values"],
                }
                assert view["local_values"] == {}
                state = _instance(host)
                (profile,) = state.gateways.profiles
                failure = state.gateways.runtime_failure(profile.profile_id)
                assert failure is not None
                assert _REFUSAL in failure.error_message
                assert await _view(host, "tool-mcp") == saved["tool-mcp"]
                await _wakes(host, workspace)

        async with releases.open(store, releases.shipped) as host:
            assert await _view(host, "feishu") == saved["feishu"]
            assert (await _binding(host, "feishu"))["config_refusal"] is None
            await _receives(releases, host, "accepted-again")
            await _answers(host, workspace, "Go on.")


_MCP_SHAPE = b"patch = MCPSettingsPatch.model_validate(dict(values))\n"
# A release whose MCP Plugin no longer takes the server name that was saved.
_RESERVED_NAME = {
    "tool-mcp": {
        "config_provider.py": (
            _MCP_SHAPE,
            _MCP_SHAPE
            + b'        if any(server.name == "shared" for server in patch.servers):\n'
            + b'            raise ValueError("the name shared is reserved")\n',
        )
    }
}


def _renamed_server() -> dict[str, object]:
    return {
        "servers": [
            {
                "name": "renamed",
                "transport": "streamable-http",
                "url": "http://127.0.0.1:9/mcp",
            }
        ]
    }


async def test_configuring_a_refused_plugin_again_replaces_what_was_kept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = tmp_path / "instance"
    releases = _Releases(tmp_path, monkeypatch)
    refusing = releases.edited("refusing", _RESERVED_NAME)
    async with scripted_inference(store, monkeypatch, ()):
        async with releases.open(store, releases.shipped) as host:
            await _configure(host, "tool-mcp", _CONFIGURED["tool-mcp"], "configure-mcp")
        async with releases.open(store, refusing) as host:
            refused = await _view(host, "tool-mcp")
            assert refused["refused_configuration"] is not None
            await _configure(host, "tool-mcp", _renamed_server(), "configure-mcp-again")
            view = await _view(host, "tool-mcp")
            assert view["refused_configuration"] is None
            assert [item["name"] for item in view["values"]["servers"]] == ["renamed"]
        async with releases.open(store, refusing) as host:
            assert await _view(host, "tool-mcp") == view


async def test_a_context_goes_on_without_a_configuration_the_release_refuses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = tmp_path / "instance"
    releases = _Releases(tmp_path, monkeypatch)
    refusing = releases.edited("refusing", _RESERVED_NAME)

    async def view(host: LaneHost, context_id: str) -> dict[str, object]:
        path = f"/ui-api/v1/contexts/{context_id}/plugins/tool-mcp/config"
        response = await host.http.get(path)
        assert response.status_code == 200, response.text
        return response.json()

    async def patch(
        host: LaneHost, context_id: str, values: dict[str, object], key: str
    ) -> dict[str, object]:
        current = await view(host, context_id)
        written = await host.http.patch(
            f"/ui-api/v1/contexts/{context_id}/plugins/tool-mcp/config",
            json={"expected_revision": current["revision"], "values": values},
            headers=headers(key, key),
        )
        assert written.status_code == 200, written.text
        return written.json()["config"]

    reply = execute_python_turn("Take the message.", "return")
    async with scripted_inference(store, monkeypatch, (reply,) * 6):
        async with releases.open(store, releases.shipped) as host:
            personal = await permitted_personal_context(host)
            saved = await patch(host, personal, _CONFIGURED["tool-mcp"], "configure")
            await converse(host, personal, "Before the release.")

        for start in range(2):
            async with releases.open(store, refusing) as host:
                config = (await view(host, personal))["config"]
                assert config["config_state"] == "required"
                assert config["refused_configuration"] == {
                    "refusal": "the name shared is reserved",
                    "values": saved["local_values"],
                }
                assert config["local_values"] == {}
                await converse(host, personal, f"After the release, start {start}.")

        async with releases.open(store, releases.shipped) as host:
            # A release that accepts the kept values puts them back in effect.
            config = (await view(host, personal))["config"]
            assert config["local_values"] == saved["local_values"]
            assert config["refused_configuration"] is None

        async with releases.open(store, refusing) as host:
            again = await patch(host, personal, _renamed_server(), "configure-again")
            assert again["refused_configuration"] is None
            assert [item["name"] for item in again["values"]["servers"]] == ["renamed"]
            await converse(host, personal, "After configuring it again.")


def _ledger(root: Path, version: str, body: str) -> bytes:
    (root / "dev.perdura").mkdir(parents=True)
    (root / "plugin.json").write_text(
        json.dumps(
            {
                "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
                "name": "ledger",
                "version": version,
                "description": "A ledger a person installed.",
                "extensions": {
                    "dev.perdura": {
                        "abi": 1,
                        "entrypoint": "dev.perdura/plugin.py:register",
                        "config": {
                            "optional": [{"name": "endpoint", "label": "Endpoint"}]
                        },
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    (root / "dev.perdura" / "plugin.py").write_text(body, encoding="utf-8")
    return build_canonical_plugin_package(root).content


async def test_changed_content_of_an_installed_package_inherits_no_configuration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = tmp_path / "instance"
    releases = _Releases(tmp_path, monkeypatch)
    earlier = releases.edited("earlier", {})
    body = "def register(ctx):\n    return None\n"

    async def admit(host: LaneHost, content: bytes, key: str) -> int:
        admitted = await host.http.post(
            "/ui-api/v1/plugins/package",
            files={"file": ("package.zip", content, "application/zip")},
            headers=headers(key, key),
        )
        return admitted.status_code

    async def activate(host: LaneHost, version: str) -> None:
        key = f"activate-{version}"
        activated = await host.http.post(
            f"/ui-api/v1/plugins/ledger/{version}/activate",
            params={"scope": "instance"},
            headers=headers(key, key),
        )
        assert activated.status_code == 200, activated.text

    async def values(host: LaneHost, version: str) -> object:
        view = await host.http.get(f"/ui-api/v1/plugins/ledger/{version}/config")
        assert view.status_code == 200, view.text
        assert view.json()["refused_configuration"] is None
        return view.json()["local_values"]

    async with scripted_inference(store, monkeypatch, ()):
        async with releases.open(store, earlier) as host:
            first = _ledger(tmp_path / "first", "1.0.0", body)
            assert await admit(host, first, "admit-first") == 200
            await activate(host, "1.0.0")
            configured = {"endpoint": "https://ledger.example.test"}
            await _configure(host, "ledger", configured, "configure-ledger")
            changed = _ledger(tmp_path / "changed", "1.0.0", f"{body}# Changed.\n")
            assert await admit(host, changed, "admit-changed") >= 400

        async with releases.open(store, releases.shipped) as host:
            # The release changed every Builtin; the installed package is pinned.
            assert await values(host, "1.0.0") == configured
            second = _ledger(tmp_path / "second", "1.1.0", f"{body}# Changed.\n")
            assert await admit(host, second, "admit-second") == 200
            assert await values(host, "1.0.0") == configured
            await activate(host, "1.1.0")
            assert await values(host, "1.1.0") == {}
            assert _instance(host).plugins.stored_configuration("ledger") is None

        async with releases.open(store, earlier) as host:
            assert await values(host, "1.1.0") == {}
