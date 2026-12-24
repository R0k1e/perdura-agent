# Validation and receipts

## Responsibility boundary

This boundary owns test selection, partitioning, evidence identity, static
checks and CI validation authority. Product behavior remains with the owning
runtime boundary. [Contribution workflow](delivery-protocol.md) describes how
fork contributors propose changes against `main`.

## Contributor entrypoints

Use the toolchain declared in `mise.toml` and the setup in
[CONTRIBUTING.md](../../CONTRIBUTING.md). Public contribution validation has no
workspace-registration requirement. Run affected product contracts with:

```bash
mise exec -- just prepare
mise exec -- just targeted packages/perdura/tests/unit
mise exec -- just static
```

Choose the specific files or pytest nodes relevant to the change. `targeted`
executes the existing selector's explicit-path route; `static` runs the
repository's static authorities. The recipes preserve the selector's exit
status. Targeted runs create diagnostic feedback and do not publish delivery
receipts. Report exact commands, outcomes and unavailable evidence in the
pull request. Hosted CI validates the complete proposed tree.

The repository disables Mise automatic installation for execution and tasks,
and exports that prohibition to subprocesses even outside the repository.
Tool installation is an explicit `mise install` operation performed only when
no gate or worker uses that installation; dependency `prepare` does not repair
Mise tools. An isolated-HOME probe resolves installed executable paths before
clearing its environment and invokes those paths without re-entering Mise.
Sharing Mise tool data with a separate cache is unsafe: an incomplete marker
in that cache makes an existing tool eligible for replacement. The validation
authority checks the repository's automatic-install settings.

`prepare` is the explicit installation boundary. It prepares locked Python,
npm and Cargo dependencies, all configured hook environments, Dashboard
inputs and the source-identified sealed sandbox runtime. Check-time preparation
validates those identities and may copy prepared bytes into a detached tree
or bind that tree's `commit-msg`, `pre-commit` and `reference-transaction`
hooks to their already published deployment;
it cannot invoke installers or build a missing runtime. When no prepared
Dashboard bundle matches the checkout's Dashboard source, it builds one from the
already prepared npm dependencies and publishes it for other checkouts. Other
missing or stale inputs require another explicit preparation, except in the
maintainer gates' prepare step, which passes `--rebuild-stale`: there a stale
input is rebuilt by the same locked commands `prepare` runs, each rebuild is
logged with its cause, and a tree with unstaged or untracked changes refuses
before anything is rebuilt. Tests and checks still install nothing. Copied editable environments are
rebound to the checkout being checked, so detached validation imports its own
source. Materialized dependency copies receive fresh access and modification
times without following symlinks: system temporary-file cleaners must not treat
new consumers as old files because a CoW clone retained the source timestamps.

Preparation records the sealed runtime key it proved in the checkout's Git
administrative directory. Preparation and test gates hold a shared lease on
the repository's runtime cache before preflight and through worker use. A
consumer that has accepted a published runtime also holds its per-entry
reader lease. Per-entry build locks keep their inode across eviction so an
already-open waiter and a later builder continue to synchronize.

Repository maintenance can reclaim prepared runtimes with
`mise exec -- uv run --no-sync python tools/perdura_development/scripts/prepare_worktree.py --worktree . --prune-runtime-cache`.
This command leaves each worktree's recorded runtime and the eight most
recent unreferenced entries available. It refuses while a preparation or
gate uses the cache, or while an existing worktree has no proven identity.
The same command retires download and wheel build inputs above 2 GiB
when no environment builder uses them.
Run it from a toolchain that uses these leases, after any earlier validation
processes that predate the leases have exited.

