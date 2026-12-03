from __future__ import annotations

import argparse
import re
import sys
import tomllib
from collections.abc import Iterator
from pathlib import Path

import yaml
from pydantic import BaseModel, ConfigDict

REPO_ROOT = Path(__file__).resolve().parents[3]
CI_WORKFLOW_RELATIVE_PATH = Path(".github/workflows/ci.yml")
GATE_RELATIVE_PATH = Path(
    "tools/perdura_development/scripts/validation/quality_gate.sh"
)
MISE_RELATIVE_PATH = Path("mise.toml")
GATES_MANIFEST_RELATIVE_PATH = Path("tools/perdura_development/config/test-gates.toml")
EXPECTED_PYTHON_VERSION = "3.13"
# Public pushes and pull requests validate main. Private maintainer delivery
# has its own local validation lifecycle.
EXPECTED_CI_BRANCHES = ("main",)
EXPECTED_CHECKOUT_REF = "${{ github.sha }}"
PYPROJECT_RELATIVE_PATH = Path("pyproject.toml")
DECLARED_PATH_SET_NAMES = ("source", "test", "tooling")
# The gate reads its scope from `[tool.perdura.python-paths]`, which is why this
# check has no list of its own to drift from it.
MEMBER_GATE_BEGIN = "# MEMBER-GATE BEGIN"
MEMBER_GATE_END = "# MEMBER-GATE END"
MEMBER_GATE_SCOPE_MARKER = "_SCOPE[@]}"
MEMBER_GATE_RATCHET_COMMAND = "ratchet "
# A member region of this kind runs only final's own whole-tree commands from
# this set: Bandit, whose exact-input cache makes it cheap, and the dependency
# license policy, which the gate runs only when one of its inputs changed.
MEMBER_GATE_WHOLE_TREE_KIND = "whole-tree"
MEMBER_GATE_WHOLE_TREE_COMMANDS = (
    'uv run --no-sync python tools/perdura_development/scripts/validation/validation_cache.py bandit -c pyproject.toml -r "${SOURCE_PATHS[@]}"',
    "mise exec -- node .github/ci/checks/check_dependency_licenses.mjs",
)
# `run_check <name> <command...>` times one check; the command follows the name.
RUN_CHECK_PREFIX = "run_check "
SHARED_GATE_COMMANDS = (
    "ruff check",
    "ruff format",
    "ty check",
    "vulture",
    "typos",
    "lint-imports",
    "check_python_reachability",
    "check_unused_callables",
    "check_secrets",
    "bandit",
    "check:dead-code",
    "check:dead-style",
    "check:prop-class-axes",
    "check:dead-surface",
    "check:constant-surface",
)
MUTATION_ACTION_FRAGMENTS = (
    "git-auto-commit-action",
    "create-pull-request",
)
MUTATION_COMMAND_PATTERN = re.compile(
    r"(?:\bgit\s+(?:push|merge|commit|branch|checkout|switch)(?![\w-])|\bgh\s+pr\s+merge\b)"
)
FINAL_UNIT_JOB = "test-final-unit"
FINAL_INTEGRATION_JOB = "test-final-integration"
FINAL_COMPATIBILITY_JOB = "test-final-compatibility"
FINAL_AGGREGATION_JOB = "test-final-coverage"
STATIC_GATE_JOB = "quality-check"
# A static check hosted CI leaves out of the static job with `--without`, by
# quality_gate.sh's name, and the job that runs the gate's own command for it.
DELEGATED_STATIC_CHECKS = {
    "dead-style": (
        "dead-style",
        "npm --prefix apps/dashboard-web run check:dead-style",
    ),
}
STATIC_GATE_INVOCATION = (
    "tools/perdura_development/scripts/validation/test_gate.py static"
)
ENVIRONMENT_INSTALL_JOBS = (
    "test-environment-install-linux",
    "test-environment-install-macos",
)
DEPENDENCY_AUDIT_JOB = "dependency-audit"
# A job carrying this condition runs only when someone dispatches CI by hand.
DISPATCH_ONLY_CONDITION = "github.event_name == 'workflow_dispatch'"
# Each package-manager job: its runner, its exact node, and its condition --
# None runs it on every push and pull request.
PLATFORM_PACKAGE_MANAGER_JOBS = {
    "test-platform-package-manager-macos": (
        "macos-latest",
        "test_controlled_brew_uses_endpoint_grants_and_explicit_external_install",
        DISPATCH_ONLY_CONDITION,
    ),
    "test-platform-package-manager-linux": (
        "ubuntu-24.04",
        "test_controlled_apt_uses_endpoint_grants_and_sessionless_sudo",
        None,
    ),
}


class CiAuthorityViolation(BaseModel):
    model_config = ConfigDict(frozen=True)

    location: str
    cause: str
    context: str
    expected: str

    def render(self) -> str:
        return (
            f"location={self.location} cause={self.cause} "
            f"context={self.context} expected={self.expected}"
        )


def _mapping(value: object) -> dict[str, object] | None:
    if not isinstance(value, dict):
        return None
    normalized: dict[str, object] = {}
    for raw_key, nested_value in value.items():
        if isinstance(raw_key, str):
            normalized[raw_key] = nested_value
            continue
        if raw_key is True:
            normalized["on"] = nested_value
    return normalized


def _string_sequence(value: object) -> tuple[str, ...] | None:
    if isinstance(value, str):
        return (value,)
    if not isinstance(value, list):
        return None
    if not all(isinstance(item, str) for item in value):
        return None
    return tuple(item for item in value if isinstance(item, str))


def _load_yaml_mapping(path: Path) -> dict[str, object]:
    parsed: object = yaml.safe_load(path.read_text(encoding="utf-8"))
    mapping = _mapping(parsed)
    if mapping is None:
        raise ValueError(
            f"location={path} cause=workflow root is not a mapping "
            f"context={type(parsed).__name__} expected=YAML mapping"
        )
    return mapping


def _violation(
    *,
    location: str,
    cause: str,
    context: object,
    expected: str,
) -> CiAuthorityViolation:
    return CiAuthorityViolation(
        location=location,
        cause=cause,
        context=repr(context),
        expected=expected,
    )


