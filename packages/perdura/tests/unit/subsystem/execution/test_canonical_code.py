from __future__ import annotations

import ast
import io
import tokenize
import unicodedata

import pytest
from hypothesis import assume, given
from hypothesis import strategies as st
from perdura.abi.execution.canonical_code import (
    ReturnNotTakenReason,
    canonicalize_agent_code,
    parse_agent_code,
    step_return_refusals,
)


@pytest.mark.parametrize("ending", ["return", "return None"])
def test_a_valueless_end_can_follow_work_without_weakening_return_position(
    ending: str,
) -> None:
    parsed = parse_agent_code(f"await message.reply('done')\n{ending}")
    assert parsed.tree is not None
    assert step_return_refusals(parsed.tree) == {}
    conditional = parse_agent_code(f"if ready:\n    return value\n{ending}")
    assert conditional.tree is not None
    refusals = step_return_refusals(conditional.tree)
    assert [(node.lineno, reason.reason) for node, reason in refusals.items()] == [
        (2, ReturnNotTakenReason.NOT_LAST_STATEMENT)
    ]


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


def _can_be_taken(code: str) -> bool:
    """Judge one Step body exactly where the runtime judges it.

    Against the tree ``parse_agent_code`` returned and before any transformer
    has run: ``_ReturnToSignalTransformer`` puts an ``ast.Call`` where the
    returned expression was, so the same read afterwards would refuse every
    return in the repository.
    """

    parsed = parse_agent_code(code)
    if parsed.tree is None:
        raise AssertionError(f"parse_agent_code refused this body: {parsed.error!r}")
    return not step_return_refusals(parsed.tree)


@pytest.mark.parametrize(
    "code",
    [
        "return report\n",
        "return 42\n",
        "return None\n",
        "return\n",
        "return True\n",
        "return 'done'\n",
        "return {'ok': True}\n",
        "return [1, 2]\n",
        "return (1, 2)\n",
        "return {1, 2}\n",
        "return {'nested': [1, {'a': True}]}\n",
    ],
)
def test_a_lone_return_of_a_constant_or_name_can_be_taken(code: str) -> None:
    """A lone return of a constant or of a Name is a taken return."""

    assert _can_be_taken(code) is True


@pytest.mark.parametrize(
    "code",
    [
        "answer = {'value': 42}\nreturn answer\n",
        "await item.start()\nclosed = 'done'\nreturn closed\n",
    ],
)
def test_a_final_return_of_a_name_this_step_bound_from_literals_can_be_taken(
    code: str,
) -> None:
    """A bare Name this Step built from literals is seen, however the prefix ran."""

    assert _can_be_taken(code) is True


@pytest.mark.parametrize(
    "code",
    [
        "print('nothing is returned here')\n",
        "value = total - failed\nprint(value)\n",
        "from perdura.abi.execution.sandbox import SuspendSignal\nraise SuspendSignal()\n",
        "def helper():\n    return 1\nhelper()\n",
        "class Report:\n    def render(self):\n        return 'x'\n",
    ],
)
def test_a_block_that_does_not_return_has_nothing_to_refuse(code: str) -> None:
    """RETURN-BLOCK-007: only a return block is judged.

    A ``return`` an Agent wrote inside its own helper is that helper's return,
    not the Step's -- the same descent boundary ``_ReturnToSignalTransformer``
    already draws -- so neither a nested function nor a class body makes a
    block a return block.
    """

    assert _can_be_taken(code) is True


@pytest.mark.parametrize(
    "code",
    [
        "print('before finish')\nreturn 42\n",
        "print('looked')\nreturn [None]\n",
        "print('looked')\nreturn {'ok': None}\n",
        "'''What this Step did.'''\nreturn report\n",
        "print(report)\nreturn report\n",
        "await item.complete()\nreturn 'done'\n",
        "await item.complete(note='closed')\nreturn {'ok': True}\n",
        "print('closing')\nawait item.complete()\nreturn 'done'\n",
        "await item.cancel(result='abandoned')\nreturn 1\n",
        "await me.dashboard.send('done')\nreturn 'done'\n",
        "await me.mailbox[s][i].reply('done')\nreturn 'done'\n",
    ],
)
def test_a_prefix_that_leaves_the_returned_names_alone_is_free(code: str) -> None:
    """Prefix statements matter only through the names they bind or mutate."""

    assert _can_be_taken(code) is True


