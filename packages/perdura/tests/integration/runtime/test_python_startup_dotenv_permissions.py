"""A filesystem none on a workspace dotenv does not stop Python startup."""

from pathlib import Path

import pytest
from helpers.conversation_runs import permitted_personal_context
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import headers, open_lane_host
from helpers.queued_inference import (
    execute_python_turn,
    return_expression,
    scripted_inference,
)
from helpers.tool_sandbox_lane_support import patch_context_permission_rules
from perdura.abi.plugin.permission import (
    FilesystemPermissionObject,
    ObjectPermissionRuleDraft,
    PermissionRuleLifetime,
    PermissionRulesDraft,
)
from perdura.kernel.context.inference_reading import inference_read_facts
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID
from perdura.kernel.run.models import SETTLED_RUN_PHASES
from perdura.primitive.identities import ContextId
from perdura.sdk import (
    FilesystemNamespace,
    PermissionLevel,
)

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = pytest.mark.contract_family("runtime.execution")


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The queued program only writes a literal marker beneath its actual workspace and then returns; dotenv contents are fixed fixture data, not a process or dependency acquisition script.",
)
async def test_a_workspace_dotenv_none_does_not_stop_python_startup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    store = tmp_path / "instance"
    folder = tmp_path / "workspace"
    folder.mkdir()
    dotenv = folder / ".env"
    dotenv.write_text("STARTUP_REFUSED_VALUE=not-admitted\n", encoding="utf-8")
    marker = folder / "python-started.marker"
    programs = (
        execute_python_turn(
            "Record that Python startup completed.",
            '(me.workspace / "python-started.marker").write_text("started")',
        ),
        execute_python_turn("Finish the startup probe.", return_expression()),
    )
    async with scripted_inference(store, monkeypatch, programs) as inference:
        async with open_lane_host(store) as host:
            personal = await permitted_personal_context(host)
            await patch_context_permission_rules(
                host.http,
                personal,
                PermissionRulesDraft(
                    rules=(
                        ObjectPermissionRuleDraft(
                            object=FilesystemPermissionObject(
                                instance_id=LOCAL_INSTANCE_ID,
                                namespace=FilesystemNamespace.HOST,
                                owner_context_id=None,
                                path=str(dotenv.resolve()),
                            ),
                            level=PermissionLevel.NONE,
                            lifetime=PermissionRuleLifetime.CONTINUING,
                        ),
                    ),
                ),
                idempotency_key="deny-startup-dotenv",
            )
            created = await host.http.post(
                "/ui-api/v1/contexts",
                json={
                    "name": "Denied startup",
                    "instructions": "Run the startup probe",
                    "folder": str(folder),
                },
                headers=headers("dotenv-startup-context", "dotenv-startup-context"),
            )
            assert created.status_code == 200, created.text
            owner = ContextId(created.json()["context_id"])
            await wait_for_context_state(
                host_server_state(host.app),
                context_id=str(owner),
                predicate=lambda state: bool(inference_read_facts(state))
                and all(
                    fact.phase in SETTLED_RUN_PHASES
                    for fact in inference_read_facts(state)
                ),
                what="the workspace startup to finish",
            )
            state = host_server_state(host.app).services.runtime.resident_state(owner)
            facts = inference_read_facts(state)
            assert facts
            assert all(fact.error is None for fact in facts), facts
            # The stored filesystem none is not admission. Startup reads the
            # ordinary workspace dotenv and the queued program runs.
            assert marker.read_text(encoding="utf-8") == "started"
            assert inference.request_count >= 1
