from __future__ import annotations

import ast
import io
import re
import tokenize
import unicodedata
import warnings
from collections.abc import Callable
from dataclasses import dataclass

_SMART_QUOTE_MAP = str.maketrans(
    {
        "\u2018": "'",
        "\u2019": "'",
        "\u201c": '"',
        "\u201d": '"',
    }
)
# What a raw line break inside a single-line string literal is written as.
_LINE_BREAK_ESCAPES = {"\n": "\\n", "\r\n": "\\r\\n", "\r": "\\r"}
_LONE_CARRIAGE_RETURN = re.compile(r"\r(?!\n)")
QUOTED_LINE_BREAKS_EVENT = "quoted_line_breaks"
_STRING_PREFIX_LETTERS = "rRbBuUfF"
_TRIPLE_QUOTES = ('"""', "'''")
_LITERAL_AND_COMMENT_TOKENS = frozenset(
    {
        tokenize.STRING,
        tokenize.FSTRING_START,
        tokenize.FSTRING_MIDDLE,
        tokenize.FSTRING_END,
        tokenize.COMMENT,
    }
)


@dataclass(frozen=True)
class CanonicalCode:
    raw_code: str
    canonical_code: str
    normalization_applied: bool
    normalization_events: tuple[str, ...]


@dataclass(frozen=True)
class ParseWarning:
    """One SyntaxWarning the parse raised, with its line in the parsed code."""

    line: int
    message: str

    def render(self, *, line_offset: int = 0) -> str:
        return f"SyntaxWarning at line {self.line + line_offset}: {self.message}"


@dataclass(frozen=True)
class ParseResult:
    canonical_code: str
    tree: ast.Module | None
    error: str | None
    error_line: int | None
    normalization_applied: bool
    normalization_events: tuple[str, ...]
    # A warning never refuses the block; the caller reports it to the Agent.
    warnings: tuple[ParseWarning, ...] = ()
    # On an error: the raw line breaks inside single-line string literals that
    # reading them as escapes did not turn into code that parses.
    unrepaired_quoted_line_breaks: int = 0


_CodeSegmentReader = Callable[[str], tuple[str, tuple[str, ...]]]


def _fold_code_segment(segment: str) -> tuple[str, tuple[str, ...]]:
    normalized = unicodedata.normalize("NFKC", segment)
    events: list[str] = []
    if normalized != segment:
        events.append("nfkc")
    translated = normalized.translate(_SMART_QUOTE_MAP)
    if translated != normalized:
        events.append("smart_quotes")
    return translated, tuple(events)


def _map_smart_quotes(segment: str) -> tuple[str, tuple[str, ...]]:
    translated = segment.translate(_SMART_QUOTE_MAP)
    return translated, (("smart_quotes",) if translated != segment else ())


def _keep_code_segment(segment: str) -> tuple[str, tuple[str, ...]]:
    return segment, ()


def _merged_events(*groups: tuple[str, ...]) -> tuple[str, ...]:
    merged: list[str] = []
    for group in groups:
        for event in group:
            if event not in merged:
                merged.append(event)
    return tuple(merged)


@dataclass(frozen=True)
class _LineBreakEscape:
    """One escape written where a raw line break stood inside a literal."""

    offset: int
    length: int


@dataclass(frozen=True)
class _ReadCode:
    code: str
    normalization_events: tuple[str, ...]
    line_break_escapes: tuple[_LineBreakEscape, ...] = ()


def _tokens(code: str) -> tuple[tokenize.TokenInfo, ...] | None:
    """Python's own reading of where literals and comments are, or None.

    None when the tokenizer refuses the source, and in the two cases where
    `tokenize` is more lenient than the compiler that runs the code: it reads
    any run of characters that are not ASCII as a NAME, where the compiler
    refuses one that is not an identifier (a typographic quote, a fullwidth
    operator), and it does not end a line at a carriage return on its own.
    """

    if _LONE_CARRIAGE_RETURN.search(code) is not None:
        return None
    try:
        tokens = tuple(tokenize.generate_tokens(io.StringIO(code).readline))
    except (tokenize.TokenError, SyntaxError):
        return None
    if any(
        token.type == tokenize.NAME and not token.string.isidentifier()
        for token in tokens
    ):
        return None
    return tokens


