# Current state and recovery

## Responsibility boundary

This document owns Actor current-state loading, independently recoverable
Context owners, interrupted Step settlement, operation reconciliation and
terminal-Step namespace recovery. Ordered history and physical generation
eligibility belong to [Event log and storage](event-log-and-storage.md).

Message history supplies queryable evidence and structural Command receipts.
It is never reduced to reconstruct startup state.

## Actor recovery

The native format has one Instance store and one store per Context. Logical
ancestry lives in the Instance Context directory and Context metadata; it does
not select nested storage roots. Stores outside the declared format and revision chain are refused without
modification. The current SQLite revision and admission baseline are both 1, the first release format.
A store carrying another revision is refused unchanged; startup does not infer
missing filesystem identity, Host Handle source provenance, or an older permission policy.

Instance recovery assembles `InstanceState` from bounded current-state records.
`ContextSupervisor` opens a declared Context lazily and:

1. creates its initial store only for a recorded provisioning intent, or opens
   its existing native store;
2. assembles a `CurrentContextState` from its sealed root and its current
   partitions, without reading the records of its history partitions;
3. checks Context identity, parent identity, provisioning identity and, for a
   ready directory entry, the exact opening acknowledgment;
4. loads definitions for current live bindings and nonterminal execution snapshots,
   validates rows with those definitions, and validates unavailable settled
   Plugin rows through the definition-independent history contract;
5. starts `ContextActor` on that validated current state.

A Context opens with current state only, so opening costs the same however long
its history is. `context.current_step` holds each Run's latest Step and, unless
the Run succeeded, every Step after its last completed one, and each open Work
item's latest activity Step; `context.current_operation` holds the Operations
those Steps originated. The history partitions (`context.step`,
`context.operation`, `context.step_prompt`, `context.prompt_definition` and
`context.history_blob`) keep every record and are read only when a read or a
Command asks for history: `ContextSupervisor.snapshot` and the first Command
make the owner load the complete state once, under the writer lock, check that
its derived current state equals the stored one, prepare the writer indexes and
discard interrupted Resource preparation before the first write. Reads that
need only current state use `ContextSupervisor.current`; a `CurrentContextState`
refuses every read of history with `ContextHistoryNotLoaded`. The Dashboard
directory rows behind the workspace list, attention, applications and Home
read current state, so a parked workspace stays listed after a restart. Such
a read loads history only for a Step in flight, which an executing Context has
loaded already, and a Home Work card only to read which Steps registered a
command subscription or whether later Runs joined a single opening Work item. The current
partitions are derived from the complete state in the same commit as the
history, so a crash leaves both or neither, and a rebuild from history gives
the stored current state.

Opening checks retained history only after what it already checked. The
disposable `history_check` table records the position the log's row invariants
(dense positions, whole Command batches, fingerprints, reply and cause
parents) were checked through, and the definitions digest and position the
typed decode was checked through. A later open checks only the rows after
those positions; changed definitions decode the whole history once.

Before serving, closed-ancestor reconciliation reads the validated lifecycle
metadata of provisioned parents. It checks the Context's directory ownership
and opening acknowledgement. The repair opens a parent only when it is
closed and eligible for the existing descendant cascade.

Completing a public-API creation at Host start reads whether its activation
committed, which the current record states, so it loads no history. After a
restart, each runtime path serving a reopened Context reads current state
where that gives the same answer and loads the history where the answer is
history:

- execution supervision, for a queued, running, pausing or cancelling Run, or
  an active Step, before it plans interrupted-Step recovery. A parked or
  paused Run has no Step in flight, so a Context whose Runs are all parked is
  supervised from current state and loads its history when a message, a
  timer firing or a read wakes it;
- Operation recovery, only to settle an unsettled Operation whose owner is
  lost. The Operations and the record that proves a workspace creation still
  owned by its child are current state;
- delivery catch-up, only for an unsettled delivery or an IM activation
  waiting on its greeting's delivery;