def _trigger_violations(workflow: dict[str, object]) -> Iterator[CiAuthorityViolation]:
    location = CI_WORKFLOW_RELATIVE_PATH.as_posix()
    triggers = _mapping(workflow.get("on"))
    if triggers is None:
        yield _violation(
            location=location,
            cause="CI trigger authority is missing",
            context=workflow.get("on"),
            expected="push, pull_request, and workflow_dispatch mapping",
        )
        return

    push = _mapping(triggers.get("push"))
    push_branches = None if push is None else _string_sequence(push.get("branches"))
    if push_branches != EXPECTED_CI_BRANCHES:
        yield _violation(
            location=f"{location}:on.push.branches",
            cause="CI push branches must equal the released and development lines",
            context=push_branches,
            expected=repr(EXPECTED_CI_BRANCHES),
        )

    pull_request = _mapping(triggers.get("pull_request"))
    pull_request_branches = (
        None if pull_request is None else _string_sequence(pull_request.get("branches"))
    )
    if pull_request_branches != EXPECTED_CI_BRANCHES:
        yield _violation(
            location=f"{location}:on.pull_request.branches",
            cause=(
                "CI pull-request branches must equal the released and development lines"
            ),
            context=pull_request_branches,
            expected=repr(EXPECTED_CI_BRANCHES),
        )

    if "workflow_dispatch" not in triggers:
        yield _violation(
            location=f"{location}:on",
            cause="CI workflow dispatch trigger is missing",
            context=tuple(sorted(triggers)),
            expected="workflow_dispatch trigger",
        )
    if "schedule" in triggers:
        yield _violation(
            location=f"{location}:on.schedule",
            cause="CI must not define a schedule trigger",
            context=triggers["schedule"],
            expected="no schedule trigger",
        )


def _permission_is_writable(value: object) -> bool:
    if isinstance(value, str):
        return value in {"write", "write-all"}
    mapping = _mapping(value)
    if mapping is None:
        return False
    return any(
        isinstance(permission, str) and permission == "write"
        for permission in mapping.values()
    )


def _job_violations(workflow: dict[str, object]) -> Iterator[CiAuthorityViolation]:
    workflow_path = CI_WORKFLOW_RELATIVE_PATH.as_posix()
    if _permission_is_writable(workflow.get("permissions")):
        yield _violation(
            location=f"{workflow_path}:permissions",
            cause="CI permissions must be read-only",
            context=workflow.get("permissions"),
            expected="contents: read with no write permission",
        )

    jobs = _mapping(workflow.get("jobs"))
    if jobs is None:
        yield _violation(
            location=f"{workflow_path}:jobs",
            cause="CI jobs mapping is missing",
            context=workflow.get("jobs"),
            expected="non-empty jobs mapping",
        )
        return

    job_names = frozenset(jobs)
    for job_name, raw_job in jobs.items():
        job = _mapping(raw_job)
        job_location = f"{workflow_path}:job={job_name}"
        if job is None:
            yield _violation(
                location=job_location,
                cause="CI job is not a mapping",
                context=raw_job,
                expected="job mapping",
            )
            continue
        if _permission_is_writable(job.get("permissions")):
            yield _violation(
                location=f"{job_location}:permissions",
                cause="CI permissions must be read-only",
                context=job.get("permissions"),
                expected="no write permission",
            )

        dependencies = _string_sequence(job.get("needs"))
        if job.get("needs") is not None and dependencies is None:
            yield _violation(
                location=f"{job_location}:needs",
                cause="job dependency declaration is invalid",
                context=job.get("needs"),
                expected="job name or list of job names",
            )
        for dependency in dependencies or ():
            if dependency not in job_names:
                yield _violation(
                    location=f"{job_location}:needs",
                    cause="job dependency does not resolve",
                    context=dependency,
                    expected="existing CI job id",
                )

        raw_steps = job.get("steps")
        if not isinstance(raw_steps, list):
            continue
        for step_index, raw_step in enumerate(raw_steps, start=1):
            step = _mapping(raw_step)
            if step is None:
                continue
            step_name = step.get("name")
            step_location = f"{job_location}:step={step_name or step_index}"
            uses = step.get("uses")
            if isinstance(uses, str) and uses.startswith("actions/checkout@"):
                checkout_options = _mapping(step.get("with"))
                checkout_ref = (
                    None if checkout_options is None else checkout_options.get("ref")
                )
                if checkout_ref != EXPECTED_CHECKOUT_REF:
                    yield _violation(
                        location=step_location,
                        cause="checkout must bind to the triggering commit SHA",
                        context=checkout_ref,
                        expected=EXPECTED_CHECKOUT_REF,
                    )
            if isinstance(uses, str) and any(
                fragment in uses for fragment in MUTATION_ACTION_FRAGMENTS
            ):
                yield _violation(
                    location=step_location,
                    cause="CI must not use repository mutation actions",
                    context=uses,
                    expected="read-only validation action",
                )
            run = step.get("run")
            mutation_match = (
                None
                if not isinstance(run, str)
                else MUTATION_COMMAND_PATTERN.search(run)
            )
            if mutation_match is not None:
                yield _violation(
                    location=step_location,
                    cause="CI must not mutate repository refs",
                    context=mutation_match.group(0),
                    expected="read-only validation command",
                )


def _test_input_violations(
    workflow: dict[str, object], repository_root: Path
) -> Iterator[CiAuthorityViolation]:
    jobs = _mapping(workflow.get("jobs"))
    if jobs is None:
        return
    for job_name, raw_job in jobs.items():
        job = _mapping(raw_job)
        if job is None:
            continue
        steps = job.get("steps")
        if not isinstance(steps, list):
            continue
        for raw_step in steps:
            step = _mapping(raw_step)
            if step is None:
                continue
            command = step.get("run")
            if not isinstance(command, str):
                continue
            targets: list[tuple[str, Path]] = []
            section_targets: set[Path] = set()
            if re.search(r"\btest_gate\.py\s+targeted\b", command):
                targets.extend(
                    (target, repository_root / target)
                    for target in re.findall(
                        r"(?:packages|apps)/[\w./-]*tests/[\w./-]+\.py", command
                    )
                )
                section_match = re.search(r"--section\s+([\w-]+)", command)
                if section_match is not None:
                    manifest_path = repository_root / GATES_MANIFEST_RELATIVE_PATH
                    if not manifest_path.is_file():
                        yield _violation(
                            location=f"{CI_WORKFLOW_RELATIVE_PATH}:job={job_name}",
                            cause="CI test section manifest does not exist",
                            context=str(manifest_path),
                            expected=f"the repository {GATES_MANIFEST_RELATIVE_PATH.as_posix()} authority",
                        )
                        continue
                    with manifest_path.open("rb") as source:
                        manifest = tomllib.load(source)
                    targeted = _mapping(manifest.get("targeted"))
                    section = (
                        None
                        if targeted is None
                        else _mapping(targeted.get(section_match.group(1)))
                    )
                    paths = None if section is None else section.get("paths")
                    if isinstance(paths, list):
                        section_targets.update(
                            repository_root / target.split("::", 1)[0]
                            for target in paths
                            if isinstance(target, str)
                        )
                        targets.extend(
                            (target, repository_root / target.split("::", 1)[0])
                            for target in paths
                            if isinstance(target, str)
                        )
            if "--workspace perdura-dashboard-web test" in command:
                targets.extend(
                    (target, repository_root / "apps/dashboard-web" / target)
                    for target in re.findall(r"src/[\w./-]+\.test\.[jt]sx?", command)
                )
            for target, path in targets:
                if not path.is_file() and not (
                    path in section_targets and path.is_dir()
                ):
                    yield _violation(
                        location=f"{CI_WORKFLOW_RELATIVE_PATH}:job={job_name}",
                        cause="CI test input does not exist",
                        context=target,
                        expected="an existing test file or selected manifest directory",
                    )


