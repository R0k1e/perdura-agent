"""Canonical release preserves a populated Instance when a builtin retires."""

import json
import sys
from contextlib import contextmanager
from pathlib import Path

import anyio
import pytest
from helpers.context_completion import run_outcome
from helpers.context_view import view_context
from helpers.host_context_observation import wait_for_personal_context
from helpers.http_sdk_lane_app import (
    LaneHost,
    application_services,
    headers,
    open_lane_host,
)
from helpers.queued_inference import (
    execute_python_turn,
    return_expression,
    scripted_inference,
)
from helpers.subprocess_environment import subprocess_environment
from helpers.tool_sandbox_lane_support import execute_agent_program
from perdura.app.plugin.package import CanonicalPluginPackage
from perdura.bootstrap import application_host
from perdura.infra.plugin.package_root_store import PluginPackageRootStore
from perdura.infra.runtime.builtin_plugin_packages import (
    canonical_builtin_plugin_packages,
    open_builtin_plugin_package_snapshot,
)
from perdura.kernel.context.resolution import ResolvedContext
from perdura.primitive.identities import ContextId

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.host")]


async def _inference_configurations(
    host: LaneHost, context_id: ContextId
) -> tuple[ResolvedContext, ...]:
    runtime = application_services(host).runtime
    view = await view_context(runtime, context_id)
    # A reopened Host reads an ended Inference's configuration only when asked.
    return tuple(
        [
            await runtime.contexts.read_inference_configuration(
                context_id, inference.origin.operation_id
            )
            for inference in view.inferences
        ]
    )


