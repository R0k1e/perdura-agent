"""Reader and writer for one Open Knowledge Format v0.2 document.

The reader is a superset of the format: `type` is the only field it cannot
synthesize, a file with no frontmatter at all is consumed whole, and no link,
tag, or unknown key can make a document unreadable. A time a document states
as a bare calendar date is read as the start of that day in UTC. The writer is
strict: it emits the fields the format defines, in the order it documents
them, followed verbatim by the unknown keys the reader preserved.

A document's name is the POSIX path of its markdown file inside its store,
ending in `.md`. Path admission lives in `perdura.abi.plugin.memory_path`.
`parse_document` receives the name its caller already admitted.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime
from pathlib import PurePosixPath

from perdura.abi.plugin.memory_path import INDEX_FILE_NAME, document_name
from perdura.abi.plugin.memory_records import (
    FrozenMemoryValue,
    MemoryActorEvent,
    MemoryConceptType,
    MemoryRecord,
    MemorySource,
    MemoryStatus,
    MemoryUsageWindow,
    instant_of,
    instant_text,
)
from perdura.plugins.builtin.llm_wiki.frontmatter import (
    dump_frontmatter,
    freeze_value,
    load_frontmatter,
)
from pydantic import BaseModel, ConfigDict, field_validator

_MARKDOWN_SUFFIX = ".md"
_FRONTMATTER_DELIMITER = "---"
# CommonMark needs angle brackets when a destination holds a space, parenthesis
# or other character that would end an unbracketed destination.
_DESTINATION_NEEDS_BRACKETS = frozenset(" \t()<>")

_DEFINED_FRONTMATTER_KEYS: tuple[str, ...] = (
    "type",
    "title",
    "description",
    "resource",
    "tags",
    "sources",
    "usage_window",
    "generated",
    "verified",
    "status",
    "stale_after",
)
_CONSUMED_FRONTMATTER_KEYS = frozenset(_DEFINED_FRONTMATTER_KEYS)


class _DeclaredFrontmatter(BaseModel):
    """The format-defined frontmatter of one document, read permissively.

    Every field is optional here even where the format recommends it: what a
    document does not state is what the record defaults to, and refusing a
    document over an absent optional is the consumer behavior OKF §11 forbids.
    """

    model_config = ConfigDict(frozen=True, extra="ignore")

    type: str = ""
    title: str = ""
    description: str = ""
    resource: str = ""
    tags: tuple[str, ...] = ()
    sources: tuple[MemorySource, ...] = ()
    usage_window: MemoryUsageWindow | None = None
    generated: MemoryActorEvent | None = None
    verified: tuple[MemoryActorEvent, ...] = ()
    status: MemoryStatus = MemoryStatus.STABLE
    stale_after: datetime | None = None

    @field_validator("type", "title", "description", "resource", mode="before")
    @classmethod
    def _read_text(cls, value: object) -> str:
        if value is None:
            return ""
        if isinstance(value, str):
            return value.strip()
        return str(value).strip()

    @field_validator("tags", mode="before")
    @classmethod
    def _read_tags(cls, value: object) -> tuple[str, ...]:
        if value is None:
            return ()
        if isinstance(value, str):
            return (value,)
        if isinstance(value, Sequence):
            return tuple(item if isinstance(item, str) else str(item) for item in value)
        return (str(value),)

    @field_validator("sources", "verified", mode="before")
    @classmethod
    def _read_entries(cls, value: object) -> tuple[object, ...]:
        if value is None:
            return ()
        if isinstance(value, Mapping):
            return (value,)
        if isinstance(value, str):
            return (value,)
        if isinstance(value, Sequence):
            return tuple(value)
        return (value,)

    @field_validator("stale_after", mode="before")
    @classmethod
    def _read_stale_after(cls, value: object) -> object:
        return instant_of(value)

    @field_validator("status", mode="before")
    @classmethod
    def _read_status(cls, value: object) -> object:
        if value is None:
            return MemoryStatus.STABLE
        if isinstance(value, str) and not value.strip():
            return MemoryStatus.STABLE
        return value


def _join_segments(*parts: str) -> str:
    """Join POSIX segments without treating a rooted right side as absolute."""

    segments: list[str] = []
    for part in parts:
        if not part:
            continue
        for segment in part.split("/"):
            if segment in {"", "."}:
                continue
            if segment == "..":
                if segments:
                    segments.pop()
                continue
            segments.append(segment)
    return "/".join(segments)


def resolve_store_link(target: str, *, from_directory: str) -> str:
    """The store-relative name a markdown destination names.

    A destination that begins with `/` is rooted at the store. Any other is
    relative to `from_directory`, the directory of the file that holds the
    link, itself store-relative and empty at the store root. A trailing slash
    names that directory's `index.md`.
    """

    destination = _unwrap_destination(target)
    if destination.startswith("/"):
        relative = destination[1:]
        directory = ""
    else:
        relative = destination
        directory = from_directory
    if relative.endswith("/") or relative == "":
        joined = _join_segments(directory, relative.rstrip("/"), INDEX_FILE_NAME)
    else:
        joined = _join_segments(directory, relative)
    return document_name(joined)


def markdown_destination(target: str) -> str:
    """`target` as a CommonMark link destination, bracketed when needed."""

    if any(character in _DESTINATION_NEEDS_BRACKETS for character in target):
        return f"<{target}>"
    return target


def index_row(*, title: str, target: str, description: str) -> str:
    """One index list item: a relative link and its description."""

    destination = markdown_destination(target)
    shown = " ".join(title.split()) or target
    line = f"* [{_escape_link_text(shown)}]({destination})"
    text = " ".join(description.split())
    if text:
        line = f"{line} - {text}"
    return line


def _escape_link_text(text: str) -> str:
    return text.replace("\\", "\\\\").replace("]", "\\]").replace("[", "\\[")


def _unwrap_destination(target: str) -> str:
    trimmed = target.strip()
    if trimmed.startswith("<") and trimmed.endswith(">") and len(trimmed) >= 2:
        return trimmed[1:-1].strip()
    return trimmed.split()[0] if trimmed else trimmed


def first_list_item_destination(line: str) -> str | None:
    """The first markdown link destination on a list-item line, or none."""

    stripped = line.lstrip()
    if not stripped.startswith(("- ", "* ", "+ ")):
        return None
    marker_end = stripped.find(" ")
    rest = stripped[marker_end + 1 :]
    start = rest.find("[")
    if start < 0:
        return None
    cursor = start + 1
    while cursor < len(rest):
        if rest[cursor] == "\\" and cursor + 1 < len(rest):
            cursor += 2
            continue
        if rest[cursor] == "]":
            break
        cursor += 1
    else:
        return None
    after = rest[cursor + 1 :].lstrip()
    if not after.startswith("("):
        return None
    inner = after[1:]
    if inner.startswith("<"):
        close = inner.find(">")
        if close < 0:
            return None
        return inner[1:close]
    close = inner.find(")")
    if close < 0:
        return None
    return inner[:close].strip()


def directory_of(name: str) -> str:
    """The store-relative directory that holds `name`, empty at the store root."""

    parent = str(PurePosixPath(name).parent)
    return "" if parent == "." else parent


def index_name_for(name: str) -> str:
    """The `index.md` of the directory that holds `name`."""

    directory = directory_of(name)
    return INDEX_FILE_NAME if not directory else f"{directory}/{INDEX_FILE_NAME}"


def parse_document(content: str, *, path: str) -> MemoryRecord:
    """Parse one markdown document into the record identified by `path`.

    `path` is the memory path the caller composed; this module never derives
    one from a filesystem location.
    """

    document_path = document_name(path)
    frontmatter_block, body_section = _split_frontmatter(content)
    frontmatter = load_frontmatter(frontmatter_block)
    declared = _DeclaredFrontmatter.model_validate(dict(frontmatter))
    body = body_section.strip("\n")
    return MemoryRecord(
        path=document_path,
        type=declared.type or MemoryConceptType.INSIGHT.value,
        title=declared.title or _title_from_document_path(document_path),
        content=body,
        description=declared.description,
        resource=declared.resource,
        tags=declared.tags,
        sources=declared.sources,
        usage_window=declared.usage_window,
        generated=declared.generated,
        verified=declared.verified,
        status=declared.status,
        stale_after=declared.stale_after,
        extensions={
            key: value
            for key, value in frontmatter.items()
            if key not in _CONSUMED_FRONTMATTER_KEYS
        },
    )


def serialize_document(record: MemoryRecord) -> str:
    """Serialize one record into strict OKF v0.2 markdown."""

    reserved_extension_keys = tuple(
        key for key in record.extensions if key in _CONSUMED_FRONTMATTER_KEYS
    )
    if reserved_extension_keys:
        raise ValueError(
            "serialize_document: extensions may not restate a key the format "
            f"defines; path={record.path!r} keys={reserved_extension_keys!r}"
        )
    frontmatter: dict[str, FrozenMemoryValue] = {"type": record.type}
    if record.title:
        frontmatter["title"] = record.title
    if record.description:
        frontmatter["description"] = record.description
    if record.resource:
        frontmatter["resource"] = record.resource
    if record.tags:
        frontmatter["tags"] = record.tags
    frontmatter["status"] = record.status.value
    if record.stale_after is not None:
        frontmatter["stale_after"] = instant_text(record.stale_after)
    if record.generated is not None:
        frontmatter["generated"] = _rendered_model(record.generated)
    if record.verified:
        frontmatter["verified"] = tuple(
            _rendered_model(event) for event in record.verified
        )
    if record.usage_window is not None:
        frontmatter["usage_window"] = _rendered_model(record.usage_window)
    if record.sources:
        frontmatter["sources"] = tuple(
            _rendered_model(source) for source in record.sources
        )
    for key, value in record.extensions.items():
        frontmatter[key] = value
    return f"---\n{dump_frontmatter(frontmatter)}---\n\n{record.content}"


def _split_frontmatter(content: str) -> tuple[str, str]:
    """Split one document into its frontmatter block and its body.

    A document carries frontmatter only when its very first line is the
    delimiter and a later line is the delimiter again; anything else is a body
    that happens to contain a horizontal rule.
    """

    lines = content.split("\n")
    if lines[0].rstrip() != _FRONTMATTER_DELIMITER:
        return "", content
    for index in range(1, len(lines)):
        if lines[index].rstrip() == _FRONTMATTER_DELIMITER:
            return "\n".join(lines[1:index]), "\n".join(lines[index + 1 :])
    return "", content


def _title_from_document_path(document_path: str) -> str:
    last = document_path.rsplit("/", 1)[-1]
    if last.endswith(_MARKDOWN_SUFFIX):
        return last[: -len(_MARKDOWN_SUFFIX)]
    return last


def _rendered_model(model: BaseModel) -> FrozenMemoryValue:
    return freeze_value(model.model_dump(mode="json", by_alias=True, exclude_none=True))


__all__ = [
    "directory_of",
    "first_list_item_destination",
    "index_name_for",
    "index_row",
    "markdown_destination",
    "parse_document",
    "resolve_store_link",
    "serialize_document",
]
