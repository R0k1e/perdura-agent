#!/usr/bin/env python3
"""A test waits for what it checks, not for a fixed wall clock.

A gate runs every integration test beside many others, so the time a launch,
a transfer or a Host start takes there is whatever the machine makes it. A
test that bounds such work with a figure of its own fails when the machine is
busy rather than when the behaviour is wrong, and is then retried, passes alone
and teaches everyone to ignore it. The testing guide states the rule: a test
waits for the event or state it checks, bounded only by the shared observation
backstop, and a short window remains only where a duration is the behaviour.

This check refuses a fixed budget at the call that sets it:

- the bound of `asyncio.timeout`, `asyncio.wait_for`, `anyio.fail_after` and
  `anyio.move_on_after`;
- a `timeout=` keyword, which covers `subprocess.run`, `Popen.wait`,
  `Thread.join`, client constructors and the repository's own helpers, and
  the helpers' `timeout_seconds=` and `timeout_s=` spellings.

A budget is accepted without a mark when it is `None` or its expression names
a value the product or the shared backstops own: a name imported from a
`perdura.` module or from `helpers.runtime_budgets`. Any other budget carries
`# product-budget: <reason>` on a line of the call or on the line just above
it, saying why the figure is the product's own promise or the duration under
test. The mark is per call,
so it cannot silently cover a budget added later.

The Dashboard's tests are judged by the same rule in their own language:

- in a unit test (`*.test.ts` and `*.test.tsx` under the Dashboard source,
  and its shared test helpers), a `vi.waitFor` or `vi.waitUntil` whose options
  do not name the shared backstop imported from `@/__tests__/observedUpdate`;
  without options it ends on Vitest's one-second default;
- in a browser flow (`tests/integration/*.mjs`) and the fixture verification
  (`fixtures/verify.mjs`), a Playwright timeout given as a literal figure: a
  `timeout:` option, the bound of `setDefaultTimeout`,
  `setDefaultNavigationTimeout`, `waitForTimeout` and `AbortSignal.timeout`,
  and the delay of `setTimeout`. A figure is a numeric literal or a name the
  file binds to one; `0`, which leaves a Playwright wait unbounded by its own
  figure, is not one. The flows' shared backstop lives in
  `tests/integration/observationBackstop.mjs`.

Either passes with `// product-budget: <reason>` on a line of the call or on
the line just above it.

Usage:
    check_test_wall_clock_budgets.py [--root <repository>] [paths...]

Without paths every judged file is judged; with paths only the judged files
among them are.
"""

from __future__ import annotations

import argparse
import ast
import io
import re
import sys
import tokenize
from dataclasses import dataclass
from pathlib import Path

REPOSITORY_ROOT = Path(__file__).resolve().parents[3]

JUDGED_ROOTS = (
    "packages/perdura/tests/integration",
    "packages/perdura/tests/helpers",
    "apps/perdura-cli/tests/integration",
)

MARK = "# product-budget:"

DASHBOARD_ROOT = "apps/dashboard-web"
# Dashboard unit tests and the helpers they share, judged for `vi.waitFor`.
_UNIT_TEST_SUFFIXES = (".test.ts", ".test.tsx")
_UNIT_HELPER_ROOTS = (
    f"{DASHBOARD_ROOT}/src/__tests__",
    f"{DASHBOARD_ROOT}/tests/support",
)
# Browser flows and the fixture verification, judged for Playwright timeouts.
_FLOW_ROOT = f"{DASHBOARD_ROOT}/tests/integration"
_FLOW_FILES = (f"{DASHBOARD_ROOT}/fixtures/verify.mjs",)
# The shared backstops themselves: each states its figure once, for the rest.
_SHARED_BACKSTOP_FILES = frozenset(
    {
        f"{DASHBOARD_ROOT}/src/__tests__/observedUpdate.ts",
        f"{_FLOW_ROOT}/observationBackstop.mjs",
    }
)
_SHARED_BACKSTOP_MODULE = re.compile(
    r"(?:^|/)(?:observedUpdate|observationBackstop)(?:\.m?[jt]sx?)?$"
)
JS_MARK = "// product-budget:"

# Positional index of the bound for each scope or wait the check knows.
_POSITIONAL_BOUNDS = {
    "asyncio.timeout": 0,
    "asyncio.wait_for": 1,
    "anyio.fail_after": 0,
    "anyio.move_on_after": 0,
}
_KEYWORD_BOUNDS = frozenset({"timeout", "timeout_seconds", "timeout_s"})
_OWNED_MODULE_PREFIXES = ("perdura.", "helpers.runtime_budgets")