- conversation dispatch and workspace reclaim, only for a Context holding
  pending mailbox or unassigned conversation input other than a Step's report:
  whether that input wakes the Context reads which results its code already
  read and which settlement a readiness restates. A report is judged by the
  report alone, so the output a parking Step left unread, which every parked
  Run holds, asks for no history.

An AgentHandle's observation reads the named Context's record, Work, results
and subscriptions, which are current state, so refreshing a held handle loads
no history of that Context. A starting Run finds the Contexts that share
memory with it from their current records, so it loads no other Context's
history either. A parent reading a settled child's outcome, and goal
completion finding a child whose outcome its creator already holds, read the
child's current record; only handing a new outcome to the creator loads the
child's history. `ContextSupervisor.history_loads` counts the loads of each
owner's life.

Schedules, subscriptions, Work, declarations, lineage and configuration are
current partitions and are read without history.

The store checks record identities, order, digests and the root's equality
with the MessageLog high-water. A malformed store cannot become an empty
replacement state. Reopening returns the same communication and execution facts;
provisioning alone does not admit an execution or execute Agent code.

Builtins are part of the running Host, and their digest is the digest of their
source, so every source update changes it. Step 4 therefore resolves a pin whose
name names a shipped Builtin to that Builtin, whatever version or digest it
recorded; Builtin names are reserved from the Catalog, and Catalog pins stay
exact. Before any Context owner opens, Host start reads the validated stores
in provisioning order and commits one native
`context.upgrade_builtin_plugins` Command through the ordinary command
processor for each Context that needs an upgrade. The Command replaces local
Builtin pins and retags compatible declarations of local or inherited
configuration with unchanged values, removals and credential admissions,
including their verified secret revisions. A closing or closed Context keeps
its close-cascade revision. History, Messages, executions,
permissions and Context identity are unchanged. It needs no quiescence: it
changes declarations only, each Run executes the configuration it was admitted
with, and nothing is resident yet. A configuration the shipped Builtin does not
accept stays stored for its old digest and out of effect, and each start
records a `context.builtin_pin_retained` diagnostic with the cause until a
person configures the Plugin again or a release accepts the values. The
Context works without it. Otherwise the next start finds nothing to change.

A settled Run, a waiting one included, keeps its saved configuration as it was
admitted. Reads that need its Plugins, such as a Handle it produced, an email
delivery it routed or its configuration view, resolve its Builtin pins to the
shipped Builtins (`settled_run_configuration`).

A pin nothing in the running Host answers resolves to no package: no shipped
Builtin and no stored Catalog package answers its name, which means a Builtin
the Host no longer ships, because Catalog removal is refused while a binding
holds a package; or its exact package is held refused. Step 4 installs no
definitions for such a pin, whether a binding or a nonterminal Run's
configuration holds it, and its Plugin's history rows stay readable through the
raw-history contract. The same start Command releases such local bindings with
their configuration and names each in the fact's `releases`, so a removed
Builtin or a refused package never locks a Context. A Catalog pin whose name the
Catalog holds only at another version stays a loud
`definition_pin_unavailable`, because re-admitting the exact package recovers
it.

An owner that still fails to open is quarantined until Host restart. The first
failure is logged once with its traceback; the `context.owner_failed`
diagnostic and every 503 refusal carry its typed cause instead of exception
text: `definition_pin_unavailable` with the Plugin names when a Catalog pin is
gone, otherwise `owner_failed` with the kind of its first failure:
`records_invalid` when a record failed validation while the owner opened,
`plugin_failed` when loading a bound Plugin's definitions failed,
`store_failed` when the store could not be opened, read or written, and
`other`. The refusal detail names the Context whose owner
cannot open, which for a lineage read is the ancestor. The Dashboard directory
and the attention query report such a Context, and a Context waiting on an
unavailable ancestor as `parent_unavailable`, instead of failing their reads. The
directory names an unavailable Context by the title its store records, read
without opening its owner, and by no title when that store is unreadable too.
Another Context's Run does not depend on it: memory resolution skips it, a held
`AgentHandle` to it reads as unknown, and a call addressing it returns a typed
`context_unavailable` result naming the Context and its cause.

