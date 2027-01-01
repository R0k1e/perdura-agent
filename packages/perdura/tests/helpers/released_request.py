"""The last request of a released v0.1.4 Agent, cut into the parts it showed.

Each part has one verdict: a question whose answer must stand in the first
request after the upgrade, or the reason why the part is gone on purpose. A
section, record or Handle state without a verdict is a loss until it has one.
"""

from __future__ import annotations

import ast
import json
import re
import sqlite3
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import closing
from pathlib import Path

from perdura.infra.persistence.message_log.released_upgrade.stored_records import (
    released_records,
)
from pydantic import JsonValue

_HEADING = re.compile(
    r"^\[(?:(?P<state>State(?: Changes)?) @ Step \d+"
    r"|(?P<title>[A-Z][A-Za-z ]+)\](?: Step=\d+)?$)",
    re.M,
)
_RECORD = re.compile(r"^# (?:record|message) name=(\S+).*\n(?:gist = (.*))?", re.M)
_HANDLE = re.compile(r"^([\w.\[\]']+): (\w+)(?:  # (.*))?$")
_STATE_KEY = re.compile(r"(\w+)=")
_FOLDER = re.compile(r"/private/var/tmp/[\w/-]+?/contexts/\w+/workspace")

type Missing = Iterable[str]


def rebuilt_request(store: Path) -> str:
    """What the release showed of a conversation of a few Steps, from its store."""

    with closing(sqlite3.connect(f"file:{store}?mode=ro", uri=True)) as connection:
        turns = {
            record.key: record.fields["turn"]
            for record in released_records(connection, "context.step_prompt")
        }
        steps = sorted(
            released_records(connection, "context.step"),
            key=lambda step: int(str(step.fields["seq"])),
        )
    shown: list[str] = []
    for step in steps:
        turn = turns[step.key]
        assert isinstance(turn, dict)
        shown.extend(
            str(turn[part])
            for part in (
                "observations_content",
                "state_rendered_text",
                "mailbox_content",
            )
        )
        execution = step.fields["execution"]
        if isinstance(execution, dict):
            shown.append(str(execution["canonical_code"]))
    return "\n\n".join(shown)


def system_message(store: Path) -> str:
    """The system message the release last gave the Agent of this store."""

    with closing(sqlite3.connect(f"file:{store}?mode=ro", uri=True)) as connection:
        *_, last = released_records(connection, "context.prompt_definition")
    segment = last.fields["segment"]
    assert isinstance(segment, dict)
    return str(segment["static_prompt_content"])


def _sections(request: str) -> Iterator[tuple[str, str]]:
    found = [*_HEADING.finditer(request)]
    ends = [*(heading.start() for heading in found[1:]), len(request)]
    for heading, end in zip(found, ends, strict=True):
        title = "State" if heading["state"] else str(heading["title"])
        yield title, request[heading.end() : end]


def _lines(body: str) -> list[str]:
    return [line for line in body.splitlines() if line.strip()]


def _states(said: str) -> dict[str, JsonValue]:
    """The ``key=value`` states behind a Handle, each value as JSON or a word."""

    plain = re.sub(r"\bNone\b", "null", said)
    plain = re.sub(r"\bTrue\b", "true", re.sub(r"\bFalse\b", "false", plain))
    states: dict[str, JsonValue] = {}
    at = 0
    while key := _STATE_KEY.match(plain, at):
        if plain[key.end()] in '"[{':
            states[key[1]], at = json.JSONDecoder().raw_decode(plain, key.end())
        else:
            word = plain[key.end() :].partition(" ")[0]
            states[key[1]], at = word, key.end() + len(word)
        at += 1
    return states


