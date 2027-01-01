"""Compare what the Dashboard of a release offered with what it offers now."""

from __future__ import annotations

import re
import tarfile
from collections.abc import Iterator, Mapping
from pathlib import Path

from pydantic import JsonValue, TypeAdapter

_PACKED = (
    Path(__file__).parents[1]
    / "fixtures/persisted/released_dashboard_1/instance.tar.xz"
)
_ANSWERS = TypeAdapter(dict[str, JsonValue])
# What the release named after its Runs and Steps.
_NAMED_NOW = {
    "attention_run_id": "attention_inference_id",
    "failed_run_count": "failed_inference_count",
    "failed_runs": "failed_inferences",
    "has_active_run": "has_active_inference",
    "intent_summary": "title",
    "latest_run": "latest_inference",
    "latest_step_activity_at": "latest_activity_at",
    "run_id": "inference_id",
    "run_title": "inference_title",
    "runs": "inferences",
    "source_run_id": "source_inference_id",
    "step_count": "code_run_count",
    "step_id": "code_run_id",
    "step_seq": "number",
}
# What tells the entries of a list apart, the narrowest first.
_IDENTITIES = (
    "message_id",
    "event_id",
    "activity_id",
    "result_id",
    "reference_id",
    "work_item_id",
    "endpoint_id",
    "run_id",
    "channel_id",
    "context_id",
    "key",
    "id",
    "name",
    "path",
    "root",
    "version",
    "model_id",
)
_ID = re.compile(r"[0-9a-f]{32,64}")


def dashboard_answers(name: str) -> dict[str, JsonValue]:
    """What v0.1.4 answered for one Instance, by path; a refusal offers nothing."""

    with tarfile.open(_PACKED) as packed:
        kept = packed.extractfile(f"dashboard/{name}.json")
        assert kept is not None
        answers = _ANSWERS.validate_json(kept.read())
    return {
        path: answer
        for path, answer in answers.items()
        if not (isinstance(answer, dict) and answer.keys() == {"status", "body"})
    }


def lost_offers(
    before: Mapping[str, JsonValue], now: Mapping[str, JsonValue], *, stopped_at: float
) -> list[tuple[str, JsonValue]]:
    """Each thing the release showed that is no more, and where it stood.

    An entry of a list is found again by its identity. A value is lost when it
    said something and there is nothing in its place. What the release made
    after the store was stopped is not in the store.
    """

    return [
        lost
        for path, answer in before.items()
        for lost in _lost(
            answer, now[path], _ID.sub("ID", path.partition("?")[0]), stopped_at
        )
    ]


def _lost(
    before: JsonValue, now: JsonValue, where: str, stopped_at: float
) -> Iterator[tuple[str, JsonValue]]:
    if not before:
        return
    if isinstance(before, list):
        entries = now if isinstance(now, list) else []
        for place, entry in enumerate(before):
            yield from _lost(entry, _same(entry, place, entries), where, stopped_at)
    elif not now:
        if not _made_after(before, where, stopped_at):
            yield where, before
    elif isinstance(before, dict):
        held = now if isinstance(now, dict) else {}
        for name, value in before.items():
            named = name if name in held else _NAMED_NOW.get(name, name)
            yield from _lost(value, held.get(named), f"{where}.{name}", stopped_at)


def _same(entry: JsonValue, place: int, entries: list[JsonValue]) -> JsonValue:
    """The entry with this identity, or the one in its place when it has none."""

    if isinstance(entry, dict):
        for name in _IDENTITIES:
            if entry.get(name) is not None:
                named = _NAMED_NOW.get(name, name)
                return next(
                    (
                        other
                        for other in entries
                        if isinstance(other, dict)
                        and entry[name] in (other.get(name), other.get(named))
                    ),
                    None,
                )
        return entries[place] if place < len(entries) else None
    return entry if entry in entries else None


def _made_after(value: JsonValue, where: str, stopped_at: float) -> bool:
    if isinstance(value, dict):
        return any(
            _made_after(at, name, stopped_at)
            for name, at in value.items()
            if not isinstance(at, dict | list) and name != "observed_at"
        )
    return where.endswith("_at") and isinstance(value, float) and value > stopped_at


__all__ = ["dashboard_answers", "lost_offers"]
