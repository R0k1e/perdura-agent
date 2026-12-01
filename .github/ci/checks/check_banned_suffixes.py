"""Reject NEW Python modules whose names end in a banned architecture suffix.

`docs/architecture/context-execution-model.md` bans `runtime` and `ops` as new-name
suffixes: each has collapsed several unrelated concepts into one string, so a
new module taking the name adds zero information and deepens the ambiguity W3 is
untangling.

Existing offenders are **grandfathered** via the explicit ``GRANDFATHERED`` set
below. W3 renames each grandfathered module to its true meaning and deletes its
entry here. Any banned-suffix module *not* in the set is new (or a resurrected
name) and is rejected. Membership is a pure path comparison, so the gate needs
neither git nor a network — it is deterministic and reviewable.

Invoked by pre-commit with the changed files as arguments; also runnable directly:
    ``uv run python .github/ci/checks/check_banned_suffixes.py <path> ...``
With no arguments it judges the whole owned source tree, which is what the
repository gate runs. That is a complete verdict rather than a sample: the
grandfather set names every surviving offender, so the rule is total over the
tree and the whole-tree answer is the per-file answer for every module at once.
Exit 0 = no new banned name. Exit 1 = at least one, each reported with the rule.
"""

from __future__ import annotations

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
# The tree this rule owns. Named here rather than in the gate command, so the
# scope has one owner: pre-commit passes a subset of it as changed files, and
# the gate passes nothing and gets all of it.
SOURCE_ROOT_RELATIVE = "packages/perdura/src"
SOURCE_ROOT = REPO_ROOT / SOURCE_ROOT_RELATIVE
BANNED_SUFFIXES = frozenset({"runtime", "ops"})

# Grandfathered banned-suffix modules (repo-relative POSIX paths). This is the W3
# rename burn-down list: shrink it as each module is renamed, never grow it.
GRANDFATHERED = frozenset(
    {
        "packages/perdura/src/perdura/api/contracts/runtime.py",
        "packages/perdura/src/perdura/api/http/routes/runtime.py",
        "packages/perdura/src/perdura/api/http/runtime.py",
        "packages/perdura/src/perdura/bootstrap/runtime.py",
        "packages/perdura/src/perdura/infra/transport/gateway/email_runtime.py",
        "packages/perdura/src/perdura/infra/transport/gateway/runtime.py",
        "packages/perdura/src/perdura/kernel/agent/config_runtime.py",
        "packages/perdura/src/perdura/kernel/agent/delivery_runtime.py",
        "packages/perdura/src/perdura/kernel/agent/runtime.py",
        "packages/perdura/src/perdura/kernel/agent/runtime_plugin_runtime.py",
        "packages/perdura/src/perdura/kernel/agent/shell_runtime.py",
        "packages/perdura/src/perdura/kernel/agent/task_attachment_runtime.py",
        "packages/perdura/src/perdura/kernel/agent/task_namespace_runtime.py",
        "packages/perdura/src/perdura/kernel/agent/task_workspace_runtime.py",
        "packages/perdura/src/perdura/kernel/agent/termination_runtime.py",
        "packages/perdura/src/perdura/kernel/agent/waiting_runtime.py",
        "packages/perdura/src/perdura/kernel/execution/history_ops.py",
        "packages/perdura/src/perdura/kernel/execution/inflight_runtime.py",
        "packages/perdura/src/perdura/kernel/execution/mailbox_history_runtime.py",
        "packages/perdura/src/perdura/kernel/execution/mailbox_runtime.py",
        "packages/perdura/src/perdura/kernel/execution/return_guard_runtime.py",
        "packages/perdura/src/perdura/kernel/execution/step_preexec_failure_runtime.py",
        "packages/perdura/src/perdura/kernel/execution/step_preflight_runtime.py",
        "packages/perdura/src/perdura/kernel/execution/step_syscall_runtime.py",
        "packages/perdura/src/perdura/kernel/execution/syscall_effect_runtime.py",
        "packages/perdura/src/perdura/kernel/execution/task_binding_runtime.py",
        "packages/perdura/src/perdura/kernel/execution/task_return_runtime.py",
        "packages/perdura/src/perdura/kernel/execution/task_review_runtime.py",
        "packages/perdura/src/perdura/kernel/execution/tool_result_runtime.py",
        "packages/perdura/src/perdura/kernel/job/auto_resume_runtime.py",
        "packages/perdura/src/perdura/kernel/job/result_runtime.py",
        "packages/perdura/src/perdura/kernel/job/runtime.py",
        "packages/perdura/src/perdura/kernel/messaging/hook_effect_runtime.py",
        "packages/perdura/src/perdura/kernel/messaging/runtime.py",
        "packages/perdura/src/perdura/kernel/task/handle_runtime.py",
        "packages/perdura/src/perdura/kernel/task/namespace_runtime.py",
        "packages/perdura/src/perdura/kernel/views/runtime.py",
        "packages/perdura/src/perdura/plugins/builtin/file/file_ops.py",
        "packages/perdura/src/perdura/plugins/builtin/primitives/communication_runtime.py",
        "packages/perdura/src/perdura/plugins/mechanism/gateway_profile_runtime.py",
        "packages/perdura/src/perdura/plugins/mechanism/memory_runtime.py",
        "packages/perdura/src/perdura/plugins/mechanism/model_runtime.py",
        "packages/perdura/src/perdura/plugins/mechanism/plugin_runtime.py",
        "packages/perdura/src/perdura/plugins/mechanism/plugin_runtime_ops.py",
        "packages/perdura/src/perdura/plugins/mechanism/product_assembly_runtime.py",
        "packages/perdura/src/perdura/plugins/mechanism/skill_runtime_ops.py",
        "packages/perdura/src/perdura/plugins/mechanism/task_runtime_ops.py",
    }
)


