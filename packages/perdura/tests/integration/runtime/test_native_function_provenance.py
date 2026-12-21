"""A real resident function's canonical source follows its native CodeRuns."""

import json
from pathlib import Path

import pytest
from helpers.conversation_runs import converse, personal_context_id
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.queued_inference import code_tool_turn, scripted_inference
from perdura.infra.persistence.context.layout import context_workspace_root
from perdura.kernel.context.code_run_state import CodeRunOutcome
from perdura.primitive.identities import ContextId

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.namespace")]

_DEFINE = "def calculate_total(items):\n    return len(items)"
_REDEFINE = "def calculate_total(items):\n    return sum(items)"


def _inspect(report_name: str) -> str:
    return (
        "import json\n"
        "page = await man('calculate_total')\n"
        f"(me.workspace / {report_name!r}).write_text(json.dumps({{"
        "'page': str(page), 'kind': page.kind, 'value': calculate_total([4, 7])}))"
    )


async def test_man_attributes_the_actual_native_function_definition_and_redefinition(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    script = (
        code_tool_turn("Define the function.", _DEFINE, title="Define total"),
        "Defined.",
        code_tool_turn("Read the original function.", _inspect("before.json")),
        "Read.",
        code_tool_turn("Correct the function.", _REDEFINE, title="Correct total"),
        "Corrected.",
        code_tool_turn("Read the corrected function.", _inspect("after.json")),
        "Read again.",
    )
    async with scripted_inference(tmp_path, monkeypatch, script) as inference:
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            owner = ContextId(context)
            runtime = host_server_state(host.app).services.runtime
            await converse(host, context, "Define a function")
            defined = await runtime.snapshot(owner)
            (definition,) = defined.code_runs.records
            await converse(host, context, "Read the function")
            before = await runtime.snapshot(owner)
            assert all(
                item.outcome is CodeRunOutcome.SUCCEEDED
                for item in before.code_runs.settled
            ), [
                (item.claim.code_run_id, item.outcome, item.detail, item.traceback)
                for item in before.code_runs.settled
            ]
            workspace = context_workspace_root(tmp_path, owner)
            original = json.loads((workspace / "before.json").read_text())
            assert original["kind"] == "object"
            assert original["value"] == 2
            assert _DEFINE in original["page"]
            assert str(definition.code_run_id) in original["page"]
            assert definition.title is not None
            assert definition.title in original["page"]
            await converse(host, context, "Correct the function")
            corrected = await runtime.snapshot(owner)
            redefinition = corrected.code_runs.records[-1]
            await converse(host, context, "Read the corrected function")
            final = await runtime.snapshot(owner)
            assert all(
                item.outcome is CodeRunOutcome.SUCCEEDED
                for item in final.code_runs.settled
            ), [
                (item.claim.code_run_id, item.outcome, item.detail, item.traceback)
                for item in final.code_runs.settled
            ]
            updated = json.loads((workspace / "after.json").read_text())
            assert updated["kind"] == original["kind"]
            assert updated["value"] == 11
            assert _REDEFINE in updated["page"]
            assert str(definition.code_run_id) in updated["page"]
            assert str(redefinition.code_run_id) in updated["page"]
            assert redefinition.title is not None
            assert definition.title in updated["page"]
            assert redefinition.title in updated["page"]
            assert "return len(items)" not in updated["page"]
            assert any(
                "return sum(items)" in str(payload)
                and str(definition.code_run_id) in str(payload)
                and str(redefinition.code_run_id) in str(payload)
                for payload in inference.received_payloads
            )