[`tools/perdura_development/config/test-gates.toml`](../../tools/perdura_development/config/test-gates.toml)
owns test sections, contract families, changed impacts, the shared worker
budget and final shards. The member
integration shard runs the families declared for the member's own changed
paths, plus its changed files in the integration partition. Declared family
impacts keep their families, and the line record adds to them. Other governed
source paths, and test helpers, conftest modules and fixtures, are first
decided by the line record of the newest ancestor of the member's base: the test files that executed a changed
line or its neighbours, or opened a changed data file, run, with every
integration file the record does not name and every file it could not
observe. A module the sandbox Task interpreter can load, computed statically
from the declared sandbox entries, and a change the record cannot map follow
imports instead, as does every path when no current record exists: such a
path selects the integration test files that reach it through the committed
import graph, not those files' whole families. The final gate's integration
partition records and publishes the record for the tree it ran on, whether or
not its tests passed; recording changes no product or sandbox code.
Dashboard web changes select the public API and the family that exercises
the Dashboard's Plugin Frame in a browser. A global input or a governed
source path with no reliable family evidence selects every family. The shard
prints the path and reason for each fallback and skips pytest when it selects
no files. After a passing ready, a follow-up selects only from the paths
changed since that pass, and the rest of the earlier evidence is inherited; a
failed run leaves its paths owed. The member front-end shard runs the
Dashboard tests `vitest related` reaches from the member's Dashboard files and
generated clients, inherits the same way, and skips without a Dashboard or
client schema path. Final runs the complete integration partition and the
whole front-end suite.
Unit, integration and compatibility take one width from that project budget:
effective CPU capacity, how many of the shared 2048 MiB worker reserve live
memory can afford, the declared ceiling, and `SIGNETUM_VALIDATION_WORKER_LIMIT`
when the operator sets a positive decimal integer. Effective CPUs respect
affinity and every visible ancestor's cgroup CPU quota. Live memory is host
availability tightened by each published cgroup memory limit on the process
and its ancestors, on platforms that expose one. The final pytest
shards leave worker counts unset, so the engine applies no second resource cap.
Startup load is printed with the allocation and does not change the width. A
section declared with zero workers stays serial. The final front-end suite
runs in full when the delivery diff touches the front end or a backend API
shape or contains an unclassified path, and is
not executed when every path is classified as leaving the front end unchanged.
A desktop native source is unclassified: it owns commands and serialized
status the dashboard consumes. The suite runner,
`tools/perdura_development/scripts/validation/test_gate.py`, is relevant on
its own; other files in that validation directory are not. A documentation-only
path, including a desktop markdown file, still leaves the suite unrequired.
An unreadable diff runs it. Desktop in that phase still runs. Pytest reuses
assertion-rewritten bytecode of unchanged repository modules and loads the
Feishu SDK and LiteLLM on first use. Integration exercises deadline, process,
browser-close and launchd behavior with test-controlled inputs and hang
backstops. Source-install scenarios clone one prepared checkout skeleton.

[`test_gate.py`](../../tools/perdura_development/scripts/validation/test_gate.py)
is the execution authority. Its `--help` describes additional diagnostic and CI
operations. Tests exercise product behavior; independently executable static
checks enforce development tooling rather than tooling tests or prose pins.

[`quality_gate.sh`](../../tools/perdura_development/scripts/validation/quality_gate.sh)
defines the static checks. Every check prints its name, elapsed seconds and
result, and a failing check does not stop the others, so one run reports every
failure before the gate fails. Its `member` scope groups the checks so that
each group judges only its own changed inputs: path-scoped checks receive the
changed files, whole-graph checks run under a ratchet against a baseline cached
per base commit, and the dependency license policy runs only when one of its
inputs changed. Maintainers run these groups as separate light member shards.
Compatibility and the complete partitions run in the final gate and hosted
CI. Checks inside one invocation run concurrently. Width is
the same project allocator on that invocation's check count, with no memory
reserve of its own. The operator limit still applies, and a nested fan-out
passes its own job count rather than multiplying by the caller's width.
Elapsed time starts when the check starts. The generated-client
writer finishes before the checks that read it. The generated-artifact writer
waits for the checks that read those paths, then finishes before the checks
that read what it rewrote. Baseline materialisation has one owner. Signetum
shards stay in sequence.

The prompt reference check judges the current tree without a baseline allowance.
Its in-process matrix runs the production prompt renderer, sandbox namespace
builders and structured manual renderer for root, child and Personal at the
first, ordinary and woken inferences under full, `-N`, `-L`, `-W` and `-PI`.
Identical manual inputs share one traversal. The check scans each distinct
rendered text once and resolves its references in each case's own inventory
and observed section headings.

Three isolated Host samples run concurrently from copies of a prepared instance:
full workspace at its first inference, `-W` child at an ordinary inference and
`-PI` Personal after a wake. The samples check the lifecycle and manual index and
include the actual provider frames in the same reference judgment. A Host
withdraws the browser module when the Chromium its Playwright release pins is
absent, so the check refuses before rendering until that Chromium is installed.
The local matrix and samples cover me paths, Handle members, catalog module paths,
literal manual targets and section references in prompts, Capabilities,
manuals, active Skill instructions and triggered guides.

A member corpus run may reuse a complete success when the checkout and
toolchain input identity matches. Final always renders. Failed runs retain
their evidence in the printed directory. A successful default run removes
its temporary files.