def _job_run_text(job: dict[str, object]) -> str:
    raw_steps = job.get("steps")
    if not isinstance(raw_steps, list):
        return ""
    commands: list[str] = []
    for raw_step in raw_steps:
        step = _mapping(raw_step)
        if step is None:
            continue
        run = step.get("run")
        if isinstance(run, str):
            commands.append(run)
    return "\n".join(commands)


def _final_validation_violations(
    workflow: dict[str, object],
) -> Iterator[CiAuthorityViolation]:
    workflow_path = CI_WORKFLOW_RELATIVE_PATH.as_posix()
    jobs = _mapping(workflow.get("jobs"))
    if jobs is None:
        return

    manifest = tomllib.loads((REPO_ROOT / GATES_MANIFEST_RELATIVE_PATH).read_text())
    ci_obligations = _mapping(manifest.get("ci_obligations")) or {}
    required_ci_jobs = _string_sequence(ci_obligations.get("required_jobs")) or ()
    if (
        not required_ci_jobs
        or ci_obligations.get("aggregate_job") != FINAL_AGGREGATION_JOB
    ):
        yield _violation(
            location=GATES_MANIFEST_RELATIVE_PATH.as_posix(),
            cause="manifest must own hosted CI obligations and their final aggregator",
            context=ci_obligations,
            expected="ci_obligations.required_jobs and aggregate_job=test-final-coverage",
        )
    required_jobs = (
        FINAL_UNIT_JOB,
        FINAL_INTEGRATION_JOB,
        FINAL_COMPATIBILITY_JOB,
        FINAL_AGGREGATION_JOB,
        *required_ci_jobs,
    )
    resolved_jobs: dict[str, dict[str, object]] = {}
    for job_name in required_jobs:
        job = _mapping(jobs.get(job_name))
        if job is None:
            yield _violation(
                location=f"{workflow_path}:jobs",
                cause="authoritative final validation job is missing",
                context=job_name,
                expected=", ".join(required_jobs),
            )
            continue
        resolved_jobs[job_name] = job

    for job_name in required_ci_jobs:
        job = resolved_jobs.get(job_name)
        if job is not None and "if" in job:
            yield _violation(
                location=f"{workflow_path}:job={job_name}",
                cause="a required hosted job must run on every push and pull request",
                context=job.get("if"),
                expected="no job condition",
            )

    for job_name in ENVIRONMENT_INSTALL_JOBS:
        job = resolved_jobs.get(job_name)
        if job is not None and (
            "test_gate.py ci-environment --marker environment_install"
            not in _job_run_text(job)
            or "if" in job
        ):
            yield _violation(
                location=f"{workflow_path}:job={job_name}",
                cause="real installation coverage must use the manifest selector unconditionally",
                context=_job_run_text(job),
                expected="test_gate.py ci-environment --marker environment_install",
            )
    audit_job = resolved_jobs.get(DEPENDENCY_AUDIT_JOB)
    if audit_job is not None and (
        "uv run --no-sync python .github/ci/checks/run_pip_audit.py"
        not in _job_run_text(audit_job)
        or "if" in audit_job
    ):
        yield _violation(
            location=f"{workflow_path}:job={DEPENDENCY_AUDIT_JOB}",
            cause="dependency audits must block required CI",
            context=_job_run_text(audit_job),
            expected="uv run --no-sync python .github/ci/checks/run_pip_audit.py",
        )

    aggregation_job = resolved_jobs.get(FINAL_AGGREGATION_JOB)
    if aggregation_job is not None:
        dependencies = _string_sequence(aggregation_job.get("needs"))
        expected_dependencies = frozenset(
            (
                FINAL_UNIT_JOB,
                FINAL_INTEGRATION_JOB,
                FINAL_COMPATIBILITY_JOB,
                STATIC_GATE_JOB,
                *(
                    DELEGATED_STATIC_CHECKS[check][0]
                    for check in _delegated_static_checks(workflow)
                    if check in DELEGATED_STATIC_CHECKS
                ),
                *required_ci_jobs,
            )
        )
        if dependencies is None or frozenset(dependencies) != expected_dependencies:
            yield _violation(
                location=f"{workflow_path}:job={FINAL_AGGREGATION_JOB}:needs",
                cause=(
                    "final receipt aggregation must depend on every final shard "
                    "and on the static gate"
                ),
                context=dependencies,
                expected=repr(tuple(sorted(expected_dependencies))),
            )
        raw_aggregation_steps = aggregation_job.get("steps")
        aggregation_steps = (
            raw_aggregation_steps if isinstance(raw_aggregation_steps, list) else []
        )
        for job_name in required_ci_jobs:
            result_expression = "${{ needs." + job_name + ".result }}"
            guarded = False
            for step_value in aggregation_steps or ():
                step = _mapping(step_value)
                if step is None:
                    continue
                environment = _mapping(step.get("env")) or {}
                run = step.get("run")
                if not isinstance(run, str):
                    continue
                guarded = guarded or any(
                    value == result_expression
                    and f'test "${variable}" = success' in run
                    for variable, value in environment.items()
                )
            if not guarded:
                yield _violation(
                    location=f"{workflow_path}:job={FINAL_AGGREGATION_JOB}",
                    cause="required hosted acceptance must pass before final receipt publication",
                    context=job_name,
                    expected=f"blocking success check for {result_expression}",
                )
        token_steps = [
            step
            for value in aggregation_steps
            if (step := _mapping(value)) is not None
            and (environment := _mapping(step.get("env"))) is not None
            and environment.get("GITHUB_TOKEN") == "${{ github.token }}"
        ]
        if len(token_steps) != 1 or "validation_receipt.py combine-final" not in str(
            token_steps[0].get("run", "")
        ):
            yield _violation(
                location=f"{workflow_path}:job={FINAL_AGGREGATION_JOB}",
                cause="read-only provider credential belongs only to final proof observation",
                context=token_steps,
                expected="one combine-final step with GITHUB_TOKEN=${{ github.token }}",
            )
        aggregation_commands = _job_run_text(aggregation_job)
        permissions = _mapping(aggregation_job.get("permissions")) or {}
        if (
            permissions.get("actions") != "read"
            or '--ci-run-id "$GITHUB_RUN_ID"' not in aggregation_commands
        ):
            yield _violation(
                location=f"{workflow_path}:job={FINAL_AGGREGATION_JOB}",
                cause="final completion must observe provider CI results, not local declarations",
                context=aggregation_commands,
                expected='actions: read and combine-final --ci-run-id "$GITHUB_RUN_ID"',
            )
        if aggregation_job.get("if") != "always()":
            yield _violation(
                location=f"{workflow_path}:job={FINAL_AGGREGATION_JOB}",
                cause="slice aggregation must run after missing or failed slices",
                context=aggregation_job.get("if"),
                expected="always()",
            )
        for shard in ("unit", "integration"):
            if (
                f"test_gate.py combine-slices --shard {shard}"
                not in aggregation_commands
            ):
                yield _violation(
                    location=f"{workflow_path}:job={FINAL_AGGREGATION_JOB}",
                    cause="final aggregation must verify every expected slice",
                    context=aggregation_commands,
                    expected=f"test_gate.py combine-slices --shard {shard}",
                )
        if (
            "tools/perdura_development/scripts/validation/validation_receipt.py combine-final"
            not in aggregation_commands
        ):
            yield _violation(
                location=f"{workflow_path}:job={FINAL_AGGREGATION_JOB}",
                cause="final aggregation must publish a combined validation receipt",
                context=aggregation_commands,
                expected="tools/perdura_development/scripts/validation/validation_receipt.py combine-final",
            )

    for shard_job_name in (
        FINAL_UNIT_JOB,
        FINAL_INTEGRATION_JOB,
        FINAL_COMPATIBILITY_JOB,
    ):
        shard_job = resolved_jobs.get(shard_job_name)
        if shard_job is None:
            continue
        shard_commands = _job_run_text(shard_job)
        if shard_job_name != FINAL_COMPATIBILITY_JOB:
            strategy = _mapping(shard_job.get("strategy"))
            planner = _mapping(jobs.get("test-final-slices"))
            shard = "unit" if shard_job_name == FINAL_UNIT_JOB else "integration"
            if (
                strategy is None
                or strategy.get("matrix")
                != f"${{{{ fromJSON(needs.test-final-slices.outputs.{shard}) }}}}"
                or "--slice-index ${{ matrix.slice }} --slices ${{ matrix.slices }}"
                not in shard_commands
                or planner is None
                or f"test_gate.py slice-matrix --shard {shard}"
                not in _job_run_text(planner)
            ):
                yield _violation(
                    location=f"{workflow_path}:job={shard_job_name}",
                    cause="final slices must use the selector matrix and exact slice arguments",
                    context=shard_commands,
                    expected="selector-owned matrix with --slice-index and --slices",
                )
        if "--receipt-output" not in shard_commands:
            yield _violation(
                location=f"{workflow_path}:job={shard_job_name}",
                cause="final shard must publish its validation receipt",
                context=shard_commands,
                expected="tools/perdura_development/scripts/validation/test_gate.py final --receipt-output",
            )

    compatibility_job = resolved_jobs.get(FINAL_COMPATIBILITY_JOB)
    if compatibility_job is not None:
        compatibility_commands = _job_run_text(compatibility_job)
        if "--shard compatibility" not in compatibility_commands:
            yield _violation(
                location=f"{workflow_path}:job={FINAL_COMPATIBILITY_JOB}",
                cause="compatibility final job must run the compatibility shard",
                context=compatibility_commands,
                expected="tools/perdura_development/scripts/validation/test_gate.py final --shard compatibility",
            )


