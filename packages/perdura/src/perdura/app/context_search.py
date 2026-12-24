"""Search canonical retained Context records without a second index."""

from __future__ import annotations

import json
from typing import Protocol

from perdura.abi.execution.context_operations import ContextCaller
from perdura.abi.json import JsonObject, JsonValue
from perdura.abi.tool.search_plane import (
    OBSERVATION_EXCERPT_RADIUS,
    OBSERVATION_MAX_EXCERPTS_PER_STEP,
    SearchPlane,
)
from perdura.app.archived_code_runs import archived_code_run, archived_text
from perdura.app.code_run_facts import code_run_sources
from perdura.app.context_execution_port import ContextExecutionMessages
from perdura.app.context_history_records import (
    code_run_history_item,
    read_code_run_submission,
)
from perdura.kernel.context.archived_code_run import ArchivedCodeRun
from perdura.kernel.context.code_run_state import CodeRunRecord, CodeRunSettlement
from perdura.kernel.context.context_tail import message_entry, settlement_text
from perdura.kernel.context.state import ContextState
from perdura.kernel.legacy import steps as legacy_steps
from perdura.kernel.legacy.steps import StepProjection, StepPromptRecord
from perdura.primitive.identities import ContextId
from pydantic import TypeAdapter

_JSON_VALUE = TypeAdapter(JsonValue)


class ContextSearchReadPort(ContextExecutionMessages, Protocol):
    async def search_snapshot(
        self,
        caller: ContextCaller,
        context_id: ContextId,
    ) -> ContextState: ...


class ContextHistorySearch:
    def __init__(
        self,
        history: ContextSearchReadPort,
    ) -> None:
        self._history = history

    async def search(
        self,
        *,
        caller: ContextCaller,
        context_id: ContextId,
        query: str,
        plane: SearchPlane,
        limit: int | None,
    ) -> JsonObject:
        if not query.strip() or (limit is not None and limit < 1):
            raise ValueError("Search requires a query and a positive optional limit")
        state = await self._history.search_snapshot(caller, context_id)
        if state.record.context_id != context_id:
            raise ValueError("Search snapshot belongs to another Context")
        needle = query.casefold()
        items: list[JsonValue] = []
        sources = (
            legacy_steps.retained_steps(state)
            if plane is SearchPlane.MESSAGES
            else code_run_sources(state)
        )
        for source in sources:
            if isinstance(source, StepProjection):
                prompt = legacy_steps.step_prompt(state, source.step_id)
                record = _step_record(source, prompt)
                if plane is SearchPlane.RESULTS:
                    item = _observation_item(record, prompt, needle=needle)
                else:
                    haystack = _plane_text(record, plane=plane)
                    item = record if needle in haystack.casefold() else None
            else:
                item = await self._native_item(
                    state, source, plane=plane, needle=needle
                )
            if item is None:
                continue
            items.append(item)
            if limit is not None and len(items) >= limit:
                break
        if plane is SearchPlane.MESSAGES and (limit is None or len(items) < limit):
            for posted in state.communication.all_messages():
                if needle not in message_entry(state, posted).text.casefold():
                    continue
                items.append(
                    {
                        "context_id": str(context_id),
                        "message_id": str(posted.message_id),
                        "message": _JSON_VALUE.validate_python(
                            posted.model_dump(mode="json")
                        ),
                    }
                )
                if limit is not None and len(items) >= limit:
                    break
        step_indices = [
            item["step"] for item in items if isinstance(item, dict) and "step" in item
        ]
        return {
            "query": query,
            "plane": plane.value,
            "n": len(items),
            "steps": step_indices,
            "items": items,
        }

    async def _native_item(
        self,
        state: ContextState,
        record: CodeRunRecord,
        *,
        plane: SearchPlane,
        needle: str,
    ) -> JsonObject | None:
        outcome = state.code_runs.settlement(record.code_run_id)
        if outcome is None or record.settled_message_id is None:
            return None
        archived = archived_code_run(state, str(record.code_run_id))
        if archived is not None:
            return _archived_item(
                state, record, archived, outcome, plane=plane, needle=needle
            )
        excerpts = (
            _observation_excerpts(settlement_text(outcome), needle=needle)
            if plane is SearchPlane.RESULTS
            else []
        )
        if plane is SearchPlane.RESULTS and not excerpts:
            return None
        source = await read_code_run_submission(
            self._history,
            state.record.context_id,
            record.code_run_id,
            record.submitted_message_id,
        )
        item = code_run_history_item(
            source, outcome, record.submitted_message_id, record.settled_message_id
        )
        item.update(context_id=str(state.record.context_id), intent=source.title)
        if plane is SearchPlane.RESULTS:
            item["observation"] = excerpts
        elif needle not in _plane_text(item, plane=plane).casefold():
            return None
        return item


