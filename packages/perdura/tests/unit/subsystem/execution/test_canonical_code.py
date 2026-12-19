from __future__ import annotations

import ast
import io
import tokenize
import unicodedata

import pytest
from hypothesis import assume, given
from hypothesis import strategies as st
from perdura.abi.execution.canonical_code import (
    canonicalize_agent_code,
    parse_agent_code,
)


def test_canonicalize_agent_code_normalizes_smart_quotes_in_syntax() -> None:
    result = canonicalize_agent_code("message = “hello”\nprint(message)")

    assert result.canonical_code == 'message = "hello"\nprint(message)'
    assert result.normalization_applied is True
    assert "smart_quotes" in result.normalization_events


def test_canonicalize_agent_code_preserves_strings_and_comments() -> None:
    code = (
        'quote = "\\u2018keep me\\u2019"\n# \\u201ccomment stays\\u201d\nprint(quote)'
    )

    result = canonicalize_agent_code(code)

    assert result.canonical_code == code
    assert result.normalization_applied is False
    assert result.normalization_events == ()


def test_parse_agent_code_returns_normalized_tree_for_smart_quotes() -> None:
    parsed = parse_agent_code("message = “hello”\nprint(message)")

    assert parsed.tree is not None
    assert parsed.error is None
    assert parsed.canonical_code == 'message = "hello"\nprint(message)'


def test_parse_agent_code_parses_a_syntax_warning_and_reports_it() -> None:
    parsed = parse_agent_code('x = 1\npattern = "a\\.b"\n')

    assert parsed.error is None
    assert parsed.tree is not None
    assert [warning.line for warning in parsed.warnings] == [2]
    assert (
        parsed.warnings[0]
        .render(line_offset=10)
        .startswith("SyntaxWarning at line 12: ")
    )


def test_parse_agent_code_reports_no_warning_for_clean_code() -> None:
    assert parse_agent_code("x = 1\n").warnings == ()


def test_parse_agent_code_still_refuses_a_syntax_error() -> None:
    parsed = parse_agent_code("def (\n")

    assert parsed.tree is None
    assert parsed.error is not None
    assert parsed.error.startswith("SyntaxError at line 1")


# A quoted line break is read as its escape. `LF` and `CRLF` below are real
# line breaks placed inside a single-line literal, which is how a `\n` the
# model under-escaped in its JSON `code` argument arrives.
LF = "\n"
CRLF = "\r\n"
CR = "\r"
_QUOTED_LINE_BREAKS = "quoted_line_breaks"


def _syntax_error_line(code: str) -> int:
    """The line Python itself reports for a source that does not parse."""

    with pytest.raises(SyntaxError) as raised:
        ast.parse(code, filename="<agent>")
    return raised.value.lineno or 1


def _literal_text(node: ast.expr) -> object:
    """What a literal spells: its value, or an f-string's literal text parts."""

    if isinstance(node, ast.Constant):
        return node.value
    if isinstance(node, ast.JoinedStr):
        parts: list[object] = []
        for value in node.values:
            if isinstance(value, ast.Constant):
                parts.append(value.value)
            elif (
                isinstance(value, ast.FormattedValue) and value.format_spec is not None
            ):
                parts.append(_literal_text(value.format_spec))
        return tuple(parts)
    raise AssertionError(f"not a literal: {ast.dump(node)}")


def _assigned_literals(code: str) -> dict[str, object]:
    """Each name a parsed result's top-level assignments bind, with its literal."""

    parsed = parse_agent_code(code)
    if parsed.tree is None:
        raise AssertionError(f"parse_agent_code refused this body: {parsed.error!r}")
    assigned: dict[str, object] = {}
    for statement in parsed.tree.body:
        if isinstance(statement, ast.Assign):
            (target,) = statement.targets
            if isinstance(target, ast.Name):
                assigned[target.id] = _literal_text(statement.value)
    return assigned


