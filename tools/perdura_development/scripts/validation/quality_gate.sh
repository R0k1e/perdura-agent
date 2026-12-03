#!/usr/bin/env bash
# The sole definition of which checks static analysis comprises, and of which
# tree each of them is entitled to judge.
#
# The gate takes an explicit scope. `final` judges the whole tree with every
# check, unnarrowed and unratcheted -- it is the guarantee the delivery branch
# receives and this file does not weaken it. `member` judges what one member
# owns: a check that accepts a path scope receives the member's changed paths,
# a check that judges a whole graph or corpus runs under the ratchet against
# the ratchet baseline the Signetum engine hands the member shard as
# `{signetum.ratchet_baseline}` (the latest verified workspace-sync source, or
# the opening base), and a check that can do neither is not a member's question
# at all. Dependency vulnerability audits run in hosted CI, independently of
# local tree validation.
#
# `member --group <name>` runs one group, so each group is its own small
# Signetum shard that judges only its own inputs and is inherited when a fixup
# does not reach them. Without `--group` every member group runs. The changed
# path list is either one path per line or the engine's contribution paths
# document, `{"schema_version": 1, "paths": [...]}`.
#
# `final --without <check>` leaves out one check that hosted CI runs in its own
# job, because its cost does not fit the static shard's bound on a hosted
# runner. Only the checks named in DELEGABLE_CHECKS may be left out, and
# check_validation_authority.py requires the job that runs each one.
#
# Every check prints `check=<name> elapsed_seconds=<s> result=<passed|failed>`.
# A failing check does not stop the others: the gate reports every failure in
# one run and fails once at the end.
#
# Checks inside one invocation run concurrently. Width is the existing allocator
# on that invocation's check count, with no memory reserve of its own. Elapsed
# time starts when the check starts, not while it waits for a worker. The
# generated-client writer finishes before the checks that read it, and the
# generated-artifact writer waits for the checks that read those paths. Baseline
# materialisation has one owner. Signetum shards stay serial: each invocation
# is one shard.
#
# Every path set comes from `[tool.perdura.python-paths]` in the tree being
# judged, read through `declared_paths.py`. This file carries no copy of one
# tree's shape, which is what lets a branch that renames a package pass its own
# gate instead of failing with `E902 No such file or directory` before judging
# anything.
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../../../.." && pwd)"
cd "${REPO_ROOT}"

readonly DECLARED_PATHS="tools/perdura_development/scripts/validation/declared_paths.py"
readonly RATCHET="tools/perdura_development/scripts/validation/ratchet.py"
readonly MEMBER_GROUPS="licenses environment files commits python-graph corpus bandit"
# The Dashboard style reachability check renders the whole Dashboard suite.
readonly DELEGABLE_CHECKS="dead-style"

usage() {
  cat >&2 <<'USAGE'
usage:
  quality_gate.sh final [--without <dead-style>]
  quality_gate.sh member [--group <licenses|environment|files|commits|python-graph|corpus|bandit>]
                         --base <commit-sha> --ratchet-baseline <commit-sha> --changed-paths-file <path>
USAGE
}

SCOPE=""
GROUP=""
BASE=""
RATCHET_BASELINE=""
CHANGED_PATHS_FILE=""
WITHOUT=" "
while [ "$#" -gt 0 ]; do
  case "$1" in
    member | final)
      SCOPE="$1"
      shift
      ;;
    --group)
      GROUP="${2:-}"
      shift 2
      ;;
    --base)
      BASE="${2:-}"
      shift 2
      ;;
    --ratchet-baseline)
      RATCHET_BASELINE="${2:-}"
      shift 2
      ;;
    --changed-paths-file)
      CHANGED_PATHS_FILE="${2:-}"
      shift 2
      ;;
    --without)
      if [[ " ${DELEGABLE_CHECKS} " != *" ${2:-} "* ]]; then
        echo "quality_gate.sh: --without names one delegable check: ${DELEGABLE_CHECKS}" >&2
        usage
        exit 2
      fi
      WITHOUT="${WITHOUT}${2} "
      shift 2
      ;;
    *)
      echo "quality_gate.sh: unknown argument: $1" >&2
      usage
      exit 2
      ;;
  esac