@pytest.mark.parametrize(
    "code",
    [
        "return report.path\n",
        "return results[0]\n",
        "return results[1:]\n",
        "return rows[index].name\n",
        "return {'a': paths[0], 'b': total}\n",
        "return {'answer': answer, 'files': paths}\n",
        "return {**report, 'total': total}\n",
        "return [*paths, first]\n",
        "return first, second\n",
        "return total - failed\n",
        "return -total\n",
        "return not ok\n",
        "return total > failed and ok\n",
        "return f'{checked} of {total} verified'\n",
        "return f'{ratio:.2f} {name!r}'\n",
        "return report if ok else None\n",
        "other = 1\nreturn {'a': answer}\n",
        "await item.complete()\nreturn {'answer': answer, 'files': paths}\n",
    ],
)
def test_a_pure_expression_over_held_names_can_be_taken(code: str) -> None:
    """Displays, subscripts, attribute reads, f-strings and operators over names this Step left alone."""

    assert _can_be_taken(code) is True


@pytest.mark.parametrize(
    "code",
    [
        "return build_report(verify_all(paths))\n",
        "return str(x)\n",
        "return {'p': str(x)}\n",
        "return {'path': str(out)}\n",
        "return f'{len(paths)} files'\n",
        "return paths[len(paths) - 1]\n",
        "return report.render()\n",
        "return [path for path in paths]\n",
        "return {path for path in paths}\n",
        "return {path: 1 for path in paths}\n",
        "return (path for path in paths)\n",
        "return lambda: report\n",
        "return (picked := report)\n",
        "return await gather_all()\n",
        "return {'text': (await man('shell')).text}\n",
        "await item.complete()\nreturn await load()\n",
        "checked = verify(paths)\nreturn build_report(checked)\n",
    ],
)
def test_a_value_that_calls_awaits_binds_or_opens_a_scope_cannot_be_taken(
    code: str,
) -> None:
    """A call, an await, a walrus, a lambda or a comprehension anywhere in the value."""

    assert _can_be_taken(code) is False


@pytest.mark.parametrize(
    "code",
    [
        "answer = 42\nreturn {'answer': answer, 'files': paths}\n",
        "x = await h.get()\nreturn x.field\n",
        "x: int = 1\nreturn [x]\n",
        "x += 1\nreturn x - failed\n",
        "x.sort()\nreturn x[0]\n",
        "x.update(y)\nreturn {'x': x}\n",
        "x.field = 1\nreturn x.field\n",
        "if ok:\n    x = 1\nreturn f'{x}'\n",
        "import json\nreturn json.decoder\n",
        "import os.path\nreturn os.sep\n",
        "from pathlib import Path as P\nreturn P.home\n",
        "def helper():\n    return 1\nreturn {'h': helper}\n",
        "class Report:\n    pass\nreturn Report.__name__\n",
        "match report:\n    case {'k': found, **rest}:\n        pass\nreturn found, rest\n",
    ],
)
def test_a_value_that_reads_a_name_this_step_bound_or_mutated_cannot_be_taken(
    code: str,
) -> None:
    """Every Name the value reads is checked against what this Step bound or mutated."""

    assert _can_be_taken(code) is False


@pytest.mark.parametrize(
    "code",
    [
        "if not paths:\n    return None\n",
        "for path in paths:\n    return path\n",
        "with opened as handle:\n    return handle\n",
        "try:\n    return first\nexcept KeyError:\n    return None\n",
    ],
)
def test_a_return_that_is_not_last_cannot_be_taken(
    code: str,
) -> None:
    assert _can_be_taken(code) is False


def _causes(code: str) -> dict[int, tuple[str, list[tuple[str, str | None]]]]:
    """Each refused return of one body by its line: the reason and what decided it."""

    parsed = parse_agent_code(code)
    if parsed.tree is None:
        raise AssertionError(f"parse_agent_code refused this body: {parsed.error!r}")
    return {
        node.lineno: (
            not_taken.reason.value,
            [
                (construct.kind.value, construct.name)
                for construct in not_taken.constructs
            ],
        )
        for node, not_taken in step_return_refusals(parsed.tree).items()
    }