def _assert_original_error(code: str) -> None:
    parsed = parse_agent_code(code)

    assert parsed.tree is None
    assert parsed.error is not None
    assert parsed.error_line == _syntax_error_line(code)
    assert parsed.canonical_code == code


def test_a_line_feed_in_a_quoted_literal_is_read_as_its_escape() -> None:
    code = f'text = "first{LF}second"{LF}'

    parsed = parse_agent_code(code)

    assert parsed.error is None
    assert parsed.tree is not None
    assert parsed.canonical_code == 'text = "first\\nsecond"\n'
    assert parsed.normalization_applied is True
    assert _QUOTED_LINE_BREAKS in parsed.normalization_events
    assert _assigned_literals(code) == {"text": "first\nsecond"}


def test_a_carriage_return_line_feed_pair_is_read_as_both_escapes() -> None:
    code = f"text = 'first{CRLF}second'{CRLF}"

    assert _assigned_literals(code) == {"text": "first\r\nsecond"}
    assert parse_agent_code(code).canonical_code == f"text = 'first\\r\\nsecond'{CRLF}"


def test_the_repaired_code_parses_as_submitted_and_is_not_read_again() -> None:
    first = parse_agent_code(f'text = "first{LF}second"{LF}')

    second = parse_agent_code(first.canonical_code)

    assert second.error is None
    assert second.canonical_code == first.canonical_code
    assert _QUOTED_LINE_BREAKS not in second.normalization_events


@pytest.mark.parametrize(
    ("code", "expected"),
    [
        pytest.param(
            f"a = 'x{LF}y'{LF}b = \"p{LF}q{LF}r\"{LF}c = 'plain'{LF}",
            {"a": "x\ny", "b": "p\nq\nr", "c": "plain"},
            id="several-literals",
        ),
        pytest.param(
            f"a = 'first{CR}second'{LF}",
            {"a": "first\rsecond"},
            id="lone-carriage-return",
        ),
        pytest.param(
            f'a = b"x{LF}y"{LF}',
            {"a": b"x\ny"},
            id="byte-string",
        ),
        pytest.param(
            f'n = 3{LF}a = f"{{n}} items{LF}{{n + 1}} next"{LF}',
            {"n": 3, "a": (" items\n", " next")},
            id="f-string-literal-text",
        ),
        pytest.param(
            f'a = f"{{{{{LF}}}}}"{LF}',
            {"a": ("{\n}",)},
            id="f-string-escaped-braces",
        ),
        pytest.param(
            f'n = 7{LF}a = f"{{n:{LF}>3}}"{LF}',
            {"n": 7, "a": (("\n>3",),)},
            id="f-string-format-specifier",
        ),
        pytest.param(
            # A raw literal keeps its backslashes: the escape the Agent wrote
            # is two characters there, as it would be had the JSON been right.
            f'a = r"x{LF}y"{LF}',
            {"a": "x\\ny"},
            id="raw-string",
        ),
        pytest.param(
            f'a = "kept \\{LF}joined"{LF}b = "x{LF}y"{LF}',
            {"a": "kept joined", "b": "x\ny"},
            id="continuation-backslash-is-left-alone",
        ),
        pytest.param(
            f'a = "kept \\{CRLF}joined"{CRLF}b = "x{CRLF}y"{CRLF}',
            {"a": "kept joined", "b": "x\r\ny"},
            id="continuation-backslash-before-crlf-is-left-alone",
        ),
        pytest.param(
            f'a = """one{LF}two"""{LF}b = "x{LF}y"{LF}',
            {"a": "one\ntwo", "b": "x\ny"},
            id="triple-quoted-text-is-left-alone",
        ),
        pytest.param(
            f"# it's a note, \"quoted\"{LF}a = 'x{LF}y'  # and it's here too{LF}b = 1{LF}",
            {"a": "x\ny", "b": 1},
            id="comments-are-left-alone",
        ),
        pytest.param(
            f'a = "it\'s{LF}fine"{LF}b = \'say "hi"{LF}now\'{LF}',
            {"a": "it's\nfine", "b": 'say "hi"\nnow'},
            id="the-other-quote-inside-a-literal",
        ),
        pytest.param(
            f'a = "ends with an escaped quote \\"{LF}"{LF}',
            {"a": 'ends with an escaped quote "\n'},
            id="escaped-quote-before-the-line-break",
        ),
    ],
)
def test_each_literal_form_is_repaired_to_the_value_its_escape_denotes(
    code: str, expected: dict[str, object]
) -> None:
    with pytest.raises(SyntaxError):
        ast.parse(code)

    assert _assigned_literals(code) == expected