def _browser_preparation_violations(
    workflow: dict[str, object],
) -> Iterator[CiAuthorityViolation]:
    jobs = _mapping(workflow.get("jobs"))
    if jobs is None:
        return
    required = (
        "npm exec --workspace perdura-dashboard-web -- playwright install chromium",
        "uv run playwright install chromium",
        "uv run python -m perdura.infra.setup.playwright_runtime_probe --launch",
    )
    for job_name in (FINAL_UNIT_JOB, FINAL_INTEGRATION_JOB):
        job = _mapping(jobs.get(job_name))
        if job is None:
            continue
        commands = _job_run_text(job)
        test_command = re.search(
            r"\btest_gate\.py\s+(?:targeted|final|ci-environment)\b", commands
        )
        preparation = "" if test_command is None else commands[: test_command.start()]
        for command in required:
            # Exact command lines distinguish the two Playwright dependency trees.
            if re.search(rf"(?m)^\s*{re.escape(command)}\s*$", preparation) is None:
                yield _violation(
                    location=f"{CI_WORKFLOW_RELATIVE_PATH}:job={job_name}",
                    cause="browser CI job must prepare and launch matching Chromium before tests",
                    context=commands,
                    expected=command,
                )


def _pytest_dashboard_dependency_violations(
    workflow: dict[str, object],
) -> Iterator[CiAuthorityViolation]:
    jobs = _mapping(workflow.get("jobs"))
    if jobs is None:
        return
    for job_name, raw_job in jobs.items():
        job = _mapping(raw_job)
        if job is None:
            continue
        commands = _job_run_text(job)
        if (
            "test_gate.py" in commands
            and "mise exec -- just prepare" not in commands.partition("test_gate.py")[0]
        ):
            yield _violation(
                location=f"{CI_WORKFLOW_RELATIVE_PATH}:job={job_name}",
                cause="validation jobs must explicitly prepare their exact-tree inputs",
                context=commands,
                expected="mise exec -- just prepare before test_gate.py",
            )
        test_command = re.search(
            r"\btest_gate\.py\s+(?:targeted|final|ci-environment)\b", commands
        )
        if test_command is None:
            continue
        # Installation supplies the tree; DashboardReleaseInput continues to
        # own build freshness and its concurrency lock.
        dashboard_install = "mise exec node@22.18.0 -- npm ci"
        preparation_commands = commands[: test_command.start()]
        if not any(
            preparation in preparation_commands
            for preparation in (
                dashboard_install,
                "mise exec -- just prepare",
            )
        ):
            yield _violation(
                location=f"{CI_WORKFLOW_RELATIVE_PATH}:job={job_name}",
                cause="pytest job must install Dashboard dependencies before tests",
                context=commands,
                expected=dashboard_install,
            )


def _frontend_browser_preparation_violations(
    workflow_paths: tuple[Path, ...], repository_root: Path
) -> Iterator[CiAuthorityViolation]:
    install = (
        "npm exec --workspace perdura-dashboard-web -- playwright install chromium"
    )
    for path in workflow_paths:
        jobs = _mapping(_load_yaml_mapping(path).get("jobs")) or {}
        for job_name, raw_job in jobs.items():
            job = _mapping(raw_job)
            if job is None:
                continue
            commands = _job_run_text(job)
            test = re.search(
                r"(?m)\bnpm\s+--workspace\s+perdura-dashboard-web\s+(?:run\s+)?test\s*$",
                commands,
            )
            if test is not None and install not in commands[: test.start()]:
                yield _violation(
                    location=f"{path.relative_to(repository_root)}:job={job_name}",
                    cause="frontend CI job must install matching Chromium before tests",
                    context=commands,
                    expected=install,
                )


