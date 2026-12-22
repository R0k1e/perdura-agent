"""A real resident function's canonical source follows its native CodeRuns."""

import json
from pathlib import Path

import anyio
import pytest
from helpers.conversation_runs import converse, personal_context_id
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.queued_inference import code_tool_turn, scripted_inference
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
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


async def test_a_sibling_settlement_keeps_the_actual_function_writer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    held_definition = (
        f"{_DEFINE}\n"
        "import asyncio\n"
        "(me.workspace / 'defined').touch()\n"
        "while not (me.workspace / 'release').exists():\n"
        "    await asyncio.sleep(0.05)"
    )
    script = (
        code_tool_turn(
            "Define and wait.", held_definition, background=True, notify="never"
        ),
        "Defined, still working.",
        code_tool_turn("Finish unrelated work.", "42"),
        "Done.",
        code_tool_turn("Read the function.", _inspect("overlap.json")),
        "Read.",
    )
    async with scripted_inference(tmp_path, monkeypatch, script):
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            owner = ContextId(context)
            server = host_server_state(host.app)
            runtime = server.services.runtime
            workspace = context_workspace_root(tmp_path, owner)
            try:
                await converse(host, context, "Define and wait")
                with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    while not (workspace / "defined").is_file():
                        await anyio.sleep(0.05)
                running = await runtime.snapshot(owner)
                (definition,) = running.code_runs.records
                assert (
                    running.code_runs.running[0].code_run_id == definition.code_run_id
                )
                await converse(host, context, "Finish unrelated work")
                observed = await runtime.snapshot(owner)
                sibling = observed.code_runs.records[-1]
                assert observed.code_runs.settlement(sibling.code_run_id) is not None
                assert observed.code_runs.settlement(definition.code_run_id) is None
                await converse(host, context, "Read the function")
                read = await runtime.snapshot(owner)
                inspection = read.code_runs.settlement(
                    read.code_runs.records[-1].code_run_id
                )
                assert inspection is not None
                assert inspection.outcome is CodeRunOutcome.SUCCEEDED, (
                    inspection.traceback
                )
                report = json.loads((workspace / "overlap.json").read_text())
                assert report["value"] == 2
                assert _DEFINE in report["page"]
                assert str(definition.code_run_id) in report["page"]
                assert str(sibling.code_run_id) not in report["page"]
            finally:
                (workspace / "release").touch()
            finished = await wait_for_context_state(
                server,
                context_id=context,
                predicate=lambda state: state.code_runs.settlement(
                    definition.code_run_id
                )
                is not None,
                what="the defining CodeRun to finish after its explicit release",
            )
            settlement = finished.code_runs.settlement(definition.code_run_id)
            assert settlement is not None
            assert settlement.outcome is CodeRunOutcome.SUCCEEDED, settlement.traceback
