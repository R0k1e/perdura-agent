"""Verify documentation links and incremental architecture decisions resolve.

The symbol gate (``.github/ci/checks/check_doc_symbols.py``) guards backticked ``perdura.*``
symbols. This sibling guards the *other* class of documentation lie: a
cross-reference that points at nothing. A knowledge base woven from relative
links rots the moment a page is renamed, a heading reworded, or a cited contract
test moved — and a dead link reads as a live one. This gate rejects, across the
authoritative docs under ``docs/`` (excluding ``plans/``, which name targets that
do not exist yet):

1. A relative Markdown link ``[text](path)`` whose target file/dir does not exist.
2. A link ``[text](path#anchor)`` (or same-file ``[text](#anchor)``) whose anchor
   matches no heading slug in the target file.
3. A backticked repo-relative test path that does not exist on disk. Test paths
   are cited as "see this test for the contract"; the citation must resolve. Two
   families are recognised, because the two stacks locate tests differently: a
   Python test lives under a test root (``packages/perdura/tests/...``,
   ``apps/perdura-cli/tests/...``), so the root names it, while a dashboard test
   sits beside the module it covers, so the file suffix names it
   (``apps/dashboard-web/...`` or ``apps/dashboard-desktop/...`` ending in
   ``.test.ts``, ``.test.tsx``, or ``.test.mjs``, whatever infix the stem
   carries). Python source modules are covered by the symbol gate; dashboard
   source modules are rule 6's, which asks a different question over a narrower
   scope. Other backticked paths (including deliberately historical ones like a
   deleted ``docs/adr/``) are prose, not citations.
4. A bold ``**Current:**`` / ``**Intended:**`` marker — the target-vs-current
   device from the old docs. Docs are WYSIWYG: they state what the code does
   today, and any outstanding target lives in a plan under ``plans/``. An
   inline-code mention (`` `Current:` ``) is not a marker and is allowed.

6. A backticked repo-relative dashboard *source* path — a module or a directory
   under ``apps/dashboard-web`` or ``apps/dashboard-desktop`` — that does not
   exist. A citation carrying a location (``…/panels.ts:209``) must resolve to a
   file, because lines exist inside a file and not inside a directory; a
   citation with no location may resolve to either, since the build and delivery
   pages name whole trees as the thing they describe. A glob is not a citation:
   it names a set of paths rather than one location a reader can open.

   **What rule 6 excludes, and why.** It reads only the documents that state the
   present — ``docs/ARCHITECTURE.md``, ``docs/architecture/`` and the top-level
   pages — and never ``docs/decisions/`` or ``docs/audits/``. Those two record
   what was observed when they were written: a decision explains why a past
   decision was valid, and this repository supersedes an accepted decision
   rather than editing it in place, so requiring its source citations to resolve
   today would force an in-place rewrite of an accepted decision every time the
   frontend moves a file — 103 of the 112 dashboard source citations in ``docs/``
   sit in ``docs/decisions/``, which is the size of that standing tax. Rule 3
   deliberately keeps the wider scope: a cited *test* is a live claim that a
   contract is held there now, which stays true or false regardless of which
   document says it.

A fifth rule reads the decision log and the change packages (``docs/``,
``plans/``, ``specs/``, ``changes/``), which is every place numbering follows a
decision into:

5. A citation naming a decision that carries a number by the name it had as a
   proposal (``ADP-<slug>`` with no extension: a link label, a backticked
   mention). Numbering renames the file, so that spelling survives the rename and
   goes on saying nobody approved a decision that is accepted. The ``.md``
   spelling belongs to the dangling-decision-path rule instead, since it names a
   file that is now absent.

7. Current state cites no history. The history set is the change packages, the
   legacy plan and specification trees and every decision record; the public
   export omits exactly that set. Every other tracked text file -- documents,
   code, comments, tests, schemas, tool text -- is current state, and it may
   not cite a decision (``ADR-NNNN``, a proposal name, a decision path) or a
   history path, because the public tree carries no decision log to resolve it
   against. A listed subject-matter file, whose decision-shaped strings are
   rule inputs or fixtures, is exempt. Supersession is reciprocal for every
   decision in the log.

External links (``http(s)://``, ``mailto:``) are ignored. Resolution is a pure
filesystem + Markdown-heading check; nothing is imported or rendered.

Run with uv:  ``uv run python .github/ci/checks/check_doc_links.py``
Exit 0 = every link, anchor, and test path resolves. Exit 1 = at least one
dangling reference (each reported with file, line, target, and the failed step).
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import re
import subprocess
import sys
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path


def _load_sibling(module_name: str):
    """Load a sibling script module by name without a package import.

    The CI checks directory is not a package, so a bare
    ``import check_doc_symbols`` is not portable across invocation working
    directories. Loading via importlib keeps the doc exclusion rule
    (``plans/``) and the markdown-file walk single-authority in
    ``check_doc_symbols`` instead of duplicating them here.
    """
    path = Path(__file__).resolve().parent / f"{module_name}.py"
    spec = importlib.util.spec_from_file_location(
        f"perdura_scripts_{module_name}", path
    )
    if spec is None or spec.loader is None:
        raise ImportError(f"[check_doc_links] cannot load sibling script: {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


_symbols = _load_sibling("check_doc_symbols")
DOCS_ROOT: Path = _symbols.DOCS_ROOT
REPO_ROOT: Path = _symbols.REPO_ROOT
iter_markdown_files = _symbols.iter_markdown_files
DECISIONS_ROOT = DOCS_ROOT / "decisions"

# Markdown inline link: [text](target). Target stops at the first ) or whitespace.
LINK_RE = re.compile(r"\[[^\]]*\]\(\s*([^)\s]+)\s*\)")
# ATX headings: leading #'s then the heading text (## Foo).
HEADING_RE = re.compile(r"^(?P<hashes>#{1,6})\s+(?P<text>.+?)\s*#*\s*$")
# A location narrows a citation to lines inside the cited file and is not part of
# the path. All three spellings the docs reach for are read: one line (``:54``),
# one range (``:179-216``), and a list of them (``:16-17, 162-178``).
_LOCATION_SUFFIX = r":[1-9][0-9]*(?:-[1-9][0-9]*)?(?:,\s*[1-9][0-9]*(?:-[1-9][0-9]*)?)*"
# Backticked repo-relative test path in either maintained Python test root. The
# root is what makes the path a test path, so everything after it is the file.
_PYTHON_TEST_PATH = r"(?:packages/perdura|apps/perdura-cli)/tests/[^`]+"
# A dashboard test sits beside the module it covers, so there is no test root to
# name it and the suffix carries the whole claim. The stem may hold any infix the
# file chose (``.layout``, ``.demoParity``, ``.native``); only the terminal
# ``.test.<ext>`` is recognised. The path must also be the entire backtick span,
# which is what keeps prose out: a bare filename names no location this gate
# could resolve, and a span holding a sentence is not a citation.
_DASHBOARD_TEST_SUFFIX = r"\.test\.(?:tsx|ts|mjs)"
_DASHBOARD_TEST_PATH = (
    rf"apps/dashboard-(?:web|desktop)/[^`\s]+{_DASHBOARD_TEST_SUFFIX}"
    rf"(?:{_LOCATION_SUFFIX})?"
)
TEST_PATH_RE = re.compile(rf"`({_PYTHON_TEST_PATH}|{_DASHBOARD_TEST_PATH})`")
TEST_PATH_LOCATION_SUFFIX_RE = re.compile(rf"^(?P<path>.+?){_LOCATION_SUFFIX}$")
# Rule 6's spelling. A dashboard source citation is the whole backtick span: the
# app root alone (a whole tree named as the thing a page describes), or a path
# under it, optionally narrowed by a location. `*` is excluded from the path
# characters because a glob names a set rather than one location a reader can
# open, so `apps/dashboard-web/**` completes no alternative here.
_DASHBOARD_SOURCE_PATH = (
    r"apps/dashboard-(?:web|desktop)(?:/[^`\s*]+)?" rf"(?:{_LOCATION_SUFFIX})?"
)
SOURCE_PATH_RE = re.compile(rf"`({_DASHBOARD_SOURCE_PATH})`")
DASHBOARD_TEST_SUFFIX_RE = re.compile(rf"{_DASHBOARD_TEST_SUFFIX}$")
# The documents rule 6 does not read, and the reason, stated once here: both
# record what was true when they were written rather than what is true now.
# A decision is superseded, not rewritten in place; an audit is a measurement
# taken at a date it names.
RECORDED_EVIDENCE_DOC_DIRS = frozenset({"decisions", "audits"})
# Forbidden WYSIWYG markers: the bold `**Current:**` / `**Intended:**` device
# from the old target-vs-current docs. Inline-code mentions (`` `Current:` ``)
# are deliberately NOT matched — a doc may describe the rejected marker in prose.
FORBIDDEN_MARKER_RE = re.compile(r"\*\*(?:Current|Intended):\*\*")
# A proposal carries no number: nothing can cite one, so the number an author
# would pick is a claim on a counter every other worktree reads at the same
# moment. An accepted decision must carry one, because a number is how it is
# cited. Numbers on legacy proposals still parse, so they are still counted.
DECISION_FILENAME_RE = re.compile(
    r"^(?P<kind>ADP|ADR)-(?:(?P<number>[0-9]{4})-)?"
    r"(?P<slug>[a-z0-9]+(?:-[a-z0-9]+)*)\.md$"
)
PROPOSAL_KIND = "ADP"
_PROPOSAL_STATUSES = frozenset({"Proposed", "Rejected"})
_DECISION_STATUSES = frozenset({"Accepted", "Superseded"})
# A proposal a human has accepted keeps its name until a delivery batch mints
# its number, so this is the one state that spans both vocabularies. Delivery
# reads it from here to decide which proposals a batch numbers.
PROPOSAL_AWAITING_A_NUMBER = "Accepted"
# The one definition of "in force" this repository has: a numbered decision
# is citable once Accepted or Superseded, and an unnumbered proposal is
# citable once a human has moved it to PROPOSAL_AWAITING_A_NUMBER -- which is
# itself the literal string "Accepted", already a member of _DECISION_STATUSES.
# check_change_traceability.py's decision-citation gate reuses this name
# rather than re-deriving the same set from the two private ones above.
IN_FORCE_DECISION_STATUSES = _DECISION_STATUSES
DECISION_STATUS_RE = re.compile(
    r"^Status:\s*(?P<status>Proposed|Rejected|Accepted|Superseded)\s*$",
    re.MULTILINE,
)
ADR_REFERENCE_RE = re.compile(r"\bADR-(?P<number>[0-9]{4})\b")
# A hyphen counts only before a number: "ADP-0115" cites a proposal, while
# "docs/decisions/ADP-" names where proposals live, which code that recognises
# the plan stage has to be able to say.
# Only a numbered ``ADP-NNNN`` spelling claims a decision identity. ``ADP:``
# and ``ADP `` are also used for adversarial design probes; they name no
# architecture decision. Unnumbered proposal names are governed separately by
# ``PROPOSAL_NAME_RE`` below.
INLINE_ADP_RE = re.compile(r"\bADP(?P<marker>-(?=[0-9]))")
DECISION_PATH_RE = re.compile(r"docs/decisions/(?P<name>AD[PR]-[0-9A-Za-z._-]+\.md)")
# A proposal named without the extension: a Markdown link label, a backticked
# mention. Numbering renames the file and rewrites the name it is stored under,
# so this spelling is the one nothing follows. The `.md` spelling is excluded on
# purpose -- it names a file, and a named file that is gone is DECISION_PATH_RE's
# rule; matching it here would put two reasons on one line. The slug is matched
# whole so `ADP-a-delivery` never claims `ADP-a-delivery-proves-more`.
PROPOSAL_NAME_RE = re.compile(
    r"\bADP-(?P<slug>[a-z0-9]+(?:-[a-z0-9]+)*)(?!\.md)(?![0-9A-Za-z-])"
)
# A proposal named inside a Supersedes:/Superseded by: field, where both the
# bare slug and the filename spelling name the same decision. PROPOSAL_NAME_RE
# excludes the `.md` spelling because a named file that is gone is a different
# rule; a supersession edge is about identity, so it reads both.
PROPOSAL_EDGE_RE = re.compile(
    r"\bADP-(?P<slug>[a-z0-9]+(?:-[a-z0-9]+)*)(?:\.md)?(?![0-9A-Za-z-])"
)
# Any proposal named in current state, whole or broken across a line: the slug
# need not be complete, because a citation wrapped at a hyphen still points at
# the log. `ADP-<slug>` and a bare `docs/decisions/ADP-` prefix name no
# proposal and do not match.
PROPOSAL_MENTION_RE = re.compile(r"\bADP-[a-z0-9][a-z0-9-]*(?:\.md)?")
# Fenced code blocks: excluded from link/heading scanning so code samples that
# contain [..](..) or leading #'s are not mistaken for links or headings.
FENCE_RE = re.compile(r"```.*?```", re.DOTALL)
# A decision's Supersedes:/Superseded by: value is not always a single line:
# both fields are also written as one prose bullet per named decision,
# starting either right on the next line or after one blank line, each
# bullet optionally wrapping onto further indented continuation
# lines. A plain `.*$` here sees only the label's own line and misses every
# bullet after the first. The bullet run is matched explicitly -- stopping at
# the first line that is not itself a bullet or an indented continuation --
# rather than scanning ahead to the next header field or heading: this
# repository's header carries many other free-form `Label:` fields (`Plan:`,
# `Related decisions:`, ...) that can themselves name an unrelated ADR, and a
# lookahead bounded only by "the next heading" would fold those into this
# field's value.
_SUPERSEDES_VALUE = r"[^\n]*(?:\n\n?(?:-[ \t][^\n]*(?:\n[ \t]+\S[^\n]*)*\n?)+)?"
SUPERSEDES_LINE_RE = re.compile(
    rf"^Supersedes:[ \t]*(?P<value>{_SUPERSEDES_VALUE})", re.MULTILINE
)
SUPERSEDED_BY_LINE_RE = re.compile(
    rf"^Superseded by:[ \t]*(?P<value>{_SUPERSEDES_VALUE})", re.MULTILINE
)

_EXTERNAL_PREFIXES = ("http://", "https://", "mailto:", "tel:")
# The history set, defined once. Change packages and the legacy plan and
# specification trees record how the repository got here, and so does every
# decision record: a file directly under docs/decisions/ whose name is a
# decision filename. The decision README is not a record; it states the
# lifecycle and is current state. The public export omits exactly this set.
HISTORY_DIRECTORIES = ("changes", "plans", "specs")
DECISIONS_DIRECTORY = "docs/decisions"
# How the export receipt names the decision records it omits.
DECISION_RECORD_GLOB = "AD[PR]-*.md"
# A history path named by current state: a change package or a path inside
# one, or a legacy plan or specification file. A placeholder such as
# `changes/<change>/` names no path, so the segment after the directory must
# start with a path character. The change-package alternative consumes the
# rest of the path so that its `specs/` or `plans/` segment is not reported a
# second time.
HISTORY_PATH_RE = re.compile(
    r"(?<![\w-])(?:"
    r"changes/[a-z0-9][\w.-]*(?:/[^\s`'\")\]>]*)?"
    r"|plans/[\w.-][\w./-]*\.md\b"
    r"|specs/[\w.-][\w./-]*\.(?:ya?ml|toml)\b"
    r")"
)
# Specifications cite decisions the way plans do -- by path, including the path
# of a proposal that has not been accepted yet. So they are held to the one rule
# a path can break on its own (the file it names must exist).
_DECISION_PATH_REFERENCE_ROOTS = (REPO_ROOT / "specs", REPO_ROOT / "changes")
# Everywhere a numbered decision can be named. Numbering follows a decision into
# plans, specifications, the docs and the decisions citing each other, so the
# rule that a numbered decision is not cited as a proposal has to read the same
# set -- a narrower one leaves a spelling the rewrite misses and nothing checks.
_PROPOSAL_NAME_ROOTS = (
    DOCS_ROOT,
    REPO_ROOT / "plans",
    REPO_ROOT / "specs",
    REPO_ROOT / "changes",
)
_PROPOSAL_NAME_SUFFIXES = frozenset({".md", ".toml", ".yaml", ".yml"})
# Files whose decision-shaped and history-shaped strings are subject matter
# rather than citation: this checker's own patterns, the tests that feed it and
# the delivery tooling constructed decision trees and change packages, and the
# privacy check and the export, whose path lists are rule inputs. A path built
# to describe a proposal is not a citation of one.
SUBJECT_MATTER_PATHS = frozenset(
    {
        ".github/ci/checks/check_doc_links.py",
        ".github/ci/checks/check_publish_facing_identity.py",
        "tools/perdura_development/scripts/prepare_perdura_migration.py",
        # A generated scanner record keyed by path; the export drops the
        # results of every path it omits.
        ".secrets.baseline",
    }
)
# The statuses whose supersession claims are binding on the decisions they name.
_IN_FORCE_DECISION_STATUSES = frozenset({"Accepted", "Superseded"})


@dataclass(frozen=True)
class LinkFailure:
    file: Path
    line: int
    target: str
    reason: str


@dataclass(frozen=True)
class DecisionQueryRecord:
    identity: str
    status: str
    title: str
    path: str
    supersedes: tuple[str, ...]
    superseded_by: tuple[str, ...]


def slugify(heading_text: str) -> str:
    """GitHub-style heading anchor slug.

    Lowercase; drop backticks and any character that is not a word char, space,
    or hyphen; collapse whitespace runs to single hyphens. ``## `done_when` and
    `wake_when` `` -> ``done_when-and-wake_when``.
    """
    lowered = heading_text.strip().lower()
    without_backticks = lowered.replace("`", "")
    kept = re.sub(r"[^\w\s-]", "", without_backticks)
    # Each whitespace char becomes one hyphen (GitHub does not collapse runs, so
    # "A — B" -> "a--b" once the em-dash is stripped). Matching that keeps our
    # anchors valid in real Markdown renderers, not just against this gate.
    return re.sub(r"\s", "-", kept.strip())


def _strip_fences(text: str) -> str:
    return FENCE_RE.sub(lambda m: "\n" * m.group(0).count("\n"), text)


def collect_heading_slugs(markdown_text: str) -> set[str]:
    """Every heading in the document, as anchor slugs (fenced blocks excluded)."""
    body = _strip_fences(markdown_text)
    slugs: set[str] = set()
    for raw_line in body.splitlines():
        match = HEADING_RE.match(raw_line)
        if match is None:
            continue
        slugs.add(slugify(match.group("text")))
    return slugs


def _line_of_index(text: str, index: int) -> int:
    return text.count("\n", 0, index) + 1


def extract_relative_links(markdown_text: str) -> list[tuple[int, str]]:
    """Relative link targets (line, target), skipping external and fenced ones."""
    body = _strip_fences(markdown_text)
    found: list[tuple[int, str]] = []
    for match in LINK_RE.finditer(body):
        target = match.group(1)
        if target.startswith(_EXTERNAL_PREFIXES):
            continue
        found.append((_line_of_index(body, match.start()), target))
    return found


def extract_test_path_refs(markdown_text: str) -> list[tuple[int, str]]:
    """Backticked test-path citations as (line, path), both stacks' spellings."""
    found: list[tuple[int, str]] = []
    for match in TEST_PATH_RE.finditer(markdown_text):
        found.append((_line_of_index(markdown_text, match.start()), match.group(1)))
    return found