_LINUX_RUNTIME_JOBS = (
    "test-final-unit",
    "test-final-integration",
    "concurrency-stress-replay",
)


def _linux_runtime_preparation_violations(
    workflow: dict[str, object],
) -> Iterator[CiAuthorityViolation]:
    jobs = _mapping(workflow.get("jobs"))
    if jobs is None:
        return
    installer = "./scripts/install.sh --prepare-system --skip-dashboard"
    probe = "command -v bwrap; bwrap --version"
    for job_name in _LINUX_RUNTIME_JOBS:
        job = _mapping(jobs.get(job_name))
        commands = "" if job is None else _job_run_text(job)
        test = re.search(
            r"\btest_gate\.py\s+(?:targeted|final|ci-environment)\b", commands
        )
        prepared = (
            set()
            if test is None
            else {line.strip() for line in commands[: test.start()].splitlines()}
        )
        if (
            job is None
            or job.get("runs-on") != "ubuntu-latest"
            or installer not in prepared
            or probe not in prepared
        ):
            yield _violation(
                location=f"{CI_WORKFLOW_RELATIVE_PATH}:job={job_name}",
                cause="Linux runtime job must prepare system dependencies before tests",
                context=commands,
                expected=f"{installer}; {probe} on this job's VM before tests",
            )


def _platform_package_manager_violations(
    workflow: dict[str, object],
) -> Iterator[CiAuthorityViolation]:
    jobs = _mapping(workflow.get("jobs"))
    if jobs is None:
        return
    for job_name, (
        platform_name,
        node_name,
        condition,
    ) in PLATFORM_PACKAGE_MANAGER_JOBS.items():
        job = _mapping(jobs.get(job_name))
        commands = "" if job is None else _job_run_text(job)
        if (
            job is None
            or job.get("runs-on") != platform_name
            or "timeout-minutes" not in job
            or job.get("if") != condition
            or "test_gate.py ci-environment --marker platform_package_manager"
            not in commands
            or node_name not in commands
        ):
            yield _violation(
                location=f"{CI_WORKFLOW_RELATIVE_PATH}:job={job_name}",
                cause="platform package-manager job must own one bounded exact node",
                context=commands,
                expected=f"{platform_name} ci-environment --marker platform_package_manager {node_name}",
            )
    linux = _mapping(jobs.get("test-platform-package-manager-linux"))
    linux_commands = "" if linux is None else _job_run_text(linux)
    preparation = (
        "mktemp -d /tmp/",
        'chmod 0755 "$fixture_root"',
        "git clone --no-hardlinks --no-checkout",
        "UV_PYTHON_INSTALL_DIR=$fixture_root/python",
        "UV_MANAGED_PYTHON=1",
        "UV_EXECUTABLE=$fixture_uv",
        "PERDURA_APT_PATH=$PERDURA_APT_ROOT/tools:",
    )
    raw_steps = None if linux is None else linux.get("steps")
    steps = raw_steps if isinstance(raw_steps, list) else []
    apt_steps = tuple(
        step
        for raw_step in steps
        if (step := _mapping(raw_step)) is not None
        and isinstance(step.get("run"), str)
        and "test_controlled_apt_uses_endpoint_grants_and_sessionless_sudo"
        in str(step["run"])
    )
    if (
        not all(fragment in linux_commands for fragment in preparation)
        or not apt_steps
        or any(
            step.get("working-directory") != "${{ env.PERDURA_APT_SOURCE }}"
            or (environment := _mapping(step.get("env"))) is None
            or environment.get("PATH") != "${{ env.PERDURA_APT_PATH }}"
            for step in apt_steps
        )
    ):
        yield _violation(
            location=f"{CI_WORKFLOW_RELATIVE_PATH}:job=test-platform-package-manager-linux",
            cause="Linux package-manager execution inputs require owned temporary ancestry",
            context=linux_commands,
            expected="unique /tmp fixture, managed Python and uv within it, independent committed source, fixture tool PATH and targeted test in that source",
        )
    unprepared_install = "./scripts/install.sh --skip-dashboard"
    unprepared_node = "test_unprepared_linux_runs_unsandboxed.py"
    prepared_install = "./scripts/install.sh --prepare-system --skip-dashboard"
    required = (unprepared_install, unprepared_node, prepared_install)
    if not all(fragment in linux_commands for fragment in required) or not (
        linux_commands.find(unprepared_install)
        < linux_commands.find(unprepared_node)
        < linux_commands.find(prepared_install)
    ):
        yield _violation(
            location=f"{CI_WORKFLOW_RELATIVE_PATH}:job=test-platform-package-manager-linux",
            cause="Linux package-manager gate must test unprepared execution before system preparation",
            context=linux_commands,
            expected="default source install, unprepared public Host test, explicit system preparation, prepared acceptance",
        )
    if "apt-get update" in linux_commands or "apt-get install" in linux_commands:
        yield _violation(
            location=(
                f"{CI_WORKFLOW_RELATIVE_PATH}:job=test-platform-package-manager-linux"
            ),
            cause="CI bootstrap must not perform uncontrolled apt network operations",
            context=linux_commands,
            expected="apt is exercised only by the controlled repository fixture",
        )


def _iter_named_values(value: object, name: str) -> Iterator[object]:
    mapping = _mapping(value)
    if mapping is not None:
        for key, nested_value in mapping.items():
            if key == name:
                nested_versions = _string_sequence(nested_value)
                if nested_versions is None:
                    yield nested_value
                    continue
                yield from nested_versions
                continue
            yield from _iter_named_values(nested_value, name)
        return
    if isinstance(value, list):
        for item in value:
            yield from _iter_named_values(item, name)


def _python_version_violations(
    workflow_paths: tuple[Path, ...],
    repository_root: Path,
) -> Iterator[CiAuthorityViolation]:
    found_version = False
    for workflow_path in workflow_paths:
        payload = _load_yaml_mapping(workflow_path)
        relative_path = workflow_path.relative_to(repository_root).as_posix()
        for version in _iter_named_values(payload, "python-version"):
            found_version = True
            if isinstance(version, str) and "${{" in version:
                continue
            if version != EXPECTED_PYTHON_VERSION:
                yield _violation(
                    location=relative_path,
                    cause="explicit workflow Python version must equal 3.13",
                    context=version,
                    expected=EXPECTED_PYTHON_VERSION,
                )
    if not found_version:
        yield _violation(
            location=".github/workflows",
            cause="workflow Python version authority is absent",
            context="no python-version entries",
            expected=EXPECTED_PYTHON_VERSION,
        )


def _declared_python_paths(repository_root: Path) -> dict[str, tuple[str, ...]]:
    document = tomllib.loads(
        (repository_root / PYPROJECT_RELATIVE_PATH).read_text(encoding="utf-8")
    )
    tool_section = _mapping(document.get("tool")) or {}
    perdura_section = _mapping(tool_section.get("perdura")) or {}
    declared = _mapping(perdura_section.get("python-paths")) or {}
    return {
        name: _string_sequence(declared.get(name)) or ()
        for name in DECLARED_PATH_SET_NAMES
    }


