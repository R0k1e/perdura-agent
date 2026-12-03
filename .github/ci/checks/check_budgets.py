"""Check measured dev-loop durations against the versioned budgets file.

The budgets live in `tools/perdura_development/config/budgets.toml`.

Contract: every loop the team iterates in gets a measured budget; exceeding it
fails a check, so speed regressions surface like any other bug.

This script takes no measurements itself — CI (or a local caller) times its
own steps and writes them to a small JSON metrics file; this script's only
job is to compare those numbers against the budgets file and report a
pass/fail job-summary table. Keeping measurement and enforcement separate
means the same metrics file can also feed a trend/plot step later without
re-running the timed commands.

Usage:
    uv run python .github/ci/checks/check_budgets.py <metrics.json>

`metrics.json` is a flat JSON object; only keys matching a `[<key>]` budget
section in the budgets file are checked (unknown keys are ignored, missing
keys are skipped with a note — not a failure, since not every caller
measures every loop in one invocation).

A duration is only comparable with the width that produced it: the shards run
as wide as the machine affords at start, so `682s` means nothing until it is
`682s at 8`. `test_gate.py` writes `<name>_workers` beside each
`<name>_seconds`, and every verdict here reports it. The budget itself remains
a plain ceiling in seconds — the width is stated so a reader can judge a
threshold against the run.

Exit 0 = every present metric is within its budget. Exit 1 = at least one
metric exceeded its budget (each reported with location/reason/context).
"""

from __future__ import annotations

import json
import os
import sys
import tomllib
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
BUDGETS_RELATIVE_PATH = "tools/perdura_development/config/budgets.toml"
BUDGETS_PATH = REPO_ROOT / BUDGETS_RELATIVE_PATH
GATES_PATH = REPO_ROOT / "tools/perdura_development/config/test-gates.toml"
# The complete final gate's wall clock is the one budgeted duration that is not
# a shard of tools/perdura_development/config/test-gates.toml.
_FINAL_GATE_METRIC = "final_gate_seconds"

# A duration and the pytest width that produced it are two scalar observations
# of one run, so they are two keys of one flat file rather than a nested object:
# every value stays a number, and every name stays honest about its unit.
DURATION_SUFFIX = "_seconds"
WIDTH_SUFFIX = "_workers"


def width_metric(duration_metric: str) -> str:
    """The key holding the width that produced ``duration_metric``.

    Derived rather than declared a second time, and refused rather than guessed
    when the name does not carry its unit -- a metric whose key does not say what
    it measures has no width key to name either.
    """
    if not duration_metric.endswith(DURATION_SUFFIX):
        raise ValueError(
            f"[check_budgets] metric key {duration_metric!r} does not end in "
            f"{DURATION_SUFFIX!r}, so the key recording the width that produced "
            f"it cannot be derived (context: keys are declared in "
            f"tools/perdura_development/config/test-gates.toml)"
        )
    return f"{duration_metric.removesuffix(DURATION_SUFFIX)}{WIDTH_SUFFIX}"


@dataclass(frozen=True)
class BudgetCheckResult:
    metric: str
    measured_seconds: float
    budget_seconds: float
    # Absent for a duration no single pytest invocation produced: the complete
    # final gate's wall clock covers three shards run concurrently, and each of
    # their widths is recorded against its own metric in the same file.
    measured_workers: int | None

    @property
    def passed(self) -> bool:
        return self.measured_seconds <= self.budget_seconds

    @property
    def width(self) -> str:
        if self.measured_workers is None:
            return "-"
        return f"{self.measured_workers}"


def load_budgets(path: Path) -> dict[str, object]:
    if not path.exists():
        raise FileNotFoundError(
            f"[check_budgets] budgets file not found at {path} "
            f"(expected {BUDGETS_RELATIVE_PATH} — see plan §W10 step 1)"
        )
    with path.open("rb") as handle:
        return tomllib.load(handle)


def _measured_workers(metrics: dict[str, object], duration_metric: str) -> int | None:
    raw = metrics.get(width_metric(duration_metric))
    if raw is None:
        return None
    # `bool` subclasses `int`, and a width of `True` would report as 1 rather
    # than as the malformed value it is.
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise KeyError(
            f"[check_budgets] metrics key {width_metric(duration_metric)!r} must "
            f"be a whole number of pytest workers, got {raw!r} "
            f"(type {type(raw).__name__}); it is written by test_gate.py "
            f"alongside {duration_metric!r}"
        )
    return raw


