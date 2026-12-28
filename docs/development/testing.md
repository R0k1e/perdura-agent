# Testing

## What a test is

Write functional tests only: each one drives observable behavior through a
real boundary of the product (the CLI, the Host's HTTP planes, the sandbox
`me` surface, a Plugin's handle methods, a kernel refusal, the Dashboard in a
browser) and asserts what a user or caller of that boundary sees.

These are not tests and are not added:

- implementation-shape tests: private call order, intermediate fields, module
  layout, "single authority" or other source-structure assertions;
- vocabulary scans: asserting that a word, key or string literal is absent so
  an old name cannot come back;
- key or catalog presence tests: asserting that a registry, catalog, schema or
  mapping contains an entry;
- mapping-table tests that restate an id-to-label or value-to-value table.

Do not assert runtime-rendered sentences or Agent-facing teaching text
(instructions, tool docs, mailbox guides, failure and preview wording)
verbatim or by substring; a valid rewrite fails the pin. Assert the structure
the boundary returns: kind, category, state and the value itself. When such an
assertion is found, delete it.

Where absence really is the observable contract, state the relation between
two observations -- `assert tool_names(after) == tool_names(before) - {"shell"}`
-- rather than an equality that pins an internal shape and breaks on any
legitimate addition.

For extensible results such as self-check inventories, assert required
membership and each required result's state. Do not compare the complete
inventory with a closed literal set: adding an independent valid check must
not break the contract being exercised.

Tests never read real credentials or the real home. A test that starts a Host
or the CLI uses a temporary instance, a temporary `HOME` and an explicitly
allocated port, and stubs the model provider.

A test reaches only this machine. The root `conftest.py` refuses every other
connection, datagram and name lookup of the test process and of the Python
processes it starts, and fails the test with the address, also when the product
handled the refusal. A test whose work is outside carries the marker `network`,
`environment_install` or `platform_package_manager`.