async def test_release_retired_builtin_before_reopen_preserves_personal_history(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    instance = tmp_path / "instance"
    old_source = tmp_path / "old-builtins" / "observability"
    extension = old_source / "dev.perdura"
    extension.mkdir(parents=True)
    (extension / "plugin.py").write_text("def register(ctx):\n    return None\n")
    (old_source / "plugin.json").write_text(
        json.dumps(
            {
                "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
                "name": "observability",
                "version": "1.0.0",
                "description": "Retired builtin package identity fixture",
                "extensions": {
                    "dev.perdura": {
                        "abi": 1,
                        "entrypoint": "dev.perdura/plugin.py:register",
                    }
                },
            }
        )
    )

    # A settings-only command commits privacy policy before either resident opens.
    configured = await anyio.run_process(
        [
            sys.executable,
            "-m",
            "perdura",
            "--instance",
            str(instance),
            "settings",
            "set",
            "--no-trace-enabled",
            "--retention-max-diagnostics",
            "800",
            "--no-evaluation-preset",
        ],
        env=subprocess_environment(),
        check=False,
    )
    assert configured.returncode == 0, configured.stderr.decode()
    assert tuple(instance.glob("traces.db*")) == ()

    @contextmanager
    def old_builtin_snapshot(
        package_roots: PluginPackageRootStore,
        packages: tuple[CanonicalPluginPackage, ...],
    ):
        with open_builtin_plugin_package_snapshot(package_roots, packages) as current:
            with open_builtin_plugin_package_snapshot(
                package_roots,
                packages=canonical_builtin_plugin_packages(old_source.parent),
            ) as retired:
                yield (*current, *retired)

    async with scripted_inference(
        instance,
        monkeypatch,
        (
            execute_python_turn(
                "Record settled evidence before retiring diagnostics.",
                return_expression("{'retired': True}"),
            ),
        ),
    ):
        with monkeypatch.context() as old_host:
            old_host.setattr(
                application_host,
                "open_builtin_plugin_package_snapshot",
                old_builtin_snapshot,
            )
            async with open_lane_host(instance) as host:
                personal = await wait_for_personal_context(application_services(host))
                settled = await execute_agent_program(
                    host.sdk, "Retain settled diagnostics retirement evidence"
                )
                assert settled.output == {"retired": True}
                evidence = await host.http.get(
                    f"/ui-api/v1/contexts/{settled.context_id}/inferences"
                )
                assert evidence.status_code == 200, evidence.text
                (execution,) = evidence.json()["items"]
                execution_id = execution["inference_id"]
                settled_plugins = await host.http.get(
                    f"/ui-api/v1/contexts/{settled.context_id}/plugins"
                )
                assert settled_plugins.status_code == 200, settled_plugins.text
                if any(
                    item["name"] == "observability"
                    and item["local_binding"] is not None
                    for item in settled_plugins.json()["bindings"]
                ):
                    released_work = await host.http.patch(
                        f"/ui-api/v1/contexts/{settled.context_id}/plugins/observability/binding",
                        headers=headers(
                            "release-settled-work-pin", "release-settled-work-pin"
                        ),
                        json={
                            "expected_revision": settled_plugins.json()["revision"],
                            "decision": "release",
                        },
                    )
                    assert released_work.status_code == 200, released_work.text
                plugins_path = f"/ui-api/v1/contexts/{personal}/plugins"
                listed = await host.http.get(plugins_path)
                assert listed.status_code == 200, listed.text
                bindings = listed.json()
                retiring = next(
                    item
                    for item in bindings["bindings"]
                    if item["name"] == "observability"
                )
                assert retiring["local_binding"] is not None
                bound = await host.http.patch(
                    f"{plugins_path}/observability/binding",
                    headers=headers(
                        "record-old-observability-pin", "record-old-observability-pin"
                    ),
                    json={
                        "expected_revision": bindings["revision"],
                        "decision": "bind",
                        "version": "1.0.0",
                    },
                )
                assert bound.status_code == 200, bound.text
                bindings = bound.json()
                old_pin = next(
                    item["local_binding"]
                    for item in bindings["bindings"]
                    if item["name"] == "observability"
                )
                settled_id = ContextId(str(settled.context_id))
                kept = await _inference_configurations(host, settled_id)
                assert [
                    "observability" in {plugin.name for plugin in configuration.plugins}
                    for configuration in kept
                ] == [True]
                context_settings = await host.http.get(
                    f"/ui-api/v1/contexts/{personal}/settings"
                )
                assert context_settings.status_code == 200, context_settings.text
                refused = await host.http.patch(
                    f"/ui-api/v1/contexts/{personal}/settings",
                    headers=headers(
                        "capture-is-instance-only", "capture-is-instance-only"
                    ),
                    json={
                        "expected_revision": context_settings.json()["revision"],
                        "patch": {"diagnostics": {"trace_enabled": True}},
                    },
                )
                assert refused.status_code == 400, refused.text
                released = await host.http.patch(
                    f"{plugins_path}/observability/binding",
                    headers=headers("retire-observability", "retire-observability"),
                    json={
                        "expected_revision": bindings["revision"],
                        "decision": "release",
                    },
                )
                assert released.status_code == 200, released.text
                history_path = f"/ui-api/v1/contexts/{personal}/history/messages"
                history = await host.http.get(history_path, params={"limit": 200})
                assert history.status_code == 200, history.text
                retained = history.json()["records"]
                assert any(
                    record["message_name"] == "context.plugin_released"
                    for record in retained
                )

    # The new source contains no retired package; reopening retains its raw history.
    async with open_lane_host(instance) as reopened:
        assert (
            await wait_for_personal_context(application_services(reopened)) == personal
        )
        history = await reopened.http.get(history_path, params={"limit": 200})
        assert history.status_code == 200, history.text
        assert history.json()["records"][: len(retained)] == retained
        plugins = await reopened.http.get(plugins_path)
        assert plugins.status_code == 200, plugins.text
        remaining = tuple(item["local_binding"] for item in plugins.json()["bindings"])
        assert old_pin not in remaining
        # What the settled Inference ran under does not follow the new source.
        assert await _inference_configurations(reopened, settled_id) == kept
        settings = application_services(reopened).runtime.state.settings
        assert (
            settings.trace_enabled,
            settings.retention_max_diagnostics,
            settings.evaluation_preset,
        ) == (False, 800, False)
        old_result = run_outcome(
            await view_context(
                application_services(reopened).runtime,
                ContextId(str(settled.context_id)),
            )
        )
        assert old_result.output == {"retired": True}
        retained_run = await reopened.http.get(
            f"/ui-api/v1/contexts/{settled.context_id}/inferences/{execution_id}/observability"
        )
        assert retained_run.status_code == 200, retained_run.text
        diagnostics = await reopened.http.get("/ui-api/v1/diagnostics/usage")
        assert diagnostics.status_code == 200, diagnostics.text
        settings_document = await reopened.http.get("/ui-api/v1/settings/instance")
        assert settings_document.status_code == 200, settings_document.text
        native_fields = {
            field["key"]: field for field in settings_document.json()["fields"]
        }
        assert native_fields["diagnostics.trace_enabled"]["effective_value"] is False
        assert (
            native_fields["diagnostics.retention_max_diagnostics"]["effective_value"]
            == 800
        )
        assert (
            native_fields["diagnostics.evaluation_preset"]["effective_value"] is False
        )
        assert (
            native_fields["diagnostics.trace_enabled"]["metadata"]["restart_required"]
            is True
        )
        assert {
            key: native_fields[key]["depends_on"]
            for key in (
                "diagnostics.trace_enabled",
                "diagnostics.retention_max_diagnostics",
                "diagnostics.evaluation_preset",
            )
        } == {
            "diagnostics.trace_enabled": None,
            "diagnostics.retention_max_diagnostics": "diagnostics.trace_enabled",
            "diagnostics.evaluation_preset": "diagnostics.trace_enabled",
        }
        traces = await reopened.http.get("/ui-api/v1/diagnostics/traces")
        assert traces.status_code == 200, traces.text
        assert traces.json() == []