def duration_metric_sections(budgets: dict[str, object]) -> dict[str, str]:
    """Metric key -> budgets file section, derived from the gate's shard names.

    A shard `<name>` that tools/perdura_development/config/test-gates.toml
    declares with the metric `<name>_seconds` is budgeted by the `[<name>]`
    section when the budgets file has one; its other sections group knobs
    (`concurrency_stress`, `perf_regression`) that are not durations this
    script checks.
    """
    with GATES_PATH.open("rb") as handle:
        gates = tomllib.load(handle)
    sections = {
        f"{name}{DURATION_SUFFIX}": name
        for name, shard in gates.items()
        if isinstance(shard, dict)
        and shard.get("metric") == f"{name}{DURATION_SUFFIX}"
        and name in budgets
    }
    sections[_FINAL_GATE_METRIC] = _FINAL_GATE_METRIC.removesuffix(DURATION_SUFFIX)
    return sections


def check_metrics(
    metrics: dict[str, object], budgets: dict[str, object]
) -> list[BudgetCheckResult]:
    results: list[BudgetCheckResult] = []
    for metric_key, section_name in duration_metric_sections(budgets).items():
        if metric_key not in metrics:
            continue
        section = budgets.get(section_name)
        if not isinstance(section, dict):
            raise KeyError(
                f"[check_budgets] {BUDGETS_RELATIVE_PATH} section [{section_name}] is "
                f"missing or not a table (needed to check metric {metric_key!r})"
            )
        budget_seconds_raw = section.get("budget_seconds")
        # `bool` subclasses `int`, so a hand-edited `budget_seconds = true`
        # would slip past a bare `isinstance(..., int | float)` and then
        # `float(True)` → 1.0, silently installing a nonsensical 1-second
        # budget. Reject bool explicitly so a malformed config fails loudly
        # with the offending section/key named, rather than gating on a bogus value.
        if isinstance(budget_seconds_raw, bool) or not isinstance(
            budget_seconds_raw, int | float
        ):
            raise KeyError(
                f"[check_budgets] {BUDGETS_RELATIVE_PATH} section [{section_name}] key "
                f"'budget_seconds' must be a number, got "
                f"{budget_seconds_raw!r} (type {type(budget_seconds_raw).__name__}); "
                f"needed to check metric {metric_key!r}"
            )
        measured_raw = metrics[metric_key]
        if isinstance(measured_raw, bool) or not isinstance(measured_raw, int | float):
            raise KeyError(
                f"[check_budgets] metrics key {metric_key!r} must be a number of "
                f"seconds, got {measured_raw!r} "
                f"(type {type(measured_raw).__name__})"
            )
        results.append(
            BudgetCheckResult(
                metric=metric_key,
                measured_seconds=float(measured_raw),
                budget_seconds=float(budget_seconds_raw),
                measured_workers=_measured_workers(metrics, metric_key),
            )
        )
    return results


def render_summary(results: list[BudgetCheckResult]) -> str:
    lines = [
        "## Dev-loop performance budgets (plan §W10)",
        "",
        "| Metric | Measured | Width | Budget | Status |",
        "| --- | --- | --- | --- | --- |",
    ]
    for result in results:
        status = "PASS" if result.passed else "FAIL"
        lines.append(
            f"| {result.metric} | {result.measured_seconds:.2f}s | {result.width} | "
            f"{result.budget_seconds:.2f}s | {status} |"
        )
    return "\n".join(lines) + "\n"


def main(argv: list[str]) -> int:
    if len(argv) != 1:
        print(
            "[check_budgets] usage: uv run python .github/ci/checks/check_budgets.py <metrics.json>",
            file=sys.stderr,
        )
        return 2
    metrics_path = Path(argv[0])
    if not metrics_path.exists():
        print(
            f"[check_budgets] metrics file not found at {metrics_path}",
            file=sys.stderr,
        )
        return 2
    metrics = json.loads(metrics_path.read_text(encoding="utf-8"))
    budgets = load_budgets(BUDGETS_PATH)
    results = check_metrics(metrics, budgets)
    if not results:
        print(
            f"[check_budgets] no recognized duration metrics in {metrics_path} "
            f"(expected one of {sorted(duration_metric_sections(budgets))})",
            file=sys.stderr,
        )
        return 1
    summary = render_summary(results)
    print(summary)
    summary_file = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_file:
        with open(summary_file, "a", encoding="utf-8") as handle:
            handle.write(summary)
    failed = [result for result in results if not result.passed]
    if failed:
        for result in failed:
            print(
                f"[check_budgets] BUDGET EXCEEDED: {result.metric}="
                f"{result.measured_seconds:.2f}s at width={result.width} > budget="
                f"{result.budget_seconds:.2f}s (section in {BUDGETS_RELATIVE_PATH}). A"
                f" duration is only comparable with the width that produced it",
                file=sys.stderr,
            )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