def _line_starts(code: str) -> list[int]:
    starts = [0]
    position = code.find("\n")
    while position != -1:
        starts.append(position + 1)
        position = code.find("\n", position + 1)
    return starts


def _folded_outside_literals(code: str) -> _ReadCode | None:
    """Fold everything the tokenizer does not read as a literal or a comment.

    None when the tokenizer cannot say where they are.
    """

    tokens = _tokens(code)
    if tokens is None:
        return None
    line_starts = _line_starts(code)
    parts: list[str] = []
    events: tuple[str, ...] = ()
    cursor = 0
    for token in tokens:
        if token.type not in _LITERAL_AND_COMMENT_TOKENS:
            continue
        start = line_starts[token.start[0] - 1] + token.start[1]
        end = line_starts[token.end[0] - 1] + token.end[1]
        if start < cursor or code[start:end] != token.string:
            return None
        folded, folded_events = _fold_code_segment(code[cursor:start])
        parts.extend((folded, token.string))
        events = _merged_events(events, folded_events)
        cursor = end
    folded, folded_events = _fold_code_segment(code[cursor:])
    parts.append(folded)
    return _ReadCode(
        code="".join(parts),
        normalization_events=_merged_events(events, folded_events),
    )


def _line_break_at(code: str, index: int) -> str:
    """The line break the Python compiler sees at `index`, or the empty string."""

    if code.startswith("\r\n", index):
        return "\r\n"
    if code.startswith(("\n", "\r"), index):
        return code[index]
    return ""


def _scan_refused_code(
    code: str,
    *,
    read_code_segment: _CodeSegmentReader,
    escape_quoted_line_breaks: bool = False,
) -> _ReadCode:
    """Read a source the tokenizer refuses, by following its quotes.

    This is an approximation of where the literals are -- it does not model
    nested quotes in an f-string replacement field, or a backslash before a
    closing triple quote -- and is used only to turn such a source into one
    the tokenizer can read. Inside a single-line literal it can write a raw
    line break as its escape; a line break after a backslash is a continuation
    and is never one of those.
    """

    result_parts: list[str] = []
    result_length = 0
    normalization_events: tuple[str, ...] = ()
    line_break_escapes: list[_LineBreakEscape] = []
    current_chunk: list[str] = []
    index = 0
    length = len(code)
    in_comment = False
    string_quote = ""
    string_is_triple = False
    string_escape = False

    def emit(text: str) -> None:
        nonlocal result_length
        result_parts.append(text)
        result_length += len(text)

    def flush_code_chunk() -> None:
        nonlocal normalization_events
        if not current_chunk:
            return
        read_chunk, events = read_code_segment("".join(current_chunk))
        emit(read_chunk)
        current_chunk.clear()
        normalization_events = _merged_events(normalization_events, events)

    while index < length:
        char = code[index]
        if in_comment:
            emit(char)
            if char == "\n":
                in_comment = False
            index += 1
            continue
        if string_quote:
            if string_is_triple:
                if code.startswith(string_quote * 3, index):
                    emit(string_quote * 3)
                    index += 3
                    string_quote = ""
                    string_is_triple = False
                    string_escape = False
                    continue
                emit(char)
                index += 1
                continue
            line_break = _line_break_at(code, index)
            if string_escape:
                string_escape = False
                escaped = line_break or char
                emit(escaped)
                index += len(escaped)
                continue
            if line_break and escape_quoted_line_breaks:
                spelled = _LINE_BREAK_ESCAPES[line_break]
                line_break_escapes.append(
                    _LineBreakEscape(offset=result_length, length=len(spelled))
                )
                emit(spelled)
                index += len(line_break)
                continue
            emit(char)
            if char == "\\":
                string_escape = True
            elif char == string_quote:
                string_quote = ""
            index += 1
            continue
        if char == "#":
            flush_code_chunk()
            in_comment = True
            emit(char)
            index += 1
            continue
        if char in {"'", '"'}:
            flush_code_chunk()
            string_quote = char
            string_is_triple = code.startswith(char * 3, index)
            if string_is_triple:
                emit(char * 3)
                index += 3
                continue
            emit(char)
            index += 1
            continue
        current_chunk.append(char)
        index += 1

    flush_code_chunk()
    return _ReadCode(
        code="".join(result_parts),
        normalization_events=normalization_events,
        line_break_escapes=tuple(line_break_escapes),
    )