def test_triple_quoted_text_and_comments_keep_their_own_line_breaks() -> None:
    code = f'a = """one{LF}two"""  # note{LF}# next{LF}b = "x{LF}y"{LF}'

    parsed = parse_agent_code(code)

    assert parsed.canonical_code == (
        f'a = """one{LF}two"""  # note{LF}# next{LF}b = "x\\ny"{LF}'
    )


def test_a_script_in_a_quoted_argv_string_is_repaired() -> None:
    code = (
        "session = await shell.new_session()\n"
        f"await session.spawn(['bash', '-lc', \"python - <<'PY'{LF}"
        f"import cv2, pytesseract{LF}"
        f'PY"], timeout=60){LF}'
    )

    parsed = parse_agent_code(code)

    assert parsed.tree is not None
    spawn_call = parsed.tree.body[1]
    literals = [
        node.value
        for node in ast.walk(spawn_call)
        if isinstance(node, ast.Constant) and isinstance(node.value, str)
    ]
    assert "python - <<'PY'\nimport cv2, pytesseract\nPY" in literals


@pytest.mark.parametrize(
    "code",
    [
        pytest.param(
            f'if True print("x"){LF}a = "x{LF}y"{LF}',
            id="an-earlier-unrelated-error",
        ),
        pytest.param(
            f'a = "x{LF}y"{LF}def ({LF}',
            id="a-later-unrelated-error",
        ),
        pytest.param(
            f'a = "never closed{LF}b = 1{LF}',
            id="a-literal-that-is-never-closed",
        ),
        pytest.param(
            f'a = "script says "hi"{LF}and ends"{LF}',
            id="the-literal-holds-its-own-quote",
        ),
        pytest.param(
            # The compiler ends a line at a lone carriage return and the
            # tokenizer does not, so what was changed cannot be confirmed.
            f'a = 1{CR}b = "x{LF}y"{LF}',
            id="a-lone-carriage-return-between-statements",
        ),
        pytest.param(
            # The field's line break is valid; the second literal is what is
            # broken. The scanner cannot tell them apart, so nothing is taken.
            f'n = 1{LF}a = f"{{n{LF}}}"{LF}b = "x{LF}y"{LF}',
            id="a-line-break-in-replacement-field-code",
        ),
    ],
)
def test_a_source_the_repair_cannot_make_parse_keeps_its_original_error(
    code: str,
) -> None:
    _assert_original_error(code)

    assert parse_agent_code(code).unrepaired_quoted_line_breaks > 0


def test_an_error_with_no_quoted_line_break_reports_none() -> None:
    parsed = parse_agent_code("x = 1 << 2\nif True print(x)\n")

    assert parsed.tree is None
    assert parsed.unrepaired_quoted_line_breaks == 0


def test_a_repair_never_moves_statements_into_a_comment() -> None:
    """PEP 701 lets a replacement field hold the literal's own quote.

    The scanner's string state then runs from that inner quote across the
    comment and the next statement. Spelling those line breaks as escapes
    yields a source that parses and binds only `a`.
    """

    code = f'a = f"{{\'"\'}}"  # note{LF}b = \'x\'{LF}c = "p{LF}q"{LF}'

    parsed = parse_agent_code(code)

    if parsed.tree is None:
        _assert_original_error(code)
    else:
        assert _assigned_literals(code) == {"a": (), "b": "x", "c": "p\nq"}


