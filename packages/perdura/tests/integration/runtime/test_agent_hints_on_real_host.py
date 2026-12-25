"""Real-Host proofs that settled CodeRuns send write receipts, EPERM syscall names, and import hints."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from helpers.context_completion import RunOutcomeStatus, run_outcome
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.queued_inference import (
    execute_python_turn,
    return_expression,
    scripted_inference,
)
from helpers.tool_sandbox_lane_support import create_agent_context

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = pytest.mark.contract_family("runtime.execution")


def _tool_result_payloads(received_payloads: list[object]) -> list[dict[str, object]]:
    """Extract every JSON tool-result message the Host sent to the scripted model."""

    seen: list[str] = []
    parsed: list[dict[str, object]] = []
    for request in received_payloads:
        if not isinstance(request, dict):
            continue
        messages = request.get("messages")
        if not isinstance(messages, list):
            continue
        for message in messages:
            if not isinstance(message, dict) or message.get("role") != "tool":
                continue
            call_id = str(message.get("tool_call_id") or "")
            if call_id in seen:
                continue
            content = message.get("content")
            if isinstance(content, str):
                text = content
            elif isinstance(content, list):
                text = "".join(
                    part.get("text", "")
                    for part in content
                    if isinstance(part, dict) and isinstance(part.get("text"), str)
                )
            else:
                continue
            try:
                body = json.loads(text)
            except ValueError:
                continue
            if isinstance(body, dict):
                seen.append(call_id)
                parsed.append(body)
    return parsed


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Fixed scripted turns write and delete workspace files via Python and shell inside a temporary instance.",
)
@pytest.mark.anyio
async def test_real_host_sends_write_receipt_for_python_and_shell_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "instance"
    turn_write = execute_python_turn(
        "Create workspace files via Python and shell.",
        """from pathlib import Path
(me.workspace / "py_out.txt").write_text("from python\\n", encoding="utf-8")
(me.workspace / "to_delete.txt").write_text("temporary\\n", encoding="utf-8")
await shell.spawn(["sh", "-c", "printf 'from shell\\n' > shell_out.txt"])
"wrote"
""",
    )
    turn_delete = execute_python_turn(
        "Delete the temporary file.",
        """(me.workspace / "to_delete.txt").unlink()
"deleted"
""",
    )
    turn_finish = execute_python_turn(
        "Finish after reading both write receipts.",
        return_expression('"done"'),
    )
    async with (
        scripted_inference(
            root, monkeypatch, (turn_write, turn_delete, turn_finish)
        ) as inference,
        open_lane_host(root) as host,
    ):
        created = await create_agent_context(host.sdk, "Write and remove files")
        ended = await wait_for_context_state(
            host_server_state(host.app),
            context_id=created.context_id,
            predicate=lambda current: run_outcome(current).status
            is not RunOutcomeStatus.PENDING,
            what="both file-writing CodeRuns to settle",
        )
        assert run_outcome(ended).status is RunOutcomeStatus.RETURNED
        results = _tool_result_payloads(inference.received_payloads)

    assert len(results) >= 2
    first = results[0]
    assert first["outcome"] == "succeeded"
    receipt = first["changed_while_this_code_ran"]
    assert isinstance(receipt, dict)
    changed = {entry["path"]: entry for entry in receipt["changed"]}
    assert set(changed) == {"py_out.txt", "to_delete.txt", "shell_out.txt"}
    assert changed["py_out.txt"]["kind"] == "text"
    assert changed["shell_out.txt"]["kind"] == "uncaptured"
    assert receipt["counts"]["changed_total"] == 3

    second = results[1]
    assert second["outcome"] == "succeeded"
    delete_receipt = second["changed_while_this_code_ran"]
    assert isinstance(delete_receipt, dict)
    deleted = {entry["path"]: entry for entry in delete_receipt["changed"]}
    assert deleted["to_delete.txt"]["kind"] == "removed"


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Fixed scripted turn invokes os.chroot in the sandbox to trigger a real kernel EPERM.",
)
@pytest.mark.anyio
async def test_real_host_names_unadmitted_syscall_on_eperm(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "instance"
    turn_eperm = execute_python_turn(
        "Trigger an unadmitted syscall EPERM.",
        "import os\nos.chroot(str(me.workspace))\n",
    )
    turn_finish = execute_python_turn(
        "Finish after reading the syscall hint.",
        return_expression('"recovered"'),
    )
    async with (
        scripted_inference(root, monkeypatch, (turn_eperm, turn_finish)) as inference,
        open_lane_host(root) as host,
    ):
        created = await create_agent_context(host.sdk, "Try chroot in sandbox")
        ended = await wait_for_context_state(
            host_server_state(host.app),
            context_id=created.context_id,
            predicate=lambda current: run_outcome(current).status
            is not RunOutcomeStatus.PENDING,
            what="EPERM CodeRun and recovery to settle",
        )
        assert run_outcome(ended).status is RunOutcomeStatus.RETURNED
        results = _tool_result_payloads(inference.received_payloads)

    assert len(results) >= 1
    first = results[0]
    assert first["outcome"] == "failed"
    detail = str(first.get("detail") or "")
    assert "chroot" in detail
    assert "syscall" in detail


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Fixed scripted turns trigger ModuleNotFoundError and NameError for runtime-provided modules.",
)
@pytest.mark.anyio
async def test_real_host_tells_agent_no_import_needed_for_runtime_modules(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "instance"
    turn_import_me = execute_python_turn(
        "Attempt to import runtime-provided me.",
        "import me\n",
    )
    turn_import_sub = execute_python_turn(
        "Attempt to import a submodule of runtime-provided work.",
        "import work.create\n",
    )
    turn_name_error = execute_python_turn(
        "Trigger a NameError/UnboundLocalError on a runtime-provided module.",
        "def helper():\n    return shell\n    import shell\nhelper()\n",
    )
    turn_finish = execute_python_turn(
        "Finish after reading the import hints.",
        return_expression('"recovered"'),
    )
    async with (
        scripted_inference(
            root,
            monkeypatch,
            (turn_import_me, turn_import_sub, turn_name_error, turn_finish),
        ) as inference,
        open_lane_host(root) as host,
    ):
        created = await create_agent_context(host.sdk, "Use runtime modules")
        ended = await wait_for_context_state(
            host_server_state(host.app),
            context_id=created.context_id,
            predicate=lambda current: run_outcome(current).status
            is not RunOutcomeStatus.PENDING,
            what="import-hint CodeRuns and recovery to settle",
        )
        assert run_outcome(ended).status is RunOutcomeStatus.RETURNED
        results = _tool_result_payloads(inference.received_payloads)

    assert len(results) >= 3
    for result, expected_name in zip(results[:3], ("me", "work", "shell"), strict=True):
        assert result["outcome"] == "failed"
        detail = str(result.get("detail") or "")
        assert expected_name in detail
        assert "without import" in detail