def _canonical_source(raw_code: str) -> _ReadCode:
    """Fold a source outside its literals and comments.

    The tokenizer says where those are whenever it can read the source. When
    it cannot, the quote-following scanner first maps typographic quotes
    alone, then folds everything it takes for code; whichever result the
    tokenizer can read is folded by the tokenizer's reading after all. Only a
    source that stays unreadable keeps the scanner's reading.
    """

    folded = _folded_outside_literals(raw_code)
    if folded is not None:
        return folded
    for read_code_segment in (_map_smart_quotes, _fold_code_segment):
        scanned = _scan_refused_code(raw_code, read_code_segment=read_code_segment)
        folded = _folded_outside_literals(scanned.code)
        if folded is not None:
            return _ReadCode(
                code=folded.code,
                normalization_events=_merged_events(
                    scanned.normalization_events, folded.normalization_events
                ),
            )
    return scanned


def canonicalize_agent_code(raw_code: str) -> CanonicalCode:
    canonical = _canonical_source(raw_code)
    return CanonicalCode(
        raw_code=raw_code,
        canonical_code=canonical.code,
        normalization_applied=canonical.code != raw_code,
        normalization_events=canonical.normalization_events,
    )


def _opens_triple_quoted(literal_start: str) -> bool:
    """Whether a STRING token, or an FSTRING_START, opens a triple-quoted literal."""

    quotes = literal_start.lstrip(_STRING_PREFIX_LETTERS)
    return quotes.startswith(_TRIPLE_QUOTES)


def _single_line_literal_spans(code: str) -> dict[int, list[tuple[int, int]]] | None:
    """Per line, the column spans Python's tokenizer reads as literal text.

    Only single-line literals count: a STRING token, or the literal text of an
    f-string, that is not triple-quoted. None when the tokenizer cannot say.
    """

    tokens = _tokens(code)
    if tokens is None:
        return None
    spans: dict[int, list[tuple[int, int]]] = {}
    open_fstrings_are_single_line: list[bool] = []
    for token in tokens:
        if token.type == tokenize.FSTRING_START:
            open_fstrings_are_single_line.append(not _opens_triple_quoted(token.string))
            continue
        if token.type == tokenize.FSTRING_END:
            if open_fstrings_are_single_line:
                open_fstrings_are_single_line.pop()
            continue
        if token.type == tokenize.STRING:
            is_single_line_literal = not _opens_triple_quoted(token.string)
        elif token.type == tokenize.FSTRING_MIDDLE:
            is_single_line_literal = (
                bool(open_fstrings_are_single_line)
                and open_fstrings_are_single_line[-1]
            )
        else:
            continue
        if is_single_line_literal and token.start[0] == token.end[0]:
            spans.setdefault(token.start[0], []).append((token.start[1], token.end[1]))
    return spans


