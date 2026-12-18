# Diagnostics, telemetry, and health

## Responsibility boundary

This boundary owns observation-only health projections, diagnostic bundle
assembly, redaction, traces, metrics, logs, and runtime anomaly views. It does
not own domain lifecycle, recovery control flow, or a second durable state
store.

## Public contracts and authoritative state

Canonical domain truth remains in per-Context MessageLogs. The diagnostic bundle is
the single portable diagnostic format under
[`perdura.infra.diagnostics`](../../packages/perdura/src/perdura/infra/diagnostics/).
The span file and telemetry exporters are observation-only and cannot rebuild
domain state. Health values are disposable current-state projections.

Trace summaries and span details carry nullable Context and execution identities.
Host-level observations have neither identity and remain in global reads and
exports. The trace-store reader maps absent attribution to null; scoped reads
retain their exact Context/execution selection.

Runtime checks report missing optional Chromium as `optional-unavailable`.
That capability does not make the core runtime incomplete or fail health; the
health item carries the same code and optional installation guidance. Plugin
health reads the running Host's package registrations, validation diagnostics
and loaded-owner state from its live registry.

Prompt-cache diagnostics consume the Kernel's recorded directive fingerprint;
they do not hash the whole Data Plane a second time. Current recorded snapshots
carry the canonical fingerprint.
Usage observations preserve input, cached-input, and cache-write-input tokens;
the latter is a breakdown of uncached input, not an addition to the prompt.

