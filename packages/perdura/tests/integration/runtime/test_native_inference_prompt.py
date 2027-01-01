"""What one native inference reads and what its own text reaches."""

import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from helpers.context_view import ContextView, view_context
from helpers.conversation_runs import (
    converse,
    personal_context_id,
    post_directed_message,
)
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    code_tool_turn,
    scripted_inference,
)
from perdura.abi.execution.run_inbox_delivery import InputClaimKind
from perdura.abi.plugin.endpoint import context_endpoint_id
from perdura.infra.persistence.context.layout import context_store_path
from perdura.infra.persistence.message_log.payload_bytes import decode_payload_bytes
from perdura.infra.persistence.message_log.record_payload import unpack_record_payload
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.context.code_run_state import CodeRunOutcome, InferencePhase
from perdura.kernel.context.rows import CODE_RUN
from perdura.kernel.run.configuration_storage import configuration_ref
from perdura.primitive.identities import ContextId, MessageId

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)


def _user_contents(payload: object) -> str:
    assert isinstance(payload, dict)
    messages = payload["messages"]
    assert isinstance(messages, list)
    return "\n".join(
        str(message["content"]) for message in messages if message["role"] == "user"
    )


def _sent_by_agent(state: ContextView) -> list[str]:
    endpoint = context_endpoint_id(state.record.context_id)
    return [
        str(getattr(message.content, "text", ""))
        for message in state.messages
        if message.sender_endpoint_id == endpoint
    ]


@pytest.mark.anyio
async def test_a_later_inference_sees_the_names_an_earlier_code_run_wrote(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with scripted_inference(
        tmp_path,
        monkeypatch,
        (
            code_tool_turn(
                "Total the invoices.",
                "invoice_total = 40 + 2\ninvoice_total",
                title="Total the invoices",
            ),
            "The total is ready.",
            "I can read it.",
        ),
    ) as inference:
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            await converse(host, context, "Total the invoices")
            state = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context,
                predicate=lambda snapshot: snapshot.namespace_view is not None,
                what="the settled CodeRun's namespace view",
            )
            (settled,) = state.code_run_ends
            await converse(host, context, "What is the total?")
            later = _user_contents(inference.received_payloads[-1])
            writer = f"{settled.claim.code_run_id} (Total the invoices)"
            (row,) = [line for line in later.splitlines() if writer in line]
            assert row.startswith("[var:invoice_total] invoice_total")
            assert "42" in row
            assert str(settled.claim.code_run_id).startswith("r_")


@pytest.mark.anyio
async def test_model_text_stays_with_the_agent_and_reaches_no_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    thought = "The invoice batch looks incomplete."
    async with scripted_inference(
        tmp_path, monkeypatch, (thought, "Still thinking.")
    ) as inference:
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            await converse(host, context, "Look at the invoice batch")
            state = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context,
                predicate=lambda snapshot: bool(snapshot.notes),
                what="the inference's own note",
            )
            assert [note.text for note in state.notes] == [thought]
            assert thought not in _sent_by_agent(state)
            await converse(host, context, "Anything else?")
            assert thought in _user_contents(inference.received_payloads[-1])


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Accepts a Channel ID as repr-quoted data for a fixed reply.",
)
def _reply_program(channel_id: str, question_id: str) -> str:
    return (
        f"await me.get({channel_id!r}).send('Forty-two.', "
        f"reply_to={question_id!r})\n"
        "None"
    )


