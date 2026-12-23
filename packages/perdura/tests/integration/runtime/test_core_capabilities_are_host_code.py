"""Core plugins are part of the running Host, not packages a Context admits.

A Context keeps no definition pin for them and its views take no package of
their own, and a Host whose core source changed goes on with what it left.
"""

from __future__ import annotations

from pathlib import Path

import psutil
import pytest
from helpers.builtin_plugins import builtins_with_edited_source, ship_builtins
from helpers.conversation_runs import personal_context_id, post_directed_message
from helpers.host_context_observation import (
    wait_for_context_state,
    wait_for_parked,
)
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, headers, open_lane_host
from helpers.instance_cache import plugin_package_root_store_for_tests
from helpers.queued_inference import (
    code_tool_turn,
    execute_python_turn,
    scripted_inference,
)
from perdura.app import context_plugin_use_cases
from perdura.infra.runtime.builtin_plugin_packages import (
    canonical_builtin_plugin_packages,
)
from perdura.kernel.context.code_run_state import CodeRunOutcome, InferencePhase
from perdura.kernel.context.state import ContextState
from perdura.kernel.core_plugins import CORE_PLUGINS
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import ContextId
from perdura.sdk import ContextCreateRequest, ContextCreateSpec
from returns.result import Success

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.plugins")]

_RUNS_ON = "import asyncio\nawait asyncio.Event().wait()"
_CONTEXTS = 20


async def _open_answered_context(host: LaneHost, index: int) -> ContextId:
    created = await host.sdk.contexts.create(
        ContextCreateRequest(
            instructions="Answer once.",
            spec=ContextCreateSpec(model_id="fake-model", mcp_servers=()),
        ),
        idempotency_key=IdempotencyKey(f"answered-{index}"),
    )
    assert isinstance(created, Success), created
    context_id = ContextId(created.unwrap().context_id)
    await wait_for_parked(host_server_state(host.app), context_id=str(context_id))
    return context_id


def _held_package_files(root: Path) -> int:
    """The descriptors this process holds on package roots and their locks."""

    packages = str(root.resolve())
    return sum(
        1 for item in psutil.Process().open_files() if item.path.startswith(packages)
    )


async def test_contexts_pin_no_core_plugin_and_their_views_hold_no_descriptor_each(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    packages = plugin_package_root_store_for_tests().root
    async with scripted_inference(
        tmp_path / "instance", monkeypatch, ("Done.",) * _CONTEXTS
    ):
        async with open_lane_host(tmp_path / "instance") as host:
            contexts = [await _open_answered_context(host, index) for index in range(2)]
            held_by_two = _held_package_files(packages)
            contexts += [
                await _open_answered_context(host, index)
                for index in range(2, _CONTEXTS)
            ]
            assert held_by_two > 0
            assert _held_package_files(packages) == held_by_two
            for context_id in (contexts[0], contexts[-1]):
                state = await host_server_state(host.app).services.runtime.current(
                    context_id
                )
                admission = state.code_runs.admissions[-1]
                configuration = state.inference_configuration(
                    admission.configuration_ref.sha256
                )
                bound = {
                    plugin.name
                    for plugin in configuration.plugins
                    if plugin.binding is not None
                }
                assert bound >= CORE_PLUGINS
                assert {item.name for item in state.definition_pins} == (
                    bound - CORE_PLUGINS
                )


def _new_code_ran(state: ContextState) -> bool:
    return (
        len(state.code_runs.settled) == 2
        and state.code_runs.active_inference() is None
        and not state.code_runs.running
    )


async def test_an_unfinished_code_run_is_recovered_after_core_source_changed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    shipped = canonical_builtin_plugin_packages()
    earlier = builtins_with_edited_source(tmp_path / "earlier", shipped, CORE_PLUGINS)
    store = tmp_path / "instance"
    ship_builtins(monkeypatch, tmp_path / "old-install", earlier)
    first = (
        code_tool_turn("Start the job.", _RUNS_ON, background=True),
        "The job runs.",
    )
    async with scripted_inference(store, monkeypatch, first):
        async with open_lane_host(store) as host:
            context = await personal_context_id(host)
            await post_directed_message(host, context, "Start a job")
            await wait_for_context_state(
                host_server_state(host.app),
                context_id=context,
                predicate=lambda state: len(state.code_runs.running) == 1
                and state.code_runs.active_inference() is None,
                what="the job to run after the inference ended",
            )

    ship_builtins(monkeypatch, tmp_path / "new-install", shipped)
    after = (
        execute_python_turn(
            "Use a core plugin.",
            "await work.create(goal='Report the job', done_when='It is reported')",
        ),
        "The job stopped with the Host.",
    )
    async with scripted_inference(store, monkeypatch, after):
        async with open_lane_host(store) as host:
            await host_server_state(host.app).services.runtime.current(
                ContextId(context)
            )
            state = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context,
                predicate=_new_code_ran,
                what="the interrupted job to be read and new code to run",
            )
    assert [code.outcome for code in state.code_runs.settled] == [
        CodeRunOutcome.INTERRUPTED,
        CodeRunOutcome.SUCCEEDED,
    ]
    assert len(state.work.items) == 1
    last = state.code_runs.admissions[-1]
    assert last.lifecycle is not None
    assert last.lifecycle.phase is InferencePhase.SUCCEEDED
    assert {
        item.name: item.content_digest
        for item in state.record.declarations.plugin_bindings
        if item.name in CORE_PLUGINS
    } == {
        item.manifest.name: item.content_digest
        for item in shipped
        if item.manifest.name in CORE_PLUGINS
    }


async def _plugin_view(host: LaneHost, context: str) -> dict[str, object]:
    response = await host.http.get(f"/ui-api/v1/contexts/{context}/plugins")
    assert response.status_code == 200, response.text
    return response.json()


async def test_a_stored_disable_of_a_core_plugin_has_no_effect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = tmp_path / "instance"
    disabled = ("tool-events", "tool-work")
    async with scripted_inference(store, monkeypatch, ()):
        with monkeypatch.context() as earlier:
            # An earlier release let a Context disable these.
            earlier.setattr(
                context_plugin_use_cases,
                "require_context_disable_allowed",
                lambda *arguments: None,
            )
            async with open_lane_host(store) as host:
                context = await personal_context_id(host)
                for name in disabled:
                    view = await _plugin_view(host, context)
                    response = await host.http.patch(
                        f"/ui-api/v1/contexts/{context}/plugins/{name}/binding",
                        json={
                            "expected_revision": view["revision"],
                            "decision": "disable",
                        },
                        headers=headers(f"disable-{name}", f"disable-{name}-key"),
                    )
                    assert response.status_code == 200, response.text

    use = execute_python_turn(
        "Use work and events.",
        "await work.create(goal='Report it', done_when='It is reported')\n"
        "await events.list_subscriptions()",
    )
    async with scripted_inference(store, monkeypatch, (use, "Done.")):
        async with open_lane_host(store) as host:
            await post_directed_message(host, context, "Track the report")
            state = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context,
                predicate=lambda state: len(state.code_runs.settled) == 1
                and state.code_runs.active_inference() is None,
                what="code to use work and events",
            )
    (code,) = state.code_runs.settled
    assert code.outcome is CodeRunOutcome.SUCCEEDED, code.detail
    assert len(state.work.items) == 1
    declarations = state.record.declarations
    assert set(declarations.disabled_plugins) == set(disabled)
    assert not {item.name for item in declarations.plugin_bindings} & set(disabled)