def _declared_path_violations(
    repository_root: Path, gate_text: str
) -> Iterator[CiAuthorityViolation]:
    """`[tool.perdura.python-paths]` is the sole declaration of judged paths.

    Every other statement of the same shape is either read from it or checked
    against it here. Five copies of this list existed before, and a branch that
    renamed a package had to find all five.
    """
    location = PYPROJECT_RELATIVE_PATH.as_posix()
    declared = _declared_python_paths(repository_root)
    empty = tuple(name for name, values in declared.items() if not values)
    if empty:
        yield _violation(
            location=location,
            cause="declared Python path authority is incomplete",
            context=f"empty_sets={empty}",
            expected="[tool.perdura.python-paths] declares source, test and tooling",
        )
        return
    document = tomllib.loads(
        (repository_root / PYPROJECT_RELATIVE_PATH).read_text(encoding="utf-8")
    )
    tool_section = _mapping(document.get("tool")) or {}
    ty_section = _mapping(_mapping(tool_section.get("ty")) or {}) or {}
    ty_include = _string_sequence(
        (_mapping(ty_section.get("src")) or {}).get("include")
    )
    union = tuple(sorted({entry for values in declared.values() for entry in values}))
    if ty_include is None or tuple(sorted(ty_include)) != union:
        yield _violation(
            location=location,
            cause="ty scope is not the declared Python path authority",
            context=f"[tool.ty.src] include={ty_include}",
            expected=f"the union of [tool.perdura.python-paths]: {union}",
        )
    vulture_section = _mapping(tool_section.get("vulture")) or {}
    if "paths" in vulture_section:
        yield _violation(
            location=location,
            cause="vulture restates the declared Python path authority",
            context="[tool.vulture] paths",
            expected="the gate passes [tool.perdura.python-paths] source on the "
            "command line",
        )
    gate_location = GATE_RELATIVE_PATH.as_posix()
    for source_path in declared["source"]:
        if source_path in gate_text:
            yield _violation(
                location=gate_location,
                cause="shared gate carries a copy of a declared source path",
                context=f"path={source_path}",
                expected="read the path set through declared_paths.py",
            )


def _logical_lines(text: str) -> Iterator[str]:
    pending = ""
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if line.endswith("\\"):
            pending = f"{pending} {line[:-1].strip()}".strip()
            continue
        yield f"{pending} {line}".strip() if pending else line
        pending = ""


def _member_gate_regions(gate_text: str) -> Iterator[tuple[str, str]]:
    """Every member region's kind, the word after the marker, and its text."""
    kind: str | None = None
    lines: list[str] = []
    for line in gate_text.splitlines():
        if MEMBER_GATE_BEGIN in line:
            words = line.split(MEMBER_GATE_BEGIN, 1)[1].split()
            kind = words[0] if words else ""
            lines = []
            continue
        if MEMBER_GATE_END in line:
            if kind is not None:
                yield kind, "\n".join(lines)
            kind = None
            continue
        if kind is not None:
            lines.append(line)


def _check_command(line: str) -> str:
    """The command a `run_check <name>` line runs; other lines unchanged."""
    if not line.startswith(RUN_CHECK_PREFIX):
        return line
    _name, _, command = line.removeprefix(RUN_CHECK_PREFIX).partition(" ")
    return command


def _is_command(line: str) -> bool:
    return (
        bool(line)
        and not line.startswith("#")
        and any(token in line for token in ("uv run", "mise exec", "ratchet ", "./"))
    )


def _member_gate_violations(gate_text: str) -> Iterator[CiAuthorityViolation]:
    """A check admitted to the member gate accepts a scope or declares a baseline.

    A check that can do neither is answering a question about the whole tree,
    which is `product` plus the member's delta and therefore not attributable
    to the member; it belongs to the final gate.
    """
    location = GATE_RELATIVE_PATH.as_posix()
    begin_count = gate_text.count(MEMBER_GATE_BEGIN)
    if begin_count == 0 or begin_count != gate_text.count(MEMBER_GATE_END):
        yield _violation(
            location=location,
            cause="member-gate regions are not delimited",
            context=f"begin={begin_count}, end={gate_text.count(MEMBER_GATE_END)}",
            expected=f"matched {MEMBER_GATE_BEGIN} / {MEMBER_GATE_END} markers",
        )
        return
    for kind, region_text in _member_gate_regions(gate_text):
        commands = tuple(
            _check_command(line)
            for line in _logical_lines(region_text)
            if _is_command(line)
        )
        if kind == MEMBER_GATE_WHOLE_TREE_KIND:
            if not commands or not set(commands) <= set(
                MEMBER_GATE_WHOLE_TREE_COMMANDS
            ):
                yield _violation(
                    location=location,
                    cause="member whole-tree region runs other than final's "
                    "whole-tree security commands",
                    context=commands,
                    expected="; ".join(MEMBER_GATE_WHOLE_TREE_COMMANDS),
                )
            continue
        for line in commands:
            if line.startswith(MEMBER_GATE_RATCHET_COMMAND):
                continue
            if MEMBER_GATE_SCOPE_MARKER in line:
                continue
            yield _violation(
                location=location,
                cause="member-gate check neither accepts a scope nor declares a "
                "baseline",
                context=line,
                expected="a narrowed command using a *_SCOPE array, or a ratchet "
                "invocation",
            )


def _gate_violations(gate_text: str) -> Iterator[CiAuthorityViolation]:
    location = GATE_RELATIVE_PATH.as_posix()
    required_expansions = (
        # The development tooling is linted with the packages and their tests.
        # It is not scanned for dead code: these are commands whose entry points
        # a shell line reaches rather than an import, which vulture reads as
        # unreachable, so the vulture and bandit expansions stay on the sources.
        'ruff check "${LINT_PATHS[@]}"',
        'ruff format --check "${LINT_PATHS[@]}"',
        # ty takes no path argument: `[tool.ty.src] include` decides its scope
        # and silently drops anything outside it, so an argument here would
        # claim coverage the command does not have.
        "ty check",
        'vulture "${SOURCE_PATHS[@]}"',
        'bandit -c pyproject.toml -r "${SOURCE_PATHS[@]}"',
    )
    for command in required_expansions:
        if command not in gate_text:
            yield _violation(
                location=location,
                cause="shared gate command does not use the declared source authority",
                context=command,
                expected="command expansion from the declared path authority",
            )

    required_commands = (
        "python tools/perdura_development/scripts/validation/prepared_hooks.py --hook-id typos --all-files",
        "lint-imports",
        "check_python_reachability.py",
        "check_unused_callables.py",
        "python .github/ci/checks/check_secrets.py",
        "mise exec -- actionlint .github/workflows/*.yml",
        "python .github/ci/checks/check_validation_authority.py",
        "npm --prefix apps/dashboard-web run check:dead-code",
        "npm --prefix apps/dashboard-web run check:dead-style",
        "npm --prefix apps/dashboard-web run check:prop-class-axes",
        "npm --prefix apps/dashboard-web run check:dead-surface",
        "npm --prefix apps/dashboard-web run check:constant-surface",
    )
    for command in required_commands:
        if command not in gate_text:
            cause = "shared gate command is missing"
            if "actionlint" in command:
                cause = "shared gate must run pinned actionlint"
            yield _violation(
                location=location,
                cause=cause,
                context=command,
                expected="command owned by the shared local/CI gate",
            )
    if "bandit -c pyproject.toml" not in gate_text:
        yield _violation(
            location=location,
            cause="Bandit must load pyproject.toml policy",
            context="bandit command lacks -c pyproject.toml",
            expected="uv run bandit -c pyproject.toml",
        )


