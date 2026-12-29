"""A person at the Dashboard and the Agent they talk to, seen only from outside.

`Person` does what the Dashboard and the public API let a person do and reads
what they return. `AgentScript` is the model: it answers a new input with the
code a test wrote for it. Nothing here reads the Host's state, its store or a
class of its runtime, so the same test judges any implementation of the Host.
"""

from __future__ import annotations

import json
import re
import threading
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field, replace
from itertools import count

import anyio
import httpx
from pydantic import TypeAdapter

from helpers.http_sdk_lane_app import LaneHost
from helpers.queued_inference import (
    ExecutePythonTurn,
    ProviderRequest,
    QueuedInferenceServer,
    ScriptedTurn,
    code_tool_turn,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

type Json = dict[str, object]
_OBJECT = TypeAdapter(dict[str, object])
_ROWS = TypeAdapter(list[dict[str, object]])

NOTED: ScriptedTurn = "Noted."


class AgentScript(QueuedInferenceServer):
    """A model that runs one program per message it was given one for.

    An inference no program was written for, and the one that reads what a
    program returned, end with a remark. A program finds the message it
    answers in `message_id`, as the model reads it beside the text.
    """

    def __init__(self) -> None:
        super().__init__(())
        self._programs: dict[int, str] = {}
        self._pause_after: str | None = None
        self._speaks = threading.Event()
        self._speaks.set()

    @local_launch_effect(
        LaunchEffect.DATA_ONLY,
        reason="The program text is a literal of the calling test and only reaches the sandbox as a scripted model answer.",
    )
    def when(
        self,
        said: str,
        code: str,
        *,
        background: bool = False,
        notify: str | None = None,
        progress_reminder: float | None = None,
    ) -> None:
        """Answer the next inference whose input holds `said` with `code`."""

        turn = code_tool_turn(
            "Do what was asked.", code, background=background, notify=notify
        )
        if progress_reminder is not None:
            turn = replace(
                turn, options={**turn.options, "progress_reminder": progress_reminder}
            )
        self._programs[id(turn)] = said
        self.answer_when(said, turn)

    def pause_after(self, said: str) -> None:
        """Say nothing more after the program for `said` until `go_on`."""

        self._pause_after = said

    def go_on(self) -> None:
        self._speaks.set()

    def _answer_outside_the_script(self, request: ProviderRequest) -> ScriptedTurn:
        return self.answer(request.payload)

    def answer(self, payload: object) -> ScriptedTurn:
        """What the model says to a request, whichever protocol carried it."""

        self._speaks.wait(RUNTIME_OBSERVATION_BUDGET_SECONDS)
        selected = self._marked_answer(payload)
        if isinstance(selected, ExecutePythonTurn) and (
            self._programs[id(selected)] == self._pause_after
        ):
            self._pause_after = None
            self._speaks.clear()
        if not isinstance(selected, ExecutePythonTurn):
            return NOTED if selected is None else selected
        # A line break in JSON text ends in a letter, which would join the id after it.
        shown = json.dumps(payload, ensure_ascii=False).replace("\\n", " ")
        before = shown.rpartition(self._programs[id(selected)])[0]
        named = re.findall(r"\bm_[0-9a-z]+", before)
        if not named:
            return selected
        return replace(selected, code=f"message_id = {named[-1]!r}\n{selected.code}")

    def asked(self) -> str:
        """Everything the model has been shown, as JSON text."""

        return json.dumps(self.received_payloads, ensure_ascii=False)


@dataclass
class Person:
    host: LaneHost
    _keys: count[int] = field(default_factory=lambda: count(1))
    # Programs that had failed before the person wrote again: what is waited for
    # since then does not come from them.
    _over: set[object] = field(default_factory=set)

    async def get(self, path: str, **query: object) -> object:
        response = await self.host.http.get(path, params=query)
        assert response.status_code == 200, f"{path}: {response.text}"
        return response.json()

    async def view(self, path: str, **query: object) -> Json:
        return _OBJECT.validate_python(await self.get(path, **query))

    async def rows(self, path: str, **query: object) -> list[Json]:
        return _ROWS.validate_python(await self.get(path, **query))

    async def send(
        self, method: str, path: str, body: object = None, **query: str
    ) -> httpx.Response:
        """One change the person asks for, under its own idempotency key."""

        key = f"person-{next(self._keys)}"
        return await self.host.http.request(
            method,
            path,
            json=body,
            params=query,
            headers={"X-Request-ID": key, "Idempotency-Key": key},
        )

    async def change(
        self, method: str, path: str, body: object = None, **query: str
    ) -> Json:
        response = await self.send(method, path, body, **query)
        assert response.status_code == 200, f"{path}: {response.text}"
        read = response.json()
        return _OBJECT.validate_python(read) if isinstance(read, dict) else {}

    async def until[T](
        self,
        read: Callable[[], Awaitable[T | None]],
        what: str,
        *,
        context: str | None = None,
    ) -> T:
        """Read again until there is an answer.

        With `context`, a program that failed since the person last wrote to
        that Agent ends the wait at once: nothing it was asked for can follow.
        """

        deadline = anyio.current_time() + RUNTIME_OBSERVATION_BUDGET_SECONDS
        while (found := await read()) is None:
            failed = [] if context is None else await self._failed(context)
            errors = [run for run in failed if run["id"] not in self._over]
            if errors or anyio.current_time() > deadline:
                seen = errors or (context and await self.code_runs(context))
                raise AssertionError(f"Never observed: {what}. {seen}")
            await anyio.sleep(0.05)
        return found

    async def _failed(self, context: str) -> list[Json]:
        """The programs the model wrote for that Agent that ended in an error."""

        return [
            run
            for run in await self.code_runs(context)
            if run["status"] == "failed" and run["origin"] == "inference"
        ]

    async def damage_told(self, context: str) -> set[tuple[str, str]]:
        """The damaged records, kind and key, that the activity says it told of."""

        page = await self.view(
            f"/ui-api/v1/contexts/{context}/activity", filter="code_runs", limit=1000
        )
        told = [
            terminal["unreadable"]
            for item in _ROWS.validate_python(page["items"])
            if isinstance(terminal := item["terminal"], dict)
        ]
        return {
            (str(record["kind"]), str(record["key"]))
            for record in told
            if isinstance(record, dict)
        }

    async def personal(self) -> str:
        return str((await self.view("/ui-api/v1/personal-context"))["context_id"])

    async def workspace(self, name: str) -> str:
        created = await self.change("POST", "/ui-api/v1/contexts", {"name": name})
        return str(created["context_id"])

    async def channels(self, context: str) -> list[Json]:
        return await self.rows(f"/ui-api/v1/contexts/{context}/channels")

    async def channel(self, context: str) -> str:
        """The conversation of this Agent that opens beside its page."""

        # An attached chat is one too; the Dashboard opens the first.
        default = next(row for row in await self.channels(context) if row["is_default"])
        return str(default["channel_id"])

    async def write(self, context: str, text: str) -> str:
        channel = await self.channel(context)
        self._over |= {run["id"] for run in await self._failed(context)}
        posted = await self.change(
            "POST",
            f"/ui-api/v1/contexts/{context}/channels/{channel}/messages",
            {"message": text},
        )
        return str(posted["message_id"])

    async def messages(self, context: str, channel: str | None = None) -> list[Json]:
        name = channel if channel is not None else await self.channel(context)
        page = await self.view(
            f"/ui-api/v1/contexts/{context}/channels/{name}/messages"
        )
        return _ROWS.validate_python(page["messages"])

    async def told(
        self, context: str, opening: str, *, channel: str | None = None
    ) -> str:
        """The first message of the Agent that starts with `opening`, once it is there."""

        return await self.until(
            lambda: self._said(context, opening, channel),
            f"a message {opening!r}",
            context=context,
        )

    async def _said(
        self, context: str, opening: str, channel: str | None
    ) -> str | None:
        for row in await self.messages(context, channel):
            text = str(member(row, "data").get("text", ""))
            if text.startswith(opening) and not member(row, "meta")["sender_is_user"]:
                return text
        return None

    async def cards(self, context: str) -> list[Json]:
        """The requests of this Agent that wait for the person."""

        return [
            row
            for channel in await self.channels(context)
            for row in await self.messages(context, str(channel["channel_id"]))
            if member(row, "data")["kind"] == "interaction_request"
            and member(member(row, "data"), "lifecycle")["state"] == "awaiting_response"
        ]

    async def asked(self, context: str, number: int = 1) -> list[Json]:
        """Exactly `number` requests that wait for the person at the same time."""

        async def read() -> list[Json] | None:
            waiting = await self.cards(context)
            return waiting if len(waiting) >= number else None

        waiting = await self.until(read, f"{number} waiting requests", context=context)
        assert len(waiting) == number, waiting
        return waiting

    async def answer(self, context: str, card: Json, response: Json) -> Json:
        return await self.change(
            "POST",
            f"/ui-api/v1/contexts/{context}/channels/messages/respond",
            {
                "channel_id": card["channel"],
                "reply_to_message_id": card["message_id"],
                "response": response,
            },
        )

    async def approve(
        self, context: str, card: Json, decision: str = "approve", **more: object
    ) -> Json:
        return await self.answer(
            context, card, {"intent": "approval", "decision": decision, **more}
        )

    async def allows(
        self,
        context: str,
        opening: str,
        decision: str = "approve",
    ) -> str:
        """Allow what the Agent asks for until it says something that starts so."""

        async def said() -> str | None:
            for card in await self.cards(context):
                await self.approve(context, card, decision)
            return await self._said(context, opening, None)

        return await self.until(said, f"a message {opening!r}", context=context)

    async def rests(self, context: str) -> None:
        """Wait until the Agent has read everything it was given and stopped."""

        async def resting() -> bool | None:
            page = await self.view(f"/ui-api/v1/contexts/{context}/inferences")
            rows = page["items"]
            assert isinstance(rows, list), rows
            phases = {row["phase"] for row in rows}
            return phases <= {"succeeded", "failed", "cancelled"} or None

        await self.until(resting, "the Agent at rest")

    async def code_runs(self, context: str) -> list[Json]:
        """Read outcomes of the operations, including calls that raised none."""
        page = await self.view(f"/ui-api/v1/contexts/{context}/code-runs")
        rows = page["items"]
        assert isinstance(rows, list), rows
        return [
            {
                "id": row["code_run_id"],
                "title": row["title"],
                "origin": row["origin"],
                "status": row["status"],
                "error": row["error"],
                "calls": _operation_outcomes(row["operations"]),
            }
            for row in rows
        ]


def _operation_outcomes(operations: list[Json]) -> list[tuple[object, object, object]]:
    parents = {item["parent_operation_id"] for item in operations}
    return [
        (item["name"], item["outcome"], item["error_summary"])
        for call in operations
        if call["operation_id"] not in parents
        for item in _ROWS.validate_python(call["effects"]) or [call]
    ]


def member(row: Mapping[str, object], name: str) -> Json:
    return _OBJECT.validate_python(row[name])


__all__ = ["NOTED", "AgentScript", "Json", "Person", "member"]