Gate tests assert behavior independent of execution speed. Use an event or
committed state to prove ordering, and a held clock or a test-supplied bound
to exercise deadline behavior. A generous backstop may diagnose a hung test.
A test waits for the event or state it checks, bounded only by the shared
observation backstop (`RUNTIME_OBSERVATION_BUDGET_SECONDS` in
`helpers/runtime_budgets.py`), never by a short fixed figure that a busy
machine can exceed. A short window remains only where a duration is the
behavior under test through a controlled clock.
`.github/ci/checks/check_test_wall_clock_budgets.py` refuses any other
fixed budget in an integration test or a shared helper: the bound of
`asyncio.timeout`, `asyncio.wait_for`, `anyio.fail_after` and
`anyio.move_on_after`, and a `timeout=`, `timeout_seconds=` or `timeout_s=`
argument. A budget passes when it is `None`, names a value imported from
production or `helpers.runtime_budgets`, or carries
`# product-budget: <reason>` on a line of the call or just above it, stating
why the figure is the product's own promise or the duration under test.
The same check judges the Dashboard's tests. A unit test's `vi.waitFor`
passes `untilObserved` from `src/__tests__/observedUpdate.ts`, whose
`untilSettled` waits for a query client's reads and writes to answer and
render; Vitest's one-second default is refused. A browser flow opens its pages
through `underObservationBackstop` from
`tests/integration/observationBackstop.mjs` and states no Playwright timeout
as a figure; it never catches a wait's timeout to report what the page showed
before. Either kind passes a figure only with
`// product-budget: <reason>` on a line of the call or just above it.
A test Host stops within the product's own stop deadline
(`HOST_STOP_DEADLINE_SECONDS`), not a shorter test figure: a hung stop still
fails at that deadline, while a stop that is slow only because the machine is
busy, such as a browser exiting under load, is not a test failure.
Measured latencies, ratios and throughput live in the dedicated
[performance suite](../architecture/validation-and-receipts.md#performance).

Tests reach production through public names. Do not import a private production
function, call or inspect a production object's private attributes, or replace
one with a patch. Inject a collaborator through an existing public constructor
or drive the Host/API instead. A test helper may own private state, and Python
protocol methods remain usable. The independently executable
`tools/perdura_development/scripts/validation/check_test_private_access.py`
checks package and app Python tests, including helper files and embedded Python
programs. It runs in `just static` and has no private-access allowlist.

## Public collaborators and observations

Public Python names are callable component boundaries; they do not by themselves
add an Agent tool or an HTTP endpoint. Rename callers together rather than
retaining a private-name alias. Exercise their returned values and lifecycle,
not their implementation layout.

`ProcessHomeRegistry(namespace_factory=...)` accepts the namespace allocator.
`PluginContext.for_plugin` may fill absent driver, shell and egress
collaborators; an existing Host collaborator wins.

The sandbox exposes `PersistentShell`, `build_system_namespace`, `bind_top_level_tool`, `write_msg`,
`normalize_vfs_error`, `stderr_text` and `filesystem_proposal_veto` for component
execution and refusal observations. `generation_tables` returns a storage
generation's table names. File Event tests register explicit subscriptions;
the Runtime's instruction watch is exercised by editing the workspace file.

Host and CLI projections use `prompt_composition_view` and
`build_trajectory_files`. HTTP lifecycle callers use `BudgetTrackingServer` and
`serve_bound_sockets`. A test double of a gateway adapter yields its inbound
events through `helpers.queued_im_events.QueuedIMEvents`; Feishu interaction callers use `on_card_action`, `build_choice_card` and
`build_approval_card`. `SearchProviderConfig` validates search configuration,
`load_websocket_client_module` loads the websocket client dependency, and
`SECCOMP_ADMITTED_SYSCALLS` states the sandbox filter's admitted calls.

## Reproduction and layering

For an existing bug, first add a real public-boundary integration reproduction
and observe the reported failure; unit and property tests are supplementary.
Retain one real public traversal per contract and move pure input matrices to
protocol or property tests using Hypothesis.

Load [Concurrency and stability](../architecture/concurrency-and-stability.md)
before planning concurrent work. Use deterministic overlap and public events;
prove "without waiting" on a held loop clock bounded by scheduler turns
(`helpers/held_loop_clock.py`), not with an upper bound on elapsed time, and
hold a fake provider until the probe it must not block has answered;
new background, concurrent or lazy paths require affected public-boundary
evidence at high width with synthetic CPU pressure through the targeted gate
before review.

## Tests on a slow machine

A test can pass only because the machine is fast: its code has run before the
test looks, or its Host stops before it asks the Agent once more.
`run_under_delays.py` runs a list of files with late code (`--late-code`), a Host
held open before it stops (`--held-host`) or both, and keeps a table that names
the delays each file met:

```sh
mise exec -- uv run --no-sync python \
  tools/perdura_development/scripts/validation/run_under_delays.py \
  --table /tmp/delays.jsonl --late-code --held-host <test files>
```

Use it on a test whose script holds several turns or that counts requests. The
scripted server states the longest wait for a program that names none, so the
next turn finds it ended and a report has ended before its Run. A program that
waits for a person or for the test would hold its call that long: let it run in
the `background`. A test of the window itself takes
`code_tool_turn(..., default_window=True)`. A file the table shows without a delay
was not reached by it: its Host runs in a process of its own, or its script holds
no program.

## Running and keeping checks

Run tests through the repository selector (`just targeted <paths-or-nodes>`),
never `pytest` directly. A one-time file, node or wall-clock target is
acceptance evidence only: it is not a permanent test, CI ceiling or budget
ratchet.

Run `mise exec -- just prepare` explicitly after dependency or runtime-source
changes. Preparation may install locked dependencies, hook environments and
the sealed sandbox runtime. Local targeted, member, batch and final checks
only validate and materialize prepared inputs; missing or stale preparation
refuses with the preparation command. They never install packages or
interpreters, including from cached or local wheels.

Every Host the test harness opens states `workspace-write` and `on-request`,
which is also the Host default. A test marked `host_default_permissions` runs
that same pair; the marker stays so existing marks still parse.
`helpers.permissions_preview.run_permissions_preview` writes
`runtime.security.sandbox` and `runtime.security.approval` to that pair.

Mark tests that actually install dependencies, acquire an interpreter or
build a runtime with `environment_install`, retaining any network or platform
markers as well. Empty dependency-free venv creation with an already present
interpreter remains local. Use recording `TaskEnvironmentCommandRunner` and
`TaskEnvironmentSeed` adapters when only decisions or proof coordination are
being exercised. Such tests do not replace real import or installation proof.
All local selectors exclude CI-owned markers; an explicit CI-only node is
refused with its owning job. Required Linux and macOS CI, and release CI,
use the same manifest-owned `ci-environment --marker environment_install`
selection for actual installation coverage.

The independent launch-effect checker follows executable arguments and reachable
helpers. Classify a statically opaque producer on its exact owning function with
`local_launch_effect`, a typed `LaunchEffect` and a concrete reason beside the
implementation. A declaration never permits a known installer. Recording
classification requires an actual replacement runner or wrapper; prepared
classification requires the gate's require-only input boundary. Undeclared
dynamic launches are findings, rather than assumed safe.

Every check must be independently executable and diagnostic. Do not load a
specification or generator at test runtime, and do not add tooling tests that
repeat the repository's independently executable static checks. Delete
implementation-detail tests, compatibility shims, duplicate renderers and
superseded assertions together with the implementation they no longer protect.
