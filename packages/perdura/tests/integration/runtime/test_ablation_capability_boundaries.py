"""Public Host boundaries for the admitted window, wake, and fresh Step.

Retained evidence stays in the fresh-per-Step and full-history suites. This
module replaces no sentence. It runs the public routes: a completion that
does not wake a withdrawn event, exact history only inside the recorded
window, and Python state that does not cross a fresh Step.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml
from helpers.conversation_runs import post_directed_message
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import headers, open_lane_host
from helpers.instance_settings import set_instance_settings
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    ExecutePythonTurn,
    ProviderRequest,
    QueuedInferenceServer,
    ScriptedTurn,
    configure_local_provider,
    execute_python_turn,
    scripted_inference,
    written_report_return,
)
from helpers.tool_sandbox_lane_support import read_written_json_object
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.execution.syscall import OperationOutcome, SyscallName
from perdura.infra.config.paths import instance_config_path
from perdura.kernel.ablation import AblationLevel, AblationPolicy
from perdura.kernel.execution.admitted_history import (
    admitted_step_floor,
    retained_visible_message_ids,
    step_is_inside,
)
from perdura.kernel.execution.models import StepTerminalKind
from perdura.primitive.identities import ContextId
from perdura.sdk import ContextCreateRequest, ContextCreateSpec, IdempotencyKey
from returns.result import Success

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = pytest.mark.contract_family("runtime.context")

_WINDOW = ("--observation-window", "3", "--observation-window-ceiling", "4")
_EVICTED = "EVICTED_SOURCE_TOKEN"
_RECENT = "RECENT_SOURCE_TOKEN"
_OLD_BODY = "old-channel-body"
_KEPT_BODY = "kept-channel-body"


def _configure(root: Path, level: AblationLevel) -> None:
    root.mkdir(parents=True)
    instance_config_path(root).write_text(
        yaml.safe_dump({"runtime": {"ablation": {"level": level.value}}}),
        encoding="utf-8",
    )


async def _create(host, key: str, goal: str) -> str:
    created = await host.sdk.contexts.create(
        ContextCreateRequest(
            goal=goal,
            spec=ContextCreateSpec(model_id=SCRIPTED_MODEL_ID, mcp_servers=[]),
        ),
        idempotency_key=IdempotencyKey(key),
    )
    assert isinstance(created, Success), created
    return str(created.unwrap().context_id)


async def _completion(host, context_id: str) -> dict:
    response = await host.http.get(
        f"/api/v1/contexts/{context_id}/completion",
        params={"wait_for_result": True},
    )
    assert response.status_code == 200, response.text
    report = response.json()
    assert isinstance(report, dict)
    return report


class _SummarizingInference(QueuedInferenceServer):
    """Answers a Compression Step without consuming a scripted turn."""

    def __init__(self, responses: tuple[ExecutePythonTurn, ...]) -> None:
        super().__init__(responses)
        self.compression_requests = 0

    def _answer_outside_the_script(
        self, request: ProviderRequest
    ) -> ScriptedTurn | None:
        messages = (
            request.payload.get("messages")
            if isinstance(request.payload, dict)
            else None
        )
        if (
            isinstance(messages, list)
            and messages
            and "source_step_range" in json.dumps(messages[-1])
        ):
            self.compression_requests += 1
            return ExecutePythonTurn(
                summary="", code="compressed_code_history = 'kept the recent turns.'"
            )
        return None


def _message_text(message: object) -> str | None:
    content = getattr(message, "content", None)
    text = getattr(content, "text", None)
    return text if isinstance(text, str) else None


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason=(
        "The fixed bash program sleeps 0.3 seconds and prints one word; "
        "it installs nothing and acquires no dependency."
    ),
)
def _completion_wake_turns() -> tuple[ExecutePythonTurn, ...]:
    return (
        execute_python_turn(
            "Starting a short command and waiting.",
            "session = await shell.new_session()\n"
            "job = await session.spawn("
            '["bash", "-lc", "sleep 0.3; printf workbench"], timeout=None)\n'
            "await suspend()\n",
        ),
        execute_python_turn(
            "Reading the same command.",
            "result = await job.get()\n"
            'observed = result["stdout"]\n'
            "await session.close()\n",
        ),
        execute_python_turn(
            "Returning the command the previous Step read.",
            "return observed\n",
        ),
    )


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason=(
        "The fixed bash program sleeps 30 seconds and prints one word; "
        "the Step reads it before it finishes and installs nothing."
    ),
)
def _pending_get_turns(*, caught: bool) -> tuple[ExecutePythonTurn, ...]:
    read = (
        "caught = ''\n"
        "try:\n"
        "    await job.get()\n"
        "except Exception as error:\n"
        "    caught = str(error)\n"
        if caught
        else "await job.get()\n"
    )
    finish = (
        execute_python_turn(
            "Returning the pending sentence the previous Step caught.",
            "return caught\n",
        )
        if caught
        else execute_python_turn(
            "Continuing after the pending read.",
            'return "continued"\n',
        )
    )
    return (
        execute_python_turn(
            "Reading a command that is still running.",
            "session = await shell.new_session()\n"
            "job = await session.spawn("
            '["bash", "-lc", "sleep 30; printf late"], timeout=None)\n' + read,
        ),
        finish,
    )


@pytest.mark.anyio
@pytest.mark.parametrize("level", [AblationLevel.FULL, AblationLevel.MINUS_W], ids=str)
async def test_completion_wakes_only_when_event_wake_is_held(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, level: AblationLevel
) -> None:
    policy = AblationPolicy(level=level)
    root = tmp_path / level.value
    _configure(root, level)
    async with scripted_inference(root, monkeypatch, _completion_wake_turns()):
        async with open_lane_host(root) as host:
            context_id = await _create(host, f"wake-{level.value}", "Read the command.")
            if policy.event_wake:
                report = await _completion(host, context_id)
            else:
                server = host_server_state(host.app)
                await wait_for_context_state(
                    server,
                    context_id=context_id,
                    predicate=lambda state: bool(state.runs)
                    and state.runs[-1].phase is RunPhase.WAITING,
                    what="the bare suspend to park",
                )
                parked = await wait_for_context_state(
                    server,
                    context_id=context_id,
                    predicate=lambda state: any(
                        operation.request.name == SyscallName("shell.invocation")
                        and operation.outcome is OperationOutcome.SUCCEEDED
                        for operation in state.operations.operations
                    ),
                    what="the command to settle without a completion wake",
                )
                assert parked.runs[-1].phase is RunPhase.WAITING, parked.runs[-1].phase
                await post_directed_message(host, context_id, "Read the command now.")
                report = await _completion(host, context_id)
    assert report["status"] == "returned", report
    assert report["output"] == "workbench"


async def _pending_sentence(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    level: AblationLevel,
    *,
    caught: bool,
) -> tuple[dict, object]:
    root = tmp_path / f"{'caught' if caught else 'uncaught'}-{level.value}"
    _configure(root, level)
    async with scripted_inference(root, monkeypatch, _pending_get_turns(caught=caught)):
        async with open_lane_host(root) as host:
            context_id = await _create(
                host, f"{'caught' if caught else 'uncaught'}-{level.value}", "Read it."
            )
            report = await _completion(host, context_id)
            state = host_server_state(host.app).services.runtime.resident_state(
                ContextId(context_id)
            )
    return report, state


@pytest.mark.anyio
@pytest.mark.parametrize("level", [AblationLevel.FULL, AblationLevel.MINUS_W], ids=str)
async def test_caught_and_uncaught_pending_reads_agree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, level: AblationLevel
) -> None:
    caught_report, caught_state = await _pending_sentence(
        tmp_path, monkeypatch, level, caught=True
    )
    uncaught_report, uncaught_state = await _pending_sentence(
        tmp_path, monkeypatch, level, caught=False
    )
    assert caught_report["status"] == "returned", caught_report
    assert caught_state.steps[0].terminal is not None
    assert caught_state.steps[0].terminal.kind is StepTerminalKind.COMPLETED
    assert uncaught_report["status"] == "returned", uncaught_report
    assert uncaught_report["output"] == "continued"
    failed = uncaught_state.steps[0]
    assert failed.terminal is not None
    assert failed.terminal.kind is StepTerminalKind.FAILED
    assert failed.terminal.error is not None
    assert (
        caught_report["output"].strip() == failed.terminal.error.agent_sentence.strip()
    )


def _history_turns() -> tuple[ExecutePythonTurn, ...]:
    # Bound 3 and ceiling 4. The first ceiling cross asks for one Maintenance
    # Step, which rides the old floor and runs the sacrificial print. The next
    # ordinary Step records the jumped floor; that Step is the read. The
    # ceiling is one past the bound, so the return after that read stays an
    # ordinary Step. The recent source is the last ordinary Step before the
    # Maintenance Step, inside both floors; the early source is not.
    return (
        execute_python_turn(
            "Recording an early source and a file.",
            "from pathlib import Path\n"
            'Path("note.txt").write_text("kept-note")\n'
            "def evicted_fn():\n"
            f'    return "{_EVICTED}"\n'
            'await me.dashboard.send("old-channel-body")\n'
            'print("evicted" + "-marker")\n',
        ),
        execute_python_turn("Leaving a spacer turn.", 'print("spacer")\n'),
        execute_python_turn("Leaving another spacer turn.", 'print("spacer-two")\n'),
        execute_python_turn("Leaving a third spacer turn.", 'print("spacer-three")\n'),
        execute_python_turn(
            "Recording a source that stays inside the window.",
            "def recent_fn():\n"
            f'    return "{_RECENT}"\n'
            'await me.dashboard.send("kept-channel-body")\n'
            'print("four")\n',
        ),
        execute_python_turn(
            "Crossing the retained-window ceiling.",
            'print("ceiling")\n',
        ),
        execute_python_turn(
            "Reading only what the admitted window still holds.",
            "def texts(hits):\n"
            "    rows = hits if isinstance(hits, list) else []\n"
            "    found = []\n"
            "    for hit in rows:\n"
            "        code = hit.get('code') if isinstance(hit, dict) else ''\n"
            "        found.append(str(code or ''))\n"
            "    return '\\n'.join(found)\n"
            "def page_text(page):\n"
            "    if isinstance(page, dict):\n"
            "        return str(page.get('text') or page)\n"
            "    return str(getattr(page, 'text', page))\n"
            'evicted_hits = await me.context.search("EVICTED_SOURCE_TOKEN", plane="code")\n'
            'recent_hits = await me.context.search("RECENT_SOURCE_TOKEN", plane="code")\n'
            "recent_history = await me.context.history(step_seq=recent_hits[0]['step'], limit=1)\n"
            "history_code = ''\n"
            "history_error = ''\n"
            "history_error_type = ''\n"
            "history_refusal = {}\n"
            "try:\n"
            "    old = await me.context.history(step_seq=0, limit=1)\n"
            "    history_code = str(old['items'][0].get('code') or '')\n"
            "except Exception as error:\n"
            "    history_error = str(error)\n"
            "    history_error_type = type(error).__name__\n"
            "    failure = getattr(error, 'error', None)\n"
            "    if failure is not None:\n"
            "        history_refusal = {'code': str(failure.code),\n"
            "                           'category': failure.category.value,\n"
            "                           'details': failure.details}\n"
            'evicted_manual = page_text(await man("evicted_fn"))\n'
            'recent_manual = page_text(await man("recent_fn"))\n'
            "from pathlib import Path\n"
            'note = Path("note.txt").read_text()\n'
            "channel = await me.dashboard.messages(limit=20)\n"
            "bodies = []\n"
            "for message in channel['messages']:\n"
            "    data = message.get('data') if isinstance(message, dict) else None\n"
            "    if isinstance(data, dict) and 'text' in data:\n"
            "        bodies.append(data['text'])\n"
            "report = {\n"
            "    'evicted_search': texts(evicted_hits),\n"
            "    'recent_search': texts(recent_hits),\n"
            "    'recent_history_code': str(recent_history['items'][0].get('code') or ''),\n"
            "    'history_code': history_code,\n"
            "    'history_error': history_error,\n"
            "    'history_error_type': history_error_type,\n"
            "    'history_refusal': history_refusal,\n"
            "    'evicted_manual': evicted_manual,\n"
            "    'recent_manual': recent_manual,\n"
            "    'note': note,\n"
            "    'messages': bodies,\n"
            "}\n",
        ),
        execute_python_turn(
            "Returning the record the previous Step read.",
            "return report\n",
        ),
    )


@pytest.mark.anyio
@pytest.mark.parametrize("level", [AblationLevel.FULL, AblationLevel.MINUS_L], ids=str)
async def test_exact_history_follows_the_recorded_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, level: AblationLevel
) -> None:
    policy = AblationPolicy(level=level)
    root = tmp_path / level.value
    _configure(root, level)
    turns = _history_turns()
    with _SummarizingInference(turns) as inference:
        await configure_local_provider(root, inference.port, monkeypatch)
        await set_instance_settings(root, _WINDOW)
        async with open_lane_host(root) as host:
            context_id = await _create(
                host, f"window-{level.value}", "Read the retained record."
            )
            report = await _completion(host, context_id)
            state = host_server_state(host.app).services.runtime.resident_state(
                ContextId(context_id)
            )
            source = next(
                step
                for step in state.steps
                if step.execution is not None
                and _EVICTED in (step.execution.canonical_code or "")
            )
            detail = await host.http.get(
                f"/ui-api/v1/contexts/{context_id}/runs/{source.run_id}/steps/"
                f"{source.step_id}/detail",
                headers=headers("ablation-step-detail"),
            )
    assert report["status"] == "returned", report
    output = report["output"]
    assert output["note"] == "kept-note"
    assert _RECENT in output["recent_search"]
    assert _RECENT in output["recent_manual"]
    assert detail.status_code == 200, detail.text
    assert _EVICTED in detail.json()["canonical_code"]
    reading = next(
        step
        for step in state.steps
        if step.execution is not None
        and "me.context.history" in (step.execution.canonical_code or "")
    )
    floor = admitted_step_floor(reading, past_is_retrievable=policy.past_is_retrievable)
    stored = {
        text
        for message in state.communication.messages
        if (text := _message_text(message)) is not None
    }
    assert {_OLD_BODY, _KEPT_BODY} <= stored
    assert _RECENT in output["recent_history_code"]
    assert _KEPT_BODY in output["messages"]
    identities = retained_visible_message_ids(
        state, reading, past_is_retrievable=policy.past_is_retrievable
    )
    if policy.past_is_retrievable:
        assert _EVICTED in output["history_code"]
        assert _EVICTED in output["evicted_search"]
        assert _EVICTED in output["evicted_manual"]
        assert {_OLD_BODY, _KEPT_BODY} <= set(output["messages"])
    else:
        window = reading.retained_turn_window
        assert floor is not None and int(source.seq) < floor, (
            f"source seq={int(source.seq)} floor={floor} "
            f"window={None if window is None else (window.mode, window.bound, window.ceiling, window.floor)} "
            f"steps={[(int(step.seq), None if step.retained_turn_window is None else int(step.retained_turn_window.floor or 0)) for step in state.steps]}"
        )
        assert not step_is_inside(source, reading=reading, floor=floor)
        assert _EVICTED not in output["history_code"]
        assert _EVICTED not in output["history_error"]
        assert output["history_error_type"] == "OperationFailed"
        assert output["history_refusal"]["code"] == "history_outside_window"
        assert output["history_refusal"]["category"] == "policy"
        assert output["history_refusal"]["details"]["requested_step"] == 0
        assert output["history_refusal"]["details"]["reading_step"] == int(reading.seq)
        assert _EVICTED not in output["evicted_search"]
        assert _EVICTED not in output["evicted_manual"]
        assert identities is not None
        visible = {
            text
            for message in state.communication.messages
            if message.message_id in identities
            and (text := _message_text(message)) in {_OLD_BODY, _KEPT_BODY}
        }
        reported = set(output["messages"])
        assert visible <= reported
        withheld = {_OLD_BODY, _KEPT_BODY} - visible
        assert withheld.isdisjoint(reported)
        older = [
            message
            for message in state.communication.messages
            if _message_text(message) in {_OLD_BODY, _KEPT_BODY}
            and float(message.occurred_at) < float(reading.started_at)
        ]
        assert older
        for message in older:
            text = _message_text(message)
            assert text is not None
            assert (text in reported) is (message.message_id in identities)


def _fresh_turns() -> tuple[ExecutePythonTurn, ...]:
    return (
        execute_python_turn(
            "Binding names, a file, and one WorkItem.",
            "from pathlib import Path\n"
            "x = 7\n"
            "box = {'n': 1}\n"
            "def kept_function():\n"
            "    return 'kept-function-body'\n"
            "class KeptClass:\n"
            "    pass\n"
            "import json as imported_json\n"
            'item = await work.create("Keep the goal", done_when="the note remains")\n'
            "await item.start()\n"
            "await item.complete()\n"
            'Path("note.txt").write_text("kept-note")\n'
            'print("seen-history")\n',
        ),
        execute_python_turn(
            "Reading what a fresh Step still holds.",
            "from pathlib import Path\n"
            "missing = [name for name in ("
            "'x', 'box', 'kept_function', 'KeptClass', 'imported_json', 'item'"
            ") if name in globals()]\n"
            'note = Path("note.txt").read_text()\n'
            "history = await me.context.history(limit=5)\n"
            "report = {\n"
            "    'missing': missing,\n"
            "    'note': note,\n"
            "    'history': str(history),\n"
            "    'bound': me.context.context_id is not None,\n"
            "}\n" + written_report_return("report"),
        ),
    )


@pytest.mark.anyio
async def test_a_fresh_step_drops_python_state_and_keeps_durable_records(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "minus-n"
    _configure(root, AblationLevel.MINUS_N)
    async with scripted_inference(root, monkeypatch, _fresh_turns()):
        async with open_lane_host(root) as host:
            context_id = await _create(
                host, "fresh-step", "Keep the file and the work."
            )
            report = await _completion(host, context_id)
            state = host_server_state(host.app).services.runtime.resident_state(
                ContextId(context_id)
            )
            output = await read_written_json_object(
                root, ContextId(context_id), context="fresh step"
            )
    assert report["status"] == "returned", report
    assert output["missing"] == []
    assert output["note"] == "kept-note"
    assert "seen-history" in output["history"]
    assert output["bound"] is True
    assert any(item.goal == "Keep the goal" for item in state.work.items)