def extract_dashboard_source_refs(markdown_text: str) -> list[tuple[int, str]]:
    """Backticked dashboard source citations as (line, path).

    Test paths are rule 3's and are skipped here, so one dead citation is
    reported once, with the reason that fits the claim it makes.
    """
    found: list[tuple[int, str]] = []
    for match in SOURCE_PATH_RE.finditer(markdown_text):
        citation = match.group(1)
        if DASHBOARD_TEST_SUFFIX_RE.search(_without_location(citation)):
            continue
        found.append((_line_of_index(markdown_text, match.start()), citation))
    return found


def states_the_present(markdown_file: Path, repo_root: Path) -> bool:
    """Whether the document asserts what is true now (see rule 6's scope)."""
    try:
        relative = markdown_file.relative_to(repo_root / "docs")
    except ValueError:
        return True
    return not (
        len(relative.parts) > 1 and relative.parts[0] in RECORDED_EVIDENCE_DOC_DIRS
    )


def extract_forbidden_markers(markdown_text: str) -> list[tuple[int, str]]:
    """Bold ``**Current:**`` / ``**Intended:**`` markers as (line, marker)."""
    found: list[tuple[int, str]] = []
    for match in FORBIDDEN_MARKER_RE.finditer(markdown_text):
        found.append((_line_of_index(markdown_text, match.start()), match.group(0)))
    return found