def _archived_item(
    state: ContextState,
    record: CodeRunRecord,
    archived: ArchivedCodeRun,
    outcome: CodeRunSettlement,
    *,
    plane: SearchPlane,
    needle: str,
) -> JsonObject | None:
    """A CodeRun a released build ran, read from its archive."""

    item: JsonObject = {
        "context_id": str(state.record.context_id),
        "code_run_id": str(record.code_run_id),
        "source_message_id": str(record.submitted_message_id),
        "terminal_message_id": str(record.settled_message_id),
        "intent": record.title,
        "code": archived.code or "",
        "result": None,
        "error": outcome.detail or None,
        "status": outcome.outcome.value,
    }
    if plane is SearchPlane.RESULTS:
        excerpts = _observation_excerpts(archived_text(archived), needle=needle)
        return {**item, "observation": excerpts} if excerpts else None
    return item if needle in _plane_text(item, plane=plane).casefold() else None


def _step_record(step: StepProjection, prompt: StepPromptRecord | None) -> JsonObject:
    execution = step.execution
    visible = None if prompt is None else prompt.recorded_visible_messages
    mailbox: list[JsonValue] = []
    if visible is not None:
        mailbox.extend(
            _JSON_VALUE.validate_python(message.model_dump(mode="json"))
            for message in visible
        )
    return {
        "context_id": str(step.context_id),
        "code_run_id": str(step.step_id),
        "step_id": str(step.step_id),
        "step": int(step.seq),
        "intent": None if execution is None else execution.intent_summary,
        "code": "" if execution is None else execution.canonical_code,
        "mailbox": mailbox,
    }


def _plane_text(record: JsonObject, *, plane: SearchPlane) -> str:
    if plane is SearchPlane.CODE:
        intent = record.get("intent") or ""
        code = record.get("code") or ""
        return f"{intent}\n{code}"
    return json.dumps(record.get("mailbox") or [], ensure_ascii=False, sort_keys=True)


def _observation_item(
    record: JsonObject,
    prompt: StepPromptRecord | None,
    *,
    needle: str,
) -> JsonObject | None:
    """This Step's record plus bounded excerpts, or None with no match.

    A Step with no recorded prompt contributes nothing.
    """

    if prompt is None:
        return None
    excerpts = _observation_excerpts(prompt.turn.observations_content, needle=needle)
    if not excerpts:
        return None
    return {**record, "observation": excerpts}


def _observation_excerpts(body: str, *, needle: str) -> list[JsonValue]:
    """Bounded excerpts around each match, each at most one window wide.

    A match whose window would overlap the previously emitted window is
    skipped rather than merged into it, so every excerpt stays at most
    ``2 * OBSERVATION_EXCERPT_RADIUS + len(needle)`` characters even when
    matches recur densely.
    """

    if not needle or not body:
        return []
    folded = body.casefold()
    cursor = 0
    step = max(len(needle), 1)
    excerpts: list[JsonValue] = []
    previous_window_end: int | None = None
    while len(excerpts) < OBSERVATION_MAX_EXCERPTS_PER_STEP:
        found = folded.find(needle, cursor)
        if found == -1:
            break
        cursor = found + step
        window_start = max(0, found - OBSERVATION_EXCERPT_RADIUS)
        window_end = min(len(body), found + len(needle) + OBSERVATION_EXCERPT_RADIUS)
        if previous_window_end is not None and window_start <= previous_window_end:
            continue
        excerpts.append({"at": found, "text": body[window_start:window_end]})
        previous_window_end = window_end
    return excerpts


__all__ = ["ContextHistorySearch", "ContextSearchReadPort"]