done

if [ -z "${SCOPE}" ]; then
  echo "quality_gate.sh: a scope is required" >&2
  usage
  exit 2
fi
if [ "${SCOPE}" = "member" ] && { [ -z "${BASE}" ] || [ -z "${RATCHET_BASELINE}" ] || [ -z "${CHANGED_PATHS_FILE}" ]; }; then
  echo "quality_gate.sh: member scope requires --base, --ratchet-baseline and --changed-paths-file" >&2
  usage
  exit 2
fi
if [ "${SCOPE}" = "member" ] && [ ! -f "${CHANGED_PATHS_FILE}" ]; then
  echo "quality_gate.sh: changed path list not found: ${CHANGED_PATHS_FILE}" >&2
  exit 2
fi
if [ "${WITHOUT}" != " " ] && [ "${SCOPE}" != "final" ]; then
  echo "quality_gate.sh: --without applies to the final scope" >&2
  usage
  exit 2
fi
if [ -n "${GROUP}" ] && { [ "${SCOPE}" != "member" ] || [[ " ${MEMBER_GROUPS} " != *" ${GROUP} "* ]]; }; then
  echo "quality_gate.sh: --group names one member group: ${MEMBER_GROUPS}" >&2
  usage
  exit 2
fi

# Whether the member group named runs in this invocation.
group() {
  [ -z "${GROUP}" ] || [ "${GROUP}" = "$1" ]
}

FAILED=()
JOB_FILE="$(mktemp)"
STATUS_FILE="$(mktemp)"
COMMIT_MESSAGE_FILE=""
SETTLED=0
CHECK_NEEDS=""
cleanup() {
  rm -f "${JOB_FILE}" "${STATUS_FILE}" ${COMMIT_MESSAGE_FILE:+"${COMMIT_MESSAGE_FILE}"}
}
trap cleanup EXIT

# Record one check. The command stays a literal `run_check` line so the
# environment audit still sees it. CHECK_NEEDS is the previous line, never a
# prefix of this one. Timing starts inside the scheduler, when the process does.
run_check() {
  local name="$1"
  local needs="${CHECK_NEEDS-}"
  local arg need kept
  CHECK_NEEDS=""
  shift
  if [[ "${WITHOUT}" == *" ${name} "* ]]; then
    echo "check=${name} elapsed_seconds=0.000 result=delegated"
    return
  fi
  # A check left out of this invocation is no dependency of the others.
  kept=""
  for need in ${needs//,/ }; do
    if [[ "${WITHOUT}" != *" ${need} "* ]]; then
      kept="${kept:+${kept},}${need}"
    fi
  done
  needs="${kept}"
  # `ratchet` is a shell function. The scheduler executes a program, so record
  # the command that function runs.
  if [ "${1-}" = "ratchet" ]; then
    shift
    set -- uv run --no-sync python "${RATCHET}" --base "${RATCHET_BASELINE}" --tool "$@"
  fi
  for arg in "$@"; do
    case "${arg}" in
      *$'\n'*)
        echo "quality_gate.sh: check ${name} has a newline in an argument" >&2
        exit 2
        ;;
    esac
  done
  {
    printf '%s\n' "${name}" "${needs}" "$#"
    for arg in "$@"; do
      printf '%s\n' "${arg}"
    done
  } >> "${JOB_FILE}"
}

# Run every recorded check. A second call is a no-op. A scheduler failure is
# itself a failed check and is not combined with a partial status file.
settle() {
  local status name
  if [ "${SETTLED}" -eq 1 ]; then
    return
  fi
  SETTLED=1
  if [ ! -s "${JOB_FILE}" ]; then
    return
  fi
  set +e
  uv run --no-sync python tools/perdura_development/scripts/validation/static_schedule.py \
    --jobs "${JOB_FILE}" --status "${STATUS_FILE}"
  status=$?
  set -e
  if [ "${status}" -ne 0 ] || [ ! -f "${STATUS_FILE}" ]; then
    FAILED+=("static-schedule")
    return
  fi
  while IFS= read -r name; do
    if [ -n "${name}" ]; then
      FAILED+=("${name}")
    fi
  done < "${STATUS_FILE}"
}