def split_target(target: str) -> tuple[str, str | None]:
    """Split ``path#anchor`` into (path, anchor); ``#anchor`` -> ("", anchor)."""
    if "#" not in target:
        return target, None
    path_part, _, anchor_part = target.partition("#")
    return path_part, anchor_part


def check_link(target: str, source_file: Path) -> str | None:
    """Return a failure reason, or None when the link resolves.

    ``source_file`` is the document containing the link; relative paths resolve
    against its parent directory, matching how any Markdown renderer reads them.
    """
    path_part, anchor = split_target(target)

    if path_part == "":
        # Same-file anchor: validate against this document's own headings.
        if anchor == "":
            return "empty link target"
        own_slugs = collect_heading_slugs(source_file.read_text(encoding="utf-8"))
        if anchor not in own_slugs:
            return f"no heading in this file matches anchor '#{anchor}'"
        return None

    resolved = (source_file.parent / path_part).resolve()
    if not resolved.exists():
        return f"link target does not exist: {path_part}"

    if anchor is None or anchor == "":
        return None

    if resolved.is_dir():
        return f"anchor '#{anchor}' points at a directory, not a file: {path_part}"

    target_slugs = collect_heading_slugs(resolved.read_text(encoding="utf-8"))
    if anchor not in target_slugs:
        return f"no heading in {path_part} matches anchor '#{anchor}'"
    return None


