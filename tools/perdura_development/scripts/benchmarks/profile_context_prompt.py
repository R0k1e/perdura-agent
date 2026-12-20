"""Manual scripted measurement of what each inference is sent, by segment.

Drives one Personal Context through a fixed conversation against the scripted
provider and reports, per request, its characters by prompt segment and the
prefix it shares with the request before it. No thresholds, verdicts or gate
integration. It needs no credential and writes to a temporary Instance.

Invoke from the repository root with PYTHONPATH=.:packages/perdura/tests. A
checkout from before me.context runs the same user turns; its Agent cannot
prune, so those turns are plain replies, and its Maintenance edits
``args["history"]``.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import re
import tempfile
import time
from dataclasses import asdict, dataclass, field
from functools import partial
from pathlib import Path

import anyio
import pytest
from helpers.conversation_runs import converse, personal_context_id
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.queued_inference import ScriptedTurn, code_tool_turn, scripted_inference
from perdura.infra.runtime.context_host import ContextHostRuntime
from perdura.kernel.context.state import ContextState
from perdura.kernel.run.maintenance_round import is_idle_maintenance
from perdura.kernel.run.models import SETTLED_RUN_PHASES
from perdura.primitive.identities import ContextId, OccurredAt
from pydantic import BaseModel

EDITS_CONTEXT = (
    importlib.util.find_spec("perdura.kernel.context.context_editing") is not None
)
# What a cached prefix character costs against an uncached one.
CACHED_PRICE = 0.1
_SECTIONS = {
    "[Capabilities]": "catalog",
    "[Me]": "me",
    "[Permissions]": "permissions",
    "[Instructions]": "instructions",
    "[Memory]": "memory",
    "[Now]": "now",
    "[Standing context]": "standing",
    "[Work history]": "history",
    "[Tail]": "tail",
    "[Current state]": "state",
    "[Input]": "input",
}
_SECTION = re.compile(
    r"(?m)^(" + "|".join(re.escape(name) for name in _SECTIONS) + r")$"
)
_WRITE_HISTORY = (
    "me.context.history.append({'kind': 'history', 'text': %r})\n"
    "me.context.standing.append({'kind': 'fact', 'text': %r})\n"
    "me.context.tail[:] = []\nNone"
)
_WRITE_HISTORY_BEFORE = (
    "entry = args['history'][-1]\n"
    "args['standing_context'].append(dict(entry, id='fact', text=%r))\n"
    "args['history'][:] = [dict(entry, text=%r)]\nargs"
)


class _Payload(BaseModel):
    messages: list[dict[str, object]]


@dataclass(frozen=True)
class Turn:
    label: str
    text: str
    answers: tuple[ScriptedTurn, ...]
    maintenance: tuple[str, str] | None = None


@dataclass(frozen=True)
class Request:
    turn: str
    chars: int
    common_prefix: int
    segments: dict[str, int]


@dataclass
class Report:
    requests: list[Request] = field(default_factory=list)


def short_conversation() -> tuple[Turn, ...]:
    return (
        Turn("plain", "Hello", ("Hello there.",)),
        Turn(
            "code",
            "Load the export",
            (
                code_tool_turn("Load.", "rows = list(range(500))\nlen(rows)"),
                "Loaded.",
            ),
        ),
        Turn("plain", "What did you load?", ("Rows.",)),
        Turn(
            "code",
            "Count them",
            (code_tool_turn("Count.", "total = len(rows)\ntotal"), "500."),
        ),
        Turn("plain", "Thanks", ("Welcome.",)),
        Turn("plain", "Anything else?", ("No.",)),
    )


def long_conversation(turns: int) -> tuple[Turn, ...]:
    """Questions and small calculations, with a large output every tenth turn.

    The turn after a large output folds it. Maintenance runs after the middle
    turn and again near the end.
    """

    result: list[Turn] = []
    for number in range(1, turns + 1):
        position = number % 10
        if position == 4:
            result.append(
                Turn(
                    "large output",
                    f"Show me the raw download log of batch {number}.",
                    (
                        code_tool_turn(
                            "Print the log.",
                            f"for i in range(400):\n"
                            f"    print(f'batch {number} file {{i:04d}}.csv ok 2048 bytes')\n"
                            f"failed_{number} = [17, 203]\nlen(failed_{number})",
                        ),
                        f"Batch {number}: 400 files, 2 failed (0017 and 0203).",
                    ),
                )
            )
        elif position == 5:
            folded: tuple[ScriptedTurn, ...] = ("The log is no longer needed.",)
            if EDITS_CONTEXT:
                folded = (
                    code_tool_turn(
                        "Fold the log.",
                        f"me.context.tail[:] = [\n"
                        f"    dict(e, text='Batch {number - 1}: 400 files, 2 failed.')\n"
                        f"    if e['kind'] == 'settlement' and 'bytes' in e['text'] else e\n"
                        f"    for e in me.context.tail\n]\nNone",
                    ),
                    *folded,
                )
            result.append(
                Turn(
                    "prune", f"Keep only the conclusion of batch {number - 1}.", folded
                )
            )
        elif position in {2, 7, 9}:
            result.append(
                Turn(
                    "code",
                    f"Add up the amounts of invoice group {number}, please.",
                    (
                        code_tool_turn(
                            "Sum the group.",
                            f"amounts_{number} = [{number} * k for k in range(1, 13)]\n"
                            f"sum(amounts_{number})",
                        ),
                        f"Group {number} adds up to {78 * number}.",
                    ),
                )
            )
        else:
            result.append(
                Turn(
                    "plain",
                    f"Question {number}: which of the supplier's terms applies to a "
                    "late delivery, and does it change what we pay this month?",
                    (
                        f"Answer {number}: clause {number} applies; a delivery more than "
                        "ten days late cuts the invoice by five percent, so this "
                        "month's payment falls accordingly.",
                    ),
                )
            )
        if number in {turns // 2, turns - 4}:
            last = result.pop()
            result.append(
                Turn(
                    last.label,
                    last.text,
                    last.answers,
                    maintenance=(
                        f"Turns up to {number}: answered contract questions, summed the "
                        "invoice groups and checked the download batches; each batch had "
                        "400 files with 0017 and 0203 failed.",
                        f"As of turn {number}: a delivery over ten days late cuts the "
                        "invoice by five percent.",
                    ),
                )
            )
    return tuple(result)


def _message_text(message: dict[str, object]) -> str:
    content = message.get("content")
    calls = message.get("tool_calls")
    return (content if isinstance(content, str) else json.dumps(content or "")) + (
        json.dumps(calls) if calls else ""
    )


def _segments_before(text: str) -> dict[str, int]:
    """One user message of the layout before me.context: sections, then JSON."""

    start = 0 if text.startswith("{") else text.rfind('\n\n{"goal"') + 2
    if start < 2 and not text.startswith("{"):
        return {"history": len(text)}
    mailbox = json.loads(text[start:])
    goal = len(json.dumps(mailbox.pop("goal"), ensure_ascii=False))
    conversation = len(json.dumps(mailbox.pop("conversation"), ensure_ascii=False))
    return {
        "standing": goal,
        "tail": conversation,
        "state": start,
        "input": len(text) - start - goal - conversation,
    }


def segments(messages: list[dict[str, object]]) -> dict[str, int]:
    """The characters each segment of one request holds."""

    system = _message_text(messages[0])
    protocol, catalog, _ = system.partition("\n\n[Capabilities]\n")
    sizes = {"system": len(protocol)}
    if catalog:
        sizes["catalog"] = len(system) - len(protocol)
    first_turn = next(
        (i for i, item in enumerate(messages) if item["role"] == "assistant"),
        len(messages),
    )
    sizes["continuation"] = sum(len(_message_text(m)) for m in messages[first_turn:])
    for message in messages[1:first_turn]:
        text = _message_text(message)
        marks = list(_SECTION.finditer(text)) if EDITS_CONTEXT else []
        if not marks:
            for name, size in _segments_before(text).items():
                sizes[name] = sizes.get(name, 0) + size
            continue
        sizes["agent"] = sizes.get("agent", 0) + marks[0].start()
        for mark, following in zip(
            marks, [*(m.start() for m in marks[1:]), len(text)], strict=True
        ):
            name = _SECTIONS[mark.group(1)]
            sizes[name] = sizes.get(name, 0) + following - mark.start()
    return sizes


def _common(left: str, right: str) -> int:
    return next(
        (i for i, (a, b) in enumerate(zip(left, right, strict=False)) if a != b),
        min(len(left), len(right)),
    )


def totals(rows: list[Request]) -> dict[str, object]:
    total = sum(row.chars for row in rows)
    common = sum(row.common_prefix for row in rows)
    by_segment: dict[str, int] = {}
    for row in rows:
        for name, size in row.segments.items():
            by_segment[name] = by_segment.get(name, 0) + size
    return {
        "requests": len(rows),
        "chars": total,
        "common_prefix_chars": common,
        "common_prefix_share": round(common / total, 4),
        "estimated_cost": round(total - common + CACHED_PRICE * common),
        "segments": by_segment,
    }


def _maintenance_settled(count: int, state: ContextState) -> bool:
    return (
        sum(
            is_idle_maintenance(run.invocation) and run.phase in SETTLED_RUN_PHASES
            for run in state.runs
        )
        >= count
    )


async def measure(conversation: tuple[Turn, ...], payload_path: Path | None) -> Report:
    report = Report()
    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    sent: list[object] = []
    try:
        with tempfile.TemporaryDirectory(prefix="prompt-profile-") as directory:
            root = Path(directory)
            async with scripted_inference(root, monkeypatch, ()) as inference:
                async with open_lane_host(root) as host:
                    context = await personal_context_id(host)
                    server = host_server_state(host.app)
                    previous = ""
                    maintained = 0

                    def record(label: str) -> None:
                        nonlocal previous
                        for payload in inference.received_payloads:
                            messages = _Payload.model_validate(payload).messages
                            text = "".join(_message_text(m) for m in messages)
                            report.requests.append(
                                Request(
                                    turn=label,
                                    chars=len(text),
                                    common_prefix=_common(previous, text),
                                    segments=segments(messages),
                                )
                            )
                            sent.append(messages)
                            previous = text

                    for number, turn in enumerate(conversation, start=1):
                        inference.load(turn.answers)
                        await converse(host, context, turn.text)
                        record(f"{number} {turn.label}")
                        if turn.maintenance is None:
                            continue
                        history, fact = turn.maintenance
                        if EDITS_CONTEXT:
                            code = _WRITE_HISTORY % (history, fact)
                            answers = (
                                code_tool_turn("Curate the context.", code),
                                "Maintained.",
                            )
                        else:
                            code = _WRITE_HISTORY_BEFORE % (fact, history)
                            answers = (code_tool_turn("Curate the context.", code),)
                        inference.load(answers)
                        runtime = server.services.runtime
                        if not isinstance(runtime, ContextHostRuntime):
                            raise TypeError("The Host has no Context runtime")
                        conversations = runtime.conversations
                        reconcile = partial(
                            conversations.reconcile_idle_maintenance,
                            ContextId(context),
                            OccurredAt(time.time() + 24 * 3600),
                            lambda *_: True,
                        )
                        await (reconcile(native=True) if EDITS_CONTEXT else reconcile())
                        maintained += 1
                        await wait_for_context_state(
                            server,
                            context_id=context,
                            predicate=lambda state, count=maintained: (
                                _maintenance_settled(count, state)
                                and not state.code_runs.pending
                                and not state.code_runs.running
                            ),
                            what="Maintenance to settle",
                        )
                        record(f"{number} maintenance")
    finally:
        monkeypatch.undo()
    if payload_path is not None:
        payload_path.write_text(json.dumps(sent, ensure_ascii=False, indent=1))
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--turns", type=int, default=44, help="0 for the short one")
    parser.add_argument("--rows", action="store_true", help="also print each request")
    parser.add_argument("--payloads", type=Path, help="write the sent messages here")
    args = parser.parse_args()
    conversation = long_conversation(args.turns) if args.turns else short_conversation()
    report = anyio.run(measure, conversation, args.payloads)
    print(
        json.dumps(
            {
                "edits_context": EDITS_CONTEXT,
                "turns": len(conversation),
                **totals(report.requests),
                **(
                    {"rows": [asdict(row) for row in report.requests]}
                    if args.rows
                    else {}
                ),
            },
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