`ContextExecutionSupervisor` separately owns each Context's execution loop and
replaceable Python residencies. The loop plans interrupted-Step recovery
before ordinary reconciliation. It consumes canonical snapshots and log
advance notifications, and submits commands to the owning Context Actor;
it owns no durable writer or replay database.

Owner failure is local. `ContextSupervisor` retains the failed Context in its
process-local unavailable map, closes its log and notification resources, and
refuses subsequent access through `ContextRuntimeUnavailableError`. It does
not reopen that owner in a retry loop. `ContextExecutionSupervisor` similarly
retains a failed loop's fault. Neither fault is a second persisted lifecycle
or permission declaration.

Opaque secret revisions reconcile against their actual owner's structural
command receipt. Before execution opens, `SecretOperationRecovery.recover_instance`
captures the pending-operation identities from the previous Host lifetime and
handles Instance receipts. `recover_context` requires the Context directory
entry and reads that Context's receipts. Later residency advances reconcile
only that startup inventory: an operation prepared by this live Host is never
classified as an interrupted write. Committed startup work is finalized and
uncommitted startup work aborted.
No recovery path copies plaintext into Actor state or replays a Message payload.

The execution observation projection can survive a Host restart as derived rows in
the Instance store. It is not loaded for Actor recovery. An admitted observation
request verifies Context provisioning identity, execution identity, projection format
and its exact watermark Message against the current canonical prefix. A
complete record-key/digest manifest captured at the current snapshot position
identifies post-watermark changes and deletions; an unverifiable entry rebuilds
from canonical reads. The process-local coverage ring remains the warm path.
Neither persisted projections nor that ring are readiness or execution inputs.

## Bounded records and incremental validation

Partition ordinals preserve the order of each state's tuples. The Context
partition catalog owns metadata, local declarations, executions, Steps, inbox,
WorkItems, communication, results and resources. There is no Job display-order
partition or Task state container. Browser pins are not Actor state.

`context.permission_rule` stores the Context's ordered object rules by their
stable rule IDs. Each record retains its actual owner, level, lifetime, goal
epoch and provenance. Recovery restores those rules without deriving grants
from history or loading separate File, Tool, Network or unmatched-policy records.
The current lineage resolver still decides their applicability when used.

`context.step_prompt` holds one closed prompt-tail record per Step; static
fronts are stored once per digest in `context.prompt_definition`. Provider
requests, recorded Full Context and trajectory readers compose the recorded
front with the admitted window of tails. Recovery assembles those partitions
without scanning historical request payloads. Operations retain request order;
settlement replaces the existing record rather than changing its ordinal.

Immutable values use `perdura.primitive.derived_index` for indexes held beside
the value, outside equality and persistence. `ContextState` indexes executions and
Steps; `RunInboxState` indexes frames and deliveries; Operation, prompt and
communication indexes serve their respective readers. `with_execution` keeps
unchanged nodes, and `prior_history_steps` reads the Context conversation's committed Step
references within the requested window. The Context prepares indexes of
recovered state before accepting commands. Carried operation folds track
measured input and read, shown and written paths. The file-path indexes share unchanged entries across states. The Step index tracks the current
attempt's progress evidence and the maintenance window.

Before commit, `revalidate_replaced_nodes` validates created or replaced nodes.
Unchanged object identities remain trusted only within that already validated
state. `IdentitySpan` bounds changed tuple members. `ContextState.admit_change`
checks execution deltas against frozen configuration ownership and the
Context signature and outcome, execution and Step links, inbox and operation
ownership. An execution admission checks the arriving Run, its definition
pins and its changed inbox links. Opening validates current state; loading history assembles and fully
validates the complete graph.

Partition planning compares predecessor and resulting ordered segments by
identity, then by value where necessary, and serializes only changed records.
The Context prepares the partition key index at writer startup using record
identities. Payload projection runs when the planner compares or writes a
changed record. The transaction verifies changed
record counts from the planned upserts/deletes rather than recounting history.
With `PERDURA_CROSS_CHECK_INCREMENTAL_STATE=1`, the validator and planner also
compute the complete answer and refuse `IncrementalStateDiverged` on a mismatch.
The test environment enables this independent oracle; it is not a second
runtime state authority.