@dataclass(frozen=True)
class Finding:
    relative_path: str
    line: int
    call: str


def _owned_names(tree: ast.Module) -> frozenset[str]:
    """Names whose value production or the shared backstops own.

    That is a name imported from such a module, a module-level name assigned
    from one, and a function parameter, which forwards its caller's budget:
    the caller's own call is where that budget is judged.
    """

    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module is not None:
            if f"{node.module}.".startswith(_OWNED_MODULE_PREFIXES):
                names.update(alias.asname or alias.name for alias in node.names)
        elif isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda):
            parameters = node.args
            names.update(
                argument.arg
                for argument in (
                    *parameters.posonlyargs,
                    *parameters.args,
                    *parameters.kwonlyargs,
                    *(a for a in (parameters.vararg, parameters.kwarg) if a),
                )
            )
    assigned = [
        statement
        for statement in tree.body
        if isinstance(statement, ast.Assign | ast.AnnAssign)
        and statement.value is not None
    ]
    grown = True
    while grown:
        grown = False
        for statement in assigned:
            targets = (
                statement.targets
                if isinstance(statement, ast.Assign)
                else [statement.target]
            )
            value = statement.value
            if value is None or not _names_any(value, frozenset(names)):
                continue
            for target in targets:
                if isinstance(target, ast.Name) and target.id not in names:
                    names.add(target.id)
                    grown = True
    return frozenset(names)


def _names_any(expression: ast.expr, names: frozenset[str]) -> bool:
    return any(
        isinstance(node, ast.Name) and node.id in names for node in ast.walk(expression)
    )


def _module_aliases(tree: ast.Module) -> dict[str, str]:
    """Local name to module for `asyncio` and `anyio`, and imported callables."""

    aliases: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name in {"asyncio", "anyio"}:
                    aliases[alias.asname or alias.name] = alias.name
        elif isinstance(node, ast.ImportFrom) and node.module in {"asyncio", "anyio"}:
            for alias in node.names:
                aliases[alias.asname or alias.name] = f"{node.module}.{alias.name}"
    return aliases


def _call_name(node: ast.Call, aliases: dict[str, str]) -> str:
    func = node.func
    if isinstance(func, ast.Name):
        return aliases.get(func.id, func.id)
    if isinstance(func, ast.Attribute):
        if isinstance(func.value, ast.Name) and func.value.id in aliases:
            return f"{aliases[func.value.id]}.{func.attr}"
        return func.attr
    return "<call>"


def _owned(expression: ast.expr, owned: frozenset[str]) -> bool:
    if isinstance(expression, ast.Constant) and expression.value is None:
        return True
    return _names_any(expression, owned)


def _marked_lines(source: str) -> frozenset[int]:
    lines: set[int] = set()
    for token in tokenize.generate_tokens(io.StringIO(source).readline):
        if token.type != tokenize.COMMENT:
            continue
        text = token.string
        if text.startswith(MARK) and text[len(MARK) :].strip():
            lines.add(token.start[0])
    return frozenset(lines)


def findings_for(path: Path, relative_path: str) -> list[Finding]:
    source = path.read_text(encoding="utf-8")
    try:
        tree = ast.parse(source)
    except SyntaxError as error:
        raise SystemExit(
            f"check_test_wall_clock_budgets.py: cannot parse {relative_path}: {error}"
        ) from error
    owned = _owned_names(tree)
    aliases = _module_aliases(tree)
    marked = _marked_lines(source)
    findings: list[Finding] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        name = _call_name(node, aliases)
        bounds: list[ast.expr] = []
        position = _POSITIONAL_BOUNDS.get(name)
        if position is not None and len(node.args) > position:
            bounds.append(node.args[position])
        bounds.extend(
            keyword.value for keyword in node.keywords if keyword.arg in _KEYWORD_BOUNDS
        )
        if not bounds or all(_owned(bound, owned) for bound in bounds):
            continue
        end = node.end_lineno or node.lineno
        if any(line in marked for line in range(node.lineno - 1, end + 1)):
            continue
        findings.append(Finding(relative_path, node.lineno, name))
    return findings


_JS_KEYWORDS_BEFORE_EXPRESSION = frozenset(
    {
        "return",
        "typeof",
        "case",
        "do",
        "else",
        "in",
        "of",
        "new",
        "delete",
        "void",
        "throw",
        "yield",
        "await",
    }
)