@pytest.mark.parametrize(
    "code",
    [
        f'a = """one{LF}two"""{LF}',
        f'a = "kept \\{LF}joined"{LF}',
        f'n = 1{LF}a = f"{{n{LF}}}"{LF}',
        f'a = f"""{{1}}{LF}two"""{LF}',
        f"# it's a note{LF}a = 1  # \"and here{LF}",
        f'a = ("x"  # note{LF}     "y"){LF}',
        "pattern = 'a\\nb'\n",
    ],
)
def test_a_source_that_parses_keeps_its_line_breaks(code: str) -> None:
    parsed = parse_agent_code(code)

    assert parsed.error is None
    assert parsed.canonical_code == code
    assert parsed.normalization_applied is False


_VALID_FRAGMENTS = (
    "a = 1",
    "b = 'one'",
    'c = "two"',
    'd = """three\nfour"""',
    "e = '''five\nsix'''",
    'f = "kept \\\njoined"',
    'g = f"{a}"',
    'h = f"{a\n}"',
    'i = f"""{a}\n{b!r:>4}"""',
    'j = f"{\'"\'}"',
    'k = f"{d["k"] if 0 else 1}"',
    "# it's a comment",
    'l = 2  # "half a quote',
    'm = r"\\n"',
    'n = b"\\x00"',
    'o = ("x"  # note\n     "y")',
    'p = "\\\\"',
    'q = """a\\""""',
    "r = “smart”",
    "\uff53 = 3",
    "if a:\n    t = '''x\n    y'''",
    "",
)


@st.composite
def _sources_that_parse(draw: st.DrawFn) -> str:
    assembled = "\n".join(
        draw(st.lists(st.sampled_from(_VALID_FRAGMENTS), min_size=1, max_size=8))
    )
    drawn = draw(
        st.one_of(
            st.just(assembled),
            st.text(alphabet="ab =1'\"\\\n#f{}r()", min_size=1, max_size=40),
        )
    )
    canonical = canonicalize_agent_code(drawn).canonical_code
    try:
        ast.parse(canonical, filename="<agent>")
    except (SyntaxError, ValueError):
        assume(False)
    return drawn


@given(_sources_that_parse())
def test_a_source_that_parses_is_unchanged_by_the_rule(code: str) -> None:
    parsed = parse_agent_code(code)

    assert parsed.error is None
    assert parsed.canonical_code == canonicalize_agent_code(code).canonical_code
    assert _QUOTED_LINE_BREAKS not in parsed.normalization_events
    assert parsed.unrepaired_quoted_line_breaks == 0


_LITERAL_CHUNKS = st.one_of(
    st.sampled_from([LF, CRLF, CR, " ", "#", "{", "'", "\t", "<<'PY'", "é", "“"]),
    st.text(alphabet="abc xyz019._-/", min_size=1, max_size=6),
)


@given(st.lists(_LITERAL_CHUNKS, max_size=12).map("".join))
def test_a_quoted_text_with_raw_line_breaks_is_the_value_it_spells(text: str) -> None:
    assert _assigned_literals(f'value = "{text}"\n') == {"value": text}


# Normalization never reaches the content of a string literal or a comment.
# The escapes below spell fullwidth characters, which NFKC folds to ASCII.
FULLWIDTH_F = "\uff46"
FULLWIDTH_K = "\uff4b"
CJK_PUNCTUATION = "\uff0c\uff1a\uff1b\uff01\uff1f\uff08\uff09"
CJK_SENTENCE = f"\u4f60\u597d{CJK_PUNCTUATION}"
_ESCAPED_TRIPLE_QUOTE = 'q = """a\\""""'


