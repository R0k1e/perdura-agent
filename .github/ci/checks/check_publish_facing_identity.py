from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import sys
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from typing import Annotated

    from tools.perdura_development.scripts.validation.local_launch_contract import (
        LaunchEffect,
        local_launch_effect,
    )

from check_doc_links import is_history_path
from pydantic import BaseModel, ConfigDict

REPO_ROOT = Path(__file__).resolve().parents[3]

# The public-tree privacy rules. This module is their one definition; the
# quality gate runs them over tracked files.
HOME_PATH_PATTERN = re.compile(
    r"/Users/(?P<posix>[A-Za-z0-9_-](?:[A-Za-z0-9._-]*[A-Za-z0-9_-])?)"
    r"|[A-Za-z]:\\{1,2}Users\\{1,2}"
    r"(?P<windows>[A-Za-z0-9_-](?:[A-Za-z0-9._-]*[A-Za-z0-9_-])?)"
)
# Placeholder home names used by tests and documentation, not a developer's.
# An angle-bracket placeholder such as `/Users/<name>` never matches the
# pattern above.
PLACEHOLDER_HOME_NAMES = frozenset({"Shared", "someone"})
EMAIL_PATTERN = re.compile(
    r"(?<![A-Za-z0-9_./-])[A-Za-z0-9][A-Za-z0-9.!#$%&'*+=?^_`{|}~-]*@"
    r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*"
    r"\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,60}[A-Za-z0-9])"
)
NOREPLY_SUFFIX = "@users.noreply.github.com"
PUBLIC_ADDRESS_EXCEPTIONS = frozenset({"git@github.com"})
RESERVED_DOMAIN_SUFFIXES = (
    "@example.com",
    ".example.com",
    ".invalid",
    ".test",
    ".example",
)
# `role@me.mailbox` and `input@me.run` name a member of the Agent's `me`
# object; they are product references, not addresses. `me.com` is a real
# mail domain and stays an address.
PRODUCT_REFERENCE_PATTERN = re.compile(
    r"^[A-Za-z_][A-Za-z0-9_]*@me\.[A-Za-z_][A-Za-z0-9_]*$"
)
REAL_ME_DOMAIN = "me.com"
HOME_PATH_CAUSE = "developer home path is present"
EMAIL_CAUSE = "personal email address is present"
EVERY_PRIVACY_CAUSE = frozenset({HOME_PATH_CAUSE, EMAIL_CAUSE})
# The pin record of vendored upstream content, read from the content's own
# directory. Its contract is stated on the installation and release
# architecture page.
PIN_RECORD_NAME = "source.json"
SHA256_PATTERN = re.compile(r"^[0-9a-f]{64}$")
JSON_TOKEN_PATTERN = re.compile(
    r'"(?:[^"\\]|\\.)*"|[{}\[\]:,]|[^\s"{}\[\]:,]+', flags=re.DOTALL
)


class PublishIdentityViolation(BaseModel):
    model_config = ConfigDict(frozen=True)

    path: str
    line: int
    matched_value: str
    cause: str
    context: str
    expected: str

    def render(self) -> str:
        return (
            f"location={self.path}:{self.line} cause={self.cause} "
            f"matched={self.matched_value!r} context={self.context!r} "
            f"expected={self.expected}"
        )


def _is_history(relative_path: Path) -> bool:
    """A historical record, which keeps the names it was written with."""
    return is_history_path(relative_path.as_posix())


def _text_content(data: bytes) -> str | None:
    if b"\0" in data:
        return None
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return None


def _violation(
    *,
    relative_path: Path,
    line_number: int,
    matched_value: str,
    cause: str,
    context: str,
    expected: str,
) -> PublishIdentityViolation:
    return PublishIdentityViolation(
        path=relative_path.as_posix(),
        line=line_number,
        matched_value=matched_value,
        cause=cause,
        context=context.strip(),
        expected=expected,
    )


_RELEASE_SURFACE = "source Runtime/CLI/Web release and one manually uploaded macOS arm64 app; no automated CD"


