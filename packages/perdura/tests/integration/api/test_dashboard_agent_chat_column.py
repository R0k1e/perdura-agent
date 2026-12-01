"""The Agent chat docks beside the page in a real browser on a real Host."""

from __future__ import annotations

from pathlib import Path

import anyio
import pytest
from helpers.app_plugins import APP_PLUGIN, APP_VERSION, ship_app_plugin
from helpers.http_app import create_test_http_app, http_app_token
from helpers.queued_inference import scripted_inference
from helpers.served_http_app import serve_http_app, served_app_client
from helpers.subprocess_environment import node_executable, subprocess_environment
from perdura.abi.plugin.ui import plugin_display_name
from pydantic import BaseModel, ConfigDict

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("public.api")]

_PERSONAL_AGENT = {"en-US": "Perdura", "zh-CN": "Perdura"}
_CONVERSATION_TAB = {"en-US": "Conversation", "zh-CN": "对话"}
_WORKSPACE_A = "Household"
_WORKSPACE_B = "Errands"
# An app is titled with its Plugin's display name.
_APP_TITLE = plugin_display_name(APP_PLUGIN)


class _FirstUse(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    conversation_in_center: bool
    composer_visible: bool
    examples: int
    column_shown: bool
    status_shown: bool
    empty_workspaces_shown: bool
    chat_toggle_shown: bool


class _Link(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    center: str | None
    has_context: bool


class _Sheet(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    x: float
    width: float
    bottom: float
    height: float


class _Box(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    x: float
    y: float
    width: float
    height: float


class _Gutters(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    page: float
    top: float
    right: float
    bottom: float


class _Choice(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    label: str
    current: bool


class _Column(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    main_width_closed: float
    main_width_open: float
    column_starts_after_page: bool
    column_gutters: _Gutters
    toggle_closed: _Box
    toggle_open: _Box
    home_title: str
    home_selector_shown: bool
    home_status_state: str
    workspace_tabs: tuple[str, ...]
    choices_on_workspace: tuple[_Choice, ...]
    switched_title: str
    switched_draft: str
    choices_while_switched: tuple[_Choice, ...]
    draft_after_switching_back: str
    title_on_other_workspace: str
    width_before_drag: float
    width_after_drag: float
    width_after_reload: float
    workspace_draft_after_reload: str
    app_heading: str
    app_workspace: str
    app_frame_shown: bool
    center_after_back: str | None
    workspace_link: _Link
    main_width_after_close: float
    narrow_sheet: _Sheet


@local_launch_effect(
    LaunchEffect.PREPARED_RUNTIME,
    reason="Run the checked-in agentChatColumnFlow.mjs browser observation with prepared Node, Playwright and Chromium against the scratch test server; the runner and authentication helper issue browser/API operations, not package installation.",
)
async def _browser(token: str, *arguments: str) -> bytes:
    completed = await anyio.run_process(
        [
            node_executable(),
            "apps/dashboard-web/tests/integration/agentChatColumnFlow.mjs",
            *arguments,
        ],
        env={
            **subprocess_environment(also_forwarding={"PERDURA_BROWSER_CAPTURE_DIR"}),
            "PERDURA_TEST_API_TOKEN": token,
        },
        check=False,
    )
    assert completed.returncode == 0, completed.stderr.decode("utf-8")[-4000:]
    return completed.stdout


@pytest.mark.parametrize("locale", ["en-US", "zh-CN"])
async def test_the_agent_chat_docks_beside_the_page_and_follows_it(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    locale: str,
) -> None:
    ship_app_plugin(tmp_path / "authored", monkeypatch)
    store_root = tmp_path / "instance"
    async with scripted_inference(
        store_root, monkeypatch, ("Setup verification succeeded.",)
    ) as inference:
        app = create_test_http_app(store_root)
        async with app.router.lifespan_context(app):
            async with serve_http_app(app) as base_url:
                token = http_app_token(app)
                async with served_app_client(base_url, token=token) as raw:
                    setup = await raw.post(
                        "/ui-api/v1/setup/config",
                        headers={"Idempotency-Key": "chat-column-setup"},
                        json={
                            "models": {
                                "default_model_id": "fake-model",
                                "models": [
                                    {
                                        "model_id": "fake-model",
                                        "model_name": "fake-model",
                                        "protocol": "openai",
                                        "api_base": f"http://127.0.0.1:{inference.port}/v1",
                                        "api_key": "local-test-key",  # pragma: allowlist secret
                                    }
                                ],
                            }
                        },
                    )
                    assert setup.status_code == 200, setup.text
                    completed = await raw.post(
                        "/ui-api/v1/setup/complete",
                        headers={"Idempotency-Key": "chat-column-complete"},
                    )
                    assert completed.status_code == 200, completed.text

                    # While Home has no content the conversation is its center.
                    first_use = _FirstUse.model_validate_json(
                        await _browser(token, "first-use", base_url, locale)
                    )
                    assert first_use == _FirstUse(
                        conversation_in_center=True,
                        composer_visible=True,
                        examples=4,
                        column_shown=False,
                        status_shown=False,
                        empty_workspaces_shown=False,
                        chat_toggle_shown=False,
                    )

                    workspaces: dict[str, str] = {}
                    for name in (_WORKSPACE_A, _WORKSPACE_B):
                        created = await raw.post(
                            "/ui-api/v1/contexts",
                            json={"name": name},
                            headers={"Idempotency-Key": f"chat-column-{name}"},
                        )
                        assert created.status_code == 200, created.text
                        workspaces[name] = created.json()["context_id"]
                    keeper = workspaces[_WORKSPACE_A]
                    plugins = await raw.get(f"/ui-api/v1/contexts/{keeper}/plugins")
                    assert plugins.status_code == 200, plugins.text
                    bound = await raw.patch(
                        f"/ui-api/v1/contexts/{keeper}/plugins/{APP_PLUGIN}/binding",
                        json={
                            "expected_revision": plugins.json()["revision"],
                            "decision": "bind",
                            "version": APP_VERSION,
                        },
                        headers={"Idempotency-Key": "chat-column-bind-app"},
                    )
                    assert bound.status_code == 200, bound.text

                    seen = _Column.model_validate_json(
                        await _browser(
                            token,
                            "column",
                            base_url,
                            locale,
                            _WORKSPACE_A,
                            _WORKSPACE_B,
                            _APP_TITLE,
                        )
                    )

    personal = _PERSONAL_AGENT[locale]
    # Opening the chat narrows the page; the column sits to its right, never over it.
    assert seen.main_width_open < seen.main_width_closed
    assert seen.column_starts_after_page is True
    # The column is inset by one gutter from the page and from the window.
    gutters = seen.column_gutters
    assert gutters.page > 0
    assert all(
        abs(gutter - gutters.page) <= 1
        for gutter in (gutters.top, gutters.right, gutters.bottom)
    )
    # Opening and closing are one control in one place.
    assert seen.toggle_open == seen.toggle_closed, (
        seen.toggle_open,
        seen.toggle_closed,
    )
    # The column talks to the page's Agent and always states what it is doing.
    assert seen.home_title == personal
    assert seen.home_selector_shown is False
    assert seen.home_status_state == "idle"
    assert _CONVERSATION_TAB[locale] not in seen.workspace_tabs
    # On a workspace the title chooses between that workspace's Agent and the Personal Agent.
    assert seen.choices_on_workspace == (
        _Choice(label=personal, current=False),
        _Choice(label=_WORKSPACE_A, current=True),
    )
    assert seen.switched_title == personal
    assert seen.choices_while_switched == (
        _Choice(label=personal, current=True),
        _Choice(label=_WORKSPACE_A, current=False),
    )
    assert seen.title_on_other_workspace == _WORKSPACE_B
    # Drafts stay with their conversation across switching and reload.
    assert seen.switched_draft == "A draft for the Personal Agent"
    assert seen.draft_after_switching_back == "A draft for the workspace Agent"
    assert seen.workspace_draft_after_reload == "A draft for the workspace Agent"
    # The divider resizes the column and the width survives a reload.
    assert seen.width_after_drag > seen.width_before_drag + 60
    assert abs(seen.width_after_reload - seen.width_after_drag) <= 1
    # An app opens as its own page and the chat talks to its workspace.
    assert seen.app_heading == _APP_TITLE
    assert seen.app_workspace == _WORKSPACE_A
    assert seen.app_frame_shown is True
    assert seen.center_after_back == "apps"
    assert seen.workspace_link == _Link(center="work", has_context=True)
    # Closing gives the page its full width back.
    assert abs(seen.main_width_after_close - seen.main_width_closed) <= 1
    # A narrow screen shows the chat as a full-width sheet from the bottom.
    assert seen.narrow_sheet.x == 0
    assert seen.narrow_sheet.width == 390
    assert abs(seen.narrow_sheet.bottom - 844) <= 1
    assert seen.narrow_sheet.height < 844
