"""Keep the long texts of recorded model requests once, by content.

A conversation sends nearly the same request again and again. Each long text
of a request is cut into sections, the row of the request names them by digest
and the owning Context's store keeps one copy of each. A cut depends only on
the lines around it, so a line that changes rewrites its own section and the
sections after it stay the ones already kept.
"""

import json
import sqlite3
from collections.abc import Callable
from hashlib import sha256
from zlib import crc32

from perdura.abi.json import is_string_object_dict
from perdura.kernel.context.inference_prompt_record import InferencePromptRecorded
from perdura.primitive.json import canonical_json

from .bound_rows import bound_rows
from .payload_bytes import decode_payload_bytes, encode_payload_bytes

PROMPT_SECTION_TABLE = "prompt_section"
PROMPT_SECTION_TABLE_SQL = """
CREATE TABLE prompt_section (
    sha256 BLOB PRIMARY KEY CHECK (length(sha256) = 32),
    body BLOB NOT NULL CHECK (length(body) >= 1)
) WITHOUT ROWID
"""

_SECTION_INSERT_SQL = (
    "INSERT INTO prompt_section (sha256, body) VALUES {rows} "
    "ON CONFLICT (sha256) DO NOTHING"
)
_SECTIONS = "$prompt_sections"
# A shorter text stands in the row itself: its digest would be no smaller.
_INLINE_CHARACTERS = 256
_SECTION_MIN_CHARACTERS = 1_500
_SECTION_MAX_CHARACTERS = 8_000
# One line in this many ends a section that is long enough.
_CUT_LINES = 16


def _sections(text: str) -> tuple[str, ...]:
    """Cut one text into consecutive sections that join back to it exactly."""

    sections: list[str] = []
    lines: list[str] = []
    size = 0
    for line in text.splitlines(keepends=True):
        lines.append(line)
        size += len(line)
        if size >= _SECTION_MAX_CHARACTERS or (
            size >= _SECTION_MIN_CHARACTERS
            and crc32(line.encode("utf-8")) % _CUT_LINES == 0
        ):
            sections.append("".join(lines))
            lines, size = [], 0
    if lines:
        sections.append("".join(lines))
    return tuple(sections)


def _map_content(value: object, change: Callable[[object], object]) -> object:
    changed = change(value)
    if changed is not value:
        return changed
    if isinstance(value, list):
        return [_map_content(item, change) for item in value]
    if is_string_object_dict(value):
        return {key: _map_content(item, change) for key, item in value.items()}
    return value


def store_prompt_sections_on(
    connection: sqlite3.Connection, fact: InferencePromptRecorded
) -> str:
    """Keep what is new in one request and return the row that names its sections."""

    kept: dict[bytes, str] = {}

    def named(value: object) -> object:
        if not isinstance(value, str) or len(value) < _INLINE_CHARACTERS:
            return value
        digests: list[str] = []
        for section in _sections(value):
            digest = sha256(section.encode("utf-8"))
            kept[digest.digest()] = section
            digests.append(digest.hexdigest())
        return {_SECTIONS: digests}

    payload = fact.model_dump(mode="json")
    row = canonical_json(
        {
            **payload,
            "messages": _map_content(payload["messages"], named),
            # Offered tools change together, so they are one text.
            "tools": named(canonical_json(payload["tools"])),
        }
    )
    sections = [(key, encode_payload_bytes(text)) for key, text in kept.items()]
    for places, values, _count in bound_rows(connection, sections):
        connection.execute(_SECTION_INSERT_SQL.format(rows=places), values)
    return row


def hydrate_prompt_sections_on(
    connection: sqlite3.Connection, payload: object
) -> object:
    """Put the kept sections back into one request row."""

    if not is_string_object_dict(payload):
        raise ValueError("A request row requires an object payload")

    def restored(value: object) -> object:
        if not is_string_object_dict(value) or _SECTIONS not in value:
            return value
        digests = value[_SECTIONS]
        if not isinstance(digests, list):
            raise ValueError("A request row names its sections as a list")
        return "".join(_section_on(connection, str(digest)) for digest in digests)

    tools = _map_content(payload["tools"], restored)
    if not isinstance(tools, str):
        raise ValueError("A request row keeps its tools as one text")
    return {
        **payload,
        "messages": _map_content(payload["messages"], restored),
        "tools": json.loads(tools),
    }


def _section_on(connection: sqlite3.Connection, digest: str) -> str:
    row = connection.execute(
        "SELECT body FROM prompt_section WHERE sha256 = ?", (bytes.fromhex(digest),)
    ).fetchone()
    if row is None:
        raise ValueError(f"A recorded request misses its section; sha256={digest}")
    section = decode_payload_bytes(row[0])
    if sha256(section.encode("utf-8")).hexdigest() != digest:
        raise ValueError(f"A kept prompt section changed; sha256={digest}")
    return section