@pytest.mark.parametrize(
    ("code", "constructs"),
    [
        ("return len(rows)\n", [("call", "len")]),
        ("return report.path.resolve()\n", [("call", "report.path.resolve")]),
        ("return make()()\n", [("call", None), ("call", "make")]),
        ("return await handle.get()\n", [("await", None), ("call", "handle.get")]),
        ("return [p for p in paths]\n", [("comprehension", None)]),
        ("return {p for p in paths}\n", [("comprehension", None)]),
        ("return {p: 1 for p in paths}\n", [("comprehension", None)]),
        (
            "return tuple(p for p in paths)\n",
            [("call", "tuple"), ("comprehension", None)],
        ),
        ("return lambda: total\n", [("lambda", None)]),
        ("return (count := total)\n", [("named_expression", None)]),
        ("return (yield total)\n", [("yield", None)]),
        ("return (yield from paths)\n", [("yield", None)]),
        (
            "return {'n': len(rows), 'm': len(paths), 's': str(total)}\n",
            [("call", "len"), ("call", "str")],
        ),
        ("total = 1\nreturn {'total': total, 'n': len(rows)}\n", [("call", "len")]),
    ],
)
def test_a_produced_value_names_each_construct_once_in_source_order(
    code: str, constructs: list[tuple[str, str | None]]
) -> None:
    (cause,) = _causes(code).values()

    assert cause == ("produced_value", constructs)


@pytest.mark.parametrize(
    ("code", "names"),
    [
        ("rows[0] = 1\nreturn rows[0]\n", ["rows"]),
        ("report.path = p\nreturn report.path\n", ["report"]),
        ("import json\nreturn json.decoder\n", ["json"]),
        ("for row in rows:\n    pass\nreturn {'last': row, 'rows': rows}\n", ["row"]),
        (
            "b = 1\na = 2\nreturn {'a': a, 'b': b, 'again': a, 'kept': kept}\n",
            ["a", "b"],
        ),
    ],
)
def test_a_name_from_this_step_is_named_once_and_a_held_name_is_not(
    code: str, names: list[str]
) -> None:
    (cause,) = _causes(code).values()

    assert cause == ("name_from_this_step", [("name", name) for name in names])


@pytest.mark.parametrize(
    "code",
    [
        "print('looked')\nreturn None\n",
        "print('closing')\nreturn\n",
        "pass\nreturn None\n",
        "await item.cancel()\nreturn\n",
        "await first.complete()\nawait second.cancel()\nreturn None\n",
    ],
)
def test_a_valueless_return_after_other_work_can_be_taken(code: str) -> None:
    assert _causes(code) == {}


@pytest.mark.parametrize(
    ("code", "causes"),
    [
        ("if ok:\n    return total\nnote = 1\n", {2: ("not_last_statement", [])}),
        ("return total\nnote = 1\n", {1: ("not_last_statement", [])}),
        (
            "try:\n    return first\nexcept KeyError:\n    return None\n",
            {2: ("not_last_statement", []), 4: ("not_last_statement", [])},
        ),
        (
            "if ok:\n    return total\nreturn len(rows)\n",
            {2: ("not_last_statement", []), 3: ("produced_value", [("call", "len")])},
        ),
        (
            "if ok:\n    return len(rows)\nx = 1\nreturn x\n",
            {
                2: ("not_last_statement", []),
            },
        ),
        (
            "if ok:\n    return total\nprint(total)\nreturn None\n",
            {2: ("not_last_statement", [])},
        ),
    ],
)
def test_each_return_of_a_refused_body_has_its_own_cause(
    code: str, causes: dict[int, tuple[str, list[tuple[str, str | None]]]]
) -> None:
    assert _causes(code) == causes


def test_a_return_inside_a_helper_is_not_a_step_return() -> None:
    assert _causes("def helper():\n    return len(rows)\nnote = helper\n") == {}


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