def check_test_path(path: str, repo_root: Path) -> str | None:
    """Return a failure reason, or None when the cited test path exists.

    Documentation may cite a precise source location as ``path/to/test.py:54`` or
    as a range list (``path/to/test.tsx:16-17, 162-178``). The location narrows
    the citation but is not part of the filesystem path.
    """
    if (repo_root / _without_location(path)).exists():
        return None
    return f"cited test path does not exist: {path}"


def _without_location(path: str) -> str:
    """The filesystem path a citation names, with any location suffix removed."""
    location_match = TEST_PATH_LOCATION_SUFFIX_RE.fullmatch(path)
    return location_match.group("path") if location_match is not None else path


def check_dashboard_source_path(path: str, repo_root: Path) -> str | None:
    """Return a failure reason, or None when the cited source path resolves.

    A located citation must name a file: a range of lines is a place inside one
    file, so a directory carrying one is a citation nobody can follow.
    """
    filesystem_path = _without_location(path)
    resolved = repo_root / filesystem_path
    if not resolved.exists():
        return f"cited dashboard source path does not exist: {path}"
    if filesystem_path != path and not resolved.is_file():
        return f"cited location names lines inside a directory: {path}"
    return None


def check_markdown_file(path: Path, repo_root: Path) -> list[LinkFailure]:
    text = path.read_text(encoding="utf-8")
    failures: list[LinkFailure] = []
    for line, target in extract_relative_links(text):
        reason = check_link(target, path)
        if reason is not None:
            failures.append(
                LinkFailure(file=path, line=line, target=target, reason=reason)
            )
    for line, test_path in extract_test_path_refs(text):
        reason = check_test_path(test_path, repo_root)
        if reason is not None:
            failures.append(
                LinkFailure(file=path, line=line, target=test_path, reason=reason)
            )
    if states_the_present(path, repo_root):
        for line, source_path in extract_dashboard_source_refs(text):
            reason = check_dashboard_source_path(source_path, repo_root)
            if reason is not None:
                failures.append(
                    LinkFailure(file=path, line=line, target=source_path, reason=reason)
                )
    for line, marker in extract_forbidden_markers(text):
        failures.append(
            LinkFailure(
                file=path,
                line=line,
                target=marker,
                reason="forbidden Current/Intended marker (docs are WYSIWYG; "
                "move target-state text to a plan under plans/)",
            )
        )
    return failures