def _delegated_static_checks(workflow: dict[str, object]) -> tuple[str, ...]:
    """The checks the static job's gate invocation leaves out with `--without`."""

    jobs = _mapping(workflow.get("jobs")) or {}
    commands = _job_run_text(_mapping(jobs.get(STATIC_GATE_JOB)) or {})
    invocation = commands.partition(STATIC_GATE_INVOCATION)[2].partition("\n")[0]
    return tuple(re.findall(r"--without\s+(\S+)", invocation))


def _delegated_static_check_violations(
    workflow: dict[str, object],
) -> Iterator[CiAuthorityViolation]:
    """Each check the static job leaves out runs in its own required job."""

    workflow_path = CI_WORKFLOW_RELATIVE_PATH.as_posix()
    jobs = _mapping(workflow.get("jobs")) or {}
    aggregation = _mapping(jobs.get(FINAL_AGGREGATION_JOB)) or {}
    aggregation_needs = _string_sequence(aggregation.get("needs")) or ()
    raw_steps = aggregation.get("steps")
    guards = [
        (_mapping(step.get("env")) or {}, str(step.get("run", "")))
        for value in (raw_steps if isinstance(raw_steps, list) else [])
        if (step := _mapping(value)) is not None
    ]
    for check in _delegated_static_checks(workflow):
        delegated = DELEGATED_STATIC_CHECKS.get(check)
        if delegated is None:
            yield _violation(
                location=f"{workflow_path}:job={STATIC_GATE_JOB}",
                cause="the static job leaves out a check no job is declared to run",
                context=check,
                expected=", ".join(DELEGATED_STATIC_CHECKS),
            )
            continue
        job_name, command = delegated
        job = _mapping(jobs.get(job_name))
        if job is None or "if" in job or command not in _job_run_text(job):
            yield _violation(
                location=f"{workflow_path}:job={job_name}",
                cause="a check left out of the static job must run in its own job on every push",
                context=check,
                expected=f"unconditional job {job_name} running {command}",
            )
        result_expression = "${{ needs." + job_name + ".result }}"
        guarded = any(
            value == result_expression and f'test "${variable}" = success' in run
            for environment, run in guards
            for variable, value in environment.items()
        )
        if job_name not in aggregation_needs or not guarded:
            yield _violation(
                location=f"{workflow_path}:job={FINAL_AGGREGATION_JOB}",
                cause="a check left out of the static job must pass before final receipt publication",
                context=job_name,
                expected=f"needs {job_name} and a blocking success check for {result_expression}",
            )


def _ci_gate_projection_violations(
    workflow: dict[str, object], ci_text: str
) -> Iterator[CiAuthorityViolation]:
    location = CI_WORKFLOW_RELATIVE_PATH.as_posix()
    entrypoint_invocations = ci_text.count(STATIC_GATE_INVOCATION)
    if entrypoint_invocations != 1:
        yield _violation(
            location=location,
            cause="CI must invoke the static gate entrypoint exactly once",
            context=f"occurrences={entrypoint_invocations}",
            expected="one quality-check invocation of test_gate.py static",
        )
    direct_invocations = ci_text.count(
        "./tools/perdura_development/scripts/validation/quality_gate.sh"
    )
    if direct_invocations:
        yield _violation(
            location=location,
            cause="CI must not run the shared gate outside its evidence entrypoint",
            context=f"occurrences={direct_invocations}",
            expected="quality_gate.sh runs only through test_gate.py static",
        )
    # A delegated check's own job runs the gate's command for that check alone.
    jobs = _mapping(workflow.get("jobs")) or {}
    delegated = [
        DELEGATED_STATIC_CHECKS[check]
        for check in _delegated_static_checks(workflow)
        if check in DELEGATED_STATIC_CHECKS
    ]
    for command in SHARED_GATE_COMMANDS:
        allowed = sum(
            _job_run_text(_mapping(jobs.get(job_name)) or {}).count(command)
            for job_name, delegated_command in delegated
            if command in delegated_command
        )
        if ci_text.count(command) > allowed:
            yield _violation(
                location=location,
                cause="CI must not duplicate shared gate commands",
                context=command,
                expected="command exists only in quality_gate.sh",
            )


def _mise_violations(repository_root: Path) -> Iterator[CiAuthorityViolation]:
    mise_path = repository_root / MISE_RELATIVE_PATH
    parsed: object = tomllib.loads(mise_path.read_text(encoding="utf-8"))
    root_mapping = _mapping(parsed)
    settings = None if root_mapping is None else _mapping(root_mapping.get("settings"))
    for setting in ("auto_install", "exec_auto_install"):
        enabled = None if settings is None else settings.get(setting)
        if enabled is not False:
            yield _violation(
                location=f"{MISE_RELATIVE_PATH.as_posix()}:settings.{setting}",
                cause="repository execution must not install shared tools during gates",
                context=enabled,
                expected="false; install tools explicitly while no worker uses them",
            )
    environment = None if root_mapping is None else _mapping(root_mapping.get("env"))
    inherited_auto_install = (
        None if environment is None else environment.get("MISE_AUTO_INSTALL")
    )
    if inherited_auto_install != "0":
        yield _violation(
            location=f"{MISE_RELATIVE_PATH.as_posix()}:env.MISE_AUTO_INSTALL",
            cause="gate subprocesses must not install tools after changing directories",
            context=inherited_auto_install,
            expected='"0"; inherit the installation prohibition outside the repository',
        )
    tools = None if root_mapping is None else _mapping(root_mapping.get("tools"))
    version = None if tools is None else tools.get("actionlint")
    if not isinstance(version, str) or version in {"latest", "stable"}:
        yield _violation(
            location=MISE_RELATIVE_PATH.as_posix(),
            cause="actionlint must be pinned in the repository toolchain",
            context=version,
            expected="explicit actionlint version",
        )