@pytest.mark.parametrize(
    "code",
    [
        "answer = 42\nreturn answer\n",
        "x.append(1)\nreturn x\n",
        "x[0] = 1\nreturn x\n",
        "del x[0]\nreturn x\n",
        "for x in items:\n    pass\nreturn x\n",
        "with opened as x:\n    pass\nreturn x\n",
        "async def helper():\n    return 1\nreturn helper\n",
        "try:\n    pass\nexcept KeyError as error:\n    pass\nreturn error\n",
        "match report:\n    case [head, *tail]:\n        pass\nreturn tail\n",
    ],
)
def test_a_final_bound_name_can_be_taken(code: str) -> None:
    assert _can_be_taken(code) is True


def test_one_return_reports_every_source_condition_holding_it() -> None:
    parsed = parse_agent_code("value = 2\nif ready:\n    return combine(value)\npass")
    assert parsed.tree is not None
    (refusal,) = step_return_refusals(parsed.tree).values()
    pending = [refusal]
    reasons = set()
    while pending:
        current = pending.pop()
        reasons.add(current.reason)
        pending.extend(current.additional)
    assert reasons == {
        ReturnNotTakenReason.NOT_LAST_STATEMENT,
        ReturnNotTakenReason.PRODUCED_VALUE,
        ReturnNotTakenReason.NAME_FROM_THIS_STEP,
    }


def _only_reason(code: str) -> ReturnNotTakenReason | None:
    parsed = parse_agent_code(code)
    assert parsed.tree is not None
    refusals = step_return_refusals(parsed.tree)
    if not refusals:
        return None
    (refusal,) = refusals.values()
    return refusal.reason


@pytest.mark.parametrize(
    "code",
    [
        "x = await wiki.read(page)\nreturn x\n",
        "r = await child.result()\nreturn r\n",
        "held = (await s.state())['session']\nreturn held\n",
        "x = await wiki.read(page)\ny = x['a']\nreturn y\n",
        "x = await wiki.read(page)\ny = x.title\nreturn y\n",
        "x = await wiki.read(page)\nalias = x\nreturn alias\n",
        "a, b = await pair()\nreturn b\n",
        "async for row in feed():\n    pass\nreturn row\n",
        "if (hit := await lookup(key)):\n    pass\nreturn hit\n",
        "x = 'Paris'\nif ready:\n    x = await wiki.read(page)\nreturn x\n",
        "x = await wiki.read(page)\nx = 'Paris'\nreturn x\n",
    ],
)
def test_a_final_return_of_a_name_taken_from_an_awaited_call_is_not_taken(
    code: str,
) -> None:
    assert _only_reason(code) is ReturnNotTakenReason.UNSEEN_VALUE


@pytest.mark.parametrize(
    "code",
    [
        "x = 'Paris'\nreturn x\n",
        "city = 'Paris'\nlabel = f'{city} and {earlier}'\nreturn label\n",
        "total = earlier + 1\nreturn total\n",
        "rows = [earlier, {'k': 'v'}]\nreturn rows\n",
        "return earlier\n",
        "await wiki.read(page)\nreturn earlier\n",
        "n = len(items)\nreturn n\n",
        "names = sorted(caps)\nreturn names\n",
        "first = next(iter(items))\nreturn first\n",
        "text = path.read_text()\nreturn text\n",
        "report = {'rows': len(df)}\nreturn report\n",
        "report = {'page': await wiki.read(page)}\nreturn report\n",
        "label = f'{await wiki.read(page)}'\nreturn label\n",
        "x = await wiki.read(page)\nlabel = [x]\nreturn label\n",
        "x = await wiki.read(page)\nsize = len(x)\nreturn size\n",
        "with open_page() as page:\n    pass\nreturn page\n",
        "if (hit := lookup(key)):\n    pass\nreturn hit\n",
        "rows = []\nrows.append(await fetch())\nreturn rows\n",
        "total = 0\ntotal += await price()\nreturn total\n",
    ],
)
def test_a_final_return_of_a_name_not_taken_directly_from_an_await_is_taken(
    code: str,
) -> None:
    assert _only_reason(code) is None


def test_the_same_name_is_taken_in_a_step_that_binds_nothing_from_a_call() -> None:
    assert _only_reason("x = await wiki.read(page)\nreturn x\n") is (
        ReturnNotTakenReason.UNSEEN_VALUE
    )
    assert _only_reason("return x\n") is None