def _decision_status(path: Path) -> str | None:
    match = DECISION_STATUS_RE.search(path.read_text(encoding="utf-8"))
    if match is None:
        return None
    return match.group("status")


def _decision_files(decisions_root: Path) -> tuple[Path, ...]:
    if not decisions_root.is_dir():
        return ()
    return tuple(
        sorted(path for path in decisions_root.glob("*.md") if path.name != "README.md")
    )


def _allowed_statuses(kind: str, number: str | None) -> frozenset[str]:
    if kind != PROPOSAL_KIND:
        return _DECISION_STATUSES
    if number is None:
        return _PROPOSAL_STATUSES | {PROPOSAL_AWAITING_A_NUMBER}
    return _PROPOSAL_STATUSES


def check_decision_records(decisions_root: Path) -> list[LinkFailure]:
    failures: list[LinkFailure] = []
    records_by_number: dict[str, list[tuple[str, Path]]] = {}

    for path in _decision_files(decisions_root):
        filename_match = DECISION_FILENAME_RE.fullmatch(path.name)
        if filename_match is None:
            failures.append(
                LinkFailure(
                    file=path,
                    line=1,
                    target=path.name,
                    reason=(
                        "decision filename must match ADP-slug.md or ADR-NNNN-slug.md"
                    ),
                )
            )
            continue

        kind = filename_match.group("kind")
        number = filename_match.group("number")
        if kind != PROPOSAL_KIND and number is None:
            failures.append(
                LinkFailure(
                    file=path,
                    line=1,
                    target=path.name,
                    reason=(
                        "an accepted decision is cited by its number, so it must "
                        "carry one: ADR-NNNN-slug.md. A proposal is the record "
                        "that has no number yet"
                    ),
                )
            )
            continue

        status = _decision_status(path)
        allowed_statuses = _allowed_statuses(kind, number)
        if status not in allowed_statuses:
            failures.append(
                LinkFailure(
                    file=path,
                    line=1,
                    target=path.name,
                    reason=(
                        f"{kind} decision has status {status!r}; "
                        f"expected one of {sorted(allowed_statuses)!r}"
                    ),
                )
            )
        if number is None:
            continue
        records_by_number.setdefault(number, []).append((kind, path))

    for number, records in sorted(records_by_number.items()):
        if len(records) == 1:
            continue
        holder_paths = sorted(path for _kind, path in records)
        holders = ", ".join(path.name for path in holder_paths)
        failures.append(
            LinkFailure(
                file=holder_paths[0],
                line=1,
                target=number,
                reason=(
                    f"decision number {number} is held by {len(records)} "
                    f"decisions, expected 1: {holders}. A number is the whole "
                    f"identity of a decision, so a citation of "
                    f"{number} resolves to none of them; keep the earliest "
                    f"holder and renumber the rest"
                ),
            )
        )
    return failures


