"""The native Python runtime records values, output and the names that changed."""

from __future__ import annotations

import ast
import json
import re
from pathlib import Path

import pytest
from helpers.context_view import ContextView
from helpers.conversation_runs import (
    converse,
    permitted_workspace_context,
    personal_context_id,
)
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, open_lane_host
from helpers.queued_inference import code_tool_turn, request_text, scripted_inference
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.plugin.security import secret_placeholder
from perdura.contracts.dashboard.code_runs import (
    DashboardCodeRunDetailView,
    DashboardNamespaceVariableView,
    DashboardNamespaceView,
)
from perdura.infra.persistence.context.layout import context_workspace_root
from perdura.kernel.context.code_run_state import CodeRunOutcome
from perdura.primitive.identities import ContextId

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = pytest.mark.anyio

_ANSWER = "Not determinable from the conversation"
_SHOWN_TEXT = "the note this code showed"
_PRINTED_TEXT = "the line this code printed"
_SECRET_NAME = "fixture_svc"  # pragma: allowlist secret
_SYNTHETIC_TOKEN = "fixture-only-secret-token"  # pragma: allowlist secret
_PLACEHOLDER = secret_placeholder(_SECRET_NAME)


async def _state(host: LaneHost, context: str) -> ContextView:
    return await wait_for_context_state(
        host_server_state(host.app),
        context_id=context,
        predicate=lambda _: True,
        what="its committed state",
    )


def _tool_result(payload: object) -> dict[str, object]:
    assert isinstance(payload, dict)
    messages = payload["messages"]
    assert isinstance(messages, list)
    result = messages[-1]
    assert result["role"] == "tool"
    body = json.loads(result["content"])
    assert isinstance(body, dict)
    return body


async def _variables(
    host: LaneHost, context: str
) -> dict[str, DashboardNamespaceVariableView]:
    response = await host.http.get(f"/ui-api/v1/contexts/{context}/namespace")
    assert response.status_code == 200, response.text
    view = DashboardNamespaceView.model_validate(response.json())
    return {variable.name: variable for variable in view.variables}


async def _detail(
    host: LaneHost, context: str, code_run_id: str
) -> DashboardCodeRunDetailView:
    response = await host.http.get(
        f"/ui-api/v1/contexts/{context}/code-runs/{code_run_id}"
    )
    assert response.status_code == 200, response.text
    return DashboardCodeRunDetailView.model_validate(response.json())


async def test_expressions_are_evaluated_once_and_only_the_last_value_is_recorded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = (
        code_tool_turn("Bind the answer.", f"answer = {_ANSWER!r}"),
        code_tool_turn("Read the answer.", "answer"),
        code_tool_turn("Print the answer.", "print(answer)"),
        code_tool_turn(
            "Observe two values.",
            "calls = []\n"
            "def observe(number):\n"
            "    calls.append(number)\n"
            "    return f'discarded {number}'\n"
            "observe(1)\nobserve(2)\n{'value': 42}",
        ),
        code_tool_turn(
            "Stop before another observation.",
            "observe(3)\nraise ValueError('stop here')\nobserve(4)",
        ),
        code_tool_turn("Check what ran.", "assert calls == [1, 2, 3]\ntuple(calls)"),
        "Done.",
    )
    async with scripted_inference(tmp_path, monkeypatch, script) as inference:
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            await converse(host, context, "Evaluate, print and observe expressions")
            state = await _state(host, context)
        (run,) = state.inference_facts
        assert run.phase is RunPhase.SUCCEEDED
        assert len(inference.received_payloads) == len(script)
        binding, reading, printing, observed, failed, checked = state.code_run_ends
        assert [item.outcome for item in state.code_run_ends] == [
            *([CodeRunOutcome.SUCCEEDED] * 4),
            CodeRunOutcome.FAILED,
            CodeRunOutcome.SUCCEEDED,
        ]
        assert binding.value_excerpt is None and not binding.stdout_tail
        assert reading.value_excerpt == repr(_ANSWER) and not reading.stdout_tail
        assert printing.value_excerpt is None and printing.stdout_tail == _ANSWER + "\n"
        assert observed.value_excerpt == "{'value': 42}" and not observed.stdout_tail
        assert failed.value_excerpt is None and not failed.stdout_tail
        assert failed.exception_type == "ValueError"
        assert checked.value_excerpt == "(1, 2, 3)"
        assert _tool_result(inference.received_payloads[2])["value"] == repr(_ANSWER)
        assert _tool_result(inference.received_payloads[3])["stdout"] == _ANSWER + "\n"
        result = _tool_result(inference.received_payloads[4])
        assert result["value"] == "{'value': 42}"
        assert "discarded" not in json.dumps(result)


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Compose only fixed show and print statements using repr-quoted fixture text and a validated source choice; no process or installer is launched.",
)
def _shown_program(source: str) -> str:
    if source not in {"text", "file"}:
        raise ValueError("Unknown fixture source")
    show = (
        f"await show({_SHOWN_TEXT!r})\n"
        if source == "text"
        else "from pathlib import Path\n"
        f"Path('note.txt').write_text({_SHOWN_TEXT!r}, encoding='utf-8')\n"
        "await show(path='note.txt')\n"
    )
    return f"print({_PRINTED_TEXT!r})\n{show}{{'checked': True}}"