@pytest.mark.anyio
async def test_a_reply_sent_from_code_reaches_the_conversation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with scripted_inference(tmp_path, monkeypatch, ()) as inference:
        inference.hold_first_response()
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            channel = str(operator_channel_id(ContextId(context)))
            asked = await post_directed_message(
                host, context, "What is six times seven?"
            )
            admitted = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context,
                predicate=lambda snapshot: bool(snapshot.inferences),
                what="the Inference authority to be committed before provider response",
            )
            (authority,) = admitted.inferences
            assert authority.lifecycle is not None
            assert authority.lifecycle.phase is InferencePhase.QUEUED
            assert authority.lifecycle.terminal_message_id is None
            (input_record,) = (
                item
                for item in admitted.inputs
                if item.source_message_id == MessageId(str(asked))
            )
            assert input_record.claimed_by is not None
            assert input_record.claimed_by.kind is InputClaimKind.INFERENCE
            assert input_record.claimed_by.consumer_id == str(
                authority.origin.operation_id
            )
            assert authority.origin.run_id is None
            assert authority.origin.input_message_id == MessageId(str(asked))
            assert authority.request_message_id == MessageId(str(asked))
            assert authority.model_id == SCRIPTED_MODEL_ID
            assert (
                authority.permission_goal_epoch == admitted.record.permission_goal_epoch
            )
            assert authority.configuration_ref == configuration_ref(
                admitted.configuration_of(authority)
            )
            assert not admitted.code_runs
            inference.load(
                (
                    code_tool_turn(
                        "Answer the question.", _reply_program(channel, str(asked))
                    ),
                    "Sent.",
                )
            )
            inference.release_first_response()
            state = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context,
                predicate=lambda snapshot: bool(snapshot.code_run_ends),
                what="the CodeRun that sent the reply",
            )
            (sent,) = state.code_run_ends
            assert sent.outcome is CodeRunOutcome.SUCCEEDED, (
                sent.detail,
                sent.traceback,
            )
            (question,) = [
                message
                for message in state.messages
                if getattr(message.content, "text", None) == "What is six times seven?"
            ]
            (answer,) = [
                message
                for message in state.messages
                if message.reply_to == question.message_id
            ]
            assert answer.channel_id == question.channel_id
            assert answer.sender_endpoint_id == context_endpoint_id(ContextId(context))
            assert getattr(answer.content, "text", None) == "Forty-two."
            assert _sent_by_agent(state) == ["Forty-two."]
            finished = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context,
                predicate=lambda snapshot: any(
                    note.text == "Sent." for note in snapshot.notes
                )
                and snapshot.active_inference is None,
                what="the Inference to finish after sending its reply",
            )
            (terminal,) = finished.inferences
            assert (
                terminal.model_copy(update={"lifecycle": authority.lifecycle})
                == authority
            )
            assert terminal.lifecycle is not None
            assert terminal.lifecycle.phase is InferencePhase.SUCCEEDED
            assert (
                terminal.lifecycle.terminal_message_id == finished.turns[-1].message_id
            )
            (record,) = finished.code_runs
            assert record.inference_id == authority.origin.operation_id
            assert record.run_id is None
            assert all(
                turn.inference_id == authority.origin.operation_id
                and turn.run_id is None
                for turn in finished.turns
            )
            requests = inference.request_count
        async with open_lane_host(tmp_path) as restarted:
            recovered = await view_context(
                host_server_state(restarted.app).services.runtime.contexts,
                ContextId(context),
            )
            assert recovered.find_inference(authority.origin.operation_id) == terminal
            assert inference.request_count == requests
        database = context_store_path(tmp_path, ContextId(context))
        with closing(
            sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True)
        ) as connection:
            assert connection.execute(
                "SELECT count(*) FROM message_log WHERE name LIKE 'run.%'"
            ).fetchone() == (0,)
            assert connection.execute(
                "SELECT message_id FROM message_log WHERE name='inference.admitted'"
            ).fetchall() == [(str(authority.admission_message_id),)]
            assert connection.execute(
                "SELECT message_id FROM message_log WHERE name='inference.reply_recorded'"
            ).fetchall() == [(str(terminal.lifecycle.terminal_message_id),)]

            # The new raw facts carry one actual Inference identity. Older
            # retained records may still have their original Run alias.
            rows = connection.execute(
                "SELECT name, data_json FROM message_log WHERE name IN "
                "('inference.admitted', 'inference.prompt_recorded', "
                "'code_run.submitted', 'inference.reply_recorded') ORDER BY seq"
            ).fetchall()
            assert [name for name, _ in rows] == [
                "inference.admitted",
                "inference.prompt_recorded",
                "code_run.submitted",
                "inference.prompt_recorded",
                "inference.reply_recorded",
            ]
            for name, payload in rows:
                body = json.loads(decode_payload_bytes(payload))
                if name == "inference.prompt_recorded":
                    assert body["inference_id"] == str(authority.origin.operation_id)
                    assert "run_id" not in body
                else:
                    if name == "code_run.submitted":
                        # The fact names the row that holds the submission.
                        ((stored,),) = connection.execute(
                            "SELECT body FROM object WHERE kind = ? AND key = ?",
                            (CODE_RUN.name, body["code_run_id"]),
                        ).fetchall()
                        origin = json.loads(unpack_record_payload(stored))[
                            "inference_origin"
                        ]
                    else:
                        origin = body[
                            "origin"
                            if name == "inference.admitted"
                            else "inference_origin"
                        ]
                    assert origin["operation_id"] == str(authority.origin.operation_id)
                    assert "run_id" not in origin
