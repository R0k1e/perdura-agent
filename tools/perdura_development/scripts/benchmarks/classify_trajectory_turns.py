"""Classify every model turn of exported Task trajectories into where the turn went.

The semantic-execution-continuity baseline asks one question of a trajectory:
of the Steps a Task took, how many did new work, and how many were spent on
the lifecycle, on re-reading what the Task already held, or on re-running a
Function it had already established. This reads the ZIP ``perdura export
trajectory`` writes and assigns each Step exactly one class, deterministically,
naming the rule that assigned it.

Classes, first match wins:

``excluded_mode``
    A compression or Maintenance Step; it is not a model turn on the work.
``lifecycle_only``
    Every top-level statement is a lifecycle call (``work.create`` or
    ``list``, a WorkItem Handle method, ``suspend``, ``turn.end``), a return,
    or pure bookkeeping with no call at all, and at least one is a lifecycle
    call or a return.
``re_derivation``
    The Step observed something, and everything it observed -- each
    ``file.show`` and each captured Python read -- repeats an earlier
    observation of this Task with the same content hash.
``function_reinspection``
    The Step made no tool call and no read beyond lifecycle calls, called a
    Function the namespace already held before the Step, and printed output.
``new_observation``
    The Step made at least one tool call or read that is not a repeat.
``other``
    Anything else, including code that does not parse.

The rules are heuristics over recorded evidence and the thresholds are stated
here rather than tuned: a Step that mixes a lifecycle call with real work is
counted as work, so lifecycle overhead is under-counted, never over-counted.
Nothing here judges whether the Task succeeded; that is the external
acceptance data's.

Usage::

    uv run --no-sync python tools/perdura_development/scripts/benchmarks/classify_trajectory_turns.py \
        run-1/perdura-trajectory.zip run-2/perdura-trajectory.zip

stdout is one versioned JSON result; stderr carries diagnostics.
"""

from __future__ import annotations

import argparse
import ast
import json
import sys
import zipfile
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum, unique
from pathlib import Path

SCHEMA_VERSION = 1
CLASSIFIER_VERSION = 1

_STEPS_MEMBER = "canonical/steps.jsonl"
_STATE_MEMBER = "canonical/state.json"
_FILE_EVENTS_MEMBER = "canonical/file_events.jsonl"
_STEP_PROMPTS_MEMBER = "canonical/step_prompts.jsonl"
_MANIFEST_MEMBER = "manifest.json"

# A check() preview is left out: it is the Step that observes what a
# criterion finds in self-produced content, which is work, not lifecycle.
_WORK_HANDLE_METHODS = frozenset(
    {
        "start",
        "complete",
        "revise",
        "cancel",
        "add_ref",
        "remove_ref",
        "add_dependency",
        "remove_dependency",
        "wait",
        "wait_for",
        "wait_for_message",
        "wait_until",
        "withdraw",
        "view",
        "state",
    }
)
_LIFECYCLE_CALL_TARGETS = frozenset({"suspend", "turn.end", "work.create", "work.list"})
LIFECYCLE_TOOL_NAMES = _LIFECYCLE_CALL_TARGETS | frozenset(
    f"work.item.{method}" for method in _WORK_HANDLE_METHODS
)
# `show` is the bare top-level primitive name; `file.show` is the qualified
# name an older exported trajectory still records. Both name the same
# observation call, so both are recognized here.
_SHOW_TOOL_NAMES = frozenset({"show", "file.show"})


@unique
class TurnClass(StrEnum):
    EXCLUDED_MODE = "excluded_mode"
    LIFECYCLE_ONLY = "lifecycle_only"
    RE_DERIVATION = "re_derivation"
    FUNCTION_REINSPECTION = "function_reinspection"
    NEW_OBSERVATION = "new_observation"
    OTHER = "other"


class TrajectoryError(ValueError):
    """An exported trajectory lacks a member or a field this classifier reads."""


@dataclass(frozen=True, slots=True)
class ToolCall:
    name: str
    source_line: int | None
    path: str | None
    content_hash: str | None