@pytest.mark.parametrize("source", ["text", "file"])
async def test_a_value_and_its_printed_and_shown_output_reach_the_next_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str
) -> None:
    script = (
        code_tool_turn("Show and evaluate.", _shown_program(source)),
        "I read it.",
    )
    async with scripted_inference(tmp_path, monkeypatch, script) as inference:
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            await converse(host, context, "Show the note and evaluate the finding")
            state = await _state(host, context)
        (run,) = state.inference_facts
        (settled,) = state.code_run_ends
        assert run.phase is RunPhase.SUCCEEDED
        assert settled.outcome is CodeRunOutcome.SUCCEEDED, settled.traceback
        assert settled.value_excerpt == "{'checked': True}"
        assert settled.stdout_tail == _PRINTED_TEXT + "\n"
        assert len(inference.received_payloads) == 2
        result = _tool_result(inference.received_payloads[1])
        assert result["value"] == settled.value_excerpt
        assert result["stdout"] == settled.stdout_tail
        assert _SHOWN_TEXT in json.dumps(result["shown"])


async def test_namespace_writers_follow_real_changes_beyond_the_excerpt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = (
        code_tool_turn(
            "Build the large value.",
            'analysis = {f"key_{index:04d}": "x" * 40 for index in range(500)}\n'
            'analysis["total_lines"] = 0\nuntouched = 1',
            title="Build analysis",
        ),
        "Built.",
        code_tool_turn(
            "Mutate it beyond its excerpt.",
            'analysis.update({"key_0499": "changed"})\n'
            'analysis["total_lines"] += 1\nfresh = 2',
            title="Mutate analysis",
        ),
        "Changed.",
        code_tool_turn(
            "Rebind to an equal dictionary.",
            "analysis = dict(reversed(list(analysis.items())))\nuntouched = 1\n"
            'assert analysis["key_0499"] == "changed"\n'
            'assert analysis["total_lines"] == 1\n'
            'assert next(iter(analysis)) == "total_lines"',
            title="Rebind equal",
        ),
        "Equal.",
        code_tool_turn("Remove the binding.", "del fresh", title="Remove fresh"),
        "Removed.",
    )
    async with scripted_inference(tmp_path, monkeypatch, script) as inference:
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            await converse(host, context, "Build the value")
            initial = await _variables(host, context)
            await converse(host, context, "Change the hidden item")
            mutated = await _variables(host, context)
            await converse(host, context, "Rebind the equal values")
            equal = await _variables(host, context)
            await converse(host, context, "Remove the fresh name")
            final = await _variables(host, context)
            state = await _state(host, context)
        assert len(inference.received_payloads) == len(script)
        assert all(run.phase is RunPhase.SUCCEEDED for run in state.inference_facts)
        built, changed, _, _ = state.code_run_ends
        assert all(
            item.outcome is CodeRunOutcome.SUCCEEDED for item in state.code_run_ends
        )
        assert initial["analysis"].excerpt == mutated["analysis"].excerpt
        assert "key_0499" not in initial["analysis"].excerpt
        assert initial["analysis"].written_by is not None
        assert initial["analysis"].written_by.code_run_id == built.claim.code_run_id
        assert mutated["analysis"].written_by is not None
        assert mutated["analysis"].written_by.code_run_id == changed.claim.code_run_id
        assert (
            final["analysis"].written_by
            == equal["analysis"].written_by
            == mutated["analysis"].written_by
        )
        assert final["untouched"].written_by == initial["untouched"].written_by
        assert initial["untouched"].written_by is not None
        assert initial["untouched"].written_by.code_run_id == built.claim.code_run_id
        assert final["analysis"].written_by_title == "Mutate analysis"
        assert mutated["fresh"].written_by is not None
        assert mutated["fresh"].written_by.code_run_id == changed.claim.code_run_id
        assert "fresh" not in final