nothing_to_judge() {
  echo "check=$1 elapsed_seconds=0.000 result=nothing-to-judge"
}

finish() {
  settle
  if [ "${#FAILED[@]}" -gt 0 ]; then
    echo "quality_gate.sh scope=${SCOPE} group=${GROUP:-all} result=failed failed=${FAILED[*]}" >&2
    exit 1
  fi
  echo "quality_gate.sh scope=${SCOPE} group=${GROUP:-all} result=passed"
  exit 0
}

COLLECTED=()
collect() {
  local output line
  output="$("$@")"
  COLLECTED=()
  while IFS= read -r line; do
    if [ -n "${line}" ]; then
      COLLECTED+=("${line}")
    fi
  done <<<"${output}"
}

declared_roots() {
  collect uv run --no-sync python "${DECLARED_PATHS}" roots "$@"
}

changed_files() {
  collect uv run --no-sync python "${DECLARED_PATHS}" files \
    --changed-paths-file "${CHANGED_PATHS_FILE}" "$@"
}

declared_roots --set source
SOURCE_PATHS=("${COLLECTED[@]}")
declared_roots --set source --set test --set tooling
LINT_PATHS=("${COLLECTED[@]}")

if [ "${SCOPE}" = "member" ]; then
  changed_files --set source --set test --set tooling --suffix .py
  PYTHON_SCOPE=("${COLLECTED[@]}")
  changed_files --under .
  CHANGED_SCOPE=("${COLLECTED[@]}")
  changed_files --under .github/workflows --suffix .yml
  WORKFLOW_SCOPE=("${COLLECTED[@]}")
  changed_files --set test --suffix .py
  TEST_SCOPE=("${COLLECTED[@]}")
  # The wall-clock budget check also judges the Dashboard's tests and browser
  # flows; it keeps only the files it judges from what it is handed.
  changed_files --under apps/dashboard-web/src --under apps/dashboard-web/tests \
    --under apps/dashboard-web/fixtures/verify.mjs
  WALL_CLOCK_SCOPE=("${TEST_SCOPE[@]}" "${COLLECTED[@]}")
  # Every input the dependency license policy reads.
  changed_files --under uv.lock --under package-lock.json --under package.json \
    --under apps/dashboard-web/package.json --under apps/dashboard-desktop \
    --under apps/dashboard-web/vendor/plugin-ui --under apps/dashboard-web/scripts/plugin-ui-assets.mjs \
    --under release --under mise.toml \
    --under .github/ci/checks/check_dependency_licenses.mjs
  LICENSE_SCOPE=("${COLLECTED[@]}")
  # Launch-contract tooling the local-gate-environment audit always reads.
  changed_files --under tools/perdura_development/scripts \
    --under .github/ci/checks/check_local_gate_environment.py
  LAUNCH_TOOLING_SCOPE=("${COLLECTED[@]}")
else
  PYTHON_SCOPE=()
  CHANGED_SCOPE=()
  WORKFLOW_SCOPE=()
  TEST_SCOPE=()
  WALL_CLOCK_SCOPE=()
  LICENSE_SCOPE=()
  LAUNCH_TOOLING_SCOPE=()
fi

# One check, run on this tree and its ratchet baseline, failing only on what
# this tree introduced. `--summary-line` names an output line that states a
# total or a banner rather than a finding: those differ between any two trees
# and would otherwise report every finding as new.
ratchet() {
  local tool="$1"
  shift
  uv run --no-sync python "${RATCHET}" --base "${RATCHET_BASELINE}" --tool "${tool}" "$@"
}