def _legacy_violations(
    *,
    relative_path: Path,
    line_number: int,
    line: str,
) -> Iterator[PublishIdentityViolation]:
    legacy_patterns = (
        (
            re.compile(r"\bmacos-v(?:\*|\d)", flags=re.IGNORECASE),
            "obsolete first-release platform claim",
            _RELEASE_SURFACE,
        ),
        (
            re.compile(
                r"Windows desktop shell " r"releases are supported",
                flags=re.IGNORECASE,
            ),
            "obsolete first-release platform claim",
            _RELEASE_SURFACE,
        ),
        (
            re.compile(
                r"(?:download|publish(?:ed)?|release(?:d)?)\s+(?:the\s+)?Linux desktop",
                flags=re.IGNORECASE,
            ),
            "obsolete first-release platform claim",
            _RELEASE_SURFACE,
        ),
        (
            re.compile(r"\bcd\s+PyReduce\b"),
            "obsolete checkout directory",
            "cd <repository-name>",
        ),
        (
            re.compile(r"(?:~\/)?\.?(?:perdura\/)?config\/config\.yml"),
            "obsolete configuration path",
            "~/.perdura/config.yml",
        ),
        (
            re.compile(r"\bfrom\s+perdura\.runtime\."),
            "obsolete public import path",
            "current perdura public package",
        ),
        (
            re.compile(r"\bKernel class\b"),
            "deprecated Kernel-facing copy",
            "current public Hub, SDK, or CLI wording",
        ),
    )
    for pattern, cause, expected in legacy_patterns:
        for match in pattern.finditer(line):
            yield _violation(
                relative_path=relative_path,
                line_number=line_number,
                matched_value=match.group(0),
                cause=cause,
                context=line,
                expected=expected,
            )


def _is_personal_address(address: str) -> bool:
    lowered = address.lower()
    domain = lowered.rsplit("@", 1)[1]
    if address in PUBLIC_ADDRESS_EXCEPTIONS or lowered.endswith(NOREPLY_SUFFIX):
        return False
    if lowered.endswith(RESERVED_DOMAIN_SUFFIXES):
        return False
    if domain != REAL_ME_DOMAIN and PRODUCT_REFERENCE_PATTERN.fullmatch(address):
        return False
    return any(character.isalpha() for character in domain)


class PinnedSpan(BaseModel):
    """Text offsets a pin record fixes, and the findings it exempts there."""

    model_config = ConfigDict(frozen=True)

    start: int
    end: int
    causes: frozenset[str]