An execution retains its admission and transition Message identities and occurrence
times. Recovery resolves each Run's content-addressed configuration from the
owning Context's configuration partition, independent of history reduction.
Admission and start commit separately. The start fact names the queued
execution and installs its first attempt without copying its configuration.
Step intent uses the selected canonical enabling identity and its paired
time; fresh wall-clock reads do not replace that cause. Physical record
`last_changed_position` remains storage metadata, not a continuation authority.

Namespace observations and recorded runtime contexts are independent Step
capture lanes. A record uses an earlier capture of the same Run as an exact
base when an edit is smaller. Otherwise it stores a checkpoint. Each lane
has at most 31 delta links. Recovery hydrates the materialized Step partition
in order and validates the reconstructed namespace and runtime binding. Typed
history resolves the same base identity through its owning log. The displayed
namespace difference still compares this Step's provider input and published
output.

## Interrupted Steps and operations

Each Context owner also holds bounded, disposable committed record-key coverage.
The command processor supplies its existing state commit plan after durable
commit and before installing the new frozen state. The owner copies only the
planned partition keys and their exact position interval. A synchronous
capture pairs that state with its owner incarnation and either the contiguous
requested interval or an explicit gap. Overflow or publication failure drops
coverage, without faulting an otherwise committed owner. It contains no
display calculation and is never loaded, persisted or replayed at recovery.
Consumers rebuild disposable projections through existing canonical readers
when coverage is missing. Log-advance streams retain their existing contracts.

Step is the Python recovery unit. A started non-terminal Step is settled by one
idempotent native Step terminal command during execution-loop recovery. The owning
Context writer checks its current committed lifecycle and execution state when
admitting that command: a non-open Context or a cancelling execution settles the
Step as CANCELLED with the recorded cancellation facts and Host-derived
execution evidence. A close that has not yet recorded execution cancellation uses
the ordinary user-requested graceful close semantics. No progress or namespace
generation is fabricated. In an open Context without cancellation, the fact branches on
whether the Step's own code ever began executing. That is a fact about execution, not
about whether a decision was recorded: the `model.infer` operation commits at
request time, before the provider answers, so a Step can hold a committed --
even a fully succeeded -- decision without a line of its own code ever
running. What only the sandbox actually running a Step's code can produce is a
further recorded operation beyond that decision, because minting one requires
`begin_step_identity`, which `exec_step` alone reaches.

A Step whose code never began contributes nothing the Agent's next context can
act on: its admitted inbox reservation is returned to pending exactly once, so
a fresh Step re-admits the same work, and a completed-but-unacted-on decision
is not kept for that purpose -- replaying it would act on a context that may
have moved while the process was down. That reservation holds the report of
the Step before the requeued one, so the fresh Step reads that report in its
Mailbox and its output among its observations. The earlier Step's code stays
in the request as assistant text, not as a native call paired with its result,
because only the Step right after a call records that call's result
(`call_precedes`), and the requeued Step contributes no turn. A Step whose code began executing keeps
its reservation consumed by the already committed decision snapshot, and its
terminal fact states what is durably known about how far execution reached;
where no further position was recorded, that is stated as unknown rather than
omitted or guessed. That REQUEUED versus RETAINED choice is the code-began
fact, and it also decides the execution's transition. A Step whose code never
began did nothing, so its execution continues: the same Run, still RUNNING,
admits the fresh Step, records no failure and logs none, and the Dashboard
reads that Step as `interrupted` (its stored terminal stays failed with
`origin=runtime_interrupted`), never as code that raised an error. A Step
whose code began fails its execution as `SANDBOX_FAILED`, which the
system-recovery allowance replaces with a successor.
The recorded prompt's visible mailbox IDs are the Agent-visible inbox;
Step `inbox_message_ids` is reserved Step input and may name a prior
`step.report`. Recovery planning does not require those two tuples to be
equal. Python from the interrupted Step is never resumed or executed again in
either case. When recovery planning cannot produce those Commands, remaining
RUNNING executions settle through the ordinary `FailRun` command, which also
settles an active Step still open on that execution.