async def test_a_synthetic_secret_reference_is_displayed_by_name_and_placeholder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = (
        code_tool_turn(
            "Store a synthetic fixture value and list the references.",
            f"ref = await workspace.secrets.store({_SECRET_NAME!r}, {_SYNTHETIC_TOKEN!r})\n"
            "nested = {'k': ref}\n"
            "names = await workspace.secrets.list()",
        ),
        code_tool_turn(
            "Read the reference.",
            f"row = next(row for row in names if row['name'] == {_SECRET_NAME!r})\n"
            "(type(ref).__name__, str(ref), row['reference'], row['origin']['context_id'])",
        ),
        "The reference is ready.",
    )
    async with scripted_inference(tmp_path, monkeypatch, script) as inference:
        async with open_lane_host(tmp_path) as host:
            context = await permitted_workspace_context(host)
            await converse(host, context, "Read the synthetic secret reference")
            state = await _state(host, context)
            variables = await _variables(host, context)
            stored, read = state.code_run_ends
            detail = await _detail(host, context, stored.claim.code_run_id)
        assert len(inference.received_payloads) == len(script)
        assert stored.outcome is CodeRunOutcome.SUCCEEDED, stored.traceback
        assert read.outcome is CodeRunOutcome.SUCCEEDED, read.traceback
        assert read.value_excerpt is not None
        expected_reference = {"kind": "opaque_secret_ref", "name": _SECRET_NAME}
        assert ast.literal_eval(read.value_excerpt) == (
            "OpaqueSecretRef",
            _PLACEHOLDER,
            expected_reference,
            context,
        )
        assert variables["ref"].type_label == "OpaqueSecretRef"
        assert variables["ref"].excerpt == repr(_PLACEHOLDER)
        assert variables["nested"].excerpt == repr({"k": _PLACEHOLDER})
        operations = detail.code_run.operations
        store_call, store = sorted(
            (op for op in operations if op.name == "workspace.secrets.store"),
            key=lambda op: not op.tool_call,
        )
        list_call, listed = sorted(
            (op for op in operations if op.name == "workspace.secrets.list"),
            key=lambda op: not op.tool_call,
        )
        for call, operation in ((store_call, store), (list_call, listed)):
            assert call.tool_call and not operation.tool_call
            assert operation.parent_operation_id == call.operation_id
            assert call.result_excerpt is not None
            assert operation.result_excerpt is not None
        assert json.loads(store_call.result_excerpt) == _PLACEHOLDER
        assert json.loads(store.result_excerpt) == expected_reference
        assert _SECRET_NAME in listed.result_excerpt
        assert _SECRET_NAME in list_call.result_excerpt
        assert _SYNTHETIC_TOKEN not in json.dumps(
            (
                read.value_excerpt,
                variables["ref"].excerpt,
                variables["nested"].excerpt,
                [op.result_excerpt for op in operations],
            )
        )


async def test_both_streams_keep_their_ends_and_name_the_whole_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = (
        code_tool_turn(
            "Print the report.",
            """import sys
for stream in (sys.stdout, sys.stderr):
    print("heading", "é" * 6000, "end", file=stream)""",
        ),
        code_tool_turn(
            "Print the full report.",
            """for stream in (sys.stdout, sys.stderr):
    print("heading", "é" * 35000, "end", file=stream)""",
        ),
        code_tool_turn(
            "Read the omitted characters.",
            """for stream in ("stdout", "stderr"):
    (path,) = (me.agentdir / stream).glob("*.txt")
    assert path.read_text(encoding="utf-8") == "heading " + "é" * 35000 + " end\\n" """,
        ),
        "Read.",
    )
    async with scripted_inference(tmp_path, monkeypatch, script) as inference:
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            await converse(host, context, "Read both reports")
    short = _tool_result(inference.received_payloads[1])
    long = _tool_result(inference.received_payloads[2])
    for stream in ("stdout", "stderr"):
        assert short[stream] == "heading " + "é" * 6000 + " end\n"
        text = long[stream]
        assert isinstance(text, str)
        assert text.startswith("heading ") and text.endswith(" end\n")
        assert 31000 < len(text) <= 32000
        assert f"{stream}/{long['code_run_id']}.txt" in text
    assert _tool_result(inference.received_payloads[3])["outcome"] == "succeeded"