@dataclass(frozen=True, slots=True)
class StepEvidence:
    step_id: str
    step_index: int
    mode: str
    outcome: str
    code: str
    tool_calls: tuple[ToolCall, ...]
    reads: tuple[tuple[str, str | None], ...]
    established_functions: frozenset[str]
    printed: bool


@dataclass(frozen=True, slots=True)
class TurnVerdict:
    step_index: int
    turn_class: TurnClass
    outcome: str
    reason: str


def classify_trajectory(archive: zipfile.ZipFile) -> dict[str, object]:
    """Classify one exported trajectory's Steps; pure over the archive's members."""

    manifest = _json_member(archive, _MANIFEST_MEMBER)
    modes = _step_modes(_json_member(archive, _STATE_MEMBER))
    reads_by_step = _reads_by_step(_jsonl_member(archive, _FILE_EVENTS_MEMBER))
    rows = sorted(
        _jsonl_member(archive, _STEPS_MEMBER),
        key=lambda row: _int(row, "step_index"),
    )
    namespaces = _namespaces_by_step(_jsonl_member(archive, _STEP_PROMPTS_MEMBER))
    seen: set[tuple[str, str | None]] = set()
    verdicts: list[TurnVerdict] = []
    for row in rows:
        evidence = _evidence(row, modes, reads_by_step, namespaces)
        verdicts.append(_classify(evidence, seen))
        seen.update(_observations(evidence))
    counts = Counter(verdict.turn_class.value for verdict in verdicts)
    return {
        "job_id": manifest.get("job_id"),
        "task_id": manifest.get("task_id"),
        "terminal_status": manifest.get("terminal_status"),
        "step_count": len(verdicts),
        "counts": {
            turn_class.value: counts.get(turn_class.value, 0)
            for turn_class in TurnClass
        },
        "steps": [
            {
                "step_index": verdict.step_index,
                "class": verdict.turn_class.value,
                "outcome": verdict.outcome,
                "reason": verdict.reason,
            }
            for verdict in verdicts
        ],
    }


def classify_archives(paths: Sequence[Path]) -> dict[str, object]:
    """Classify each archive and total the classes across all of them."""

    trajectories: list[dict[str, object]] = []
    totals: Counter[str] = Counter()
    for path in paths:
        with zipfile.ZipFile(path) as archive:
            classified = classify_trajectory(archive)
        classified["source"] = str(path)
        for key, value in _mapping(classified["counts"]).items():
            if isinstance(value, int):
                totals[key] += value
        trajectories.append(classified)
    return {
        "schema_version": SCHEMA_VERSION,
        "classifier_version": CLASSIFIER_VERSION,
        "status": "classified",
        "trajectories": trajectories,
        "totals": {
            turn_class.value: totals.get(turn_class.value, 0)
            for turn_class in TurnClass
        },
    }


def _classify(evidence: StepEvidence, seen: set[tuple[str, str | None]]) -> TurnVerdict:
    def verdict(turn_class: TurnClass, reason: str) -> TurnVerdict:
        return TurnVerdict(
            step_index=evidence.step_index,
            turn_class=turn_class,
            outcome=evidence.outcome,
            reason=reason,
        )

    if evidence.mode != "normal":
        return verdict(TurnClass.EXCLUDED_MODE, f"step mode is {evidence.mode}")
    try:
        module = ast.parse(evidence.code)
    except SyntaxError:
        return verdict(TurnClass.OTHER, "the Step's code does not parse")
    if _lifecycle_only(module, evidence.tool_calls):
        return verdict(
            TurnClass.LIFECYCLE_ONLY,
            "every statement is a lifecycle call, a return, or call-free bookkeeping",
        )
    work_calls = tuple(
        call for call in evidence.tool_calls if call.name not in LIFECYCLE_TOOL_NAMES
    )
    observations = _observations(evidence)
    new = observations - seen
    if (
        observations
        and not new
        and all(call.name in _SHOW_TOOL_NAMES for call in work_calls)
    ):
        return verdict(
            TurnClass.RE_DERIVATION,
            f"all {len(observations)} observations repeat earlier ones with the same content",
        )
    called = _called_names(module)
    reinspected = sorted(called & evidence.established_functions)
    if not work_calls and not evidence.reads and reinspected and evidence.printed:
        return verdict(
            TurnClass.FUNCTION_REINSPECTION,
            "ran established Functions and printed: " + ", ".join(reinspected),
        )
    if work_calls or evidence.reads:
        return verdict(
            TurnClass.NEW_OBSERVATION,
            f"{len(work_calls)} work tool calls and {len(evidence.reads)} reads, "
            f"{len(new)} not seen before",
        )
    return verdict(TurnClass.OTHER, "no tool call, no read, and not lifecycle-only")


