"""Read a Step's prompt snapshot back out of a trajectory archive's members.

A reader of `perdura export trajectory` holds two members and nothing else:
`canonical/step_prompts.jsonl`, one line per Step in history order, and
`canonical/prompt_definitions.jsonl`, one line per static front. This is that
reader, written from the layout alone: it copies values and orders lines.
"""

from __future__ import annotations

import json
from collections.abc import Mapping

STEP_PROMPTS_MEMBER = "canonical/step_prompts.jsonl"
PROMPT_DEFINITIONS_MEMBER = "canonical/prompt_definitions.jsonl"

_TURN_COPIES = {
    "current_mailbox_content": "mailbox_content",
    "current_mailbox_media": "mailbox_media",
    "current_mailbox_segments": "mailbox_segments",
    "observations_content": "observations_content",
    "observations_media": "observations_media",
    "observation_segments": "observation_segments",
    "observation_is_call_result": "observation_is_call_result",
    "current_step_index": "step_index",
}
_FRONT_COPIES = ("static_prompt_content", "capability_instruction", "capabilities")


def jsonl_rows(content: bytes) -> list[dict[str, object]]:
    rows: list[dict[str, object]] = []
    for line in content.decode("utf-8").splitlines():
        value = json.loads(line)
        if not isinstance(value, dict):
            raise AssertionError("Trajectory JSONL member rows must be objects")
        row: dict[str, object] = {}
        for key, item in value.items():
            if not isinstance(key, str):
                raise AssertionError("Trajectory JSON object keys must be strings")
            row[key] = item
        rows.append(row)
    return rows


def _object_mapping(value: object) -> dict[str, object]:
    if not isinstance(value, dict):
        raise AssertionError("Expected a JSON object")
    result: dict[str, object] = {}
    for key, item in value.items():
        if not isinstance(key, str):
            raise AssertionError("Trajectory JSON object keys must be strings")
        result[key] = item
    return result


def step_prompt_lines(files: Mapping[str, bytes]) -> list[dict[str, object]]:
    return jsonl_rows(files[STEP_PROMPTS_MEMBER])


def prompt_definitions(files: Mapping[str, bytes]) -> dict[str, dict[str, object]]:
    fronts: dict[str, dict[str, object]] = {}
    for row in jsonl_rows(files[PROMPT_DEFINITIONS_MEMBER]):
        digest = row["definition_digest"]
        definition_value = row["definition"]
        assert isinstance(digest, str)
        definition = _object_mapping(definition_value)
        assert digest not in fronts
        fronts[digest] = definition
    return fronts


def reconstructed_snapshots(files: Mapping[str, bytes]) -> dict[str, dict[str, object]]:
    """Every state-assembled Step's snapshot, by Step id, from the two members."""

    lines = step_prompt_lines(files)
    fronts = prompt_definitions(files)
    snapshots: dict[str, dict[str, object]] = {}
    for position, line in enumerate(lines):
        if line["snapshot_source"] != "state":
            continue
        digest = line["definition_digest"]
        own = _object_mapping(line["snapshot"])
        step_index = line["step_index"]
        step_id = line["step_id"]
        assert isinstance(digest, str)
        assert isinstance(step_index, int)
        assert isinstance(step_id, str)
        front = fronts[digest]
        snapshot: dict[str, object] = {key: front[key] for key in _FRONT_COPIES}
        snapshot["context_prefix"] = {"sections": front["sections"]}
        turn = line["turn"]
        if isinstance(turn, dict):
            for snapshot_key, turn_key in _TURN_COPIES.items():
                snapshot[snapshot_key] = turn[turn_key]
            state = turn["state"]
            if isinstance(state, dict):
                snapshot["namespace_observation"] = state["namespace_observation"]
        snapshot.update(own)
        retained = [
            dict(earlier_turn)
            for earlier in lines[:position]
            for earlier_turn, earlier_index in (
                (earlier["turn"], earlier["step_index"]),
            )
            if isinstance(earlier_turn, dict)
            and isinstance(earlier_index, int)
            and earlier_index < step_index
        ]
        # Each snapshot clears state before its newest FULL anchor;
        # the archive's original turn remains available to earlier Steps.
        anchor = next(
            (
                index
                for index in range(len(retained) - 1, -1, -1)
                if isinstance(state := retained[index]["state"], dict)
                and state["form"] == "full"
            ),
            len(retained),
        )
        for turn_before_anchor in retained[:anchor]:
            turn_before_anchor["state"] = None
        if retained:
            retained[0]["definition"] = front
        snapshot["retained_turns"] = retained
        snapshots[step_id] = snapshot
    return snapshots


__all__ = [
    "PROMPT_DEFINITIONS_MEMBER",
    "STEP_PROMPTS_MEMBER",
    "jsonl_rows",
    "prompt_definitions",
    "reconstructed_snapshots",
    "step_prompt_lines",
]