Two test modules that pytest would import under one module name, because
neither lies in a package, are refused by `check_test_module_names.py`.
`check_test_private_access.py` checks private imports, attribute access and
literal reflection or patch targets throughout package and app tests. Member
file checks judge changed tests; the complete static gate judges all tests.
`check_test_wall_clock_budgets.py` refuses a fixed wall-clock budget in an
integration test, a shared helper, a Dashboard unit test or a browser flow
that is not marked as the product's own, as the
[testing guide](../development/testing.md#what-a-test-is) states, with the
same member and complete scopes.

## Hosted CI

The workflow in [`.github/workflows/ci.yml`](../../.github/workflows/ci.yml)
uses GitHub-hosted runners and read-only repository permissions. Fork pull
requests require no repository secrets or private maintainer records. The
workflow runs the complete static, unit, integration and persisted-compatibility
partitions for the exact checked-out tree.

Pushes and pull requests to main run those partitions, the Linux and macOS
installation jobs, the Linux package-manager job, the dependency audit, the
generated-artifact check, and the Dashboard job, which runs the Dashboard test
suite and production build. No job repeats a selection the final partitions
already make. The static job runs the static gate `--without dead-style`, and
its own `dead-style` job runs that check: it renders the whole Dashboard suite,
which outlasts the static shard's bound on a hosted runner when its corpus is
not cached, so the job keeps the corpus in the Actions cache keyed on the
Dashboard sources. The final aggregation requires both jobs, and
`check_validation_authority.py` refuses a check left out of the static job that
no required job runs. Local `static` runs every check. The macOS Homebrew package-manager contract, live
mail and concurrency stress replay run only when CI is dispatched by hand, as
does the Performance workflow. No workflow runs on a schedule or on pushes to
other branches.

The persisted compatibility partition runs store admission, upgrade and JSON
migration tests for the checked-out tree. The static gate separately checks
current persistence declarations and test fixture integrity.

Successful pytest collection remains quiet. Collection failures retain complete
stdout in a diagnostic artifact and print its path, byte count and bounded
head and tail on stderr. Failure diagnostics are uploaded through the existing
bounded ZIP bundle; credentials and generated evidence are never source files.

The unit and integration matrix derives from `test_gate.py slice-matrix`.
`final --shard <name> --slice-index <index> --slices <count>` selects exact files
before pytest imports them. Slice aggregation refuses missing, overlapping,
duplicate or mismatched evidence. Final aggregation requires every expected
partition to succeed. Failed, cancelled or missing jobs cannot produce a
successful combined result.

The manifest also owns dedicated markers and their hosting jobs. Every local
gate selection, including explicit targeted nodes, enforces that boundary. Required
Linux and macOS installation jobs and release CI use the same
`ci-environment --marker environment_install` selector for real package,
interpreter and synthetic-wheel installations. A recording runner is decision
evidence only. The required dependency-audit job owns online vulnerability
queries; neither advisory nor blocking audit queries run in local gates.

The manifest's `ci_obligations` table names the required hosted jobs and the
aggregation job. Local native final receipts describe the local partition:
`extensions.perdura.validation_scope` records excluded markers, required CI
jobs and pending CI jobs. Completing static, unit, integration and compatibility
partitions does not make `completeness.final` true while any hosted obligation
is pending. `execution.external_obligations` lists completed obligations only.
A legacy completion boolean cannot replace this scope for a manifest that
declares hosted obligations. Historical receipts retain their own exact
historical manifest scope; they do not acquire completion of later obligations.

`combine-final --ci-run-id` is used only by the manifest's hosted aggregation
job. That step receives a read-only Actions token and queries the fixed GitHub
API host for the actual run attempt and required job results. It derives the
required execution step names from the checked-out workflow and requires each
such step to have completed successfully. The installation selector separately
rejects empty and entirely skipped execution. No local environment variable or
caller-supplied success list substitutes for provider observations.

The typed CI completion proof records repository, workflow, run ID and attempt,
provider head SHA, actual checkout SHA/tree, observed job IDs and successful
execution steps. A pull request merge checkout is bound to its exact base/head
parents and GitHub's commit/tree response. Fork runs whose provider run record
omits pull-request associations use the runner's pull-request event payload for
that same base/head pair, with the same remote commit/tree verification. This
uses the run's event rather than a later, mutable pull-request merge reference.
Missing, failed, skipped, ambiguous or mismatched proof fails aggregation; it
cannot publish complete final evidence.

### Performance

The [Performance workflow](../../.github/workflows/performance.yml) runs on
manual dispatch and measures the dispatched commit. One GitHub-hosted macOS
runner measures
the backend and Dashboard serially after preparation. Repository maintainers
read the measured values and budget failures in the Actions job log.
The workflow is independent of member, batch, and required hosted validation.

`tools/perdura_development/config/test-gates.toml` assigns five Python
workloads to the `performance` marker:
download start latency during concurrent transfers, start and shared settle
latency for many downloads, a populated Actor's loop-thread CPU cost,
Host event-loop lag during shell sessions, and a Message commit into a
10,000-Message history against one into a short history.
The Dashboard's 5,000-Step search benchmark runs in the same workflow. Each
workload compares its measurement with
[`tools/perdura_development/config/budgets.toml`](../../tools/perdura_development/config/budgets.toml).
The functional download test uses an origin held until the Agent observes
pending Handles. The functional Dashboard test checks which Step matches.
Shutdown and deadline tests exercise lifecycle outcomes, ordering or a
controlled clock. To run the performance inventory locally, use
`mise exec -- just prepare` followed by `mise exec -- just performance`.

## Evidence identity and execution

[`validation_receipt.py`](../../tools/perdura_development/scripts/validation/validation_receipt.py)
binds evidence to the exact repository tree, lockfiles, toolchain, manifest,
commands and completed shards. A receipt from another identity cannot replace
current execution. The vendored schema under
`tools/perdura_development/schemas/reposeal/` identifies the interoperable
evidence document. Receipt artifacts are generated outputs
and stay out of Git.

[`repository_inventory.py`](../../tools/perdura_development/scripts/validation/repository_inventory.py)
owns tracked and non-ignored repository inventory. Selection, hashing and source
fingerprinting consume it. Nested Python commands use `uv run --no-sync`;
the outer invocation owns preparing the environment. Dashboard validation uses
the checkout's lockfile and source fingerprint through its existing build
input authority. The dead-style check asks that authority whether the release
input is fresh and does not build one. A copied or stale bundle, a missing
fingerprint, or a fingerprint that disagrees with the sources is not frontend
acceptance evidence.

Workers use one project allocator locally and in CI. A parallel shard's width
is the least of its declared ceiling, effective CPUs, how many of its worker
reserve live memory can afford, and the operator limit when set, at least one.
An invalid operator limit refuses. Startup load is printed and the limiting
bound names the input that set the width. Gates take no lock and do not wait
for load. Each final shard prints its actual width and those inputs before
starting pytest, so a failed or aborted job retains the reason its width
narrowed. A process that is already one pytest worker keeps a nested fan-out
at one lane. Tests own
unique ports, scratch roots and child processes. After every pytest job the
gate ends remaining processes in that job's session and processes running
from its scratch, names each one, and fails an otherwise passing job
that leaked one. A process runs from scratch when its cwd, exe or an argv
element, bare or as an option value (`--name=/path`, `-o/path`), lies under
the job's basetemp or a scratch root this invocation created and still holds:
its RAM volume or its own temporary directory, never an inherited `TMPDIR` or
operator parent another gate shares. A process whose cmdline, cwd or exe
cannot be read is skipped; the sweep continues. A RAM guardian whose volume
will not release names each process it sees running from the volume. Integration scratch may use
a supported RAM-backed volume, with ordinary temporary storage as its declared
fallback; scratch storage never becomes source or receipt authority.
Owned scratch cleanup restores owner access on restrictive directories before
retrying removal, without following symlinks or suppressing unrelated failures.
An unlocked RAM ownership record with an unsupported or malformed payload is
diagnosed and retained; it does not prevent independent valid records from being
reclaimed. Live ownership locks and device identity checks remain authoritative.
Existing platform capability conditions report unsupported tests explicitly. Provider-live
tests remain opt-in and cannot become hidden CI prerequisites.

## Independently executable authorities

- `uv run --no-sync python .github/ci/checks/check_doc_links.py`
- `uv run --no-sync python .github/ci/checks/check_validation_authority.py`
- `uv run --no-sync python .github/ci/checks/check_architecture_boundaries.py`
- `uv run --no-sync python .github/ci/checks/check_local_gate_environment.py`
- `uv run --no-sync python .github/ci/checks/check_persisted_declarations.py`
- `uv run --no-sync python tools/perdura_development/scripts/validation/prepared_hooks.py --hook-id <configured-id> --all-files`

Run these through `mise exec --` when the toolchain is not already active.
Generated-artifact freshness remains with each generator; static checks and CI
compose the declared authorities. The public-tree privacy checker and exporter
share one path/content rule authority, including digest-pinned upstream content.

The dependency audit checks Python dependencies and the complete npm lock,
including development dependencies. High and critical npm advisories block the
required hosted audit; unavailable audit services are reported separately from a verdict.
Runtime socket addresses use the canonical short per-user directory owned by
`infra/runtime/sandbox/temp_root.py`, independently of test scratch and TMPDIR.

Worker memory observations report both summed RSS and physical/proportional
memory peaks. Darwin uses `proc_pid_rusage` physical footprint, Linux uses
PSS, and other supported psutil platforms use USS. Unavailable process samples
are counted explicitly and are never substituted with RSS. The existing
80-percent reserve warning uses the physical/proportional observation; it
remains diagnostic and does not alter selection or verdicts.