def _read_json_object(path: Path) -> dict[str, object] | None:
    if path.is_symlink() or not path.is_file():
        return None
    try:
        value = json.loads(path.read_bytes().decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    return value if isinstance(value, dict) else None


def _file_references(value: object) -> Iterator[tuple[str, str]]:
    """(name, sha256) of every file reference anywhere in a pin record."""
    if isinstance(value, dict):
        name = value.get("name")
        digest = value.get("sha256")
        if isinstance(name, str) and isinstance(digest, str):
            yield name, digest
        for member in value.values():
            yield from _file_references(member)
    elif isinstance(value, list):
        for member in value:
            yield from _file_references(member)


@dataclass
class _JsonFrame:
    """The position inside one open JSON object or array during a scan."""

    is_object: bool
    key: str | None = None
    index: int = 0

    def advance(self) -> None:
        self.key = None
        self.index += 1

    def position(self) -> str | int:
        if self.is_object and self.key is not None:
            return self.key
        return self.index


def _json_string_values(
    text: str,
) -> Iterator[tuple[tuple[str | int, ...], int, int, str]]:
    """(path, start, end, value) of every string value in valid JSON text."""
    frames: list[_JsonFrame] = []
    for token in JSON_TOKEN_PATTERN.finditer(text):
        lexeme = token.group(0)
        if lexeme in ("{", "["):
            frames.append(_JsonFrame(is_object=lexeme == "{"))
        elif lexeme in ("}", "]"):
            frames.pop()
        elif lexeme == ",":
            frames[-1].advance()
        elif lexeme.startswith('"'):
            decoded: str = json.loads(lexeme)
            if frames and frames[-1].is_object and frames[-1].key is None:
                frames[-1].key = decoded
                continue
            yield (
                tuple(frame.position() for frame in frames),
                token.start(),
                token.end(),
                decoded,
            )


def _archive_is_pinned(record: dict[str, object]) -> bool:
    sources = record.get("sources")
    if not isinstance(sources, list):
        return False
    digests = (source.get("sha256") for source in sources if isinstance(source, dict))
    return any(
        isinstance(digest, str) and SHA256_PATTERN.fullmatch(digest) is not None
        for digest in digests
    )


def _listing_spans(
    listing: dict[str, object], text: str, *, archive_is_pinned: bool
) -> Iterator[PinnedSpan]:
    crates = listing.get("crates")
    unlicensed_crates = frozenset(
        index
        for index, crate in enumerate(crates if isinstance(crates, list) else ())
        if isinstance(crate, dict) and crate.get("files") == []
    )
    for path, start, end, value in _json_string_values(text):
        if (
            len(path) == 2
            and path[0] == "texts"
            and isinstance(path[1], str)
            and SHA256_PATTERN.fullmatch(path[1]) is not None
            and hashlib.sha256(value.encode("utf-8")).hexdigest() == path[1]
        ):
            yield PinnedSpan(start=start, end=end, causes=EVERY_PRIVACY_CAUSE)
        elif (
            archive_is_pinned
            and len(path) == 4
            and path[0] == "crates"
            and path[2] == "authors"
            and path[1] in unlicensed_crates
        ):
            yield PinnedSpan(start=start, end=end, causes=frozenset({EMAIL_CAUSE}))


def pinned_spans(
    tree_root: Path, relative_path: Path, data: bytes, text: str
) -> tuple[PinnedSpan, ...]:
    """The spans of one file's text that its directory's pin record fixes."""
    if relative_path.name == PIN_RECORD_NAME:
        return ()
    record = _read_json_object(tree_root / relative_path.parent / PIN_RECORD_NAME)
    if record is None:
        return ()
    digest = hashlib.sha256(data).hexdigest()
    if any(
        name == relative_path.name
        and SHA256_PATTERN.fullmatch(pinned) is not None
        and pinned == digest
        for name, pinned in _file_references(record)
    ):
        return (PinnedSpan(start=0, end=len(text), causes=EVERY_PRIVACY_CAUSE),)
    if record.get("listing") != relative_path.name:
        return ()
    listing = _read_json_object(tree_root / relative_path)
    if listing is None:
        return ()
    return tuple(
        _listing_spans(listing, text, archive_is_pinned=_archive_is_pinned(record))
    )


def _is_pinned(spans: tuple[PinnedSpan, ...], start: int, end: int, cause: str) -> bool:
    return any(
        span.start <= start and end <= span.end and cause in span.causes
        for span in spans
    )


def _legacy_text_violations(
    relative_path: Path, text: str, spans: tuple[PinnedSpan, ...]
) -> Iterator[PublishIdentityViolation]:
    line_start = 0
    for line_number, line in enumerate(text.splitlines(keepends=True), start=1):
        for violation in _legacy_violations(
            relative_path=relative_path, line_number=line_number, line=line
        ):
            start = line_start + line.index(violation.matched_value)
            end = start + len(violation.matched_value)
            if not any(
                span.start <= start
                and end <= span.end
                and span.causes == EVERY_PRIVACY_CAUSE
                for span in spans
            ):
                yield violation
        line_start += len(line)


def _binary_violations(
    tree_root: Path, relative_path: Path, data: bytes
) -> tuple[PublishIdentityViolation, ...]:
    """Home paths stored inside a binary file.

    A SQLite database, an image or an archive member keeps text it was given as
    plain bytes, so a recorded path is as public as it is in a text file. Each
    byte is read as one Latin-1 character, which keeps every ASCII path intact
    and never fails to decode; the finding's line is its byte offset. A pin
    record that fixes the file's bytes exempts it as it exempts a text file.
    """
    content = data.decode("latin-1")
    spans = pinned_spans(tree_root, relative_path, data, content)
    findings: list[tuple[int, str, str, str]] = [
        (
            match.start(),
            match.group(0),
            HOME_PATH_CAUSE,
            "a placeholder such as <repo> or /Users/<name>",
        )
        for match in HOME_PATH_PATTERN.finditer(content)
        if (match.group("posix") or match.group("windows"))
        not in PLACEHOLDER_HOME_NAMES
    ]
    return tuple(
        _violation(
            relative_path=relative_path,
            line_number=offset,
            matched_value=matched_value,
            cause=cause,
            context=content[max(0, offset - 40) : offset + 80]
            .encode("unicode_escape")
            .decode("ascii"),
            expected=expected,
        )
        for offset, matched_value, cause, expected in sorted(findings)
        if not _is_pinned(spans, offset, offset + len(matched_value), cause)
    )


def public_tree_violations(
    tree_root: Path, relative_path: Path
) -> tuple[PublishIdentityViolation, ...]:
    """Every privacy and current-identity finding in one tracked file."""
    if _is_history(relative_path):
        return ()
    data = (tree_root / relative_path).read_bytes()
    text = _text_content(data)
    if text is None:
        return _binary_violations(tree_root, relative_path, data)
    spans = pinned_spans(tree_root, relative_path, data, text)
    violations: list[PublishIdentityViolation] = []
    line_start = 0
    for line_number, line_with_end in enumerate(
        text.splitlines(keepends=True), start=1
    ):
        line_offset = line_start
        line_start += len(line_with_end)
        line = line_with_end.splitlines()[0]
        # (start, end, matched value, cause, expected) within the line.
        findings: list[tuple[int, int, str, str, str]] = []
        for match in HOME_PATH_PATTERN.finditer(line):
            name = match.group("posix") or match.group("windows")
            if name not in PLACEHOLDER_HOME_NAMES:
                findings.append(
                    (
                        *match.span(),
                        match.group(0),
                        HOME_PATH_CAUSE,
                        "a placeholder such as <repo> or /Users/<name>",
                    )
                )
        for match in EMAIL_PATTERN.finditer(line):
            if _is_personal_address(match.group(0)):
                findings.append(
                    (
                        *match.span(),
                        match.group(0),
                        EMAIL_CAUSE,
                        "a GitHub noreply or reserved example/test address",
                    )
                )
        for start, end, matched_value, cause, expected in findings:
            if _is_pinned(spans, line_offset + start, line_offset + end, cause):
                continue
            violations.append(
                _violation(
                    relative_path=relative_path,
                    line_number=line_number,
                    matched_value=matched_value,
                    cause=cause,
                    context=line,
                    expected=expected,
                )
            )
    violations.extend(_legacy_text_violations(relative_path, text, spans))
    return tuple(violations)


def _tracked_files(
    repository_root: Path,
) -> Annotated[
    tuple[Path, ...],
    local_launch_effect(
        LaunchEffect.DATA_ONLY,
        reason="The fixed git ls-files command only reads the tracked-file index; the repository path is separate argv data.",
    ),
]:
    completed = subprocess.run(
        ["git", "-C", str(repository_root), "ls-files", "-z"],
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    return tuple(Path(name) for name in completed.stdout.split("\0") if name)


def inspect_public_tree(
    repository_root: Path, files: Iterable[Path] | None = None
) -> tuple[PublishIdentityViolation, ...]:
    """Judge the named files, or every tracked file, against the privacy rules."""
    resolved_root = repository_root.resolve()
    selected = _tracked_files(resolved_root) if files is None else tuple(files)
    violations: list[PublishIdentityViolation] = []
    for relative_path in selected:
        path = resolved_root / relative_path
        if path.is_symlink() or not path.is_file():
            continue
        violations.extend(public_tree_violations(resolved_root, relative_path))
    return tuple(violations)


def inspect_publish_facing_identity(
    repository_root: Path,
) -> tuple[PublishIdentityViolation, ...]:
    resolved_root = repository_root.resolve()
    violations: list[PublishIdentityViolation] = []
    for relative_path in _tracked_files(resolved_root):
        path = resolved_root / relative_path
        if _is_history(relative_path) or path.is_symlink() or not path.is_file():
            continue
        data = path.read_bytes()
        text = _text_content(data)
        if text is None:
            continue
        spans = pinned_spans(resolved_root, relative_path, data, text)
        violations.extend(_legacy_text_violations(relative_path, text, spans))
    return tuple(
        sorted(
            violations,
            key=lambda violation: (
                violation.path,
                violation.line,
                violation.cause,
                violation.matched_value,
            ),
        )
    )


def inspect_release_workflow_authority(repository_root: Path) -> tuple[str, ...]:
    workflow_root = repository_root / ".github" / "workflows"
    disabled_workflows = (
        workflow_root / "cd.yml",
        workflow_root / "dashboard-unsigned-packaging.yml",
        workflow_root / "mac-release.yml",
    )
    return tuple(
        f"automated release workflow must remain disabled: {path.relative_to(repository_root)}"
        for path in disabled_workflows
        if path.exists()
    )


def _parse_arguments() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Validate publish-facing repository and product identity.",
    )
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=REPO_ROOT,
        help="Repository root containing the publish-facing corpus.",
    )
    parser.add_argument(
        "--check-public-tree",
        action="store_true",
        help="Judge tracked files against the public-tree privacy rules.",
    )
    parser.add_argument(
        "--files",
        nargs="*",
        type=Path,
        help="With --check-public-tree, judge only these repository-relative paths.",
    )
    parser.add_argument(
        "--check-release-workflow",
        action="store_true",
        help="Validate that automated release and desktop packaging workflows remain disabled.",
    )
    return parser.parse_args()


def main() -> int:
    arguments = _parse_arguments()
    if arguments.check_public_tree:
        privacy_violations = inspect_public_tree(arguments.repo_root, arguments.files)
        if privacy_violations:
            for privacy_violation in privacy_violations:
                print(privacy_violation.render(), file=sys.stderr)
            return 1
        print("Public tree privacy passed")
        return 0
    if arguments.check_release_workflow:
        workflow_violations = inspect_release_workflow_authority(arguments.repo_root)
        if workflow_violations:
            for workflow_violation in workflow_violations:
                print(workflow_violation, file=sys.stderr)
            return 1
        print("Automated release workflow authority passed")
        return 0
    violations = inspect_publish_facing_identity(arguments.repo_root)
    if violations:
        for violation in violations:
            print(violation.render(), file=sys.stderr)
        return 1
    print("Publish-facing identity passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
