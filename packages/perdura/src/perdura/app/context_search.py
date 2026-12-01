"""Search canonical retained Context Step records without a second index."""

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
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.admitted_history import (
    admitted_step_floor,
    history_reading_step,
    step_is_inside,
)
from perdura.kernel.execution.step_prompt_record import StepPromptRecord
from perdura.kernel.run.projections import StepProjection
from perdura.primitive.identities import ContextId
from pydantic import TypeAdapter

_JSON_VALUE = TypeAdapter(JsonValue)


class ContextSearchReadPort(Protocol):
    async def search_snapshot(
        self,
        caller: ContextCaller,
        context_id: ContextId,
    ) -> ContextState: ...


class ContextHistorySearch:
    def __init__(
        self,
        history: ContextSearchReadPort,
        *,
        past_is_retrievable: bool = True,
    ) -> None:
        self._history = history
        self._past_is_retrievable = past_is_retrievable

    async def search(
        self,
        *,
        caller: ContextCaller,
        context_id: ContextId,
        query: str,
        plane: SearchPlane,
        limit: int | None,
        caller_state: ContextState | None = None,
    ) -> JsonObject:
        if not query.strip() or (limit is not None and limit < 1):
            raise ValueError("Search requires a query and a positive optional limit")
        state = await self._history.search_snapshot(caller, context_id)
        if state.record.context_id != context_id:
            raise ValueError("Search snapshot belongs to another Context")
        needle = query.casefold()
        items: list[JsonValue] = []
        steps = state.steps
        reading = history_reading_step(
            caller_state,
            caller,
            target_context_id=context_id,
            past_is_retrievable=self._past_is_retrievable,
        )
        floor = (
            None
            if reading is None
            else admitted_step_floor(
                reading, past_is_retrievable=self._past_is_retrievable
            )
        )
        for step in steps:
            if reading is not None and not step_is_inside(
                step, reading=reading, floor=floor
            ):
                continue
            prompt = state.step_prompts.get(step.step_id)
            record = _step_record(step, prompt)
            if plane is SearchPlane.OBSERVATION:
                item = _observation_item(record, prompt, needle=needle)
                if item is None:
                    continue
                items.append(item)
            else:
                haystack = _plane_text(record, plane=plane)
                if needle not in haystack.casefold():
                    continue
                items.append(record)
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