def _string_values(code: str) -> list[object]:
    return [
        node.value
        for node in ast.walk(ast.parse(code))
        if isinstance(node, ast.Constant) and isinstance(node.value, (str, bytes))
    ]


def _tokens_of(code: str, token_type: int) -> list[str]:
    return [
        token.string
        for token in tokenize.generate_tokens(io.StringIO(code).readline)
        if token.type == token_type
    ]


@pytest.mark.parametrize(
    "code",
    [
        pytest.param(
            f'{_ESCAPED_TRIPLE_QUOTE}; y = "{FULLWIDTH_F}"\n',
            id="after-an-escaped-triple-quote",
        ),
        pytest.param(
            f'd = {{"{FULLWIDTH_K}": 1}}\ns = f"{{d["{FULLWIDTH_K}"]}}"\n',
            id="nested-quotes-in-a-replacement-field",
        ),
        pytest.param(
            f'{_ESCAPED_TRIPLE_QUOTE}\nmessage = "{CJK_SENTENCE}"\n',
            id="cjk-punctuation-after-an-escaped-triple-quote",
        ),
        pytest.param(
            f'd = {{"k": 1}}\ns = f"{{d["k"]}}{CJK_SENTENCE}{{\'{CJK_SENTENCE}\'}}"\n',
            id="cjk-punctuation-around-a-replacement-field",
        ),
        pytest.param(
            f"a = f\"{{'\"'}}\"\nmessage = '{CJK_SENTENCE}'\n",
            id="cjk-punctuation-after-a-quoted-quote-in-a-field",
        ),
        pytest.param(
            f'message = "{CJK_SENTENCE}"\nraw = r"{CJK_SENTENCE}\\d"\n'
            f'data = "{CJK_SENTENCE}".encode()\n',
            id="plain-and-raw-literals",
        ),
        pytest.param(
            f'text = """{CJK_SENTENCE}\n{CJK_SENTENCE}"""\n',
            id="triple-quoted-text",
        ),
    ],
)
def test_normalization_keeps_every_string_literal_value(code: str) -> None:
    canonical = canonicalize_agent_code(code)

    assert canonical.canonical_code == code
    assert canonical.normalization_applied is False
    assert _string_values(canonical.canonical_code) == _string_values(code)
    assert parse_agent_code(code).canonical_code == code


def test_normalization_keeps_comments_and_still_folds_the_names_beside_them() -> None:
    code = (
        f"{_ESCAPED_TRIPLE_QUOTE}  # {CJK_SENTENCE}\n"
        f'\uff56\uff41\uff4c\uff55\uff45 = "{CJK_SENTENCE}"  # it\'s {FULLWIDTH_F}\n'
        "print(\uff56\uff41\uff4c\uff55\uff45)\n"
    )

    canonical = canonicalize_agent_code(code)

    assert canonical.canonical_code == (
        f"{_ESCAPED_TRIPLE_QUOTE}  # {CJK_SENTENCE}\n"
        f'value = "{CJK_SENTENCE}"  # it\'s {FULLWIDTH_F}\n'
        "print(value)\n"
    )
    assert "nfkc" in canonical.normalization_events


def test_a_smart_quoted_literal_keeps_its_content() -> None:
    code = f"print(\u201c{CJK_SENTENCE}\u201d)\n"

    parsed = parse_agent_code(code)

    assert parsed.canonical_code == f'print("{CJK_SENTENCE}")\n'
    assert "smart_quotes" in parsed.normalization_events


def test_fullwidth_operators_and_digits_outside_literals_are_still_folded() -> None:
    code = f'total \uff1d \uff11 \uff0b \uff12\nlabel \uff1d "{CJK_SENTENCE}"\n'

    parsed = parse_agent_code(code)

    assert parsed.error is None
    assert parsed.canonical_code == f'total = 1 + 2\nlabel = "{CJK_SENTENCE}"\n'


