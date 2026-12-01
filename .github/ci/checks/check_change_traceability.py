"""Validate the Review, Specification, Plan, and Decision ownership graph."""

import argparse
import importlib.util
import json
import re
import sys
import tomllib
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType


def _load_sibling(module_name: str) -> ModuleType:
    """Load a sibling script module by name without a package import.

    The CI checks directory is not a package, so a bare ``import
    check_doc_links`` is not portable across invocation working directories.
    ``check_doc_links.py`` already loads ``check_doc_symbols`` this way; this
    check reuses the same pattern to load ``check_doc_links`` itself, so the
    definition of which decision statuses are "in force" (``Accepted`` or
    ``Superseded`` -- the same set that lets a numbered ``ADR`` be cited, and
    that an unnumbered ``ADP`` awaiting its number is literally ``Accepted``)
    lives in exactly one place rather than being re-derived here.
    """
    path = Path(__file__).resolve().parent / f"{module_name}.py"
    spec = importlib.util.spec_from_file_location(
        f"perdura_scripts_{module_name}", path
    )
    if spec is None or spec.loader is None:
        raise ImportError(f"[check_change_traceability] cannot load sibling: {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


_doc_links = _load_sibling("check_doc_links")
IN_FORCE_DECISION_STATUSES = _doc_links.IN_FORCE_DECISION_STATUSES
DECISION_STATUS_RE = _doc_links.DECISION_STATUS_RE

_DECISIONS_DIRECTORY = "docs/decisions"


@dataclass(frozen=True)
class Issue:
    code: str
    path: str
    detail: str


@dataclass(frozen=True)
class AwaitingApproval:
    """A covered or deferred clause whose specification exists unapproved.

    A plan stage is not a failure: the clause has an owner and is waiting for
    the human approval that makes the specification binding.
    """

    clause: str
    path: str
    specification: str


@dataclass(frozen=True)
class Traceability:
    issues: tuple[Issue, ...]
    awaiting_approval: tuple[AwaitingApproval, ...]


def _decision_status(path: Path) -> str | None:
    match = DECISION_STATUS_RE.search(path.read_text(encoding="utf-8"))
    return match.group("status") if match is not None else None


def validate(
    repository: Path,
    changes_root: str = "changes",
    decisions_root: str = "docs/decisions",
) -> Traceability:
    """Return deterministic structural issues for all governed changes."""
    root = repository.resolve()
    changes = root / changes_root
    issues: list[Issue] = []
    clauses: dict[tuple[str, str], dict[str, object]] = {}
    specifications: dict[str, dict[str, object]] = {}
    approved_specifications: set[str] = set()
    owners: dict[tuple[str, str], list[str]] = defaultdict(list)
    awaiting: list[AwaitingApproval] = []

    # A checked-out public release may have no pending change packages. Keep
    # the authority available for future development, but do not require an
    # empty `changes/` directory to be committed merely to satisfy the check.
    if not changes.is_dir():
        return Traceability(issues=(), awaiting_approval=())

    for change in sorted(path for path in changes.iterdir() if path.is_dir()):
        if (change / "change.toml").is_file():
            # Signetum validates new records through ready/final. Historical
            # native contracts keep this checker; mixed ownership is invalid.
            if (change / "review.toml").exists() or (change / "specs").exists():
                issues.append(
                    _issue(
                        root,
                        "mixed-change-authority",
                        change,
                        "a Signetum record cannot also carry native review/specification authority",
                    )
                )
            continue
        _reject_legacy_yaml(root, change, issues)
        review_path = change / "review.toml"
        review = _load_contract(root, review_path, "review", issues)
        if review is None:
            continue
        review_id = review.get("id")
        if not isinstance(review_id, str) or not review_id:
            issues.append(
                _issue(root, "invalid-review-id", review_path, "review.id is required")
            )
            continue
        raw_clauses = review.get("clauses")
        if not isinstance(raw_clauses, list) or not raw_clauses:
            issues.append(
                _issue(
                    root, "missing-review-clauses", review_path, "clauses are required"
                )
            )
            continue
        for raw_clause in raw_clauses:
            if not isinstance(raw_clause, dict):
                issues.append(
                    _issue(
                        root,
                        "invalid-review-clause",
                        review_path,
                        "clause must be a table",
                    )
                )
                continue
            clause_id = raw_clause.get("id")
            if not isinstance(clause_id, str) or not clause_id:
                issues.append(
                    _issue(
                        root,
                        "invalid-review-clause",
                        review_path,
                        "clause.id is required",
                    )
                )
                continue
            key = (review_id, clause_id)
            if key in clauses:
                issues.append(
                    _issue(root, "duplicate-review-clause", review_path, clause_id)
                )
            else:
                clause: dict[str, object] = {
                    "path": review_path,
                    "review": review,
                }
                clause.update(
                    {
                        key: value
                        for key, value in raw_clause.items()
                        if isinstance(key, str)
                    }
                )
                clauses[key] = clause

        specs_root = change / "specs"
        if specs_root.is_dir():
            for spec_path in sorted(specs_root.glob("*.toml")):
                specification = _load_contract(root, spec_path, "specification", issues)
                if specification is None:
                    continue
                spec_id = specification.get("id")
                if not isinstance(spec_id, str) or not spec_id:
                    issues.append(
                        _issue(
                            root,
                            "invalid-specification-id",
                            spec_path,
                            "id is required",
                        )
                    )
                    continue
                if spec_id in specifications:
                    issues.append(
                        _issue(root, "duplicate-specification", spec_path, spec_id)
                    )
                    continue
                specifications[spec_id] = {**specification, "path": spec_path}
                if specification.get("status") == "approved":
                    approved_specifications.add(spec_id)

    decisions_dir = (root / decisions_root).resolve()

    for spec_id, specification in specifications.items():
        spec_path = _path_value(specification.get("path"))
        if spec_path is None:
            continue
        review_ref = _mapping(specification.get("review"))
        review_id = review_ref.get("id") if review_ref is not None else None
        clause_ids = review_ref.get("clauses") if review_ref is not None else None
        if not isinstance(review_id, str) or not isinstance(clause_ids, list):
            issues.append(
                _issue(root, "invalid-specification-review", spec_path, spec_id)
            )
            continue

        plan_path: Path | None = None
        plan_content: str | None = None
        if spec_id in approved_specifications:
            plan_value = specification.get("plan")
            plan_path = _repository_path(root, plan_value)
            if plan_path is None or not plan_path.is_file():
                issues.append(_issue(root, "missing-plan", spec_path, str(plan_value)))
            else:
                try:
                    plan_content = plan_path.read_text(encoding="utf-8")
                except OSError as error:
                    issues.append(
                        _issue(root, "unreadable-plan", plan_path, str(error))
                    )

        issues.extend(
            _decision_citation_issues(
                root,
                spec_path,
                specification.get("decisions"),
                decisions_dir,
                checked=spec_id in approved_specifications,
            )
        )

        for raw_clause_id in clause_ids:
            if not isinstance(raw_clause_id, str):
                issues.append(
                    _issue(root, "unknown-review-clause", spec_path, str(raw_clause_id))
                )
                continue
            key = (review_id, raw_clause_id)
            if key not in clauses:
                issues.append(
                    _issue(root, "unknown-review-clause", spec_path, raw_clause_id)
                )
                continue
            if spec_id in approved_specifications:
                owners[key].append(spec_id)
            if (
                spec_id in approved_specifications
                and plan_content is not None
                and plan_path is not None
                and re.search(
                    rf"(?<![A-Za-z0-9_-]){re.escape(raw_clause_id)}(?![A-Za-z0-9_-])",
                    plan_content,
                )
                is None
            ):
                issues.append(
                    _issue(root, "plan-missing-clause", plan_path, raw_clause_id)
                )

    for key, clause in clauses.items():
        disposition = clause.get("disposition")
        specification = clause.get("specification")
        clause_owners = owners.get(key, [])
        clause_path = _path_value(clause.get("path"))
        if clause_path is None:
            continue
        if len(clause_owners) > 1:
            issues.append(_issue(root, "duplicate-clause-owner", clause_path, key[1]))
        if disposition in {"covered", "deferred"}:
            if (
                isinstance(specification, str)
                and specification in specifications
                and specification not in approved_specifications
            ):
                awaiting.append(
                    AwaitingApproval(
                        clause=key[1],
                        path=_relative(root, clause_path),
                        specification=specification,
                    )
                )
            elif (
                not isinstance(specification, str)
                or specification not in approved_specifications
            ):
                issues.append(
                    _issue(
                        root, "missing-specification", clause_path, str(specification)
                    )
                )
            elif specification not in clause_owners:
                issues.append(_issue(root, "ownership-mismatch", clause_path, key[1]))
            if disposition == "deferred" and _is_complete(clause["review"]):
                issues.append(_issue(root, "unresolved-deferral", clause_path, key[1]))
        elif disposition == "out_of_scope":
            reason = clause.get("reason")
            if not isinstance(reason, str) or not reason.strip():
                issues.append(
                    _issue(root, "missing-out-of-scope-reason", clause_path, key[1])
                )
            if clause_owners:
                issues.append(_issue(root, "out-of-scope-owned", clause_path, key[1]))
        else:
            issues.append(_issue(root, "invalid-disposition", clause_path, key[1]))

    return Traceability(
        issues=tuple(
            sorted(issues, key=lambda item: (item.path, item.code, item.detail))
        ),
        awaiting_approval=tuple(
            sorted(awaiting, key=lambda item: (item.path, item.clause))
        ),
    )


def _reject_legacy_yaml(root: Path, change: Path, issues: list[Issue]) -> None:
    legacy_paths = [change / "review.yaml"]
    specs_root = change / "specs"
    if specs_root.is_dir():
        legacy_paths.extend(sorted(specs_root.glob("*.yaml")))
    for path in legacy_paths:
        if path.is_file():
            issues.append(
                _issue(
                    root,
                    "legacy-yaml-authority",
                    path,
                    "TOML is the sole change authority",
                )
            )


def _load_contract(
    root: Path, path: Path, section: str, issues: list[Issue]
) -> dict[str, object] | None:
    if not path.is_file():
        issues.append(
            _issue(root, f"missing-{section}", path, "required contract is absent")
        )
        return None
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as error:
        issues.append(_issue(root, "invalid-toml", path, str(error)))
        return None
    contract = data.get(section)
    if not isinstance(contract, dict):
        issues.append(_issue(root, f"missing-{section}-section", path, section))
        return None
    return {key: value for key, value in contract.items() if isinstance(key, str)}


def _mapping(value: object) -> dict[str, object] | None:
    if not isinstance(value, dict):
        return None
    return {key: item for key, item in value.items() if isinstance(key, str)}


def _repository_path(root: Path, value: object) -> Path | None:
    if not isinstance(value, str):
        return None
    candidate = (root / value).resolve()
    return candidate if candidate.is_relative_to(root) else None


def _path_value(value: object) -> Path | None:
    return value if isinstance(value, Path) else None


def _decision_citation_issues(
    root: Path,
    spec_path: Path,
    raw_decisions: object,
    decisions_dir: Path,
    *,
    checked: bool,
) -> list[Issue]:
    """Validate one specification's ``decisions = [...]`` citations.

    A citation is a repo-relative path to a ``docs/decisions/*.md`` record.
    The shape is validated unconditionally; whether the cited decision is
    currently *in force* (``IN_FORCE_DECISION_STATUSES``: ``Accepted`` or
    ``Superseded`` -- an unnumbered proposal a human has accepted reads
    ``Accepted`` too, so citing one awaiting its delivery-time number is the
    normal lifecycle, not a violation) is judged only once ``checked`` is
    true. ``checked`` is the specification's own approval: CLAUDE.md already
    requires an approved standalone ADP/ADR before implementation, so a
    not-yet-approved specification may freely cite a still-``Proposed``
    decision while both are drafted together -- the citation only has to
    resolve to something *accepted* once implementation is authorized.
    """
    if raw_decisions is None:
        return []
    if not isinstance(raw_decisions, list):
        return [_issue(root, "invalid-specification-decisions", spec_path, "decisions")]
    decisions: list[str] = []
    for item in raw_decisions:
        if not isinstance(item, str):
            return [
                _issue(root, "invalid-specification-decisions", spec_path, "decisions")
            ]
        decisions.append(item)
    if not checked:
        return []

    issues: list[Issue] = []
    for decision_value in decisions:
        decision_path = _repository_path(root, decision_value)
        if (
            decision_path is None
            or not decision_path.is_file()
            or not decision_path.is_relative_to(decisions_dir)
        ):
            issues.append(
                _issue(root, "unresolved-decision-citation", spec_path, decision_value)
            )
            continue
        status = _decision_status(decision_path)
        if status not in IN_FORCE_DECISION_STATUSES:
            issues.append(
                _issue(
                    root,
                    "decision-not-accepted",
                    spec_path,
                    f"{decision_value} status={status!r}",
                )
            )
    return issues


def _is_complete(review: object) -> bool:
    document = _mapping(review)
    if document is None:
        return False
    acceptance = _mapping(document.get("acceptance"))
    result = acceptance.get("result") if acceptance is not None else None
    return (
        document.get("status") in {"complete", "completed", "closed"}
        or result == "accepted"
    )


def _relative(root: Path, path: Path) -> str:
    try:
        relative = path.resolve().relative_to(root)
    except ValueError:
        relative = path
    return relative.as_posix()


def _issue(root: Path, code: str, path: Path, detail: str) -> Issue:
    return Issue(code, _relative(root, path), detail)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--repository", type=Path, default=Path("."))
    parser.add_argument("--changes-root", default="changes")
    parser.add_argument("--decisions-root", default="docs/decisions")
    arguments = parser.parse_args(argv)
    result = validate(
        arguments.repository, arguments.changes_root, arguments.decisions_root
    )
    print(
        json.dumps(
            {
                "awaiting_approval": [
                    clause.__dict__ for clause in result.awaiting_approval
                ],
                "issues": [issue.__dict__ for issue in result.issues],
                "schema_version": 1,
                "valid": not result.issues,
            },
            sort_keys=True,
        )
    )
    return 0 if not result.issues else 3


if __name__ == "__main__":
    raise SystemExit(main())