def _relative_to_repo(path: Path) -> str:
    resolved = path.resolve()
    try:
        return resolved.relative_to(REPO_ROOT).as_posix()
    except ValueError as exc:
        raise ValueError(
            f"[check_banned_suffixes] path outside the repository: {resolved} "
            f"(cause: not relative to REPO_ROOT={REPO_ROOT}; context: pre-commit "
            f"passes repo-relative paths, so an out-of-tree path is a broken "
            f"invocation, not a file to silently allow)"
        ) from exc


def banned_suffix_of(stem: str) -> str | None:
    trailing = stem.split("_")[-1]
    return trailing if trailing in BANNED_SUFFIXES else None


def check_path(path: Path) -> str | None:
    """Return a violation message, or None when the path is allowed."""
    if path.suffix != ".py":
        return None
    offending = banned_suffix_of(path.stem)
    if offending is None:
        return None
    relative = _relative_to_repo(path)
    if relative in GRANDFATHERED:
        return None
    return (
        f"{relative}: new module name ends in banned suffix '_{offending}' "
        f"(cause: '{offending}' spans multiple unrelated concepts — see "
        f"docs/architecture/context-execution-model.md; context: banned suffixes = "
        f"{sorted(BANNED_SUFFIXES)}, and this path is not in the grandfathered "
        f"burn-down set). Name the domain concept this module serves instead."
    )


def paths_to_check(argv: list[str]) -> list[Path]:
    """The modules this run judges: the named ones, or the whole owned tree.

    A named path outside ``SOURCE_ROOT`` is dropped rather than judged. The
    check owns its own scope, so a caller narrowing it by diff may hand it the
    member's whole changed set without that widening what the rule applies to.
    """
    if argv:
        return [
            path
            for path in (Path(argument) for argument in argv)
            if _relative_to_repo(path).startswith(f"{SOURCE_ROOT_RELATIVE}/")
        ]
    return sorted(SOURCE_ROOT.rglob("*.py"))


def main(argv: list[str]) -> int:
    candidates = paths_to_check(argv)
    violations = [
        message
        for message in (check_path(path) for path in candidates)
        if message is not None
    ]
    if violations:
        print(
            "[check_banned_suffixes] "
            f"{len(violations)} new module name(s) use a banned suffix:\n"
        )
        for message in violations:
            print(f"  {message}")
        return 1
    print(
        f"[check_banned_suffixes] OK: {len(candidates)} module name(s) checked, "
        f"{len(GRANDFATHERED)} still on the rename burn-down list."
    )
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
