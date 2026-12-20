"""One CodeRun's own copy of ``me.context``: four plain lists it may edit.

Code changes the lists with any Python. When the CodeRun ends, what they hold
is compared with what was read, by entry id, and only the difference goes to
the Host: an unchanged entry travels as its id alone.
"""

from __future__ import annotations

import copy

from perdura.abi.json import JsonObject, JsonValue
from pydantic import TypeAdapter

# The Host calls a CodeRun makes for me.context and me.maintain.
CONTEXT_READ = "me.context.read"
MAINTAIN = "me.maintain"
SEGMENTS = ("standing", "history", "tail", "state")
_FIELDS = ("kind", "text", "sources")
_ENTRIES = TypeAdapter(list[JsonObject])
_FACTS = TypeAdapter(dict[str, str])
_VERSION = TypeAdapter(int)
_VALUE: TypeAdapter[JsonValue] = TypeAdapter(JsonValue)


def _field(value: object) -> JsonValue:
    """One edited field as JSON; a tuple of sources is a list."""

    return _VALUE.validate_python(list(value) if isinstance(value, tuple) else value)


class CodeRunContext:
    """The standing context, work history, tail and current state as lists.

    Each entry is a dict ``{"id", "kind", "text", "sources"}``. Remove one to
    drop it, change its text to replace it, append a dict without an id to add
    one. Standing context and history change only in Maintenance.
    """

    standing: list[JsonObject]
    history: list[JsonObject]
    tail: list[JsonObject]
    state: list[JsonObject]

    def __init__(self, reading: JsonObject) -> None:
        self._version = _VERSION.validate_python(reading["version"])
        self._facts = _FACTS.validate_python(reading.get("state_facts") or {})
        self._read = {
            name: _ENTRIES.validate_python(reading[name]) for name in SEGMENTS
        }
        self.maintenance = bool(reading.get("maintenance"))
        for name in SEGMENTS:
            setattr(self, name, copy.deepcopy(self._read[name]))

    def edit(self) -> JsonObject | None:
        """What changed since the read, or None when nothing did."""

        edit: JsonObject = {"version": self._version}
        for name in SEGMENTS:
            current = getattr(self, name)
            original = self._read[name]
            if current == original:
                continue
            if not isinstance(current, list):
                current = list(current)
            read = {str(entry["id"]): entry for entry in original}
            entries: list[JsonValue] = []
            for item in current:
                if isinstance(item, str):
                    item = {"text": item}
                if not isinstance(item, dict):
                    raise TypeError(
                        f"me.context.{name} holds entry dicts, not {type(item).__name__}"
                    )
                known = read.get(str(item.get("id")))
                if known is None:
                    entries.append(
                        {
                            key: _field(item[key])
                            for key in _FIELDS
                            if item.get(key) is not None
                        }
                    )
                    continue
                row: JsonObject = {"id": known["id"]}
                for key in _FIELDS:
                    if key in item and item[key] != known[key]:
                        row[key] = _field(item[key])
                entries.append(row)
            edit[name] = {
                "base": [
                    {
                        "id": entry["id"],
                        "digest": self._facts.get(str(entry["id"]), ""),
                    }
                    for entry in original
                ],
                "entries": entries,
            }
        return edit if len(edit) > 1 else None

    def __repr__(self) -> str:
        sizes = ", ".join(f"{name}={len(getattr(self, name))}" for name in SEGMENTS)
        return f"<me.context {sizes}>"


class ContextHolder:
    """What a running CodeRun keeps: when it started and its own ``me.context``."""

    started_at: float
    # Read on first use.
    context: CodeRunContext | None


__all__ = ["CONTEXT_READ", "MAINTAIN", "CodeRunContext", "ContextHolder"]