def _mask_javascript(source: str) -> tuple[str, dict[int, str]]:
    """The source with every string, template text, regex and comment blanked.

    Blanked characters become spaces and newlines stay, so offsets and lines
    in the result are those of the source. Template substitutions stay code.
    Comments are returned by their starting line.
    """

    out = list(source)
    comments: dict[int, str] = {}
    length = len(source)
    index = 0
    line = 1
    # Each open template literal records the brace depth its `${` started at.
    templates: list[int] = []
    braces = 0
    previous = ""  # last significant code character or keyword

    def blank(start: int, end: int) -> None:
        for position in range(start, end):
            if out[position] != "\n":
                out[position] = " "

    def template_text(start: int) -> int:
        """Blank template text from `start`; stop after a closing backtick or at `${`."""
        nonlocal braces
        position = start
        while position < length:
            character = source[position]
            if character == "\\":
                position += 2
                continue
            if character == "`":
                blank(start, position)
                templates.pop()
                return position + 1
            if character == "$" and source.startswith("${", position):
                blank(start, position)
                braces += 1
                return position + 2
            position += 1
        blank(start, length)
        return length

    while index < length:
        character = source[index]
        if character == "\n":
            line += 1
            index += 1
            continue
        if character.isspace():
            index += 1
            continue
        if source.startswith("//", index):
            end = source.find("\n", index)
            end = length if end == -1 else end
            comments[line] = source[index:end]
            blank(index, end)
            index = end
            continue
        if source.startswith("/*", index):
            end = source.find("*/", index + 2)
            end = length if end == -1 else end + 2
            comments[line] = source[index:end]
            line += source.count("\n", index, end)
            blank(index, end)
            index = end
            continue
        if character in "'\"":
            position = index + 1
            while position < length and source[position] not in (character, "\n"):
                position += 2 if source[position] == "\\" else 1
            blank(index + 1, min(position, length))
            index = position + 1
            previous = "a"
            continue
        if character == "`":
            templates.append(braces)
            end = template_text(index + 1)
            line += source.count("\n", index, end)
            index = end
            previous = "a"
            continue
        if character == "}" and templates and braces == templates[-1] + 1:
            braces -= 1
            end = template_text(index + 1)
            line += source.count("\n", index, end)
            index = end
            previous = "a"
            continue
        if character == "/" and (
            previous == ""
            or previous in "(,=:[!&|?{};+-*%<>~^"
            or previous in _JS_KEYWORDS_BEFORE_EXPRESSION
        ):
            position = index + 1
            in_class = False
            while position < length and source[position] != "\n":
                current = source[position]
                if current == "\\":
                    position += 2
                    continue
                if current == "[":
                    in_class = True
                elif current == "]":
                    in_class = False
                elif current == "/" and not in_class:
                    break
                position += 1
            blank(index + 1, min(position, length))
            index = position + 1
            previous = "a"
            continue
        if character == "{":
            braces += 1
        elif character == "}":
            braces -= 1
        if character.isalpha() or character in "_$":
            end = index
            while end < length and (source[end].isalnum() or source[end] in "_$"):
                end += 1
            word = source[index:end]
            previous = word if word in _JS_KEYWORDS_BEFORE_EXPRESSION else "a"
            index = end
            continue
        previous = "a" if character.isdigit() or character in ")]" else character
        index += 1
    return "".join(out), comments


_OPENERS = {"(": ")", "[": "]", "{": "}"}
_CLOSERS = frozenset(_OPENERS.values())


def _closing(masked: str, opening: int) -> int:
    """Offset of the bracket that closes the one at `opening`."""

    depth = 0
    for position in range(opening, len(masked)):
        character = masked[position]
        if character in _OPENERS:
            depth += 1
        elif character in _CLOSERS:
            depth -= 1
            if depth == 0:
                return position
    return len(masked) - 1


def _arguments(masked: str, opening: int) -> list[str]:
    """The top-level arguments of the call whose parenthesis opens at `opening`."""

    closing = _closing(masked, opening)
    arguments: list[str] = []
    depth = 0
    start = opening + 1
    for position in range(opening + 1, closing):
        character = masked[position]
        if character in _OPENERS:
            depth += 1
        elif character in _CLOSERS:
            depth -= 1
        elif character == "," and depth == 0:
            arguments.append(masked[start:position])
            start = position + 1
    last = masked[start:closing]
    if last.strip():
        arguments.append(last)
    return arguments


def _value_after(masked: str, start: int) -> str:
    """The expression from `start` to the end of its property or argument."""

    depth = 0
    for position in range(start, len(masked)):
        character = masked[position]
        if character in _OPENERS:
            depth += 1
        elif character in _CLOSERS:
            if depth == 0:
                return masked[start:position]
            depth -= 1
        elif character == "," and depth == 0:
            return masked[start:position]
    return masked[start:]