The Instance-owned `_instance/logs/host.log` and its bounded rotations are the
only process-log authority. Persisted records expose stable request, trace,
span, Context, execution, Step, Operation, and process correlation fields when those
identities exist. Sandbox stderr is forwarded into the same Host log with its
owning Context/execution and child-process identity; no derived error index or Sandbox marker
log exists. When a Context's run loop sees an execution it observed unsettled settle as
failed, it writes one record carrying that Context and execution identity and the failure's
origin, category and summary: ERROR for a runtime fault, WARNING for an Agent report or a
declared limit. An execution that had already failed when the loop started is not logged again.
A run loop that itself fails is not only logged: the execution supervisor
records a `context.execution_failed` runtime diagnostic for its Context, which
reaches the attention projection, and restarts or isolates the loop as
[Runtime model](runtime-model.md) states. A source that becomes unavailable is
stated to its subscribed Contexts as an Agent-visible fact rather than a log
line alone ([source supervision](event-system.md#source-supervision)).

Two floors decide what enters that authority. Product records follow the level
resolved from `PERDURA_LOG_LEVEL`, which `--debug` sets to `DEBUG`. Every other
record follows the dependency floor on `HostProcessLoggingPolicy`, defaulting to
`WARNING` and enforced at the standard-library root so a record below it is
never constructed. There is no per-logger mute list or exception in either
direction. Each record's location names the module, function, and line that
emitted it, taken from the emitting record rather than inferred from the call
stack.

One HTTP request produces exactly one access record, emitted by
`RequestIdMiddleware` where request identity is in scope; the server runtime's
own access log is disabled. Its level follows what an operator can act on: a
response of 500 or above, or a handler that raised, is `WARNING`; a client
error other than 401 and 403 is `INFO`; every other response, the expected
authentication rejections and a request its client abandoned before any
response are `DEBUG`. The Dashboard issues many reads per minute, so routine
traffic is not part of the default console. The Sandbox child resolves its
level from the same vocabulary through the level forwarded in its environment,
and owns no file sink, interceptor, or second format. Its routine progress
lines reach the Host log at `DEBUG`; its warnings and errors keep their own
level.

The default `INFO` console of a healthy Host is therefore short: the
loopback-only statement, the Dashboard address, the ready marker of the
resident services, one line for the process boundary that resolved, and one
line each for remote access and the browser module, whether set up or not. An
inactive sandbox is a `WARNING`. Per-Request access records, per-Step execution and sandbox records, each
sandbox's boot sequence and each model completion are `DEBUG`. A record that
reports a fault stays at `WARNING` or above: a failed Step decision, a failed
Run, a rejected request, a capability that was requested and could not start.
What remains a startup `WARNING` on a healthy Host is the macOS process
boundary statement, because it describes a real limit of that platform (a Task
and the Host share one loopback). Absent optional capabilities, namely
Tailscale remote access and the Chromium browser module, are normal states
reported at `INFO`; a remote access client that is installed but not signed in
or running, and a browser that is installed but does not launch, stay
`WARNING`.

The resident Host `LoopWatchdog` is observation-only. Its event-loop heartbeat
publishes progress notifications at a cadence derived from the one configured
`PERDURA_LOOP_WATCHDOG_STALL_SECONDS` threshold; a dedicated monitor waits for
those notifications or the current heartbeat deadline. It does not sample a
mutable timestamp at a poll interval. A missed deadline is captured once with
its lag, observer delay, and recovery state before the Host log record or any
thread dump is emitted. A monitor that was itself delayed, or a heartbeat that
recovered before an on-time observation, is reported without claiming a
historical stack location; only an on-time observation of a still-overdue
heartbeat captures current thread stacks, with the watched loop first. The Host
log retains a bounded dump and the diagnostics store retains a bounded excerpt.
When the loop task holding the loop belongs to a Context's writer, the record
names that Context. A stall the monitor waited out is followed by one recovery
record whose `stalled_seconds` spans the last heartbeat before the stall to the
first after it. Watchdog observations leave Host lifecycle, request handling, health state, and
recovery unchanged.

## Composition and implementation entrypoints

- [`perdura.infra.diagnostics.service`](../../packages/perdura/src/perdura/infra/diagnostics/service.py)
  assembles health and diagnostic evidence.
- [`perdura.infra.diagnostics.bundle`](../../packages/perdura/src/perdura/infra/diagnostics/bundle.py)
  selects Instance, exact Context, explicit subtree, or internal execution evidence and writes the compact
  Host support archive. Public and CLI diagnostics select Context identity;
  `--include-descendants` adds the canonical directory subtree. `host.log` and
  the installation and health reports stay Instance-wide support evidence.
  Opaque execution selection remains an internal support and Dashboard read
  authority. No Public, Host, or Remote SDK route exports a diagnosis archive.
- [`perdura.infra.diagnostics.redaction`](../../packages/perdura/src/perdura/infra/diagnostics/redaction.py)
  owns redaction.
- [`perdura.primitive.text_redaction`](../../packages/perdura-abi/src/perdura/primitive/text_redaction.py)
  owns exact recursive replacement. The diagnostic boundary registers values
  from the Instance API token authority, configured local secret backend and
  secret-like environment variables before applying heuristic redaction.
  Credential files are never diagnostic archive members.
- [`perdura.infra.telemetry`](../../packages/perdura/src/perdura/infra/telemetry/) owns
  OpenTelemetry capture, the bounded local span file and the runtime diagnostic store.
- [`perdura.cli.process_logging`](../../apps/perdura-cli/src/perdura/cli/process_logging.py)
  owns Host process logging: admission, sinks, rotation, and correlation.
- [`perdura.primitive.logging`](../../packages/perdura-abi/src/perdura/primitive/logging.py)
  owns the level vocabulary and severity rank shared by every process.
- [`perdura.infra.runtime.sandbox.process_logging`](../../packages/perdura/src/perdura/infra/runtime/sandbox/process_logging.py)
  applies that vocabulary inside the Sandbox child.
- Host and Dashboard health routes live under `perdura.api.http`.
- [`perdura.cli.commands.diagnostic`](../../apps/perdura-cli/src/perdura/cli/commands/diagnostic.py)
  is the operator CLI entrypoint.

### Span storage and export

The Host keeps no trace database and no trace schema. OpenTelemetry
instrumentation stays in place and feeds optional exports configured through
the profile: an external OTLP collector (or the console exporter) and, while
`trace_enabled` is on, the local span file `_instance/logs/spans.jsonl`
(`perdura.infra.telemetry.span_file`). The span file holds one `SpanRecord` JSON
object per line and is bounded by size: when the active file reaches its limit
it replaces the single rotated generation `spans.1.jsonl`, so the pair never
holds more than twice the limit and the oldest spans leave first. Rotation is
by span, not by trace, so a trace that straddles the rotation can lose its
oldest spans. The diagnostics bundle writes the retained spans of its scope as
`spans.jsonl`; `perdura observe trace` and the Dashboard Traces view read the
same pair through `SpanFileReader`, which gives each span without its own
Context or Run the identity of its trace root. Startup phase timings are also
written to the Host log (below). Model-call and Operation timings live in the
Inference and Operation records, not in spans.

The runtime diagnostic store has its own Instance-root database,
`runtime-diagnostics.db`. An earlier release kept diagnostics and spans together
in `traces.db`; a current Host never opens, migrates or deletes that file. The
storage generation gate still admits it, the protected-storage boundary still
denies Run capabilities access to it, and an Instance that carries one starts
and upgrades normally. Its diagnostics and spans are not read.

### Context/execution observation series

CLI `observe usage`, `run-series` and `trace` compose the native diagnostics
queries over exact-current persisted Context and Instance snapshots. They read
the runtime diagnostic database and span file read-only, create no execution Host or capture resources,
perform no sandbox probes and can read while a resident Host owns the Instance.
The canonical query computations remain shared with Dashboard observation.

The existing [query provider](../../packages/perdura/src/perdura/infra/diagnostics/observability_query.py)
serves native Instance diagnostics through typed reads with explicit Context
and execution identity. `DiagnosticsQueries` admits authenticated operator Dashboard
and local CLI calls with no Bridge capabilities. Diagnostics has no built-in
Plugin package or Bridge port. Instance Settings opens the existing native
System, Usage, Attention and Traces views.

Committed Instance settings own `trace_enabled`, `retention_max_diagnostics` and
`evaluation_preset`. Their defaults and bounds are declared in
`kernel/instance/settings_models.py`; retention must be positive. `trace_enabled`
switches the local span file; `retention_max_diagnostics` sizes the runtime diagnostic
store (twenty records per unit); no other store reads it. A stored setting under its
earlier name `retention_max_traces` loads as `retention_max_diagnostics`. The shared settings declarations mark them Instance-only, operator
writable and restart-required. The Host freezes these values before acquiring
capture resources. Saving affects the next Host start. `perdura settings set` uses the settings-only composition to write those values
before a resident Host starts; `settings get` reads the shared committed Instance
snapshot even while a Host runs, without opening trace capture. Contexts
and Agents cannot write these controls. The capture DTO carries resolved
values and declares no second set of defaults.

Host composition binds its startup record to the current execution context,
so overlapping Host tasks and threads do not select or restore one another's
records. Nested CLI/Host composition adopts an unstarted record in that
context. Host composition records named startup intervals in memory
(`perdura.infra.telemetry.startup`). Each record samples one epoch origin;
phase cuts and CLI-run marks project monotonic elapsed time onto that origin,
so system-clock adjustments cannot reverse intervals or alter their durations:
config load, plugin declaration, browser probe, process-boundary resolution,
store open, store recovery, provider composition, and HTTP ready on the HTTP
path. Debug logging separately reports the duration of Context Builtin
rebinding and stored permission migration. When startup completes, one debug-level Host log line reports the total and every phase
duration (a healthy start prints no new info line). After capture opens, the existing tracer also emits `host.startup` and
its children, with those timestamps, to whatever span exports are configured. A local CLI resident
open emits `cli.run` from that factory open until the first inference
`complete()` begins. `RuntimeStatsView.startup` is the live diagnostics projection of the
same in-memory record; a diagnostics/system read never reads the span file
for startup. Host-level spans carry no Context or execution identity.

[Dashboard observability routes](../../packages/perdura/src/perdura/api/http/dashboard/observability.py)
expose Context and execution summaries. A Context summary reads canonical records and
per-execution diagnostics without a span read. An execution series lazily retains measured
Step rows and replaceable aggregate contributions in Host memory. Its key
includes the Context owner's incarnation and its watermark is the captured
Context position. Contiguous committed record-key coverage selects changed
Steps and prompt dependencies. The writer publishes already planned changed
keys after durable commit and state installation, before exposing the snapshot
at that position. It performs no observer aggregation, prompt assembly or
await. Snapshot and coverage are captured together; a publication gap or an
unknown partition invalidates reuse. A changed prompt invalidates its next
prompt-bearing successor, while model display lookup is a separate dependency. A gap or new process owner validates the bounded
derived `run_projection` table in the Instance store before rebuilding. Model display identities are compared independently of that position.
Every request freshly reads retained diagnostics and execution spans, replacing or
removing only changed overlays. Missing measurements remain unavailable.

[Store usage](../../packages/perdura/src/perdura/infra/diagnostics/store_usage.py)
measures logical bytes on each read, off the event loop: regular-file sizes by
`lstat`, a hard-linked inode once, no symbolic link followed. The Context
summary carries `state_bytes` for the Context root, `subtree_state_bytes` for it
and every live descendant, and the subtree's Context count. The system stats
carry every Context root together, one row per Instance cache root, and the
shared Task-environment cache the Host resolves on its own line, attributed to
no Context. A root that cannot be read is reported unavailable with its reason,
never as zero, and no figure is persisted.

The [measurement functions](../../packages/perdura/src/perdura/infra/diagnostics/observability_measurements.py)
share pure size/diff and spend primitives with recorded Step readers:
[observation deltas](../../packages/perdura/src/perdura/kernel/execution/observation_deltas.py)
and [execution usage](../../packages/perdura/src/perdura/kernel/execution/usage.py).
Token totals retain cache-write input and mixed-price availability semantics;
summary totals cover the complete recorded execution independently of Step pagination.
The projection is derived data. Persistent entries bind Context provisioning
identity, execution, projection format, exact snapshot position and its Message
identity. Complete canonical record-key/digest manifests identify deltas and
removed dependencies across restart; they are captured only when the store root
matches the captured snapshot. An unverified prefix, mismatch, corruption or
unknown dependency rebuilds and rewrites. The table holds measured rows and
metadata, never telemetry overlays or assembled historical prompts. It has
finite entry and UTF-8 byte capacities, evicts old entries, and prunes missing
executions when writing a Context's projection. No execution deletion command exists.
Observation reads alone write it outside ordinary Actor commits. Context
tombstoning deletes its entries securely with the existing WAL truncation;
a late read cannot recreate a tombstoned owner's entries. Sealed state,
history, canonical exports and recovery do not read this table.
The provider has finite entry and retained-byte capacities with LRU eviction;
an oversized result is served without retention. Same-key builds serialize and
share completed work. The worker capacity declared in `infra/diagnostics/observability_query.py`
bounds cold inputs and owned worker work.
Prompt assembly and pure row derivation run off the event loop, walking one
prompt at a time and retaining only the predecessor boundary. Cancellation
waits for its owned worker and prevents staged publication. Authorization and
owner availability precede every cache lookup. Full response materialization
and serialization still scale with the number of returned Steps.
The Host composition closes projection admission, waits for occupied build
slots and clears retained entries before releasing its canonical read stores.

Both consumers hold the current and immediately preceding Step's
`AgentPromptSnapshot` at derivation time, so per-Step and per-category size
deltas and itemized Variable/Handle diffs are computed once in the kernel and
rendered by each surface without re-deriving the arithmetic.

Visible Tool observability has one authority: the persisted
`StepExecutionRecord.tool_calls` tuple and its immutable `ToolCallRecord`
entries. `OperationRecord` remains the syscall/model-decision history and is
not a second Tool inventory. `tool_statistics` groups the canonical calls by
their exact `tool_name` and computes total, mean, and nearest-rank p95 duration;
it rejects non-finite durations at the projection boundary. Context and execution
summaries consume the same pure measurement, so totals and per-Step rows cannot
drift. A `man` count is therefore the row whose canonical name is `man`, not
an extra persisted counter.

The Dashboard surface answers two operator questions and states a verdict for
the first. The verdict is a recomputed projection over the stored health
report's status, the process-boundary degradation code, and the attention
count; it carries no acknowledged, muted, or triaged state, so a group that
stops occurring stops counting on its own.

What needs handling is one projection rather than a row per occurrence.
[`perdura.infra.diagnostics.attention`](../../packages/perdura/src/perdura/infra/diagnostics/attention.py)
collapses failed Step terminals, failed canonical `ToolCallRecord` entries, and
stored `RuntimeDiagnosticRecord`s into one group per Context/execution, kind,
and that kind's own subject — the recorded terminal error summary, the failing
`tool_name`, or the diagnostic code — carrying an occurrence count and the
first and last clock any occurrence was recorded with. A failure that a later
completed Step or a succeeded execution recovered leaves the projection; a
failed Step that already names its tool errors is one tool-failure group.
Grouping happens where the complete set exists, so a count is never a count of
a truncated page. Error diagnostics on a succeeded execution leave; warnings
stay. A group whose failure a later succeeded execution of the same Context
superseded is history: it stays listed with `superseded` set, lists after every
outstanding group so a page limit never drops one for it, and no verdict,
count or ranking counts it. An execution succeeded when it settled succeeded,
or when it neither failed nor was cancelled and its latest Step completed, as a
conversation's execution that answered its message and waits for the next one.
A Run-owned occurrence is superseded by such an execution admitted after its
own; one without a Run by such an execution that completed after it.
Each group carries the typed facts a reader words it from in its own
language: a Step error's error category, operation failure code and model
request provider code with its exhausted attempts, and a diagnostic's code and
recorded provider code. The Dashboard words every label and sentence of the
list from these; the recorded `summary` stays the developer's sentence.
A Host's diagnostic store stamps each record with the Host run that recorded
it, the runtime identity of the Instance lock holder. An unscoped, Host-level
diagnostic such as `host.heartbeat_overdue` counts as attention only while
that Host run is the one running; a reader with no running Host counts none.
A `context.residency_failed` diagnostic counts until the running Host opens
that Context's observers after it, a first start or a restart. Neither rule
deletes a record: every stored diagnostic stays readable.
Diagnostic records retain their optional Context, execution, Step and Operation
attribution. An unscoped observation remains visible without inventing an owner.
If a Context owner is unavailable and has a recorded owner-failure diagnostic,
Instance and Context attention reads retain that exact-owner diagnostic group
and continue reading healthy siblings. The failed owner's execution and Step
attention is unavailable; retained execution diagnostics are not reclassified
without their settlement state. An execution-filtered read still refuses the
unavailable owner rather than claiming an empty result. Owner diagnostics retain
the recorded failure after recovery; they do not assert current availability.

Instance Settings exposes Runtime diagnostics as a persistent searchable destination,
including when the settings document is unavailable. The Runtime's settings catalog
declares it as a surface holding capture settings and paths. Capture settings lead the
surface and state that they apply at the next start; paths close it; the read-only
board between them mounts without the settings document. Long raw output in a health
item folds behind a full output disclosure with nothing removed. The initial Instance view
shows attention and sampled runtime state before affected Context selection;
Usage and Traces are secondary disclosures at the exact selected scope.
Connection changes clear the local investigation selection. Refresh and
connection-stream state remain visible independently of the verdict. Failed
sections state their failure and offer manual retry; no interval fetch is added.
Existing CLI export remains the export entry. Setup admission is unchanged.

The Dashboard keeps the three scopes distinct. Instance scope renders the
attention groups first, then the runtime state — health items and process
gauges, each stating the instant it was sampled, because neither carries a
change event — with instance usage buckets and retained traces as secondary
disclosures. Job scope renders Job-wide totals, Job-scoped attention, and a
Task comparison ordered by open attention. Task scope renders one Step axis
whose token, context-composition, and phase-duration channels are read against
the same Step positions, with per-Step markers for a changed canonical prefix,
a missed cache, a failed Tool call, a failed Step, and a recorded diagnostic; a
Step with no recorded measurement leaves a gap rather than a zero. Selecting a
Step opens its exact recorded provider transcript in place, as ordered role and
unmodified content, and states the recorded unavailable reason when no prompt
snapshot exists. Structured Step presentation — Data Plane sections, mailbox
items, Handle contracts, namespace diffs, code history — remains the Workbench
Step inspector's and is rendered nowhere else. Every diagnostics read is keyed
by its connection and refreshed by the one shared instance projection stream;
nothing on this surface polls. The normal-user Workbench Task review is a
separate presentation projection: it may show recorded Step bands and
Task-owned Handle observations, but it has no contextual link or automatic
navigation into this diagnostics surface.

## Dependencies and downstream consumers

Diagnostics read MessageLogs, retained Host logs, runtime integrity evidence,
and persisted Sandbox profiles. Dashboard and CLI surfaces consume typed
projections. Observation failures cannot mutate or redirect the observed
control flow.

Process-boundary diagnostics distinguish a strict OS boundary from
`MANAGED_PROCESS` degradation. They report the resolved guarantee set and the
degradation code/detail; a failed bwrap or Seatbelt probe also retains bounded
probe command, rendered-profile, return-code, and stderr evidence in the same
Host-log/runtime-evidence path. The Dashboard additionally reads a structured
file-enforcement-strength reading, cut on strength rather than on which
mechanism produced it — strict (kernel-enforced, no known gap: bwrap or
Seatbelt) or degraded with Python-interpreter confinement only (no kernel
enforcement at all, including Linux managed degraded, which does not apply
Landlock) — rather than a generic degraded state or a log line alone.
This evidence explains why a strict guarantee was unavailable without becoming
a Task state or a second persistence store.

`perdura export trajectory` is the sole lossless Task-evidence exporter. It
writes a non-overwriting ZIP whose `canonical/` members are projections of Job
MessageLog, `OperationRecord`, `StepExecutionRecord`, Channel communication,
and usage. A Step's prompt is one line of `canonical/step_prompts.jsonl`,
written in history order. A
line holds the Step's identities, its `definition_digest`, its `turn` (what
later Steps retain of it, or null when they retain nothing) and its `snapshot`
(the Step's assembled prompt without retained turns, less each key whose value
the `turn` or the static front already holds). Each distinct front is one line
of `canonical/prompt_definitions.jsonl` under its digest. A Step's
`AgentPromptSnapshot` is the front its line names, then the `turn` values the
snapshot keys repeat, then the line's `snapshot` keys over them, with
`retained_turns` set to the `turn` of every earlier line of smaller Step index
and the front set as the definition of the first; that is what
`assemble_recorded_prompt` returns. Current prompt reconstruction uses these compact records and shared fronts.
`prompts.jsonl`, `operations.jsonl`,
`steps.jsonl`, `chat.jsonl` and `completions.jsonl` name the Step or Operation
and do not embed a snapshot. The export is addressed by Context and carries no
Run identity: `canonical/context.json` holds the Context's identity, goal, title,
lifecycle, pause state and log position, and `canonical/result.json` its goal
outcome. It holds no raw Message stream; `messages.jsonl` of
`perdura export diagnose` is that stream. `canonical/usage.json` is this Context's totals.
`canonical/file_events.jsonl` keeps its existing shape. `canonical/python_value_bodies.jsonl` holds each retained UTF-8 text
body once, including Step output bodies. `manifest.json` `files[]` lists every
member; a fact the exporter does not persist is named in `known_missing`.
The export retains the Instance cache declaration documents like the Host, so
an export with no Host running reuses them instead of regenerating them. It
fails with `output_already_exists` only when the target path already exists;
any other failure is `trajectory_export_failed` with its cause.

`manifest.json` `run_manifests` lists, oldest first, every
`instance.run_manifest_recorded` fact in effect when the Context was created or
when one of its Steps started: each holds from its record until the next one,
and carries `recorded_at`, the ablation configuration, every resolved switch,
the research reason, and the observation window, its ceiling and the default
model's provider context window in effect when the run started. A manifest recorded after the Context's last Step is not
listed, so an archive names exactly the configurations its Context ran under.

`perdura export diagnose` and the authenticated operator Dashboard use the same
diagnosis builder and ZIP writer. The Dashboard failure card downloads the
archive for the exact Context and Run. Public, Host and Remote SDK routes do
not export diagnosis archives. `perdura export trajectory` remains an
exact-Context export and does not take a subtree.

- no selector exports the Instance;
- `--context-id` exports that exact Context;
- `--context-id --include-descendants` exports that Context plus every live descendant `ContextDirectory.descendant_context_ids` records, at every depth, including a closed Context and a grandchild;
- `--include-descendants` without a Context is invalid. An execution id is not a CLI selector. Python `build_diagnostic_bundle(..., run_id=)` still selects one Run of one Context and refuses `include_descendants`.

Subtree membership is read from the committed Instance MessageLog (`<instance>/_instance/db/domain.db`) through `read_committed_context_directory`, which recovers the canonical `ContextDirectory` and uses its parent links. Layout builders then open `<instance>/contexts/<sha256(context_id)>/domain.db`. The selector does not search private instance files and does not infer containment from physical placement. Each selected store is accepted only when `require_context_store_owner` agrees that the recovered Context matches that directory entry's context, parent, provisioning message, and opened acknowledgement. Exact Context and Instance exports do not apply that directory check. A descendant that disagrees is unreadable: it stays in `selection` with its canonical parent edge, its Messages are omitted, and `evidence_status` is `partial`. A root that disagrees fails the export. A missing or unreadable canonical directory, a root that is not a live directory member, or a root store that cannot be read fails the export instead of guessing a store from the filesystem, and that subtree error archive records `evidence_status` `partial`. Exact Context and Instance error archives keep `evidence_status` `complete`. A selected descendant whose store is missing, unreadable, or identity-mismatched remains in `manifest.json` `selection` with its parent edge and `store_readable: false`; collector diagnostics name that gap and `evidence_status` is `partial`. Readable selected Contexts stay in the archive, including canonical failure, wait, and operation ids already recorded in their Messages. Closed Context stores remain readable and are included when their identity matches. The archive does not copy a raw database or a credential file.

Trace queries finish fetching on the SQLite connection thread so an interrupted
Dashboard request cannot leave a cursor retaining an old snapshot. The trace
writer limits reused WAL allocation to 4 MiB once SQLite can reset it.
A pinned snapshot may temporarily keep the WAL larger.

Every valid scope uses `manifest.json`, optional `host.log`, `messages.jsonl`,
`runtime-evidence.json`, optional `sandbox-profiles.json`, optional
`core-dumps.json`, optional `diagnostics.jsonl`, and optional `spans.jsonl`.
Existing `runtime_status.json`, `health_report.json` and
`install_diagnostics.log` are collected with redaction, at most 1 MiB of source
per report. Oversized or invalid JSON is represented by a valid collection
envelope; the manifest reports missing, unreadable and truncated evidence.
Process-log collection retains at most 32 MiB from the newest available tails,
including compressed rotations, before decoding and redaction. Selected Message
rows stream in canonical order through each captured Context high-water directly
into the exclusively staged ZIP. Redaction, structured validation, sizes and
digests advance per member chunk; the manifest is written after those entries.
Collection retains one Context current-state snapshot at a time and bounded
report data, rather than a complete Message history or decompressed log rotation.
`host.log`, `runtime_status.json`, `health_report.json` and
`install_diagnostics.log` remain the existing Instance-wide support evidence
for every scope, including a subtree. The exporter does not parse or filter
those files by Context. Canonical Messages are limited to readable selected
stores. Execution diagnostics and spans are limited to the selected membership:
the subtree, or the exact Context, Run, or whole Instance named by the other
selectors. A subtree reads those diagnostics and spans for every canonical
selected Context id, including a missing, unreadable, or identity-mismatched
descendant, and including a Context-level diagnostic that has no run id. That
read uses `SQLiteRuntimeDiagnosticStore.list_records(context_id=...)`,
and `SpanFileReader.list_context_spans`. It does not use the Context store's run list
and does not infer membership from trace metadata. Each span is selected by
its effective Context ownership, independent of the trace root: the span's own
Context id when that id is set, otherwise the trace root's Context id. A
shared trace exports only spans whose effective Context is canonical and
selected, so a span of an unselected Context on that trace is omitted. Exact
Context and Run exports still read each retained Context/Run pair from the
readable store. The Instance export remains the unfiltered read of the same
stores. The Instance-wide support evidence above stays unfiltered by this
span selection. `diagnostics.jsonl` is
the exported scope's retained `RuntimeDiagnosticRecord` rows (one JSON object
per line) and `spans.jsonl` is its retained OTel spans, both read verbatim
from the existing `SQLiteRuntimeDiagnosticStore` and `SpanFileReader` read
authorities and, like every other canonical member, present only when the
scope has matching retained evidence. The manifest declares `not_truncated`,
`truncated`, or `unknown` for each member, and its `scope` is `instance`,
`context`, `subtree`, or `run`. A subtree manifest records `selection` and
`evidence_status`. A completed subtree with every selected store readable is
`complete`; a subtree that omitted an unreadable or mismatched descendant, or
a subtree error archive whose collection stopped early, is `partial`. Exact
Context and Instance manifests leave `selection` empty and `evidence_status`
`complete`, including when their own collection fails. The
span file is size-bounded, so a `spans.jsonl` member reports `truncated` with
`spans_retention_pruned` once the file has replaced its previous generation.
The Instance span collector reports when its safety ceiling is reached. The subtree applies that same span ceiling,
and the same diagnostic-record ceiling, to the whole selected membership and
records truncation when either ceiling is reached. Redaction ends by replacing
the current user's home directory, as configured and as resolved, with `~` and
the login name, wherever it stands as a whole word, with `<user>` in every
member and the manifest. Every JSON and JSONL member is parsed again
after redaction, and a failed validation aborts publication with no ZIP.
The manifest is the only archive index and collection-diagnostic authority.
Runtime evidence combines
DB, Step generation, Resource, and Sandbox boot probes with the host process
environment observation: each declared name present with its owning boundary,
the `PERDURA_`-prefixed names this build does not declare, and any
operating-system outbound TLS trust path in effect. A declared name's value is
never copied into the archive. The ZIP is a bounded/redacted transport for
Host logs and a complete read-only export of the selected canonical Messages;
it is not another state or logging authority.

