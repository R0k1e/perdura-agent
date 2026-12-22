"""Repeating a Skill transition is an idempotent outcome, never an owner fault."""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest
from helpers.context_completion import RunOutcomeStatus, wait_for_context_completion
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_app import create_test_http_app, http_app_token
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    code_tool_turn,
    execute_python_turn,
    scripted_inference,
    written_report_return,
)
from helpers.tool_sandbox_lane_support import json_object, read_written_json_object
from perdura.abi.execution.process_boundary import SandboxMode
from perdura.abi.execution.run_phase import RunPhase
from perdura.kernel.context.code_run_state import CodeRunOutcome
from perdura.sdk import (
    ChannelId,
    Client,
    ContextCreateRequest,
    ContextCreateSpec,
    ContextId,
    IdempotencyKey,
    MessageRequest,
)
from returns.result import Success

_SKILL_MD = """---
name: ledger-notes
description: Keep a small ledger.
metadata:
  version: 1.0.0
  when_to_use: Use when a task keeps a ledger.
---

# Ledger notes

Record each entry on its own line.
"""


def _skill_package(tmp_path: Path) -> Path:
    source = tmp_path / "ledger-notes"
    source.mkdir()
    (source / "SKILL.md").write_text(_SKILL_MD, encoding="utf-8")
    return source


def _spec(source: Path) -> ContextCreateSpec:
    return ContextCreateSpec(
        model_id=SCRIPTED_MODEL_ID,
        plugins=[source],
        mcp_servers=[],
        sandbox=SandboxMode.FULL_ACCESS,
    )


_REPEATED_TRANSITIONS = execute_python_turn(
    "Activate and deactivate the Skill twice each.",
    'first = await skill.activate("ledger-notes")\n'
    'again = await skill.activate("ledger-notes")\n'
    'off = await skill.deactivate("ledger-notes")\n'
    'off_again = await skill.deactivate("ledger-notes")\n'
    'report = {"first": first, "again": again, "off": off, "off_again": off_again}\n'
    + written_report_return(),
)


@pytest.mark.anyio
async def test_repeating_a_skill_transition_keeps_the_context_owner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = _skill_package(tmp_path)
    store_root = tmp_path / "instance"
    async with scripted_inference(store_root, monkeypatch, (_REPEATED_TRANSITIONS,)):
        app = create_test_http_app(store_root)
        async with app.router.lifespan_context(app):
            async with Client.connect(
                "http://perdura.test",
                transport=httpx.ASGITransport(app=app),
                token=http_app_token(app),
            ) as client:
                created = await client.contexts.create(
                    ContextCreateRequest(
                        instructions="Keep a ledger", spec=_spec(source)
                    ),
                    idempotency_key=IdempotencyKey("skill-repeat:start"),
                )
                assert isinstance(created, Success), created
                context_id = created.unwrap().context_id
                completed = await wait_for_context_completion(
                    client, ContextId(context_id)
                )
                assert isinstance(completed, Success), completed
                assert completed.unwrap().status is RunOutcomeStatus.RETURNED
                report = await read_written_json_object(
                    store_root, ContextId(context_id), context="repeat report"
                )
                outcomes = {
                    key: json_object(value, context=key)
                    for key, value in report.items()
                }
                assert {
                    key: (item["state"], item["changed"])
                    for key, item in outcomes.items()
                } == {
                    "first": ("active", True),
                    "again": ("active", False),
                    "off": ("inactive", True),
                    "off_again": ("inactive", False),
                }


_ACTIVATE_AND_PARK = execute_python_turn(
    "Activate the Skill and wait for the operator.",
    'await skill.activate("ledger-notes")\n'
    "await events.subscribe(source=events.source.timer.after(3600.0))\nawait suspend()",
)
_ACTIVATE_AGAIN = execute_python_turn(
    "Activate the already active Skill after the Host reopened.",
    'again = await skill.activate("ledger-notes")\n'
    'report = {"again": again}\n' + written_report_return(),
)