def _enclosing_call(masked: str, offset: int) -> tuple[int, int]:
    """Offsets of the parentheses of the innermost call around `offset`."""

    depth = 0
    for position in range(offset, -1, -1):
        character = masked[position]
        if character in _CLOSERS:
            depth += 1
        elif character in _OPENERS:
            if depth == 0:
                if character == "(":
                    return position, _closing(masked, position)
            else:
                depth -= 1
    return offset, offset


_NUMBER = re.compile(
    r"(?<![\w$.])(?:\d[\d_]*(?:\.[\d_]*)?|\.\d[\d_]*)(?:[eE][+-]?\d+)?n?"
)
# A name, not a property access: `.name` is skipped; `...name` spreads a name.
_IDENTIFIER = re.compile(r"(?<![\w$])(?<![^.]\.)[A-Za-z_$][\w$]*")
_LITERAL_ONLY = re.compile(r"^[\s\d_.eE+\-*/%()n]*$")
_BINDING = re.compile(r"\b(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*=\s*")
_IMPORT = re.compile(r"\bimport\s*(?:type\s+)?\{([^}]*)\}\s*from\s*[\"']([^\"']+)[\"']")
_WAIT_FOR = re.compile(r"\bvi\s*\.\s*(waitFor|waitUntil)\s*\(")
_FIRST_ARGUMENT_BOUNDS = re.compile(
    r"(?:\.\s*(setDefaultTimeout|setDefaultNavigationTimeout|waitForTimeout)"
    r"|\b(AbortSignal\s*\.\s*timeout))\s*\("
)
_SET_TIMEOUT = re.compile(r"(?<![\w$.])setTimeout\s*\(")
_TIMEOUT_OPTION = re.compile(r"(?<![\w$.])timeout\s*:")


def _backstop_names(source: str) -> frozenset[str]:
    names: set[str] = set()
    for imported, module in _IMPORT.findall(source):
        if _SHARED_BACKSTOP_MODULE.search(module):
            for alias in imported.split(","):
                parts = alias.split()
                if parts:
                    names.add(parts[-1])
    return frozenset(names)


def _literal_names(masked: str) -> frozenset[str]:
    """Names the file binds to a figure, which stand for that figure."""

    names: set[str] = set()
    for match in _BINDING.finditer(masked):
        value = _value_after(masked, match.end()).split(";")[0]
        if value.strip() and _LITERAL_ONLY.match(value) and _NUMBER.search(value):
            names.add(match.group(1))
    return frozenset(names)


def _is_figure(expression: str, literal_names: frozenset[str]) -> bool:
    if expression.strip() == "0":
        return False
    if _NUMBER.search(expression):
        return True
    return any(name in literal_names for name in _IDENTIFIER.findall(expression))


def _line_of(masked: str, offset: int) -> int:
    return masked.count("\n", 0, offset) + 1


def _javascript_marked_lines(comments: dict[int, str]) -> frozenset[int]:
    return frozenset(
        line
        for line, text in comments.items()
        if text.startswith(JS_MARK) and text[len(JS_MARK) :].strip()
    )


def javascript_findings_for(
    path: Path, relative_path: str, *, flow: bool
) -> list[Finding]:
    source = path.read_text(encoding="utf-8")
    masked, comments = _mask_javascript(source)
    marked = _javascript_marked_lines(comments)
    backstops = _backstop_names(source)
    candidates: list[
        tuple[int, int, int, str]
    ] = []  # offset, call open, call close, call

    def refused_unless_marked(offset: int, opening: int, name: str) -> None:
        candidates.append((offset, opening, _closing(masked, opening), name))

    for match in _WAIT_FOR.finditer(masked):
        opening = match.end() - 1
        arguments = _arguments(masked, opening)
        options = arguments[1] if len(arguments) > 1 else ""
        if not (set(_IDENTIFIER.findall(options)) & backstops):
            refused_unless_marked(match.start(), opening, f"vi.{match.group(1)}")
    if flow:
        literal_names = _literal_names(masked)
        for match in _FIRST_ARGUMENT_BOUNDS.finditer(masked):
            opening = match.end() - 1
            arguments = _arguments(masked, opening)
            if arguments and _is_figure(arguments[0], literal_names):
                name = match.group(1) or "AbortSignal.timeout"
                refused_unless_marked(match.start(), opening, name)
        for match in _SET_TIMEOUT.finditer(masked):
            opening = match.end() - 1
            arguments = _arguments(masked, opening)
            if len(arguments) > 1 and _is_figure(arguments[1], literal_names):
                refused_unless_marked(match.start(), opening, "setTimeout")
        for match in _TIMEOUT_OPTION.finditer(masked):
            if _is_figure(_value_after(masked, match.end()), literal_names):
                opening, closing = _enclosing_call(masked, match.start())
                candidates.append((match.start(), opening, closing, "timeout:"))
    findings: list[Finding] = []
    for offset, opening, closing, name in sorted(candidates):
        first = min(_line_of(masked, offset), _line_of(masked, opening))
        last = max(_line_of(masked, offset), _line_of(masked, closing))
        if any(line in marked for line in range(first - 1, last + 1)):
            continue
        findings.append(Finding(relative_path, _line_of(masked, offset), name))
    return findings