A Sandbox that exits abnormally while running agent code writes its own core
dump under its execution runtime artifacts at
`core-dumps/<runtime_identity>/<runtime_identity>.core-dump.json`. The Host
prepares only the current residency's empty directory. Its OS profile allows
that directory; managed Agent file writes still refuse diagnostic paths, and
boot records and other residencies remain protected. The dump contains the
exit signal, the Step index, the signal
site, the agent's own locals, and the twenty most recent syscalls by name
and `OperationId`. An exception agent code raises is never such an exit: any
`BaseException` that is not runtime-owned control flow is an ordinary Step
failure and leaves no dump. The dying process is the only writer — an uncatchable death
leaves no dump and the Host does not substitute one — and the artifact is
diagnostics-only: it is collected into `core-dumps.json` under the same
redaction as every other member, is never projected to an agent, is never a
canonical Message, and never participates in Actor recovery.

## Decisions, specifications, and active plans

[Event log and storage](event-log-and-storage.md) owns the distinction between
domain truth and observation stores.
Only the dying Sandbox writes a core dump.
Persisted Step Tool-call records are the one authority for a Step's Tool calls;
this surface extends that authority into aggregate observability without adding
another record or counter.
A Step is opened here as its exact recorded transcript, and structured Step
presentation stays with the Workbench Step inspector.
`perdura export trajectory` and `perdura export diagnose` form the one export
command group. The trajectory projection members embed no prompt snapshot:
`canonical/step_prompts.jsonl` holds one line per Step, and
`canonical/prompt_definitions.jsonl` holds each distinct prompt front once.

