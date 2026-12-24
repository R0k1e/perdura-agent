"""An inference a stop left unfinished goes on with the Builtins the next release ships."""

from __future__ import annotations

from pathlib import Path

import anyio
import pytest
from helpers.builtin_plugins import builtins_with_edited_source
from helpers.conversation_runs import (
    permitted_personal_context,
    personal_context_id,
    post_directed_message,
)
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.queued_inference import QueuedInferenceServer, scripted_inference
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.bootstrap import application_host
from perdura.infra.plugin.package_archive import CanonicalPluginPackage
from perdura.infra.runtime.builtin_plugin_packages import (
    canonical_builtin_plugin_packages,
)
from perdura.kernel.context.code_run_state import InferenceAdmission, InferencePhase
from perdura.kernel.context.state import ContextState

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.plugins")]

_EDITED = frozenset({"claude-code-provider", "litellm", "weixin"})
_ANSWERS = ("The answer.",) * 8


def _ship(
    monkeypatch: pytest.MonkeyPatch, packages: tuple[CanonicalPluginPackage, ...]
) -> None:
    monkeypatch.setattr(
        application_host, "shipped_builtin_plugin_packages", lambda: packages
    )


def _latest(state: ContextState) -> InferenceAdmission | None:
    admissions = state.code_runs.admissions
    return admissions[-1] if admissions else None


def _settled_phase(state: ContextState) -> InferencePhase | None:
    latest = _latest(state)
    if latest is None or latest.lifecycle is None:
        return None
    phase = latest.lifecycle.phase
    return None if phase is InferencePhase.QUEUED else phase


async def _stop_with_an_unfinished_run(
    store: Path, inference: QueuedInferenceServer, *, requested: bool
) -> str:
    """Stop a Host whose inference was admitted, or whose model request is open."""

    inference.hold_first_response()
    async with open_lane_host(store) as host:
        context_id = await permitted_personal_context(host)
        await post_directed_message(host, context_id, "Hello")
        stopped = await wait_for_context_state(
            host_server_state(host.app),
            context_id=context_id,
            predicate=lambda state: _latest(state) is not None,
            what="the inference to be admitted",
        )
        if requested:
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                while not inference.received_payloads:
                    await anyio.sleep(0.01)
        assert _settled_phase(stopped) is None
    inference.release_first_response()
    return context_id


async def _settled(store: Path, context_id: str) -> ContextState:
    async with open_lane_host(store) as host:
        assert await personal_context_id(host) == context_id
        state = await wait_for_context_state(
            host_server_state(host.app),
            context_id=context_id,
            predicate=lambda state: _settled_phase(state) is not None,
            what="the unfinished inference to end",
        )
        history = await host.http.get(
            f"/ui-api/v1/contexts/{context_id}/history/messages"
        )
        assert history.status_code == 200, history.text
        return state


@pytest.mark.parametrize("requested", [False, True], ids=["admitted", "requested"])
async def test_an_inference_goes_on_with_the_shipped_builtins(
    requested: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    shipped = canonical_builtin_plugin_packages()
    store = tmp_path / "instance"
    _ship(monkeypatch, builtins_with_edited_source(tmp_path / "old", shipped, _EDITED))
    async with scripted_inference(store, monkeypatch, _ANSWERS) as inference:
        context_id = await _stop_with_an_unfinished_run(
            store, inference, requested=requested
        )
        _ship(monkeypatch, shipped)
        state = await _settled(store, context_id)
    latest = _latest(state)
    assert latest is not None and latest.lifecycle is not None
    assert _settled_phase(state) is InferencePhase.SUCCEEDED, latest.lifecycle.failure
    configuration = state.inference_configuration(latest.configuration_ref.sha256)
    assert {
        plugin.name: plugin.binding.content_digest
        for plugin in configuration.plugins
        if plugin.binding is not None
    } == {package.manifest.name: package.content_digest for package in shipped}


async def test_an_inference_goes_on_without_a_builtin_the_release_dropped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    shipped = canonical_builtin_plugin_packages()
    store = tmp_path / "instance"
    _ship(monkeypatch, shipped)
    async with scripted_inference(store, monkeypatch, _ANSWERS) as inference:
        context_id = await _stop_with_an_unfinished_run(
            store, inference, requested=False
        )
        _ship(
            monkeypatch,
            tuple(item for item in shipped if item.manifest.name != "weixin"),
        )
        state = await _settled(store, context_id)
    latest = _latest(state)
    assert latest is not None and latest.lifecycle is not None
    assert _settled_phase(state) is InferencePhase.SUCCEEDED, latest.lifecycle.failure