def _javascript_kind(relative_path: str) -> str | None:
    """`unit` or `flow` for a judged Dashboard test file, else None."""

    if relative_path in _SHARED_BACKSTOP_FILES:
        return None
    if relative_path in _FLOW_FILES or (
        relative_path.startswith(f"{_FLOW_ROOT}/")
        and relative_path.endswith(".mjs")
        and "/fixtures/" not in relative_path[len(_FLOW_ROOT) :]
    ):
        return "flow"
    if relative_path.startswith(f"{DASHBOARD_ROOT}/src/") and relative_path.endswith(
        _UNIT_TEST_SUFFIXES
    ):
        return "unit"
    if relative_path.endswith((".ts", ".tsx")) and any(
        relative_path.startswith(f"{helper}/") for helper in _UNIT_HELPER_ROOTS
    ):
        return "unit"
    return None


def _python_judged(root: Path, path: Path) -> bool:
    return path.suffix == ".py" and any(
        path.is_relative_to((root / directory).resolve()) for directory in JUDGED_ROOTS
    )


def _judged(root: Path, paths: list[str]) -> list[Path]:
    if not paths:
        python = (
            path
            for directory in (root / judged for judged in JUDGED_ROOTS)
            if directory.is_dir()
            for path in directory.rglob("*.py")
            if "__pycache__" not in path.parts
        )
        dashboard = root / DASHBOARD_ROOT
        javascript = (
            path
            for directory in (
                dashboard / "src",
                dashboard / "tests",
                dashboard / "fixtures",
            )
            if directory.is_dir()
            for path in directory.rglob("*")
            if "node_modules" not in path.parts
            and path.is_file()
            and _javascript_kind(path.relative_to(root).as_posix()) is not None
        )
        return sorted({*python, *javascript})
    selected: list[Path] = []
    for text in paths:
        path = (root / text).resolve()
        if not path.is_file() or not path.is_relative_to(root):
            continue
        if _python_judged(root, path) or (
            _javascript_kind(path.relative_to(root).as_posix()) is not None
        ):
            selected.append(path)
    return sorted(set(selected))


def _findings(root: Path, path: Path) -> list[Finding]:
    relative_path = path.relative_to(root).as_posix()
    kind = _javascript_kind(relative_path)
    if kind is None:
        return findings_for(path, relative_path)
    return javascript_findings_for(path, relative_path, flow=kind == "flow")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--root", type=Path, default=REPOSITORY_ROOT)
    parser.add_argument("paths", nargs="*")
    arguments = parser.parse_args(argv)
    root = arguments.root.resolve()
    files = _judged(root, arguments.paths)
    findings = [finding for path in files for finding in _findings(root, path)]
    if not findings:
        print(
            f"[check_test_wall_clock_budgets] OK: {len(files)} file(s), every "
            "budget follows an event, the shared backstop or a marked product "
            "promise."
        )
        return 0
    print(
        f"[check_test_wall_clock_budgets] {len(findings)} fixed wall-clock "
        "budget(s) in tests:",
        file=sys.stderr,
    )
    for finding in findings:
        print(
            f"  {finding.relative_path}:{finding.line}  {finding.call}",
            file=sys.stderr,
        )
    print(
        "\nWait for the event or state the test checks, bounded by "
        "RUNTIME_OBSERVATION_BUDGET_SECONDS from helpers.runtime_budgets, or "
        "pass the product's own constant. A figure that is the product's "
        f"promise or the duration under test carries `{MARK} <reason>` on a "
        "line of the call or the line just above it. A Dashboard unit test "
        "passes untilObserved from @/__tests__/observedUpdate to vi.waitFor; a "
        "browser flow takes FLOW_OBSERVATION_BACKSTOP_MS from "
        "tests/integration/observationBackstop.mjs; either may carry "
        f"`{JS_MARK} <reason>` instead.",
        file=sys.stderr,
    )
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