def _lifecycle_only(module: ast.Module, tool_calls: tuple[ToolCall, ...]) -> bool:
    lifecycle_statements = 0
    for statement in module.body:
        calls = [node for node in ast.walk(statement) if isinstance(node, ast.Call)]
        if isinstance(statement, ast.Return) and not calls:
            lifecycle_statements += 1
            continue
        if not calls:
            continue
        lines = range(statement.lineno, (statement.end_lineno or statement.lineno) + 1)
        recorded = {call.name for call in tool_calls if call.source_line in lines}
        if not all(_is_lifecycle_call(call, recorded) for call in calls):
            return False
        lifecycle_statements += 1
    return lifecycle_statements > 0


def _is_lifecycle_call(call: ast.Call, recorded: set[str]) -> bool:
    target = _dotted_name(call.func)
    if target in _LIFECYCLE_CALL_TARGETS:
        return True
    return (
        isinstance(call.func, ast.Attribute)
        and call.func.attr in _WORK_HANDLE_METHODS
        and f"work.item.{call.func.attr}" in recorded
    )


def _dotted_name(node: ast.expr) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        owner = _dotted_name(node.value)
        return None if owner is None else f"{owner}.{node.attr}"
    return None


def _called_names(module: ast.Module) -> set[str]:
    return {
        node.func.id
        for node in ast.walk(module)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
    }


def _observations(evidence: StepEvidence) -> set[tuple[str, str | None]]:
    shown = {
        (call.path, call.content_hash)
        for call in evidence.tool_calls
        if call.name in _SHOW_TOOL_NAMES and call.path is not None
    }
    return shown | set(evidence.reads)


def _evidence(
    row: Mapping[str, object],
    modes: Mapping[str, str],
    reads_by_step: Mapping[str, tuple[tuple[str, str | None], ...]],
    namespaces: Mapping[str, Mapping[str, object]],
) -> StepEvidence:
    step_id = _str(row, "step_id")
    execution = _mapping(row.get("execution"))
    terminal = _mapping(row.get("terminal"))
    text_output = _mapping(execution.get("text_output"))
    functions = namespaces.get(step_id, {}).get("functions")
    return StepEvidence(
        step_id=step_id,
        step_index=_int(row, "step_index"),
        mode=modes.get(step_id, "normal"),
        outcome=str(terminal.get("kind") or "unknown"),
        code=str(row.get("generated_code") or ""),
        tool_calls=tuple(_tool_calls(execution.get("tool_calls"))),
        reads=reads_by_step.get(step_id, ()),
        established_functions=frozenset(
            path
            for function in (functions if isinstance(functions, list) else ())
            for path in (_mapping(function).get("public_path"),)
            if isinstance(path, str)
        ),
        printed=bool(str(text_output.get("display") or "").strip()),
    )


def _tool_calls(raw: object) -> Iterable[ToolCall]:
    if not isinstance(raw, list):
        return
    for raw_entry in raw:
        entry = _mapping(raw_entry)
        if not entry or entry.get("parent_invocation_key"):
            continue
        name = entry.get("tool_name")
        if not isinstance(name, str):
            continue
        line = entry.get("source_line")
        yield ToolCall(
            name=name,
            source_line=line if isinstance(line, int) else None,
            path=_shown_path(entry) if name in _SHOW_TOOL_NAMES else None,
            content_hash=_shown_hash(entry) if name in _SHOW_TOOL_NAMES else None,
        )


def _shown_path(entry: Mapping[str, object]) -> str | None:
    arguments = _mapping(entry.get("args"))
    keyword = _mapping(arguments.get("kwargs")).get("path")
    if isinstance(keyword, str):
        return keyword
    positional = arguments.get("args")
    if isinstance(positional, list) and positional and isinstance(positional[0], str):
        return positional[0]
    return None