# What a Handle's line says otherwise now, or says no more, and why.
_HANDLE_STATES_GONE: Mapping[str, str] = {
    "reference": "Said only of an object that is not there.",
    "wait": "A WorkItem has no wait of its own; what it waited for is an input.",
    "action": "The message or command is the function shown under action.",
    "refs": "A position in the old mailbox names nothing now; the text stays.",
    "elapsed": "The time of an ended call no longer changes.",
    "read": "Said as result=unread.",
}
_HANDLE_VALUES: Mapping[tuple[str, str], str] = {
    # A WorkItem is active from its creation.
    ("phase", "ready"): "active",
}


def _handles(body: str, new: str) -> Missing:
    now = {
        found[1]: found
        for line in re.findall(r"^\[handle:[^ ]+\] (.*)$", new, re.M)
        if (found := _HANDLE.match(line))
    }
    for line in _lines(body):
        if line.startswith("# "):
            continue
        said = _HANDLE.match(line)
        if said is not None and said[1].startswith("me.") and said[1] not in now:
            # Every Agent has these; they are listed once its code ran.
            if said[1] not in new:
                yield line
            continue
        if said is None or said[1] not in now or now[said[1]][2] != said[2]:
            yield line
            continue
        states = _states(now[said[1]][3] or "")
        for key, value in _states(said[3] or "").items():
            if key in _HANDLE_STATES_GONE:
                continue
            expected = _HANDLE_VALUES.get((key, str(value)), value)
            if states.get(key) != expected:
                yield f"{said[1]}: {key}={value!r}, now {states.get(key)!r}"


def _names(kind: str) -> Callable[[str, str], Missing]:
    def missing(body: str, new: str) -> Missing:
        shown = _FOLDER.sub("<workspace directory>", new)
        return (
            line
            for line in _lines(body)
            if not line.startswith("# ")
            and re.search(rf"^\[{kind}:\w+\] {re.escape(line)}", shown, re.M) is None
        )

    return missing


def _subscriptions(body: str, new: str) -> Missing:
    """The line behind the name the Handle has, which the Handles hold."""

    return (
        line
        for line in re.findall(r"^# \w+: (.*)$", body, re.M)
        if re.search(rf"^\[sub:.*{re.escape(line)}$", new, re.M) is None
    )


_CONFINEMENT = "Your code runs in an OS sandbox: "


def _bindings(body: str, new: str) -> Missing:
    for line in _lines(body):
        said = line.partition("  # ")[0]
        if said.startswith("me.goal = "):
            # The instructions, an entry of the standing context.
            said = ast.literal_eval(said.removeprefix("me.goal = "))
        elif said.startswith(_CONFINEMENT):
            # What confines the code is a fact of the machine the Host runs on.
            said = _CONFINEMENT
        if not said.startswith("# ") and said not in new:
            yield line


def _summaries(body: str, new: str) -> Missing:
    """Each summary; the Steps beside it are held to their stored code."""

    for summary in re.findall(r"^# Compacted Steps .*\n((?:# .*\n)+)", body, re.M):
        for line in summary.splitlines():
            if line.removeprefix("# ") not in new:
                yield line


def _gist(field: str, form: str) -> Callable[[Mapping[str, object]], Missing]:
    return lambda gist: (form.format(gist[field]),)


def _opening_skills(gist: Mapping[str, object]) -> Missing:
    statements = gist["statements"]
    assert isinstance(statements, list)
    for statement in statements:
        yield from (
            str(subject).partition(":")[0]
            for subject in statement.get("subjects", ())
            if statement["contributor_id"] == "skills"
        )


def _fired(gist: Mapping[str, object]) -> Missing:
    # News of an instruction file: its text is held to [Instructions].
    if not str(gist["subscription_id"]).startswith("event:instructions:"):
        yield str(gist["text"])


def _changed_work(gist: Mapping[str, object]) -> Missing:
    lines = gist["lines"]
    assert isinstance(lines, list)
    return (f"[handle:{line['item']}]" for line in lines)


