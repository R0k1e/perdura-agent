"""The text a person reads, matched and cut around the match for search."""

from collections.abc import Iterable

from markdown_it import MarkdownIt
from markdown_it.token import Token

# The Dashboard renders messages as GitHub-flavoured Markdown without raw HTML.
_MARKDOWN = MarkdownIt("commonmark", {"html": True}).enable(["table", "strikethrough"])
_INLINE_SKIPPED = frozenset(("html_inline",))
_BLOCK_TEXT = frozenset(("fence", "code_block"))
EXCERPT_CHARS = 160
_LEADING_CHARS = 48


def rendered_text(markdown: str) -> str:
    """The Markdown's visible text on one line: links show their text."""

    parts: list[str] = []
    for token in _MARKDOWN.parse(markdown):
        if token.type == "inline":
            parts.extend(_inline_text(token.children or ()))
        elif token.type in _BLOCK_TEXT:
            parts.append(token.content)
        parts.append(" ")
    return " ".join("".join(parts).split())


def _inline_text(children: Iterable[Token]) -> Iterable[str]:
    for child in children:
        if child.type in ("text", "code_inline", "image"):
            yield child.content
        elif child.type in ("softbreak", "hardbreak"):
            yield " "
        elif child.type not in _INLINE_SKIPPED and child.children:
            yield from _inline_text(child.children)


def match_start(text: str, needle: str) -> int | None:
    """Where `needle` first occurs in `text`, compared case-insensitively."""

    folded: list[str] = []
    offsets: list[int] = []
    for offset, character in enumerate(text):
        for folded_character in character.casefold():
            folded.append(folded_character)
            offsets.append(offset)
    found = "".join(folded).find(needle.casefold())
    return None if found < 0 else offsets[found]


def excerpt(text: str, needle: str) -> str:
    """A bounded part of `text` around its first match, else its opening."""

    start = match_start(text, needle) or 0
    if len(text) <= EXCERPT_CHARS:
        return text
    begin = max(0, min(start - _LEADING_CHARS, len(text) - EXCERPT_CHARS))
    end = begin + EXCERPT_CHARS
    return (
        ("…" if begin > 0 else "")
        + text[begin:end].strip()
        + ("…" if end < len(text) else "")
    )
