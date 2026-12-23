"""One built-in Skill builds an app: its UI guidance is a reference the Agent reads."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from helpers.context_completion import RunOutcomeStatus, wait_for_context_completion
from helpers.http_app import (
    open_test_http_client,
    read_test_context_step_context,
    read_test_context_steps,
)
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    execute_python_turn,
    scripted_inference,
    written_report_return,
)
from helpers.tool_sandbox_lane_support import read_written_json_object
from perdura.abi.execution.process_boundary import SandboxMode
from perdura.infra.runtime.builtin_plugin_packages import builtin_plugins_root
from perdura.sdk import (
    ContextCreateRequest,
    ContextCreateSpec,
    ContextId,
    IdempotencyKey,
)
from returns.result import Success

_SKILL_ROOT = builtin_plugins_root() / "plugin" / "skills" / "plugin-authoring"
# Where the Skill's references plane is materialized for a Run, below
# me.agentdir at skills/<package>/<skill>/, apart from Plugin drafts.
_UI_REFERENCE = "skills/plugin/plugin-authoring/references/ui-design.md"

_LIST_AND_ACTIVATE = execute_python_turn(
    "Listing the Skills and activating the one that builds an app.",
    'dev_manual = await man("workspace.plugins.dev")\n'
    'rows = await skill.list()\nactivated = await skill.activate("plugin-authoring")',
)
_READ_REFERENCE = execute_python_turn(
    "Reading the UI reference the Skill names.",
    f"with open(me.agentdir / {_UI_REFERENCE!r}, encoding='utf-8') as file:\n"
    "    reference = file.read()\n"
    'draft = await workspace.plugins.dev.new("draft-conflict", "1.0.0")\n'
    "try:\n"
    '    await workspace.plugins.dev.new("draft-conflict", "1.1.0")\n'
    "except Exception as error:\n"
    "    refusal = str(error)\n"
    "else:\n"
    '    refusal = ""\n'
    'report = {"skills": sorted(row["name"] for row in rows), '
    '"state": activated["state"], "reference": reference, "dev_manual_kind": dev_manual.kind, '
    '"draft_path": draft["path"], "draft_refusal": refusal}\n'
    + written_report_return(),
)


@pytest.mark.anyio
async def test_plugin_authoring_is_the_one_app_skill_and_its_ui_reference_is_readable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store_root = tmp_path / "instance"
    async with scripted_inference(
        store_root, monkeypatch, (_LIST_AND_ACTIVATE, _READ_REFERENCE)
    ):
        async with open_test_http_client(store_root) as client:
            created = await client.contexts.create(
                ContextCreateRequest(
                    instructions="Build a small app",
                    spec=ContextCreateSpec(
                        model_id=SCRIPTED_MODEL_ID,
                        mcp_servers=[],
                        sandbox=SandboxMode.FULL_ACCESS,
                    ),
                ),
                idempotency_key=IdempotencyKey("one-app-skill:start"),
            )
            assert isinstance(created, Success), created
            context_id = ContextId(created.unwrap().context_id)
            completed = await wait_for_context_completion(client, context_id)
            assert isinstance(completed, Success), completed
            assert completed.unwrap().status is RunOutcomeStatus.RETURNED, completed
            report = await read_written_json_object(
                store_root, context_id, context="one app skill report"
            )
            steps = await read_test_context_steps(store_root, context_id)
            step = await read_test_context_step_context(
                store_root, context_id, steps[-1].step_id
            )

    skills = report["skills"]
    assert isinstance(skills, list)
    assert "plugin-authoring" in skills
    assert report["state"] == "active"
    draft_path, refusal = report["draft_path"], report["draft_refusal"]
    assert isinstance(draft_path, str) and isinstance(refusal, str)
    assert draft_path in refusal
    original_manifest = json.loads(
        (Path(draft_path) / "plugin.json").read_text(encoding="utf-8")
    )
    assert original_manifest["version"] == "1.0.0"
    assert report["reference"] == (
        _SKILL_ROOT / "references" / "ui-design.md"
    ).read_text(encoding="utf-8")
    assert report["dev_manual_kind"] == "module"
    # The active Skill reaches the request that follows its activation.
    prompt = "\n".join(
        row.content for row in step.full_context if isinstance(row.content, str)
    )
    assert "Read the [App UI reference](references/ui-design.md)" in prompt


pytestmark = pytest.mark.contract_family("runtime.plugins")