if [ "${SCOPE}" = "final" ]; then
  run_check licenses mise exec -- node .github/ci/checks/check_dependency_licenses.mjs
  run_check local-gate-environment uv run --no-sync python .github/ci/checks/check_local_gate_environment.py
  # The final graph is check-only. In particular, do not invoke pre-commit's
  # whitespace or EOF fixers here: those hooks rewrite the checkout and make a
  # passing validation change the object it was supposed to judge.
  run_check diff-check git diff --check
  run_check check-yaml uv run --no-sync python tools/perdura_development/scripts/validation/prepared_hooks.py --hook-id check-yaml --all-files
  run_check large-files uv run --no-sync python tools/perdura_development/scripts/validation/prepared_hooks.py --hook-id check-added-large-files --all-files
  run_check ruff-check uv run --no-sync ruff check "${LINT_PATHS[@]}"
  run_check ruff-format uv run --no-sync ruff format --check "${LINT_PATHS[@]}"
  run_check typos uv run --no-sync python tools/perdura_development/scripts/validation/prepared_hooks.py --hook-id typos --all-files
  run_check actionlint mise exec -- actionlint .github/workflows/*.yml
  run_check banned-suffixes uv run --no-sync python .github/ci/checks/check_banned_suffixes.py
  run_check test-module-names uv run --no-sync python .github/ci/checks/check_test_module_names.py
  run_check test-private-access uv run --no-sync python tools/perdura_development/scripts/validation/check_test_private_access.py
  run_check test-wall-clock-budgets uv run --no-sync python .github/ci/checks/check_test_wall_clock_budgets.py
else
  if group licenses; then
    if [ "${#LICENSE_SCOPE[@]}" -gt 0 ]; then
      # The policy reads the whole dependency graph, so it runs whole only
      # when one of its declared inputs changed.
      # MEMBER-GATE BEGIN whole-tree -- every command here is final's own.
      run_check licenses mise exec -- node .github/ci/checks/check_dependency_licenses.mjs
      # MEMBER-GATE END
    else
      nothing_to_judge licenses
    fi
  fi
  if group environment; then
    if [ "${#TEST_SCOPE[@]}" -gt 0 ] || [ "${#LAUNCH_TOOLING_SCOPE[@]}" -gt 0 ]; then
      # MEMBER-GATE BEGIN narrowed -- the changed test modules and the fixed check-only roots.
      run_check local-gate-environment uv run --no-sync python .github/ci/checks/check_local_gate_environment.py --tests "${TEST_SCOPE[@]}"
      # MEMBER-GATE END
    else
      nothing_to_judge local-gate-environment
    fi
  fi
  if group files; then
    if [ "${#CHANGED_SCOPE[@]}" -gt 0 ]; then
      # MEMBER-GATE BEGIN narrowed -- every command here receives a path scope.
      run_check check-yaml uv run --no-sync python tools/perdura_development/scripts/validation/prepared_hooks.py --hook-id check-yaml --files "${CHANGED_SCOPE[@]}"
      run_check large-files uv run --no-sync python tools/perdura_development/scripts/validation/prepared_hooks.py --hook-id check-added-large-files --files "${CHANGED_SCOPE[@]}"
      run_check typos uv run --no-sync python tools/perdura_development/scripts/validation/prepared_hooks.py --hook-id typos --files "${CHANGED_SCOPE[@]}"
      run_check secrets uv run --no-sync python .github/ci/checks/check_secrets.py --files "${CHANGED_SCOPE[@]}"
      run_check public-tree uv run --no-sync python .github/ci/checks/check_publish_facing_identity.py \
        --check-public-tree --files "${CHANGED_SCOPE[@]}"
      run_check public-command-references uv run --no-sync python .github/ci/checks/check_public_command_references.py \
        --files "${CHANGED_SCOPE[@]}"
      # MEMBER-GATE END
    fi
    if [ "${#PYTHON_SCOPE[@]}" -gt 0 ]; then
      # MEMBER-GATE BEGIN narrowed -- every command here receives a path scope.
      run_check ruff-check uv run --no-sync ruff check "${PYTHON_SCOPE[@]}"
      run_check ruff-format uv run --no-sync ruff format --check "${PYTHON_SCOPE[@]}"
      # check_banned_suffixes owns its own scope and drops anything outside it,
      # so the whole changed Python set is a safe narrowing argument.
      run_check banned-suffixes uv run --no-sync python .github/ci/checks/check_banned_suffixes.py "${PYTHON_SCOPE[@]}"
      # MEMBER-GATE END
    fi
    if [ "${#TEST_SCOPE[@]}" -gt 0 ]; then
      # MEMBER-GATE BEGIN narrowed -- the changed test modules against every test module.
      run_check test-module-names uv run --no-sync python .github/ci/checks/check_test_module_names.py "${TEST_SCOPE[@]}"
      run_check test-private-access uv run --no-sync python tools/perdura_development/scripts/validation/check_test_private_access.py "${TEST_SCOPE[@]}"
      # MEMBER-GATE END
    fi
    if [ "${#WALL_CLOCK_SCOPE[@]}" -gt 0 ]; then
      # MEMBER-GATE BEGIN narrowed -- the changed tests, Python and Dashboard.
      run_check test-wall-clock-budgets uv run --no-sync python .github/ci/checks/check_test_wall_clock_budgets.py "${WALL_CLOCK_SCOPE[@]}"
      # MEMBER-GATE END
    fi
    if [ "${#WORKFLOW_SCOPE[@]}" -gt 0 ]; then
      # MEMBER-GATE BEGIN narrowed -- every command here receives a path scope.
      run_check actionlint mise exec -- actionlint "${WORKFLOW_SCOPE[@]}"
      # MEMBER-GATE END
    fi
    if [ "${#CHANGED_SCOPE[@]}" -eq 0 ]; then
      nothing_to_judge files
    fi
  fi
fi

# Message scope is a commit range, independent of changed path selection.
# Each commit is judged by its own message and diff, even after hook bypass.
if [ "${SCOPE}" = "member" ]; then
  if group commits; then
    run_check commit-messages uv run --no-sync python .github/ci/checks/check_commit_message_format.py --range="${BASE}..HEAD" --first-parent
  fi
else
  # The checker applies the rule's effective committer date to the non-merge
  # commits contributed beyond the published delivery branch. A shallow
  # checkout without that ref can judge only HEAD.
  DELIVERY_BRANCH="$(uv run --no-sync python -c 'from tools.perdura_development.scripts.validation.repository_manifest import DELIVERY_BRANCH; print(DELIVERY_BRANCH)')"
  if git rev-parse --verify --quiet "${DELIVERY_BRANCH}" >/dev/null; then
    run_check commit-messages uv run --no-sync python .github/ci/checks/check_commit_message_format.py --range="${DELIVERY_BRANCH}..HEAD"
  else
    COMMIT_MESSAGE_FILE="$(mktemp)"
    git log -1 --format=%B > "${COMMIT_MESSAGE_FILE}"
    run_check commit-messages uv run --no-sync python .github/ci/checks/check_commit_message_format.py "${COMMIT_MESSAGE_FILE}" --ref=HEAD
  fi
fi

# Whole-graph and whole-corpus checks. None of them accepts a path scope:
# whether a symbol is dead, whether a decision link dangles, and whether the
# import graph is legal are properties of the tree rather than of a file. In
# `final` each judges the tree outright; in `member` each is compared with its
# own result on the ratchet baseline, which ratchet.py caches per base commit.
#
# `[tool.ty.src] include` decides what ty checks; a path argument outside it is
# silently dropped, so passing one states a coverage this command does not
# have. The test tree is in that scope. Its remaining diagnostics are declared
# as warnings in pyproject.toml so bringing it into scope did not turn every
# commit red at once; they print on every run, and `uv run ty check
# --error-on-warning` is the whole list still to clear.
if [ "${SCOPE}" = "final" ]; then
  run_check ty uv run --no-sync ty check --exit-zero-on-warning
  run_check vulture uv run --no-sync vulture "${SOURCE_PATHS[@]}"
  run_check unused-callables uv run --no-sync python .github/ci/checks/check_unused_callables.py
  run_check lint-imports uv run --no-sync lint-imports
  run_check architecture-boundaries uv run --no-sync python .github/ci/checks/check_architecture_boundaries.py
  run_check python-reachability uv run --no-sync python .github/ci/checks/check_python_reachability.py
  run_check test-subprocess-environment uv run --no-sync python .github/ci/checks/check_test_subprocess_environment.py
  run_check abi-reachability uv run --no-sync python tools/perdura_development/scripts/audits/audit_abi_reachability.py \
    --fail-on-findings
  run_check validation-authority uv run --no-sync python .github/ci/checks/check_validation_authority.py
  # Native historical packages retain their structural checker. The installed
  # Skill qualifies new change records through its own lifecycle.
  run_check change-traceability uv run --no-sync python .github/ci/checks/check_change_traceability.py
  run_check doc-symbols uv run --no-sync python .github/ci/checks/check_doc_symbols.py
  run_check case-collisions uv run --no-sync python .github/ci/checks/check_case_collisions.py
  run_check doc-links uv run --no-sync python .github/ci/checks/check_doc_links.py
  run_check public-command-references uv run --no-sync python .github/ci/checks/check_public_command_references.py
else
  if group python-graph; then
    # MEMBER-GATE BEGIN ratcheted -- every command here declares a baseline.
    run_check ty ratchet ty --summary-line '^Found [0-9]+ diagnostic' \
      --summary-line '^All checks passed' -- ty check --output-format concise --exit-zero-on-warning
    run_check vulture ratchet vulture -- vulture @source
    run_check unused-callables ratchet unused-callables -- python .github/ci/checks/check_unused_callables.py
    run_check lint-imports ratchet lint-imports --summary-line '^Contracts: ' --summary-line '^Analyzed ' \
      -- lint-imports
    run_check architecture-boundaries ratchet architecture-boundaries -- python .github/ci/checks/check_architecture_boundaries.py
    run_check python-reachability ratchet python-reachability -- python .github/ci/checks/check_python_reachability.py
    run_check test-subprocess-environment ratchet test-subprocess-environment \
      -- python .github/ci/checks/check_test_subprocess_environment.py
    # Ratcheted with the same baseline-aware form `final` uses above, so the
    # member and final invocations of this check are the same command and a
    # finding the baseline excuses never appears in either side's finding set.
    run_check abi-reachability ratchet abi-reachability \
      --summary-line '^public ABI symbols:' \
      --summary-line '^reachable from production:' \
      --summary-line '^reachable only via tests:' \
      --summary-line '^unreachable:' \
      --summary-line '^=== ' \
      --summary-line '\([0-9]+\)$' \
      -- python tools/perdura_development/scripts/audits/audit_abi_reachability.py \
      --fail-on-findings
    # MEMBER-GATE END
  fi
  if group corpus; then
    # MEMBER-GATE BEGIN ratcheted -- every command here declares a baseline.
    run_check validation-authority ratchet validation-authority \
      -- python .github/ci/checks/check_validation_authority.py
    run_check change-traceability ratchet change-traceability \
      -- python .github/ci/checks/check_change_traceability.py
    run_check doc-symbols ratchet doc-symbols -- python .github/ci/checks/check_doc_symbols.py
    run_check case-collisions ratchet case-collisions -- python .github/ci/checks/check_case_collisions.py
    run_check doc-links ratchet doc-links -- python .github/ci/checks/check_doc_links.py
    # MEMBER-GATE END
  fi
fi

# The reference matrix is a current-tree invariant, including on a member.
# It never ratchets missing names against a previously broken rendering.
# Final always renders. A member corpus run may reuse a successful exact-input
# result; the script's own default, without this flag, still renders.
if [ "${SCOPE}" = "final" ]; then
  run_check prompt-references uv run --no-sync python tools/perdura_development/scripts/validation/check_prompt_references.py
elif group corpus; then
  run_check prompt-references uv run --no-sync python tools/perdura_development/scripts/validation/check_prompt_references.py --reuse-success
fi

if [ "${SCOPE}" = "member" ]; then
  if group bandit; then
    # The member runs final's own whole-tree Bandit command, which reuses an
    # exact-input success.
    # MEMBER-GATE BEGIN whole-tree -- every command here is final's own.
    run_check bandit uv run --no-sync python tools/perdura_development/scripts/validation/validation_cache.py bandit -c pyproject.toml -r "${SOURCE_PATHS[@]}"
    # MEMBER-GATE END
  fi
  finish
fi

# Everything below neither accepts a path scope nor reports a comparable
# finding set, or reads state outside the tree entirely. A member cannot close
# while an advisory published this morning is red, and a member that touched no
# generated contract cannot be the one to notice the whole tree's npm lockfile
# is platform-incomplete. These are the tree's questions, so `final` is where
# they are asked.

# Generated artifacts are derived from the contracts, so a contract change that
# skips regeneration leaves the OpenAPI document, the Remote SDK and the browser
# client describing a shape the server no longer serves. Readers of those paths
# finish first. The Dashboard client is a different tree and has no such edge.
CHECK_NEEDS=licenses,local-gate-environment,diff-check,check-yaml,large-files,ruff-check,ruff-format,typos,actionlint,banned-suffixes,test-module-names,test-private-access,ty,vulture,unused-callables,lint-imports,architecture-boundaries,python-reachability,test-subprocess-environment,abi-reachability,validation-authority,change-traceability,doc-symbols,case-collisions,doc-links,prompt-references
run_check generated-artifacts uv run --no-sync python .github/ci/checks/check_generated_artifacts.py
run_check generated-api mise exec -- npm --prefix apps/dashboard-web run generate:api:check

# The pre-commit hook only sees a lockfile an author actually touched, so a lock
# that is already platform-incomplete stays invisible to it. Here it is checked
# unconditionally: a lock missing its macOS/Windows native bindings installs
# cleanly on Linux and only breaks on the platform CI does not build on.
run_check npm-lockfiles uv run --no-sync python .github/ci/checks/check_npm_lockfiles.py package-lock.json

# The dashboard's dead-code, dead-style, and reachability checks are whole
# frontend-graph analyses with no path-scoped invocation, and the ratchet's
# base-tree materialisation only prepares a Python environment (it symlinks
# `.venv`, never installs `node_modules`), so there is nothing for these to
# run against on the base side of a comparison. `final` is where they run.
# generated-api writes the Dashboard client. These readers wait even when that
# write failed, and their own failures are still reported.
CHECK_NEEDS=generated-api
run_check dead-code mise exec -- npm --prefix apps/dashboard-web run check:dead-code
CHECK_NEEDS=generated-api
run_check dead-style mise exec -- npm --prefix apps/dashboard-web run check:dead-style
run_check dashboard-styles mise exec -- npm --prefix apps/dashboard-web run check:styles
run_check dashboard-stylelint mise exec -- npm --prefix apps/dashboard-web run check:stylelint
CHECK_NEEDS=generated-api
run_check prop-class-axes mise exec -- npm --prefix apps/dashboard-web run check:prop-class-axes
CHECK_NEEDS=generated-api
run_check dead-surface mise exec -- npm --prefix apps/dashboard-web run check:dead-surface
CHECK_NEEDS=generated-api
run_check constant-surface mise exec -- npm --prefix apps/dashboard-web run check:constant-surface
# A hand-authored layout fixture must mirror the DOM production renders.
# Invoked by path rather than through an npm script so that
# `tools/perdura_development/config/test-gates.toml`'s
# `[authorities.fixture_dom_mirror]` entry can declare `gated = true` and have
# check_validation_authority.py verify that declaration against this file's own
# text; the checker derives its project root from its own location and needs no
# working directory.
CHECK_NEEDS=generated-api
run_check fixture-dom-mirror mise exec -- node apps/dashboard-web/scripts/check-fixture-dom-mirror.mjs

CHECK_NEEDS=generated-artifacts,generated-api
run_check secrets uv run --no-sync python .github/ci/checks/check_secrets.py
run_check persisted-declarations uv run --no-sync python .github/ci/checks/check_persisted_declarations.py
# The public-tree privacy rules judge every tracked file here; the member gate
# above ran them on CHANGED_SCOPE. Both writers have finished, failed or not.
CHECK_NEEDS=generated-artifacts,generated-api
run_check public-tree uv run --no-sync python .github/ci/checks/check_publish_facing_identity.py --check-public-tree
# bandit reads its policy from [tool.bandit] in pyproject.toml (bandit does not
# auto-discover pyproject, so -c is required). That policy defers the checks that
# overlap ruff's active flake8-bandit "S" rules to ruff, the single security-lint
# authority; bandit still enforces every non-overlapping check. It reads the
# Python tree generated-artifacts rewrites, and not the Dashboard client.
CHECK_NEEDS=generated-artifacts
run_check bandit uv run --no-sync python tools/perdura_development/scripts/validation/validation_cache.py bandit -c pyproject.toml -r "${SOURCE_PATHS[@]}"

finish