A restarted execution can be RUNNING after its last Step terminal committed,
before the next Step started: the stop came between two Steps, or recovery
just settled a Step whose code never began. Nothing of it was lost, so the
same execution continues. Supervision admits its next Step as it would have
without the stop, under the authority the execution was admitted with; it
records no failure, logs no error and admits no successor. Only a failed
`SANDBOX_FAILED` execution, such as one whose interrupted Step's code began,
is replaced within the system-recovery allowance by a successor with
`recovery_of` provenance and freshly resolved authority; that never resumes
the failed execution record.

Operation state remains independently durable:

- `REQUEST_COMMITTED` that never began cannot imply an external result;
- `EXECUTING` without a trusted terminal result settles as
  `OUTCOME_UNKNOWN` whether or not effect settlement is projected to the
  Agent. Turning that projection off removes the unknown status, its
  sentence, and the unknown-outcome guide from the Agent. It does not record
  the operation as not dispatched, not started, or cancelled. The Step
  interruption sentence drops only its uncertainty clause. Generic process
  interruption and namespace recovery stay. A later result read of the
  recorded unknown outcome remains `OperationOutcomeUnknown`;
- `SETTLED` retains its exact outcome;
- a repeated matching `OperationId` returns its recorded outcome without
  calling the executor;
- a conflicting identity is rejected.

The Host sends a settled outcome to the live sandbox without recording
delivery confirmation. A crash can leave the actual send unknown. Operation
recovery and matching retries use the recorded outcome.
`OperationOutcomeCertainty` projects phase and outcome.

File captures submitted with a Step exit are recorded as settled operations
on the exit. Their operation views retain the capture identity, read hash
or write versions and the exit as their source. The Step and these captures
become durable in one commit. Earlier write carries remain durable at their
own recording boundaries.

## Namespace generation recovery

A completed, failed, or errored settled Step may publish one immutable directory
keyed by its terminal Message identity; a cancelled Step publishes no such
directory, because hard cancellation never asks the executor for the value
graph a manifest would reference. A hard-cancelled Step's terminal fact still
carries `StepExecutionEvidence` (code-began and outcome-unknown-operation
facts), which the Host derives from committed Operation state rather than
from anything the executor would report. The manifest independently
addresses:

- the ordinary value graph: a skeleton pickle naming its parts and, as files
  of the same directory, the out-of-band buffers it names, each listed by
  ordinal, size and digest;
- newline-delimited Handle records;
- the bounded namespace observation.

The sandbox pickles every top-level name on its own. Names whose values reach
one object that carries identity (anything but strings, bytes, numbers and the
classes, functions and modules a load finds again by name) are encoded again
together as one part, so no object is in two parts. A part of at least one
memory page, and every buffer of at least one page a part reaches, is an
out-of-band buffer of the skeleton. The sandbox hands the skeleton and every
such buffer over as shared-memory segments of their own, so no object it
creates is larger than its `RLIMIT_FSIZE`. A value the pickler cannot encode
(an open file, a socket, a generator, a lock, some C extension objects), a
buffer larger than that limit and a part whose own encoding is larger omit
from the generation exactly the top-level names that reach them, and the
generation of every other name is saved. In a state-projecting presentation
their `[Variables]` rows
state why (the buffer's size and the limit, or the pickler's error) and that
the value is lost if the residency is replaced; after a restore from that
generation, the namespace recovery lists them under `lost_names`. A skeleton
whose in-band parts together exceed the limit, a skeleton that cannot be
pickled, or a segment that cannot be created makes the value graph unavailable
with a typed reason, which for a skeleton over the limit names its largest
in-band contributors; the Step keeps its own exit and the execution continues.