## Validation entrypoints

- `packages/perdura/tests/unit/host/diagnostics/`
- `packages/perdura/tests/unit/infra/diagnostics/`
- `packages/perdura/tests/unit/host/sandbox/test_core_dump.py`
- `packages/perdura/tests/integration/runtime/test_agent_core_dump.py`
- `packages/perdura/tests/unit/infra/diagnostics/test_diagnostics_bundle.py`
- `apps/perdura-cli/tests/unit/test_diagnostic_command.py`
- `apps/perdura-cli/tests/unit/test_diagnostic_command_failures.py`
- `apps/perdura-cli/tests/unit/test_trajectory_export.py`

## Operations

Use the installed `perdura export diagnose` CLI, or the internal builder it calls, to produce Instance, exact Context, or explicit subtree evidence. Trajectory export remains exact Context. There is no remote diagnosis export.
`/health` is a liveness/readiness projection, not proof that every Context or
provider is healthy. Redaction must complete before an archive is published.
Missing or unreadable optional evidence is named in the manifest and never
represented by a fabricated placeholder file.

A provider inference failure has two statements and one typed record. Its
developer `summary` is one stable class sentence that quotes nothing the provider sent;
the Host log and an execution's `error.message` read it. A failed Step and the
execution it ended also record `model_failure`: the provider code, the attempts
when retries were exhausted, and the upstream text below, with the technical
detail of the same failure -- its category, the exception type and message its
adapter stated under the request's credential mask, the HTTP status, the reply
shape it rejected, how long the request ran and how many provider calls it made. The Dashboard reads
that record, never the class sentence, for a failed model request. Its `agent_sentence` is what the
Agent, and the parent of a Task the failure ended, read: the category and code,
the attempts when it was retried, and the provider's own error text. That text
is produced by one function, `perdura.abi.plugin.upstream_error.upstream_error_text`,
which reads the parsed error body's `message`, `code`, `type` and `param`, else
the response text, else the error's type, and masks every credential the request
carried. When that text is longer than a mailbox gist, the one length cut is
the gist fold, and it names `whole at` the gist.
What a request carried is
stated by one function per adapter, where its requests are authenticated -- the
subscription token, the Codex account id, the model key and any credential the
operator's own request arguments send -- and never by scanning the text. It reads no
response header and no request content. A failed web search states its
upstream's answer through the same function.
The Host log and the existing inference trace span carry the remaining
diagnostic detail: provider, model, provider error code and location, attempt,
timeout owner, timeout reason, transport phase, exception type, and the
remaining timeout when one was projected into a transport. The retry wrapper
writes one `provider inference failed` line per failed provider call: a call it
retries is a warning that also states the attempt and the wait before the next,
and the request's final failure is a warning too: whether it is an error is
its caller's to say, so a Run it fails logs that Run's failure while a
best-effort request such as Run naming logs nothing more. A provider adapter logs its
own attempt detail at debug level, because only the wrapper knows whether the
request retries. That line also carries the HTTP status, the rejected
reply shape, the adapter's stated exception message and the upstream's stated
text exactly as the adapter masked them, so a failure the classification does
not name is readable from the Host log; the `llm.request` span carries the same
status, shape and message. The log line and the span keep the first 500
characters of each, and every Agent-visible statement keeps
the one gist-fold cut. A timeout therefore
identifies whether the operation deadline or a transport-progress guardrail
expired without creating a second diagnostic store. A request parameter the
LiteLLM adapter drops because the model does not accept it is named in the Host
log once per model and parameter set.

## External prerequisites

Telemetry export requires the configured collector endpoint when enabled.
Diagnostic collection must remain useful when optional exporters or external
providers are unavailable.
