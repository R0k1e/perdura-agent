"""The entries of the Instructions section and their row identity.

Instructions is one state section whose body is a sequence of entries, each one
comment naming its source followed by that source's text verbatim: a declared
AGENTS.md entry is introduced by its resolved source name (`context:AGENTS.md`), an
activated Skill by `skill: <name>`; in a CHANGES segment a Skill entry that
was not present before carries `# now active` on its header. This module is
the sole authority for that framing -- `build_data_plane_sections` renders
through it and the state-segment diff (`agent_prompt_state_form`) reads it back
-- so an entry's identity (its source name, or `skill: <name>`) is one fact
stated once.

A retained turn records the section's rendered body, not its entries, so the diff
recovers entries from the body. Entry text is verbatim source text and may hold
`# ` headings of its own; an entry therefore begins only at a header line of one
of the three shapes the producers emit, and only after a blank line.
"""

from __future__ import annotations

import re

from pydantic import BaseModel, ConfigDict, Field

# Appended to a row's name to say it is no longer present; every CHANGES row
# family (namespace paths, pin names, concept paths, entries) states removal so.
REMOVED_MARKER = "  # removed"
# Appended to the header of a Skill entry's CHANGES row when the entry was not
# present before: the row states the activation, not only the Skill's text.
# FULL Instructions never carry it.
ACTIVATED_MARKER = "  # now active"
SKILL_ENTRY_PREFIX = "skill: "

# The header shapes a producer emits: a Skill, a declared file resolved under a
# scope (`context:` or `run:`), and a declared provider's own contribution
# (`AgentDataPlaneContribution.source`'s default). Retained historical bodies
# can still carry the former job/task source names.
_ENTRY_HEADER = re.compile(
    r"^# (?:skill: |context:|run:|job:|task:|declared-provider$)"
)
_HEADER_PREFIX = "# "


class InstructionEntry(BaseModel):
    """One Instructions entry: its identity and its exact rendered text."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    key: str = Field(min_length=1)
    text: str = Field(min_length=1)


def declared_instruction_entry(*, source: str, body: str) -> InstructionEntry:
    """A declared entry: one comment naming its source, then its text verbatim."""

    return InstructionEntry(key=source, text=f"{_HEADER_PREFIX}{source}\n{body}")


def skill_instruction_entry(*, name: str, content: str) -> InstructionEntry:
    """An activated Skill: one comment naming it, then its body verbatim."""

    key = f"{SKILL_ENTRY_PREFIX}{name}"
    return InstructionEntry(key=key, text=f"{_HEADER_PREFIX}{key}\n{content}")


def render_instruction_entries(entries: tuple[InstructionEntry, ...]) -> str:
    """Render entries as the section body, one blank line between two."""

    return "\n\n".join(entry.text for entry in entries)


def parse_instruction_entries(body: str) -> tuple[InstructionEntry, ...]:
    """Recover the entries of a recorded Instructions section body."""

    groups: list[list[str]] = []
    if not body:
        return ()
    previous_blank = False
    for line in body.split("\n"):
        starts_entry = not groups or (
            previous_blank and _ENTRY_HEADER.match(line) is not None
        )
        if starts_entry:
            if groups and groups[-1][-1] == "":
                groups[-1].pop()
            groups.append([line])
        else:
            groups[-1].append(line)
        previous_blank = line == ""
    return tuple(_entry_of(group) for group in groups)


def instruction_changes_body(
    previous_body: str | None, current_body: str | None
) -> str:
    """The rows a CHANGES segment carries for Instructions, or `""` for none.

    Each entry added or changed since `previous_body` in full, a Skill entry
    that was not present before with its header marked active, then each entry
    no longer present as its name marked removed. `None` on either side is a
    section that is absent there. Rows are separated by a blank line, exactly as
    entries are in FULL, so verbatim text is never run into the next row.
    """

    previous = parse_instruction_entries("" if previous_body is None else previous_body)
    current = parse_instruction_entries("" if current_body is None else current_body)
    previous_by_key = {entry.key: entry for entry in previous}
    current_keys = {entry.key for entry in current}
    changed_or_added = tuple(
        entry for entry in current if previous_by_key.get(entry.key) != entry
    )
    removed = tuple(
        f"{_HEADER_PREFIX}{key}{REMOVED_MARKER}"
        for key in previous_by_key
        if key not in current_keys
    )
    rows = tuple(
        entry.text if entry.key in previous_by_key else _added_row(entry)
        for entry in changed_or_added
    )
    return "\n\n".join((*rows, *removed))


def _added_row(entry: InstructionEntry) -> str:
    """An added entry in full; an added Skill's header also states it active."""

    if not entry.key.startswith(SKILL_ENTRY_PREFIX):
        return entry.text
    header, newline, body = entry.text.partition("\n")
    return f"{header}{ACTIVATED_MARKER}{newline}{body}"


def _entry_of(lines: list[str]) -> InstructionEntry:
    header = lines[0]
    key = header.removeprefix(_HEADER_PREFIX)
    return InstructionEntry(key=key, text="\n".join(lines))


__all__ = [
    "ACTIVATED_MARKER",
    "REMOVED_MARKER",
    "InstructionEntry",
    "declared_instruction_entry",
    "instruction_changes_body",
    "parse_instruction_entries",
    "render_instruction_entries",
    "skill_instruction_entry",
]