def _names_a_retired_target(record: object, target_identity: str) -> bool:
    """Whether a decision marks one named supersession target as retired.

    The marker sits beside the identity in the header field, as
    `Supersedes: ADP-some-slug (retired)`, so the claim is stated where the
    edge is stated rather than inferred from prose elsewhere in the file.
    """
    path = getattr(record, "path", None)
    if path is None:
        return False
    text = (REPO_ROOT / str(path)).read_text(encoding="utf-8")
    match = SUPERSEDES_LINE_RE.search(text)
    if match is None:
        return False
    value = " ".join(match.group("value").split())
    slug = target_identity.removeprefix("ADP-").removeprefix("ADR-")
    index = value.find(slug)
    if index < 0:
        return False
    return "(retired)" in value[index : index + len(slug) + 40]


def _decision_edges(text: str, pattern: re.Pattern[str]) -> tuple[str, ...]:
    """Every decision identity named in one Supersedes:/Superseded by: field.

    An unnumbered proposal supersedes and is superseded exactly as a numbered
    decision is, and it is named by its slug because it has no number yet, so
    both spellings are collected here. Reading only the numbered spelling made
    every proposal-to-proposal edge invisible to the reciprocity check.
    """
    match = pattern.search(text)
    if match is None:
        return ()
    value = match.group("value")
    numbered = (f"ADR-{number}" for number in ADR_REFERENCE_RE.findall(value))
    proposals = (
        f"ADP-{proposal.group('slug')}" for proposal in PROPOSAL_EDGE_RE.finditer(value)
    )
    return tuple(dict.fromkeys((*numbered, *proposals)))


def decision_query_records(decisions_root: Path) -> tuple[DecisionQueryRecord, ...]:
    records: list[DecisionQueryRecord] = []
    for path in _decision_files(decisions_root):
        filename = DECISION_FILENAME_RE.fullmatch(path.name)
        if filename is None:
            continue
        text = path.read_text(encoding="utf-8")
        title = next(
            (
                line.removeprefix("# ").strip()
                for line in text.splitlines()
                if line.startswith("# ")
            ),
            path.stem,
        )
        number = filename.group("number")
        identity = f"ADR-{number}" if number is not None else path.stem
        try:
            relative_path = str(path.relative_to(REPO_ROOT))
        except ValueError:
            relative_path = str(path.relative_to(decisions_root))
        records.append(
            DecisionQueryRecord(
                identity=identity,
                status=_decision_status(path) or "Unknown",
                title=title,
                path=relative_path,
                supersedes=_decision_edges(text, SUPERSEDES_LINE_RE),
                superseded_by=_decision_edges(text, SUPERSEDED_BY_LINE_RE),
            )
        )
    return tuple(sorted(records, key=lambda record: record.path))


def query_decisions(
    records: tuple[DecisionQueryRecord, ...], topic: str, status: str | None
) -> tuple[DecisionQueryRecord, ...]:
    normalized_topic = topic.casefold()
    return tuple(
        record
        for record in records
        if (status is None or record.status == status)
        and normalized_topic
        in " ".join((record.identity, record.title, record.path)).casefold()
    )


def render_decision_query(
    records: tuple[DecisionQueryRecord, ...], output_format: str
) -> str:
    if output_format == "json":
        return json.dumps(
            [record.__dict__ for record in records], sort_keys=True, indent=2
        )
    header = "| Decision | Status | Title | Supersedes | Superseded by | Path |"
    separator = "| --- | --- | --- | --- | --- | --- |"
    rows = [header, separator]
    rows.extend(
        "| "
        + " | ".join(
            (
                record.identity,
                record.status,
                record.title.replace("|", "\\|"),
                ", ".join(record.supersedes) or "—",
                ", ".join(record.superseded_by) or "—",
                record.path,
            )
        )
        + " |"
        for record in records
    )
    return "\n".join(rows)