A generation saves only what changed. The Host offers the sandbox the digests
of the buffers of the generation it continues, the last one this execution
read or published; a buffer with one of them crosses as its digest, and the
store hard-links that file of the continued generation, from the head or its
demoted place, into the staging directory before publishing it. Every
generation directory therefore holds every file its manifest names, and the
retention rule below frees a shared buffer only with its last directory. If
the continued generation no longer holds a named buffer, nothing is published
and the Host dumps again and writes every buffer. Change is found by content:
every part is pickled on every dump and compared by digest, so a value mutated
in place through any reference is written. The Handle binding walk runs only
over values whose encoding met a Handle or a mapping outside `dict`, or could
not be encoded, and a state-projecting `[Variables]` row keeps its excerpt and fingerprint while
its value's content digest is unchanged; a restored value keeps the
fingerprint its generation recorded. Only a reply the Host cannot parse
or a named segment it cannot open is a control-protocol failure. Restore
copies each buffer into memory the restored value owns.

Context current state owns the namespace head: the owning execution and the
reference of the newest generation a terminal Step committed, moved in that
same commit. The commit also records, on the publishing Step, the head it
replaced, so the lineage is the head walked through those links in execution
order across the Context's executions; it is never derived from Step order or
timestamps. The retention rule keeps the lineage's newest
`namespace_generation_keep` generations (declared in `kernel/config.py`), whichever execution owns each and whether or not that execution settled.
The head is state under the Context root; its predecessor is cache, in its
Context's Instance cache entry. The runtime acquires the cache lease within
its shared-lock wait budget, recreating a removed area beneath the Instance
cache when needed. Recovery tries the head and then its
predecessor and never scans unreferenced directories.
The first prompt after a process replacement states that head when the
presentation projects state: the snapshot
Step it names, or that no saved user namespace exists when the head is absent.
That projecting prompt's state segment shows the current bindings. `minus_pi`
withholds the restored-name inventory. The same prompt still states the
interrupted Step's boundary and any uncertain effect. The generation
remains, and an explicit read or print is what a later request shows. An ordinary exception
that publishes its generation is not described as a rolled-back namespace.
The Context's Python value repository keeps exactly the values
`retained_python_value_refs` of current state names. The Context's execution
loop prunes every other value once after it starts and again after each
execution settles, only while no Step is active, no Operation of the Context is
unsettled and its creation is activated: those are the only writers that write
a value before committing the record naming it.
Corruption is lane-local: a bad Handle record cannot discard other Handles or
the observation, and an unusable value graph does not fabricate values.

Namespace generation admission uses the revision declared by
`kernel/execution/namespace_generation.py`. An unsupported revision or a lane
that fails its declared contract is unavailable and is left unchanged.

Handles are rebuilt from current Kernel or host-resource authority according to
`HandleSpec.lifecycle_kind`. Every rebuilt Handle is listed, and the first
Step after the replacement resolves its states like any other Step: the
result state and whether the result was read come from the Operation record,
so recovery restores no read fact of its own. An undeclared or retired Handle type is dropped
with an Agent-visible recovery report and cannot block Actor readiness. Tool
implementations and kernel callables always come from current runtime
composition and are never persisted.
Resource recovery uses the bound driver's Context-scoped
`HeldObjectAuthority.holds` and `recorded_end`, without assigning the object
to the new execution. The contribution-owner chain selects that driver;
current grants still constrain later calls.

The value graph is encoded by the one namespace pickler without copying
anything first, so identity, sharing, cycles, and types survive a restore. The
live namespace and every nested Handle are encoded by reference and resolved
when the graph loads: a name bound to `globals()` restores to the namespace
being restored into, and a nested Handle becomes the Handle the Host resolved
for its path. A resolved nested Handle whose container did not survive is not
dropped and gets no fabricated container: it is reachable as
`me.detached_handles[<original path>]` until the Agent rebinds it.