def _shown_hash(entry: Mapping[str, object]) -> str | None:
    result = entry.get("result")
    if isinstance(result, Mapping):
        digest = result.get("sha256")
        if isinstance(digest, str):
            return digest
    return None


def _reads_by_step(
    events: Iterable[Mapping[str, object]],
) -> dict[str, tuple[tuple[str, str | None], ...]]:
    grouped: dict[str, list[tuple[str, str | None]]] = {}
    for event in events:
        if event.get("op") != "read":
            continue
        step_id = event.get("step_id")
        path = event.get("path")
        if not isinstance(step_id, str) or not isinstance(path, str):
            continue
        digest = event.get("before_hash")
        grouped.setdefault(step_id, []).append(
            (path, digest if isinstance(digest, str) else None)
        )
    return {step_id: tuple(reads) for step_id, reads in grouped.items()}


def _step_modes(state: Mapping[str, object]) -> dict[str, str]:
    steps = state.get("steps")
    if not isinstance(steps, list):
        raise TrajectoryError("canonical/state.json has no steps list")
    modes: dict[str, str] = {}
    for raw_step in steps:
        step = _mapping(raw_step)
        step_id = step.get("step_id")
        if isinstance(step_id, str):
            modes[step_id] = str(step.get("mode") or "normal")
    return modes


def _namespaces_by_step(
    lines: Iterable[Mapping[str, object]],
) -> dict[str, dict[str, object]]:
    """Each Step's namespace observation, read from the Step's own line.

    A line's snapshot holds only what its turn does not, so the observation
    is the snapshot's own key when it has one and the turn's state otherwise.
    """

    namespaces: dict[str, dict[str, object]] = {}
    for line in lines:
        step_id = line.get("step_id")
        if not isinstance(step_id, str):
            continue
        snapshot = _mapping(line.get("snapshot"))
        observation = (
            snapshot["namespace_observation"]
            if "namespace_observation" in snapshot
            else _mapping(_mapping(line.get("turn")).get("state")).get(
                "namespace_observation"
            )
        )
        namespaces[step_id] = _mapping(observation)
    return namespaces


def _json_member(archive: zipfile.ZipFile, name: str) -> dict[str, object]:
    try:
        value = json.loads(archive.read(name))
    except KeyError as error:
        raise TrajectoryError(f"the archive has no {name}") from error
    if not isinstance(value, dict):
        raise TrajectoryError(f"{name} is not a JSON object")
    return value


def _jsonl_member(archive: zipfile.ZipFile, name: str) -> list[dict[str, object]]:
    try:
        text = archive.read(name).decode("utf-8")
    except KeyError as error:
        raise TrajectoryError(f"the archive has no {name}") from error
    rows = [json.loads(line) for line in text.splitlines() if line.strip()]
    if not all(isinstance(row, dict) for row in rows):
        raise TrajectoryError(f"{name} holds a line that is not a JSON object")
    return rows


def _mapping(value: object) -> dict[str, object]:
    if not isinstance(value, Mapping):
        return {}
    keyed: dict[str, object] = {}
    for key, item in value.items():
        keyed[str(key)] = item
    return keyed


def _str(row: Mapping[str, object], key: str) -> str:
    value = row.get(key)
    if not isinstance(value, str):
        raise TrajectoryError(f"a step row has no text {key}")
    return value


def _int(row: Mapping[str, object], key: str) -> int:
    value = row.get(key)
    if not isinstance(value, int) or isinstance(value, bool):
        raise TrajectoryError(f"a step row has no integer {key}")
    return value


def main(arguments: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("archives", nargs="+", type=Path)
    parsed = parser.parse_args(arguments)
    try:
        result = classify_archives(parsed.archives)
    except (
        TrajectoryError,
        OSError,
        zipfile.BadZipFile,
        json.JSONDecodeError,
    ) as error:
        print(f"classify_trajectory_turns: {error}", file=sys.stderr)
        print(
            json.dumps(
                {
                    "schema_version": SCHEMA_VERSION,
                    "status": "refused",
                    "reason": str(error),
                },
                sort_keys=True,
            )
        )
        return 2
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