def check_reciprocal_decision_edges(
    records: tuple[DecisionQueryRecord, ...],
    decisions_root: Path,
) -> list[LinkFailure]:
    by_identity = {record.identity: record for record in records}
    failures: list[LinkFailure] = []
    for record in records:
        # A supersession is in force only once the decision making it is.
        # A proposal states what it *would* supersede; demanding the target
        # answer a claim nobody has accepted would make every open proposal
        # rewrite the decision it hopes to replace.
        if record.status not in _IN_FORCE_DECISION_STATUSES:
            continue
        # Every decision states its supersession on both sides: a one-sided
        # edge leaves the superseded file reading "Superseded by: None" while
        # a live decision replaces it.
        for target_identity in record.supersedes:
            target = by_identity.get(target_identity)
            if target is not None and record.identity in target.superseded_by:
                continue
            # A retired proposal cannot answer. Deleting a superseded ADP once
            # its content is carried forward is an established practice, and
            # the file is deliberately not kept as an empty placeholder, so
            # demanding a reciprocal line from it would make retirement
            # permanently ungateable. The marker is required rather than
            # inferred from the target's absence: a misspelled slug is also
            # absent, and that is exactly what this check exists to catch.
            if target is None and _names_a_retired_target(record, target_identity):
                continue
            failures.append(
                LinkFailure(
                    file=decisions_root / Path(record.path).name,
                    line=1,
                    target=target_identity,
                    reason=(
                        f"{record.identity} supersedes {target_identity}, but the "
                        "target does not reciprocally name it in Superseded by"
                    ),
                )
            )
        for successor_identity in record.superseded_by:
            successor = by_identity.get(successor_identity)
            if successor is not None and record.identity in successor.supersedes:
                continue
            failures.append(
                LinkFailure(
                    file=decisions_root / Path(record.path).name,
                    line=1,
                    target=successor_identity,
                    reason=(
                        f"{record.identity} names {successor_identity} as its "
                        "successor, but the successor does not reciprocally supersede it"
                    ),
                )
            )
    return failures


def is_history_path(relative_path: str) -> bool:
    """Whether a repository-relative POSIX path belongs to the history set."""
    parts = relative_path.split("/")
    if parts[0] in HISTORY_DIRECTORIES:
        return True
    directory, _, name = relative_path.rpartition("/")
    return (
        directory == DECISIONS_DIRECTORY
        and DECISION_FILENAME_RE.fullmatch(name) is not None
    )


# What each citation pattern names, in the order overlapping matches are kept:
# a decision path also contains a decision identity, and is reported once.
_CURRENT_STATE_CITATIONS = (
    (DECISION_PATH_RE, "cites a decision record by path"),
    (HISTORY_PATH_RE, "cites a history path"),
    (ADR_REFERENCE_RE, "cites a numbered decision"),
    (PROPOSAL_MENTION_RE, "cites a decision proposal"),
)
_CURRENT_STATE_CAUSE = (
    "current state cites no decision or history path: state the rule and its "
    "reason here, because the public tree carries no decision log"
)


def current_state_citations(path: Path, text: str) -> list[LinkFailure]:
    """Every decision or history citation in one current-state text."""
    kept: list[tuple[int, int, str, str]] = []
    for pattern, kind in _CURRENT_STATE_CITATIONS:
        for match in pattern.finditer(text):
            start, end = match.span()
            if any(
                start < kept_end and kept_start < end
                for kept_start, kept_end, _, _ in kept
            ):
                continue
            kept.append((start, end, match.group(0), kind))
    return [
        LinkFailure(
            file=path,
            line=_line_of_index(text, start),
            target=target,
            reason=f"{kind}; {_CURRENT_STATE_CAUSE}",
        )
        for start, _end, target, kind in sorted(kept)
    ]


def tracked_current_state_files(repo_root: Path) -> tuple[Path, ...]:
    """Tracked regular text files outside the history set and the subject matter.

    A symbolic link is read through its target, which is tracked in its own
    right, and a file that is not UTF-8 text names no citation.
    """
    listed = subprocess.run(
        ("git", "-C", str(repo_root), "ls-files", "-z", "--cached"),
        check=True,
        capture_output=True,
    ).stdout.decode("utf-8")
    files: list[Path] = []
    for relative_path in sorted(filter(None, listed.split("\0"))):
        if is_history_path(relative_path) or relative_path in SUBJECT_MATTER_PATHS:
            continue
        path = repo_root / relative_path
        if path.is_symlink() or not path.is_file():
            continue
        files.append(path)
    return tuple(files)


def check_current_state_citations(paths: tuple[Path, ...]) -> list[LinkFailure]:
    failures: list[LinkFailure] = []
    for path in paths:
        content = path.read_bytes()
        if b"\0" in content:
            continue
        try:
            text = content.decode("utf-8")
        except UnicodeDecodeError:
            continue
        failures.extend(current_state_citations(path, text))
    return failures