The Context environment directory `.venv`, under the Context root, is kept
through execution settlement. Once the Context is CLOSED it is evicted behind a
durable install record, published before the venv's rename so an interrupted
eviction is redone at the next Host start, and reinstalled from that record
when a reopened Context next starts a residency; the venv and its record are
removed with the Context root. It is reusable while its `pyvenv.cfg` records the sealed runtime's
Python minor version. A missing directory is created empty; a symlink or a
venv of another minor version is discarded by one rename into the Instance
cache and replaced by an empty one before Sandbox launch, the replacement is
stated to the first Step, and packages an earlier execution installed are not
reconstructed: a restore that needs one reports `RUNTIME_INCOMPATIBLE`. A
reused venv is not proved and no install receipt is read. The sealed runtime
is proved -- metadata refusals and a real import probe of the bootstrap -- at
most once per seed identity per Host process, and again only if its seed
manifest or site-packages directory changed on disk. The Host import-path
refusal reads the site-packages top level, the only place a `.pth` file takes
effect. The Host does not refresh the tree per Step.

Network policy replays as canonical permission state, in the same store and
lifecycle as File and Tool policy. Everything the network path builds from it
is a volatile projection rebuilt on demand and never recovered: the composed
child environment, the copy-on-write Host home view, the ephemeral DNS map, the
execution process gateway, and every open stream. Recovery therefore restores what an
execution is permitted to reach, never a connection it once held, and never a denied
operation waiting to be retried.

Execution reconciliation removes generation directories outside the retained
Context lineage set. Historical execution attribution does not create a second
retention root: the Context owns the head and retained predecessors.
A crash before the terminal Step reference is committed therefore leaves only
an orphan, never an alternative recovery authority.

## Persisted formats and forward compatibility

SQLite roots, namespace generations, Python values and secret-operation
formats each carry an explicit revision owned by their format declaration.
Current data opens directly; known older revisions upgrade through registered
adjacent steps, and unknown revisions receive typed refusals without source
mutation. Format changes use the containing artifact's upgrade authority and
retained source fixtures for its adjacent steps.

Actor-state partitions own payload annotations and record keys; their shapes
advance with the store root, without independent partition migration chains.
Root steps upgrade stored payloads and preserve sealed-state validation.
MessageDefinition exposes the shared JSON migration chain for immutable
Message payload decoding. Current state is never reconstructed by replay.
Closed Contexts keep the same canonical store.

Namespace Handles name interaction requests by `message_id`. The catalog
classifies physical writers and artifact owners and records provenance for
retained source fixtures.

### Context goal outcomes and submitted results

The Context owns one current goal outcome and its Python-value references.
An execution ending is not that outcome. A valid typed return, explicit
valueless return without a return shape, or taken RunFailed commits the goal
outcome once; an operator revision of the goal text clears any settled outcome
so the function is pending again. Valueless completion stores its exact Step
evidence without a Python value, and creator readiness resolves to None without
copying a value. Result observation, cross-store typed-value copy and creator
readiness recover from canonical outcome identity and receipts.
A crash after commit but before copying/notifying cannot duplicate completion
or replay Agent code. New actionable messages reopen current work through the
same transition as goal revision. Creation arguments and return shape stay fixed.

Explicit submitted deliverables and their optional reliable notification are
separate canonical operations. A notification failure cannot undo submission.
Recovery uses retained Context outcome, submission, execution and receipt state;
there is no Home dispatch partition or relay. See
[runtime ownership](runtime-model.md).

## Composition and implementation entrypoints

- [`perdura.kernel.messaging.actor_current_state`](../../packages/perdura/src/perdura/kernel/messaging/actor_current_state.py)
  defines bounded current-state storage contracts.
- [`perdura.kernel.messaging.actor_state_contracts`](../../packages/perdura/src/perdura/kernel/messaging/actor_state_contracts.py)
  owns each partition's payload annotation and record-key projection, and
  decodes and identity-checks its records. A partition's shape advances with
  the store's root revision, not with a version of its own.
- [`perdura.kernel.messaging.payload_digest`](../../packages/perdura/src/perdura/kernel/messaging/payload_digest.py)
  renders the structural digest that detects a changed persisted shape.
- [`perdura.infra.persistence.message_log.sqlite`](../../packages/perdura/src/perdura/infra/persistence/message_log/sqlite.py)
  atomically commits history and current-state deltas and loads current state.
- [`perdura.infra.runtime.actor_state_recovery`](../../packages/perdura/src/perdura/infra/runtime/actor_state_recovery.py)
  validates and assembles current state.