def _script_authority_violations(
    *,
    entry_location: str,
    path_value: str,
    declaration: dict[str, object],
    repository_root: Path,
    gate_text: str,
    selector_path: str | None,
    selector_source: str | None,
) -> Iterator[CiAuthorityViolation]:
    gated = declaration.get("gated")
    if not isinstance(gated, bool):
        yield _violation(
            location=entry_location,
            cause="declared script authority must state gated: true or false",
            context=declaration,
            expected="gated: true|false",
        )
        return
    if not gated:
        reason = declaration.get("reason")
        if not isinstance(reason, str) or not reason.strip():
            yield _violation(
                location=entry_location,
                cause="an authority declared not gated must state why",
                context=declaration,
                expected="a non-empty reason: string",
            )
        return

    script_file = repository_root / path_value
    if not script_file.is_file():
        yield _violation(
            location=entry_location,
            cause="declared authority script does not exist",
            context=path_value,
            expected="an existing repository file",
        )
        return

    if path_value == selector_path:
        # The selector is what runs the gate, not a command the gate runs --
        # the checkable relation points the other way: its own source must
        # invoke the declared gate path.
        selector_own_source = script_file.read_text(encoding="utf-8")
        if GATE_RELATIVE_PATH.as_posix() not in selector_own_source:
            yield _violation(
                location=entry_location,
                cause="the gated selector does not invoke the declared gate",
                context=path_value,
                expected=f"a reference to {GATE_RELATIVE_PATH.as_posix()}",
            )
        return

    # A script authority is enforced when the gate runs it as a command, or
    # when the selector runs it -- directly, or (like validation.receipts)
    # by importing it, which is why the module stem is also a candidate.
    candidates = (path_value, Path(path_value).name, Path(path_value).stem)
    found = any(candidate in gate_text for candidate in candidates)
    if not found and selector_source is not None:
        found = any(candidate in selector_source for candidate in candidates)
    if not found:
        yield _violation(
            location=entry_location,
            cause=(
                "authority declared gated: true does not appear in a "
                "command the gate or the selector runs"
            ),
            context=path_value,
            expected=(
                f"a reference in {GATE_RELATIVE_PATH.as_posix()} or the "
                "validation selector"
            ),
        )


def _declared_authority_violations(
    repository_root: Path, gate_text: str
) -> Iterator[CiAuthorityViolation]:
    """Every script in the gate manifest's `[authorities]` states whether a gate runs it.

    A declared authority is enforced by the gate or the repository-owned
    selector, or its entry says why not. This function carries no exemption
    list of its own -- each entry's own `gated`/`reason` fields are the sole
    source of truth for what is exempt, so a future authority arrives covered
    or declared uncovered rather than silently unobserved.
    """
    manifest_path = repository_root / GATES_MANIFEST_RELATIVE_PATH
    location = manifest_path.as_posix()
    if not manifest_path.is_file():
        yield _violation(
            location=location,
            cause="validation authority manifest does not exist",
            context=str(manifest_path),
            expected=f"the repository {GATES_MANIFEST_RELATIVE_PATH.as_posix()} authority",
        )
        return
    with manifest_path.open("rb") as source:
        manifest = tomllib.load(source)
    authorities = _mapping(manifest.get("authorities"))
    if authorities is None:
        yield _violation(
            location=location,
            cause="gate manifest authorities table is missing",
            context=manifest.get("authorities"),
            expected="an [authorities.<name>] table per declared script",
        )
        return

    selector_declaration = _mapping(authorities.get("selector"))
    selector_path = (
        None if selector_declaration is None else selector_declaration.get("path")
    )
    selector_source: str | None = None
    if isinstance(selector_path, str):
        selector_file = repository_root / selector_path
        if selector_file.is_file():
            selector_source = selector_file.read_text(encoding="utf-8")

    for name, leaf in authorities.items():
        entry_location = f"{location}:authorities.{name}"
        leaf_mapping = _mapping(leaf)
        path_value = None if leaf_mapping is None else leaf_mapping.get("path")
        if leaf_mapping is None or not isinstance(path_value, str):
            yield _violation(
                location=entry_location,
                cause="declared authority does not name its script",
                context=leaf,
                expected="{path = <script>, gated = true|false[, reason = <why not>]}",
            )
            continue
        yield from _script_authority_violations(
            entry_location=entry_location,
            path_value=path_value,
            declaration=leaf_mapping,
            repository_root=repository_root,
            gate_text=gate_text,
            selector_path=selector_path if isinstance(selector_path, str) else None,
            selector_source=selector_source,
        )


def inspect_ci_authority(repository_root: Path) -> tuple[CiAuthorityViolation, ...]:
    resolved_root = repository_root.resolve()
    ci_path = resolved_root / CI_WORKFLOW_RELATIVE_PATH
    gate_path = resolved_root / GATE_RELATIVE_PATH
    workflow_paths = tuple(
        sorted(
            (*ci_path.parent.glob("*.yml"), *ci_path.parent.glob("*.yaml")),
            key=lambda path: path.as_posix(),
        )
    )
    workflow = _load_yaml_mapping(ci_path)
    ci_text = ci_path.read_text(encoding="utf-8")
    gate_text = gate_path.read_text(encoding="utf-8")
    violations = (
        *tuple(_trigger_violations(workflow)),
        *tuple(_job_violations(workflow)),
        *tuple(_test_input_violations(workflow, resolved_root)),
        *tuple(_final_validation_violations(workflow)),
        *tuple(_pytest_dashboard_dependency_violations(workflow)),
        *tuple(_browser_preparation_violations(workflow)),
        *tuple(_frontend_browser_preparation_violations(workflow_paths, resolved_root)),
        *tuple(_platform_package_manager_violations(workflow)),
        *tuple(_linux_runtime_preparation_violations(workflow)),
        *tuple(_python_version_violations(workflow_paths, resolved_root)),
        *tuple(_gate_violations(gate_text)),
        *tuple(_declared_path_violations(resolved_root, gate_text)),
        *tuple(_member_gate_violations(gate_text)),
        *tuple(_ci_gate_projection_violations(workflow, ci_text)),
        *tuple(_delegated_static_check_violations(workflow)),
        *tuple(_mise_violations(resolved_root)),
        *tuple(_declared_authority_violations(resolved_root, gate_text)),
    )
    return tuple(
        sorted(
            violations,
            key=lambda violation: (
                violation.location,
                violation.cause,
                violation.context,
            ),
        )
    )


def _parse_arguments() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Validate exact-SHA, read-only CI, its shared gate, and the "
            f"authority gating {GATES_MANIFEST_RELATIVE_PATH.as_posix()} declares."
        ),
    )
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=REPO_ROOT,
        help="Repository root to validate.",
    )
    return parser.parse_args()


def main() -> int:
    arguments = _parse_arguments()
    violations = inspect_ci_authority(arguments.repo_root)
    if violations:
        for violation in violations:
            print(violation.render(), file=sys.stderr)
        return 1
    print("CI validation authority passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