def _dangling_decision_paths(
    path: Path,
    text: str,
    decisions_root: Path,
) -> Iterator[LinkFailure]:
    """Report decision paths naming a file that is not there.

    A citation by number survives a rename; a citation by path does not, and the
    number check cannot see it -- a renamed decision leaves its old number held
    by whichever decision kept it, so the number still resolves while the path
    names a file that is gone.
    """
    for match in DECISION_PATH_RE.finditer(text):
        name = match.group("name")
        if (decisions_root / name).is_file():
            continue
        yield LinkFailure(
            file=path,
            line=_line_of_index(text, match.start()),
            target=match.group(0),
            reason=(
                f"no decision file named {name} exists under docs/decisions; "
                "a renamed decision keeps its number resolvable but not its path"
            ),
        )


def check_decision_path_references(
    paths: tuple[Path, ...],
    decisions_root: Path,
) -> list[LinkFailure]:
    """Verify that every decision path a specification names still exists."""
    failures: list[LinkFailure] = []
    for path in paths:
        text = path.read_text(encoding="utf-8")
        failures.extend(_dangling_decision_paths(path, text, decisions_root))
    return failures


def numbered_decisions_by_slug(decisions_root: Path) -> dict[str, tuple[str, ...]]:
    """Every numbered decision file name, keyed by the slug a proposal shares.

    Numbering renames `ADP-<slug>.md` to `ADR-NNNN-<slug>.md`, so the slug is
    the identity a proposal name keeps. A slug can be held more than once; the
    caller decides what that means for it.
    """
    numbered: dict[str, list[str]] = {}
    for path in _decision_files(decisions_root):
        filename_match = DECISION_FILENAME_RE.fullmatch(path.name)
        if filename_match is None or filename_match.group("kind") == PROPOSAL_KIND:
            continue
        if filename_match.group("number") is None:
            continue
        numbered.setdefault(filename_match.group("slug"), []).append(path.name)
    return {slug: tuple(names) for slug, names in numbered.items()}


def check_numbered_decisions_are_cited_by_number(
    paths: tuple[Path, ...],
    decisions_root: Path,
) -> list[LinkFailure]:
    """Reject a citation that names a numbered decision as a proposal.

    A number is the whole identity of an accepted decision, and the name a
    proposal carried before it had one says the opposite: that nobody has
    approved this yet. The two spellings differ only by an extension, so the
    rename that carries a decision to its number moves the file and leaves every
    label naming it behind.
    """
    numbered = numbered_decisions_by_slug(decisions_root)
    failures: list[LinkFailure] = []
    for path in paths:
        text = path.read_text(encoding="utf-8")
        for match in PROPOSAL_NAME_RE.finditer(text):
            holders = numbered.get(match.group("slug"))
            if holders is None:
                continue
            decision = " or ".join(holders)
            failures.append(
                LinkFailure(
                    file=path,
                    line=_line_of_index(text, match.start()),
                    target=match.group(0),
                    reason=(
                        f"{decision} carries a number and is cited by it; naming "
                        "it as a proposal says nobody has approved it"
                    ),
                )
            )
    return failures


def iter_proposal_citation_files() -> tuple[Path, ...]:
    files: list[Path] = []
    for root in _PROPOSAL_NAME_ROOTS:
        if not root.is_dir():
            continue
        files.extend(
            path
            for path in root.rglob("*")
            if path.is_file() and path.suffix in _PROPOSAL_NAME_SUFFIXES
        )
    return tuple(sorted(set(files)))


def iter_decision_path_reference_files() -> tuple[Path, ...]:
    files: list[Path] = []
    for root in _DECISION_PATH_REFERENCE_ROOTS:
        files.extend(path for path in root.rglob("*.yaml") if path.is_file())
    return tuple(sorted(files))


def _check() -> int:
    md_files = iter_markdown_files(DOCS_ROOT)
    failures: list[LinkFailure] = []
    for md_file in md_files:
        failures.extend(check_markdown_file(md_file, REPO_ROOT))
    failures.extend(check_decision_records(DECISIONS_ROOT))
    failures.extend(
        check_reciprocal_decision_edges(
            decision_query_records(DECISIONS_ROOT), DECISIONS_ROOT
        )
    )
    failures.extend(
        check_current_state_citations(tracked_current_state_files(REPO_ROOT))
    )
    failures.extend(
        check_decision_path_references(
            iter_decision_path_reference_files(),
            DECISIONS_ROOT,
        )
    )
    failures.extend(
        check_numbered_decisions_are_cited_by_number(
            iter_proposal_citation_files(),
            DECISIONS_ROOT,
        )
    )

    if failures:
        print(
            f"[check_doc_links] {len(failures)} dangling reference(s) across "
            f"{len(md_files)} doc file(s):\n"
        )
        for failure in failures:
            location = failure.file.relative_to(REPO_ROOT)
            print(
                f"  {location}:{failure.line}: '{failure.target}' -> {failure.reason}"
            )
        return 1

    print(
        f"[check_doc_links] OK: links, anchors, and test paths across "
        f"{len(md_files)} doc file(s) all resolve."
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers(dest="command")
    query_parser = subparsers.add_parser("query")
    query_parser.add_argument("--topic", required=True)
    query_parser.add_argument("--status")
    query_parser.add_argument(
        "--format", choices=("markdown", "json"), default="markdown"
    )
    arguments = parser.parse_args(argv)
    if arguments.command != "query":
        return _check()
    records = query_decisions(
        decision_query_records(DECISIONS_ROOT), arguments.topic, arguments.status
    )
    print(render_decision_query(records, arguments.format))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