@pytest.mark.anyio
async def test_a_persisted_active_skill_reactivated_after_reopen_succeeds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The persisted shape of a workspace that faulted on reactivation recovers.

    The faulting activation never committed, so such a workspace persists only
    the active Skill and a Run whose next Step calls ``skill.activate`` again.
    Reopening the Host and driving that Step must succeed on the same owner.
    """
    source = _skill_package(tmp_path)
    store_root = tmp_path / "instance"
    async with scripted_inference(
        store_root, monkeypatch, (_ACTIVATE_AND_PARK, _ACTIVATE_AGAIN)
    ):
        app = create_test_http_app(store_root)
        async with app.router.lifespan_context(app):
            state = host_server_state(app)
            async with Client.connect(
                "http://perdura.test",
                transport=httpx.ASGITransport(app=app),
                token=http_app_token(app),
            ) as client:
                created = await client.contexts.create(
                    ContextCreateRequest(
                        instructions="Keep a ledger", spec=_spec(source)
                    ),
                    idempotency_key=IdempotencyKey("skill-reopen:start"),
                )
                assert isinstance(created, Success), created
                started = created.unwrap()
                await wait_for_context_state(
                    state,
                    context_id=started.context_id,
                    predicate=lambda snapshot: bool(snapshot.runs)
                    and snapshot.runs[-1].phase is RunPhase.WAITING,
                    what="the Run parked with its Skill active",
                )

        app = create_test_http_app(store_root)
        async with app.router.lifespan_context(app):
            async with Client.connect(
                "http://perdura.test",
                transport=httpx.ASGITransport(app=app),
                token=http_app_token(app),
            ) as client:
                sent = await client.channels.send_message(
                    ContextId(started.context_id),
                    ChannelId(started.channel_id),
                    MessageRequest(message="Continue the ledger."),
                    idempotency_key=IdempotencyKey("skill-reopen:wake"),
                )
                assert isinstance(sent, Success), sent
                completed = await wait_for_context_completion(
                    client, ContextId(started.context_id)
                )
                assert isinstance(completed, Success), completed
                assert completed.unwrap().status is RunOutcomeStatus.RETURNED
                report = await read_written_json_object(
                    store_root, ContextId(started.context_id), context="reopen report"
                )
                again = json_object(report["again"], context="again")
                assert (again["state"], again["changed"]) == ("active", False)


_ACTIVATE_THEN_SUSPEND = execute_python_turn(
    "Activate the Skill and suspend with nothing else to wait for.",
    'await skill.activate("ledger-notes")\nawait suspend()',
)
_READ_THE_SKILL_STATE = execute_python_turn(
    "Read the Skill's state on the Step the activation woke.",
    "rows = await skill.list()\n"
    'report = {"states": [row["state"] for row in rows if row["name"] == "ledger-notes"]}\n'
    + written_report_return(),
)


@pytest.mark.anyio
async def test_activating_a_skill_then_suspending_wakes_the_task_at_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A park with only the activation behind it is ended by the activation.

    Nothing else registers a waker, so without the activation's own wake the Run
    would stay parked and a non-interactive Context would stop pending.
    """
    source = _skill_package(tmp_path)
    store_root = tmp_path / "instance"
    async with scripted_inference(
        store_root, monkeypatch, (_ACTIVATE_THEN_SUSPEND, _READ_THE_SKILL_STATE)
    ) as inference:
        app = create_test_http_app(store_root)
        async with app.router.lifespan_context(app):
            async with Client.connect(
                "http://perdura.test",
                transport=httpx.ASGITransport(app=app),
                token=http_app_token(app),
            ) as client:
                created = await client.contexts.create(
                    ContextCreateRequest(
                        instructions="Keep a ledger", spec=_spec(source)
                    ),
                    idempotency_key=IdempotencyKey("skill-wake:start"),
                )
                assert isinstance(created, Success), created
                context_id = created.unwrap().context_id
                completed = await wait_for_context_completion(
                    client, ContextId(context_id)
                )
                assert isinstance(completed, Success), completed
                assert completed.unwrap().status is RunOutcomeStatus.RETURNED
                report = await read_written_json_object(
                    store_root, ContextId(context_id), context="wake report"
                )
                assert report["states"] == ["active"]
                assert inference.request_count == 2