- [`perdura.kernel.run.interrupted_step_recovery`](../../packages/perdura/src/perdura/kernel/run/interrupted_step_recovery.py)
  plans fail-forward settlement.
- [`perdura.infra.runtime.execution.python_runtime_factory`](../../packages/perdura/src/perdura/infra/runtime/execution/python_runtime_factory.py)
  restores referenced generations and the exact environment.
- [`perdura.infra.runtime.sandbox.namespace_generation_store`](../../packages/perdura/src/perdura/infra/runtime/sandbox/namespace_generation_store.py)
  owns immutable lane storage and orphan removal.
- [`perdura.kernel.syscall.outcome_lookup`](../../packages/perdura/src/perdura/kernel/syscall/outcome_lookup.py)
  owns recorded-outcome reuse.
- [`perdura.infra.persistence.contract_catalog`](../../packages/perdura/src/perdura/infra/persistence/contract_catalog.py)
  owns current persistence declarations and fixture metadata.

## Validation entrypoints

- `packages/perdura/tests/integration/runtime/test_actor_current_state_recovery.py`
- `packages/perdura/tests/integration/runtime/test_a_store_opens_without_its_history.py`
- `packages/perdura/tests/integration/api/test_a_restart_keeps_every_workspace_listed.py`
- `packages/perdura/tests/integration/runtime/test_primitive_model_public_boundaries.py`
- `packages/perdura/tests/integration/runtime/test_instance_state_restart.py`
- `packages/perdura/tests/unit/infra/runtime/sandbox/test_handle_recovery_lifecycle.py`
- `packages/perdura/tests/integration/runtime/test_a_step_that_ran_no_code_did_not_happen.py`
- `packages/perdura/tests/unit/kernel/job/test_interrupted_step_recovery.py`
- `packages/perdura/tests/integration/runtime/test_clean_shutdown_step_settlement.py`
- `packages/perdura/tests/integration/runtime/test_a_restart_resumes_work_waiting_on_its_provider.py`
- `packages/perdura/tests/integration/runtime/test_a_run_a_stop_caught_between_steps_continues.py`
- `packages/perdura/tests/unit/host/sandbox/test_namespace_generation_store.py`
- `packages/perdura/tests/integration/runtime/test_current_store_admission.py`
- `packages/perdura/tests/integration/runtime/test_fresh_store_generation_gate.py`
- `packages/perdura/tests/unit/kernel/messaging/test_payload_digest.py`
- `packages/perdura/tests/integration/runtime/test_a_restarted_workspace_resumes_its_wait_and_its_shell.py`
- `packages/perdura/tests/integration/runtime/test_a_returned_workspace_is_read_after_a_restart.py`

## Operations

Startup holds readiness closed until current state, operation reconciliation,
Step settlement, runtime composition, and referenced generation validation are
complete. Graceful shutdown drains accepted Actor commands, and a Context's
mailbox closes only after its stopping Steps have had a bounded settlement
window: a Step still executing when shutdown begins is settled in that same
runtime, funded by `step_settlement_timeout_seconds` on top of its own
execution ceiling, before the mailbox that would carry its outcome closes. A Step that still
cannot settle inside that window is left non-terminal, exactly like a process
stop that discards uncommitted Python memory, and the next start's restart
recovery settles it with `origin=runtime_interrupted` -- evidence, after this
window exists, that the previous stop was not orderly, or that the stop ended
the Step's model request before the provider answered. The stop is not that
request's outcome, so nothing is recorded for it and its code never began. A
process stop cannot
erase accepted history or materialized state.

Email startup reconciliation reads each lease's referenced canonical execution before
transport acquisition. It removes terminal/orphan entries and their bindings,
restores eligible nonterminal entries against their frozen configuration, and
keeps an unavailable owner unreconnected for explicit recovery. Instance state
stores execution identity only, with no mirrored execution phase. The native SQLite
revision is declared in `infra/persistence/message_log/format_identity.py`;
roots outside its registered upgrade chain are refused unchanged.