async def test_show_pages_share_the_stdout_budget_and_give_exact_calls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = (
        code_tool_turn(
            "Read the first pages.",
            """from pathlib import Path
Path("report.txt").write_text("a" * 25000)
notes = "b" * 20000
await show(path="report.txt", offset=7, limit=20000)
await show(notes, offset=3, limit=15000)
pass""",
        ),
        code_tool_turn(
            "Continue the report.",
            """print("x" * 20000)
await show(notes, offset=3, limit=15000)
pass""",
        ),
        "Read.",
        "Read again.",
    )
    async with scripted_inference(tmp_path, monkeypatch, script) as inference:
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            await converse(host, context, "Read the pages")
            await converse(host, context, "What did the pages say?")
    first = _tool_result(inference.received_payloads[1])
    second = _tool_result(inference.received_payloads[2])
    assert len(json.dumps(first["shown"])) <= 32000
    assert "a" * 20000 in json.dumps(first["shown"])
    assert "b" * 15000 not in json.dumps(first["shown"])
    assert "b" * 15000 not in json.dumps(second["shown"])
    assert isinstance(first["shown"], list)
    page, deferred = first["shown"]
    assert (page["offset"], page["end"], page["total"]) == (7, 20007, 25000)
    assert page["next"].startswith("await show(path=")
    assert page["next"].endswith(", offset=20007, limit=20000)")
    call = "await show(notes, offset=3, limit=15000)"
    assert call in json.dumps(deferred)
    assert call in json.dumps(second["shown"])
    retained = request_text(inference.received_payloads[-1])
    assert "a" * 20000 in retained
    assert "b" * 15000 not in retained
    assert page["next"] in retained
    assert retained.count(json.dumps({"next": call})[1:-1]) == 2