@pytest.mark.parametrize(
    ("prefix", "prefix_literals"),
    [
        pytest.param("", {}, id="alone"),
        pytest.param(
            'd = None\ns = f"{d["k"]}"\n',
            {"s": ()},
            id="after-nested-quotes-in-a-replacement-field",
        ),
        pytest.param(
            'a = f"{\'"\'}"\n',
            {"a": ()},
            id="after-a-quoted-quote-in-a-field",
        ),
        pytest.param(
            f"{_ESCAPED_TRIPLE_QUOTE}\n",
            {"q": 'a"'},
            id="after-an-escaped-triple-quote",
        ),
    ],
)
def test_a_repaired_source_keeps_its_literal_content(
    prefix: str, prefix_literals: dict[str, object]
) -> None:
    code = f'{prefix}message = "{CJK_SENTENCE}{LF}{CJK_SENTENCE}"\n'

    parsed = parse_agent_code(code)

    # Where the scanner cannot follow the quotes the source keeps its original
    # error; it is never repaired into one whose literal was folded.
    if parsed.tree is None:
        assert parsed.error_line == _syntax_error_line(code)
    else:
        assigned = _assigned_literals(code)
        assert assigned["message"] == f"{CJK_SENTENCE}\n{CJK_SENTENCE}"
        assert {name: assigned[name] for name in prefix_literals} == prefix_literals


def test_a_smart_quoted_literal_with_a_line_break_keeps_its_content() -> None:
    code = f"print(\u201c{CJK_SENTENCE}{LF}{CJK_SENTENCE}\u201d)\n"

    parsed = parse_agent_code(code)

    assert parsed.canonical_code == f'print("{CJK_SENTENCE}\\n{CJK_SENTENCE}")\n'


_LITERAL_TEXTS = st.text(
    alphabet=st.sampled_from(
        [*CJK_PUNCTUATION, FULLWIDTH_F, FULLWIDTH_K, "\u4f60", "a", " ", "#", "\u201c"]
    ),
    max_size=6,
)


@st.composite
def _statements_with_literals(draw: st.DrawFn) -> str:
    text = draw(_LITERAL_TEXTS)
    name = draw(st.sampled_from(["value", "\uff56\uff41\uff4c", "n\uff11", "k"]))
    return draw(
        st.sampled_from(
            [
                f'{name} = "{text}"',
                f"{name} = '{text}'",
                f'{name} = """{text}\\""""',
                f'{name} = """{text}\n{text}"""',
                f'{name} = f"{{d["{text}"]}}{text}"',
                f'{name} = f"{{\'"\'}}{text}"',
                f'{name} = f"{{{name}!r:>4}}{text}{{{{}}}}"',
                f'{name} = rb"abc" if {name} else r"{text}"',
                f"{name} = {name}  # {text} it's \"",
                f"# {text}",
                f'{name} = ("{text}"  # {text}\n    "{text}")',
                f'def {name}({name}="{text}"):\n    return {name}',
            ]
        )
    )


@given(st.lists(_statements_with_literals(), min_size=1, max_size=6).map("\n".join))
def test_a_source_that_parses_keeps_literal_values_and_folds_its_names(
    code: str,
) -> None:
    submitted = ast.parse(code)

    canonical = canonicalize_agent_code(code).canonical_code

    # Python folds identifiers itself, so the two trees can only differ where
    # a literal's value changed.
    assert ast.dump(ast.parse(canonical)) == ast.dump(submitted)
    assert _tokens_of(canonical, tokenize.COMMENT) == _tokens_of(code, tokenize.COMMENT)
    names = _tokens_of(canonical, tokenize.NAME)
    assert names == [unicodedata.normalize("NFKC", name) for name in names]
    assert canonicalize_agent_code(canonical).canonical_code == canonical
    assert parse_agent_code(code).canonical_code == canonical