def _escapes_lie_in_single_line_literals(proposed: _ReadCode) -> bool:
    """Whether Python reads every written escape as part of a single-line literal.

    The scanner that wrote them only approximates where literals are, so the
    tokenizer that will run the code has the last word on what was changed.
    """

    spans = _single_line_literal_spans(proposed.code)
    if spans is None:
        return False
    for escape in proposed.line_break_escapes:
        line_start = proposed.code.rfind("\n", 0, escape.offset) + 1
        line = proposed.code.count("\n", 0, line_start) + 1
        column = escape.offset - line_start
        if not any(
            start <= column and column + escape.length <= end
            for start, end in spans.get(line, ())
        ):
            return False
    return True


def _parse_canonical_code(
    canonical_code: str,
) -> tuple[ast.Module, tuple[ParseWarning, ...]]:
    with warnings.catch_warnings(record=True) as caught_warnings:
        warnings.simplefilter("always", SyntaxWarning)
        tree = ast.parse(canonical_code, filename="<agent>")
    reported = tuple(
        ParseWarning(line=warning.lineno or 1, message=str(warning.message))
        for warning in caught_warnings
        if issubclass(warning.category, SyntaxWarning)
    )
    return tree, reported


def _read_quoted_line_breaks_as_escapes(
    raw_code: str,
    canonical: CanonicalCode,
) -> tuple[ParseResult | None, int]:
    """Read a source that did not parse once more, and count what it holds.

    Returns the parse of the source with each quoted line break written as its
    escape, when that parses and changed nothing but single-line literals, and
    the number of quoted line breaks found in the canonical source either way.
    The least-folded source is tried first, so that a literal the tokenizer
    can read once its line breaks are escapes is never folded by the scanner.
    """

    quotes_mapped = _scan_refused_code(raw_code, read_code_segment=_map_smart_quotes)
    found = 0
    for source in dict.fromkeys(
        (raw_code, quotes_mapped.code, canonical.canonical_code)
    ):
        proposed = _scan_refused_code(
            source,
            read_code_segment=_keep_code_segment,
            escape_quoted_line_breaks=True,
        )
        found = len(proposed.line_break_escapes)
        if found == 0 or not _escapes_lie_in_single_line_literals(proposed):
            continue
        repaired = _canonical_source(proposed.code)
        try:
            tree, reported = _parse_canonical_code(repaired.code)
        except SyntaxError:
            continue
        return (
            ParseResult(
                canonical_code=repaired.code,
                tree=tree,
                error=None,
                error_line=None,
                normalization_applied=True,
                normalization_events=_merged_events(
                    quotes_mapped.normalization_events
                    if source == quotes_mapped.code
                    else (),
                    canonical.normalization_events
                    if source == canonical.canonical_code
                    else (),
                    repaired.normalization_events,
                    (QUOTED_LINE_BREAKS_EVENT,),
                ),
                warnings=reported,
            ),
            found,
        )
    return None, found


def parse_agent_code(raw_code: str) -> ParseResult:
    canonical = canonicalize_agent_code(raw_code)
    try:
        tree, reported = _parse_canonical_code(canonical.canonical_code)
    except SyntaxError as exc:
        # Only a source that cannot run is read again, so the second reading
        # never chooses between two valid programs.
        repaired, quoted_line_breaks = _read_quoted_line_breaks_as_escapes(
            raw_code, canonical
        )
        if repaired is not None:
            return repaired
        line = exc.lineno or 1
        return ParseResult(
            canonical_code=canonical.canonical_code,
            tree=None,
            error=f"SyntaxError at line {line}: {exc.msg}",
            error_line=line,
            normalization_applied=canonical.normalization_applied,
            normalization_events=canonical.normalization_events,
            unrepaired_quoted_line_breaks=quoted_line_breaks,
        )
    return ParseResult(
        canonical_code=canonical.canonical_code,
        tree=tree,
        error=None,
        error_line=None,
        normalization_applied=canonical.normalization_applied,
        normalization_events=canonical.normalization_events,
        warnings=reported,
    )