async def test_discarded_tool_results_carry_the_authored_gist(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = (
        code_tool_turn(
            "Start the commands.",
            """session = await shell.new_session()
await session.spawn(["printf", "alpha"])
await session.spawn(["printf", "beta"])
pass""",
        ),
        code_tool_turn("Check the history.", "await session.history()\npass"),
        "Read.",
    )
    async with scripted_inference(tmp_path, monkeypatch, script) as inference:
        async with open_lane_host(tmp_path) as host:
            await converse(
                host, await permitted_workspace_context(host), "Check the history"
            )
    result = _tool_result(inference.received_payloads[2])
    assert isinstance(result["gists"], list)
    (history,) = [op for op in result["gists"] if op["name"].endswith(".history")]
    assert history["gist"]["items"] == 2
    assert history["gist"]["last"]["command"] == ["printf", "beta"]


async def test_unsampled_structured_inputs_are_named_until_shown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = (
        code_tool_turn(
            "Read the inputs.",
            """from pathlib import Path
import csv, json
folder = Path(me.workspace)
await show(path=folder / "seen.csv")
rows = list(csv.reader((folder / "rates.csv").open()))
seen = list(csv.reader((folder / "seen.csv").open()))
prices = json.loads((folder / "prices.json").read_text())
note = (folder / "note.txt").read_text()""",
        ),
        code_tool_turn(
            "Sample the inputs.",
            """await show(path=folder / "rates.csv")
await show(path=folder / "prices.json")
pass""",
        ),
        code_tool_turn(
            "Read again.",
            """rows = list(csv.reader((folder / "rates.csv").open()))
prices = json.loads((folder / "prices.json").read_text())""",
        ),
        "Read.",
    )
    async with scripted_inference(tmp_path, monkeypatch, script) as inference:
        async with open_lane_host(tmp_path) as host:
            context = await permitted_workspace_context(host)
            folder = context_workspace_root(tmp_path, ContextId(context))
            for name in ("seen.csv", "rates.csv"):
                (folder / name).write_text("unit,rate\nbox,5\n")
            (folder / "prices.json").write_text('{"box": 5}')
            (folder / "note.txt").write_text("One box costs five.")
            await converse(host, context, "Compare the inputs")
    first = _tool_result(inference.received_payloads[1])
    later = _tool_result(inference.received_payloads[3])
    assert first["outcome"] == later["outcome"] == "succeeded"
    assert isinstance(first["context"], list)
    (warning,) = first["context"]
    assert re.findall(r"await show\(path=.*?\)", warning) == [
        f"await show(path={str(folder / name)!r})"
        for name in ("rates.csv", "prices.json")
    ]
    assert not later.get("context")


async def test_many_unsampled_inputs_share_one_bounded_warning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = (
        code_tool_turn(
            "Read the batch.",
            """for index in range(500):
    (me.workspace / f"batch-{index:03d}.json").read_text()
pass""",
        ),
        "Read.",
    )
    async with scripted_inference(tmp_path, monkeypatch, script) as inference:
        async with open_lane_host(tmp_path) as host:
            context = await permitted_workspace_context(host)
            folder = context_workspace_root(tmp_path, ContextId(context))
            for index in range(500):
                (folder / f"batch-{index:03d}.json").write_text('{"rate": 5}')
            await converse(host, context, "Read the batch")
    result = _tool_result(inference.received_payloads[1])
    assert result["outcome"] == "succeeded"
    assert isinstance(result["context"], list)
    assert len(result["context"]) == 1
    (warning,) = result["context"]
    assert re.findall(r"batch-\d+\.json", warning) == [
        f"batch-{index:03d}.json" for index in range(5)
    ]
    assert "495" in warning


async def test_input_warnings_follow_suffixes_even_for_large_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = (
        code_tool_turn(
            "Read the large input.",
            """import json
payload = json.loads((me.workspace / "large.JSON").read_text())
assert len(payload["data"]) == 1024 * 1024 - 11
pass""",
        ),
        code_tool_turn(
            "Read source, notes and logs.",
            """import sys
sys.path.insert(0, str(me.workspace))
import fixture_module
assert fixture_module.x == 1
for name in ("source.py", "note.md", "events.log"):
    (me.workspace / name).read_text()
pass""",
        ),
        code_tool_turn(
            "Read the file I wrote.",
            """own = me.workspace / "own.json"
own.write_text('{"value": 42}')
own.read_text()
pass""",
        ),
        "Read.",
    )
    async with scripted_inference(tmp_path, monkeypatch, script) as inference:
        async with open_lane_host(tmp_path) as host:
            context = await permitted_workspace_context(host)
            folder = context_workspace_root(tmp_path, ContextId(context))
            large = folder / "large.JSON"
            large.write_text('{"data":"' + "x" * (1024 * 1024 - 11) + '"}')
            assert large.stat().st_size == 1024 * 1024
            (folder / "fixture_module.py").write_text("x = 1\n")
            for name in ("source.py", "note.md", "events.log"):
                (folder / name).write_text('{"value": 42}')
            await converse(host, context, "Read the files")
    first, incidental, written = map(_tool_result, inference.received_payloads[1:])
    assert all(item["outcome"] == "succeeded" for item in (first, incidental, written))
    assert str(large) in json.dumps(first.get("context"))
    assert not incidental.get("context")
    assert not written.get("context")


async def test_newly_hidden_runtime_names_give_a_working_remedy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = (
        code_tool_turn("Bind a name.", "show = 1"),
        code_tool_turn("Use the value.", "print(show)"),
        code_tool_turn("Restore the name.", "del show\nawait show('restored')"),
        "Read.",
    )
    async with scripted_inference(tmp_path, monkeypatch, script) as inference:
        async with open_lane_host(tmp_path) as host:
            await converse(host, await personal_context_id(host), "Check the binding")
    first, second, third = map(_tool_result, inference.received_payloads[1:])
    assert first["outcome"] == second["outcome"] == third["outcome"] == "succeeded"
    assert "del show" in json.dumps(first)
    assert "del show" not in json.dumps(second)
    assert "restored" in json.dumps(third["shown"])