@pytest.mark.anyio
async def test_native_skill_mutation_preserves_admission_and_survives_reopen(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    source = _skill_package(tmp_path)
    store_root = tmp_path / "instance"
    turns = (
        code_tool_turn(
            "Activate the ledger Skill.",
            'first = await skill.activate("ledger-notes")\n'
            'again = await skill.activate("ledger-notes")\n'
            'assert first["changed"] and not again["changed"]\n'
            "entries = await skill.list()\n"
            'assert next(row["state"] for row in entries if row["name"] == "ledger-notes") == "active"\n'
            "first",
        ),
        "Ledger instructions are active.",
        code_tool_turn(
            "Deactivate the ledger Skill after reopening.",
            'again = await skill.activate("ledger-notes")\n'
            'off = await skill.deactivate("ledger-notes")\n'
            'off_again = await skill.deactivate("ledger-notes")\n'
            'assert not again["changed"] and off["changed"] and not off_again["changed"]\n'
            "entries = await skill.list()\n"
            'assert next(row["state"] for row in entries if row["name"] == "ledger-notes") == "inactive"\n'
            "off",
        ),
        "Ledger instructions are inactive.",
    )
    async with scripted_inference(store_root, monkeypatch, turns) as inference:
        app = create_test_http_app(store_root)
        async with app.router.lifespan_context(app):
            async with Client.connect(
                "http://perdura.test",
                transport=httpx.ASGITransport(app=app),
                token=http_app_token(app),
            ) as client:
                created = await client.contexts.create(
                    ContextCreateRequest(
                        instructions="Keep a ledger", spec=_spec(source)
                    ),
                    idempotency_key=IdempotencyKey("native-skill:start"),
                )
                assert isinstance(created, Success), created
                started = created.unwrap()
                active = await wait_for_context_state(
                    host_server_state(app),
                    context_id=started.context_id,
                    predicate=lambda snapshot: any(
                        note.text == "Ledger instructions are active."
                        for note in snapshot.code_runs.notes
                    )
                    and snapshot.code_runs.active_inference() is None,
                    what="the native inference to finish with the activated Skill",
                )
                assert active.runs == ()
                assert all(
                    item.outcome is CodeRunOutcome.SUCCEEDED
                    for item in active.code_runs.settled
                )
                admission = active.code_runs.admissions[-1]
                assert admission.execution_skills == ()
                (pin,) = admission.effective_skills
                assert pin.name == "ledger-notes"
                assert "Record each entry on its own line." in str(
                    inference.received_payloads[-1]
                )

        app = create_test_http_app(store_root)
        async with app.router.lifespan_context(app):
            async with Client.connect(
                "http://perdura.test",
                transport=httpx.ASGITransport(app=app),
                token=http_app_token(app),
            ) as client:
                sent = await client.channels.send_message(
                    ContextId(started.context_id),
                    ChannelId(started.channel_id),
                    MessageRequest(message="Stop applying the ledger instructions."),
                    idempotency_key=IdempotencyKey("native-skill:continue"),
                )
                assert isinstance(sent, Success), sent
                inactive = await wait_for_context_state(
                    host_server_state(app),
                    context_id=started.context_id,
                    predicate=lambda snapshot: any(
                        note.text == "Ledger instructions are inactive."
                        for note in snapshot.code_runs.notes
                    )
                    and snapshot.code_runs.active_inference() is None,
                    what="the reopened native inference to finish after deactivation",
                )
                assert inactive.runs == ()
                assert all(
                    item.outcome is CodeRunOutcome.SUCCEEDED
                    for item in inactive.code_runs.settled
                )
                continued = inactive.code_runs.admissions[-1]
                assert tuple(item.name for item in continued.execution_skills) == (
                    "ledger-notes",
                )
                assert continued.current_execution_skills == ()
                assert inactive.code_runs.admissions[0].effective_skills == (pin,)


pytestmark = pytest.mark.contract_family("runtime.plugins")