# What each mailbox record left to find, or why nothing is left of it.
_RECORDS: Mapping[str, str | Callable[[Mapping[str, object]], Missing]] = {
    "communication.message_posted": "Held to the stored text of the message.",
    "context.changed": _changed_work,
    "context.metadata_changed": _gist("goal", "{}"),
    "event.fired": _fired,
    "handle.ready": _gist("handle", "[handle:{}]"),
    "run.compression_requested": "Maintenance has a request of its own.",
    "run.maintenance_requested": "Maintenance has a request of its own.",
    "run.opening_brief": _opening_skills,
    "run.skill_activated": _gist("skill", "# skill: {}"),
    "step.report": "The entry of the code says how it ended.",
    "step.write_receipt": "The code that wrote the files is an entry.",
    "syscall.succeeded": _gist("subscription_id", "[sub:{}]"),
}


def _records(body: str, new: str) -> Missing:
    for name, gist in _RECORD.findall(body):
        verdict = _RECORDS.get(name)
        if verdict is None:
            yield f"a record without a verdict: {name}"
        elif not isinstance(verdict, str):
            yield from (
                f"{name}: {sought}"
                for sought in verdict(ast.literal_eval(gist))
                if sought not in new
            )


_OFFERED = re.compile(r"^ *(?:module|primitive) ([\w.]+)", re.M)
# What the release offered to code and no version offers now, and why.
_OFFERS_GONE: Mapping[str, str] = {
    "events.action": "The action of a subscription is an async function.",
    "suspend": "An Agent rests when its code ends; no code is parked.",
    "verify": "An Agent checks its own values with ordinary Python.",
}


def _capabilities(body: str, new: str) -> Missing:
    offered = {*_OFFERED.findall(new), *_OFFERS_GONE}
    return (name for name in _OFFERED.findall(body) if name not in offered)


def _instructions(body: str, new: str) -> Missing:
    """Each file and Skill by its name, and its text line by line."""

    said = {line.partition("  # now ")[0] for line in _lines(body)}
    return said - {*new.splitlines()}


_PROTOCOL = "How a version works; the system message of this one says it of itself."

_SECTIONS: Mapping[str, str | Callable[[str, str], Missing]] = {
    "Capabilities": _capabilities,
    "Code History": _summaries,
    "Code History Changes": _summaries,
    "Context": _PROTOCOL,
    "Filesystem": _PROTOCOL,
    "Functions": _names("fn"),
    "Goal": "A goal is the instructions, and its phase is that of its WorkItem.",
    "Handles": _handles,
    "Harness": _PROTOCOL,
    "Identity": _PROTOCOL,
    "Instructions": _instructions,
    "Mailbox": _records,
    "Me": _bindings,
    "Model": _PROTOCOL,
    "Namespace Recovery": "It told of one restore; a later restore tells its own.",
    "Observations": "Held to the stored output of the code.",
    "Result": "Held to the stored output of the code.",
    "State": "Its parts are sections of their own.",
    "Subscriptions": _subscriptions,
    "Variables": _names("var"),
}


def lost_sections(before: str, new: str) -> list[str]:
    """What the released request showed that has no place in the new one."""

    lost: list[str] = []
    # A later section says what changed since an earlier one of its name.
    current: dict[str, dict[str, str]] = {}
    for title, body in _sections(before):
        verdict = _SECTIONS.get(title)
        if verdict is None:
            lost.append(f"a section without a verdict: {title}")
        elif title in {"Handles", "Variables", "Functions", "Subscriptions"}:
            current.setdefault(title, {}).update(
                (line.partition(": ")[0], line) for line in _lines(body)
            )
        elif not isinstance(verdict, str):
            lost += (f"{title}: {part}" for part in verdict(body, new))
    for title, lines in current.items():
        verdict = _SECTIONS[title]
        assert not isinstance(verdict, str)
        lost += (f"{title}: {part}" for part in verdict("\n".join(lines.values()), new))
    return lost


__all__ = ["lost_sections", "rebuilt_request", "system_message"]
