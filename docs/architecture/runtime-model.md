# Runtime model

## Responsibility boundary

This page owns command writers, structured lifetimes, scheduling, the resident
code host and fault containment. Context containment is a domain relation; it does not
add a supervisor for every ancestry edge.

## Ownership

| Authority | Durable state | Volatile responsibility |
| --- | --- | --- |
| `InstanceActor` | Administration, Catalog and Context provisioning directory | Serializes Instance Commands |
| `ContextActor` | Declarations, communication, Inferences, CodeRuns, Operations, WorkItems, Subscriptions, Inbox inputs, references and results | Serializes one Context's Commands; the only writer of its rows and facts |
| `ContextSupervisor` | None | Opens Context writers lazily, quarantines unavailable owners and retires a deleting Context's owner |
| `ContextScheduler` | None | Runs one task per started Context in one Host task group, holding that Context's scheduler lanes, code host and operation dispatch |
| Scheduler | None | Keeps the two lanes per Context, applies the wake table and grants atomic Inbox claims |
| Code host | None | Owns the Agent's resident process, its event loop and namespace commits |
| Operation dispatch | None | Admits, authorizes and settles each controlled effect |

The Host brackets these owners with structured anyio lifetimes. A Context's
parent identity is not its parent's Actor reference. The ordinary root Context
uses the same provisioning, declaration and execution contracts as every child.
There is no Home role, permanent root Task, Home operation port or dispatch relay.

Instance and Context writers share the stateless domain-command processor,
immutable Message ABI, typed Command registry and atomic append/current-state
transaction. An execution or Python runtime owns no separate MessageLog.

Execution has one model. An Inference is one model call; a CodeRun is one
Python program submitted to the Agent's resident process, from submission to
settlement. They are the only executions. A CodeRun's `origin` is `inference`
(the model submitted it), `subscription` (a subscription action) or
`maintenance`; execution, settlement and recovery are the same for all three,
and only the default of whether its settlement wakes the model differs. The
data flow is one line: a fact, an Inbox claim, an Inference or CodeRun, an
Operation, a fact.

The ContextActor records a submitted CodeRun before returning its receipt.
Submission compiles the program, extracts the top-level names it writes, and
reports any overlap with the names of CodeRuns still running in its receipt;
the model can rename and resubmit. A returned value is summarized in the
settlement and a large value is stored by reference in the Context's
content-addressed value store.

Claims and every controlled effect recheck the current authorization and the
Context's instructions revision. A revision of the instructions by the
creator is an Inbox input that wakes the Agent and ends no grant. Code still
running under the earlier instructions is cancelled: its next call is refused
or the Host cancels it, and its settlement names the revision as the cause.

Model text is recorded only in the Agent's own context and is sent to nobody.
Every outbound message is sent by code, for example
`await me.get(message_id).reply(...)` or `await child.send(...)`. An inference
that claimed inputs from several senders answers each in code; there is no
text reply path.

## Context provisioning and recovery

The Instance directory records an exact provisioning intent before a Context
store is created. `ContextSupervisor.ensure_context` verifies that intent,
creates or opens its store, and submits the idempotent opening Command. Recovery
checks the opening acknowledgement against the directory. This is a recoverable
cross-store protocol, not a cross-store transaction.

The Host completes the ordinary personal Context's provisioning before exposing
its application services. Reopening reuses its recorded intent and identity.

A Context marked DELETING or DELETED in the directory has no owner: the
supervisor refuses to open it with the typed deleted fact, and
`ContextSupervisor.retire` stops a deleting Context's owner and waits until its
log is closed before its root is removed. Host start completes every
interrupted deletion and closes any open Context it finds under a CLOSED one
before residency reconciliation begins. Reconciliation visits every Context at
Host start and whenever an advance names no Context, which means the Instance
or the Host changed. An advance of one Context visits that Context, the
Contexts whose last visit failed or that are still closing, every open child
Agent, and, when the Context's own record changed, its descendants, which read
its lifecycle and settings. No ancestor needs a visit: residency opens nothing
in an ancestor from a descendant's state, a closing ancestor that waits for its
descendants is still closing, and a delegation's result is committed into the
delegator by the receiver's own observers, or by the completion of the
receiver's close. Releasing a closing Context's residency
also releases its materialized Plugin views and runs the Instance cache's
reclaim pass once observer stop has joined and every driver release has settled.
Driver release runs before transport release, so close can stop and join an
in-flight startup before transport cleanup waits on that startup's owner lock.
A stop that fails or uses up the shared allowance still releases that Context's
transport, memory, and drivers, retains the Plugin views, and does not finalize.
Each Context observer owns a structured child group for fan-out, schedules,
delivery and file bindings. A background failure stops that group, records a
Context residency diagnostic and leaves sibling Contexts and the Host available.
The supervisor alone replaces a failed observer lifetime, never a log advance: it
joins the children, releases the subscription and binding, and starts a new
lifetime after a doubling delay, with one diagnostic per failure. A stop or close
wins at any point, the delay included. A close that fails or is cancelled is
not settlement: new starts are rejected, and the next close still stops every
Context the supervisor owns and closes source bindings. The first failure is
kept, and later Context and source-binding releases still run within the shared
remaining budget. Recovery of a previous
Host's operations is not repeated, because this Host's own executions are still
running. Failures
closer together than a stable period count towards a ceiling; past it, or when
cleanup itself failed, the Context stays quarantined and its directory row reads
unavailable with the reason, until it is stopped or the Host restarts. The
execution supervisor applies the same bounded restart to a Context's execution
loop: a loop that fails after it started publishes one
`context.execution_failed` diagnostic for its Context per failure and is
replaced after the doubling delay, its reconciliation recovering from committed
state; past the ceiling, or a failure before its first start, the Context's
execution stays unavailable until the Host restarts and other Contexts are
unaffected. Its close does not wait for that restart: each attempt of a close
starts a new loop, which ends what the rows say is still open. When a loop's
command to end a turn or a call is refused because something else ended it
since, that end stands and is no failure of the loop. Resident-content
declaration reads join the sole Plugin materializer before reading an execution view.
This is one startup operation, without a background setup watcher; later
Instance defaults resolve through the normal Context configuration authority.

A deleting Context retains one retirement result across cancelled or timed-out
waiters. Store removal requires confirmed log closure; a failed close remains
unavailable for that supervisor lifetime. SQLite log closure rejects new
operations immediately and retains one driver-close task and result. Cancelling
a waiter does not cancel that release, and a failed driver close is not a
successful retry. Pending or failed release results remain owned by database
path across Host lifetimes in the same process, so a new Host cannot delete a
store still owned by an earlier connection. Context Actor quiescence, mailbox
cleanup and log closure draw from the one Host stop clock once a stop has been
requested. That clock is 75 seconds from the first stop request. The Context
unwind phase is capped at 65 seconds and is shared by every residency callback;
a later Context receives only what that phase and the Host deadline still have
left, after a 5-second reserve for one process escalation. A Context close or
service rollback while the Host is still running uses that operation's own
cleanup budget and does not start this phase. The cap is not a delay inserted
into a healthy stop.

Explicit damaged-workspace deletion may quiesce owners before the directory
marks DELETING. Quiescence abandons reconciliation and cancels the execution
child group immediately rather than waiting for running CodeRuns to settle; it still joins all final cleanup before confirming release.
The supervisor excludes each member from reopening for the rest
of its lifetime while confirming the same writer/log closure. Every deletion
also ends the reads of the store first: a read-only SQLite connection makes the
log index beside a closed store again, so a store is copied or removed only
after its last read. The execution
supervisor retains each admitted loop's resource-release outcome after it
leaves the live table. Successful release is recorded only after the structured
child group and every final cleanup complete, before signalling loop completion.
A primary execution fault still prevents new admission; it does not block
deletion when resource release succeeded. Unknown or failed resource release
blocks deletion. Before removing a retired Context root, deletion joins venv
reclaim through its environment manager, serializing with any in-flight
close eviction and its install-record publication. Failed resident or capacity release retains its owning record
until successful release. This changes no Context's
canonical lifecycle. A failed pre-deletion check preserves source state and
requires a new Host lifetime for recovery of excluded owners.

Opening a writer loads and validates materialized current state, checks Context
identity, parent and provisioning acknowledgement, requires the Catalog
packages its bindings and unfinished executions name, then validates typed
history. It never reconstructs
current state by reducing history or executes historical Python. The same
Context layout builder serves every containment depth.

`ContextActor` owns a bounded mailbox. Expected domain refusals fail a request
without faulting the owner. A refusal is a `CommandRefusal`. Every domain
refusal type carries that marker. The one place that runs a Command's handler
raises its untyped `ValueError` or `LookupError` as `ContextCommandRefused`,
because the stored rows did not allow the Command; callers that race another
writer catch that type. A malformed Command is a `CommandDecisionRefused`.
Nothing has been appended at that
point, so the owner's state is untouched and faulting it would only make a
repeatable request a permanently unavailable workspace. An unexpected writer failure marks that Context
unavailable before faulting the mailbox. The supervisor contains the failure,
closes the owned log and observation hub, and preserves the durable directory
and store for explicit recovery. Sibling writers and Instance administration
remain available. Opening, unexpected command and cleanup failures publish
Context-scoped owner diagnostics through the Host's existing diagnostic sink.
These records state the failure phase and exception class, without raw exception
text. The first failure remains the unavailable owner's cause; later cleanup
failures receive separate diagnostics without replacing it. A failed owner is
not automatically reopened within that supervisor lifetime. Explicit recovery
opens a new Host and supervisor lifetime; repeating a read does not retry the writer.
The rows of a Context answer although its owner failed, so whoever states or
decides that a Context can act asks the supervisor as well: a person's reads, a
delegation, an AgentHandle and the list of Workspaces. A Context at rest gets no
owner; the start of the Host checks its packages once in the owner's place.

An error while opening or cleaning up an owner also belongs to that Context.
Ambient cancellation propagates to the surrounding lifetime; cancellation
raised by an owner's own startup or cleanup must not cancel unrelated owners.
Cleanup is shielded and bounded.

Current Context assembly for startup and stored-state reads shares the
supervisor's bounded state assembly budget with full-history recovery.
Assembly runs off the Host loop, and the supervisor publishes the owner only
after it validates the assembled state against the Instance directory. The
explicit version-switch check still opens and verifies every ready Context's
full history.

An `InstanceActor` fault makes the Instance control plane unavailable for the
process lifetime. It does not erase Context state. The actor reports the fault
to its owner once, where it decides it, and the Host stops to be started
again; diagnostics report the fault until it stops.

The Host retains one open directory descriptor for its validated Instance
root. Instance and Context state, history, command and filesystem admission
share that lease. A missing, inaccessible or replaced root permanently stops
new reads, writes and Agent execution for that Host, even if the original path
returns. The next authority access detects the loss and wakes the structured
capability owner to stop execution and observers before releasing Context
writers, transports and runtime dependencies. The Host then releases its
managed processes and hub and stops to be started again; the runtime fault
diagnostic answers until it has stopped. Cleanup does not recreate the root or
write into a replacement; evidence publication remains unconfirmed when its
original directory is unavailable. A fresh Host performs normal store
validation and recovery.

## Scheduling, claims and wakes

Each Context has two lanes, each with a global concurrency limit:

| Lane | Within one Context | Global |
| --- | --- | --- |
| Inference | At most one at a time; input arriving during it waits for the next | Round-robin under each provider's concurrency limit |
| Code | Several CodeRuns run concurrently on the resident event loop | Resident process count and CPU slots |

The ready index is rebuilt at Host start from the rows: unclaimed Inbox
inputs, submitted CodeRuns and due timers. A claim records the Host session
and attempt number.

Every reason to wake a model is a typed Inbox input. The native admission
records the exact Inference identity, its input claims, model, pinned
configuration reference and admitted authority. The same transaction records
its active lifecycle. A fact has exactly one consumer, chosen by one atomic
claim in fixed order: a live coroutine awaiting
it (a reply, a card, an Operation, a WorkItem); then a subscription whose
source matches it; then the wake table. The claimant is recorded. A consumer
lost to a restart passes the fact to the next consumer, so no input is lost.
The claim commits with the input when code already awaits it, and with the wait
when the input came first and no inference was opened for it. The inference
that reads an interrupted CodeRun also takes the answers that CodeRun awaited.
What the Agent's own code posts, a card included, is no input to it.
An inference claims every pending input atomically when it starts.

| Input | Wakes the model |
| --- | --- |
| A message from a person or another Agent | Yes; a follow-up anchored to a delegation or card is first routed directly to its owner |
| CodeRun settled, `origin=inference` | Yes, for every result; the submitting model answers for it |
| CodeRun settled, `origin=subscription` | Only on failure, `NeedsDecision` or unknown outcome |
| Either default above | Overridable at submission by `notify="always"`, `"on_failure"` or `"never"` on the `code` tool and `events.subscribe` |
| `NeedsDecision` | Yes, once per settlement |
| Long-running reminder | Yes; not fatal |
| A result an awaiting coroutine consumed (Operation, reply, WorkItem) | No |
| A call that ended after its code, which nobody awaits | As the settlement of that code, by its `notify` |
| A delegated result nobody awaits | Yes, the delegator once; Personal for work it delegated for the person |
| Instructions revised by the creator | Yes |
| Maintenance due | Starts a maintenance-mode inference |
| An inference ended because its context was full | Goes on with the same work in a new inference after Maintenance |
| An idle Agent with an open WorkItem it owns | One reminder listing those WorkItems, until an item is taken up again or a wait is declared for it |

A result the `code` tool already returned inline to the model counts as
claimed and does not wake again.

Four edges follow from these rules rather than adding new ones. An Operation
that settles while no coroutine awaits it reaches the model through the
settlement of the CodeRun that started it, not as an input of its own.
Closing an Agent settles none of its WorkItems: they stay open, come back
when it reopens. A delegator's code awaiting one ends with the reason when the
owner is closed, lost or failed, and may await it again. The Agent's instructions are its
opening brief; creation posts no separate opening message. A delegation's
identity derives from the delegating call, so a replayed call reuses the
same WorkItem; the Runtime never re-delegates failed work, and delegating
again is the delegator's decision.

The consecutive no-progress ceiling (`kernel/run/no_progress.py`, default 5)
counts model-submitted CodeRuns, one chain per submitting inference. A
settlement makes progress
when it consumed new input, changed state (a changed file, a successful
mutating Operation, or on success a changed namespace) or observed something
new. A failure is judged by what it did, not by the values it left: the same
code, failure category and location and the same requests are the same
failure, and dynamic exception text is no progress. At the ceiling the model
chain stops being woken by such settlements. Any progress resets the count. A
ceiling that is hit reports as that limit whatever kept failing.

A subscription is judged by outcomes alone: as many failed firings in a row
pause it, a successful one resets the count whatever it found, and one whose
outcome is unknown pauses it at once ([Event system](event-system.md)). The
person is told the source, the count and the latest error, and a confirmation
resumes it.

Agent Context controls act on current work inside the owning Actor command
decision. Operator controls carry revision/conflict protection so a stale
observed command cannot stop a successor; conflicts never refresh and retry
an old intent. Pausing stops claims; inputs queue until resume.

Each persistence submission receives a fresh finite mailbox admission and
start deadline. Dequeue transfers a live request to the Actor. A request that
expires or is abandoned while queued never runs. After that handoff the
caller remains attached through settlement, including when its surrounding
cancellation scope is cancelled. The executor owns its operation budget and
the Actor returns the resulting outcome.

Each mailbox ask retains a unique request identity, safe command name and identity,
caller Context, CodeRun and Operation where available, and enqueue, admission,
processing, outcome and reply timestamps on the monotonic clock. Start timeout
and failed reply delivery diagnostics share these facts. Caller identities are
task-scoped and remain distinct from the target Actor. Payloads and failure text
are excluded. A timeout adds no effect retry.

Body-free log-advance subscriptions wake reconciliation and own no recovery
cursor. There is no periodic state-polling loop.

A cancelled CodeRun has `runtime.execution.compute_stop_grace_seconds`
to finish cleanup before the Host interrupts its process. The default is
ten seconds.

The first stop request assigns `runtime.execution.cancellation_escalation_seconds`
to the execution subsystem's owned TaskGroup. Its default is the sum of the
decision and operation budgets, a five-second reserve and the settlement
budget, 370 seconds with the shipped configuration. Repeated or concurrent
requests do not extend it. Expiry cancels the scheduler and the code host,
then the existing bounded cleanup releases owned resources. Cancellation does
not manufacture a settlement; reopening the Context settles running CodeRuns
as interrupted through the recovery authority. Host process teardown remains a
separate lifetime.

If a stop waiter is cancelled before its execution owner finishes, that owner
continues its bounded cleanup. After successful exit, a CLOSING Context receives
the existing Host activity hint so residency reconciliation can finish without
another domain command. The hint neither records a fact nor retries an external
effect. An OPEN Context receives no close hint.

## Resident process

Each active Agent has one resident sandbox process with one event loop and one
global namespace, a `dict`. The Host's own event loop runs only the Runtime
(scheduling, persistence, inference calls) and never Agent code, so N active
Agents run N resident processes and N event loops beside the Host's.

The event loop runs for the life of the process. Submitting a CodeRun sends it
over the existing IPC; the process compiles it with
`PyCF_ALLOW_TOP_LEVEL_AWAIT` against the shared namespace and starts the
resulting coroutine with `loop.create_task`. Code compiles as a module:
top-level `return` does not exist, and a final expression's value is the
CodeRun's value, shown to the model only.

- A top-level assignment writes the shared dictionary and is visible to other
  CodeRuns at once, before settlement. Mutable objects are shared by
  reference. asyncio objects stored in the namespace, Handles included, can
  be awaited by another CodeRun. Function locals belong to their call.
- There is no per-CodeRun overlay or merge: an overlay would isolate only
  rebinding, not in-place mutation.
- Switching happens only at `await`. CPU-bound or blocking synchronous calls
  go to `await asyncio.to_thread(...)`; heavy computation can run in a
  separate process through the shell.
- A contextvar records the current CodeRun id; child tasks, syscalls and
  printed output are attributed to it. A CodeRun settles when every task in
  its scope has ended. Cancelling a CodeRun cancels only its scope.
- An event-loop watchdog records which CodeRun blocked the loop past its
  threshold and at which line, and reports it to the model in the
  long-running reminder.
- Different Agents, children of one workspace included, have separate
  processes and namespaces and exchange data only through messages, WorkItems
  and files.

A process is created when a Context first needs to run code and restores the
newest committed namespace. It is idle when no CodeRun runs; a coroutine
awaiting something is running. The code lane of a Context (`ContextLanes`) owns
one rule for the process and for the shell, browser and MCP sessions its code
opened: once the Context has committed nothing for 15 minutes
(`code_idle_reclaim_seconds`), both end. A session lives on when its process
ended earlier, and ends by the same rule without one. A command that still runs
in a session, or one that waits for an approval, is an open call of ended code:
it needs no process, but the 15 minutes start only once it has ended, because it
may need its session.

`CodeResidencyPool` makes room earlier, for every Context of a
`ContextScheduler`. A process has one of `max_resident_tasks` places while at
least one of its CodeRuns works. A CodeRun with a call that waits for what
others commit, such as a reply, a WorkItem, a Handle or a person's answer, does
not work, nor does one with a call that waits for the secret store, which may
need a person first: the wait itself says so, and once all its CodeRuns wait the
process gives its place back and keeps its memory. The answer goes to the code
once the process has a place again, from the same queue in which new code waits.
So the Agents that others wait for always find a place. Between two CodeRuns of a turn
a process keeps its place, and is asked to close only when another Context waits
for one, least recently used first. Once the turn is over the process rests: it
has no place, and the resting processes together may hold
`resting_code_max_bytes` (512 MiB), beyond which the one idle longest closes.
The Host reads what a process and its children hold (resident bytes, as the
runtime statistics show them) once when it comes to rest after code, because
nothing runs in it until the next code. A process above the limit alone does not
rest.

The namespace is committed before a process closes, so the next one restores it
and tells the Agent which names could not be saved.

The namespace commits at every CodeRun settlement and before reclaim. A
commit is the namespace at that moment, values written by still-running
CodeRuns included. It writes only the top-level names assigned since the last
commit and deduplicates large values by content. A value that cannot be
serialized (an open connection, a live Handle session) is recorded as missing
and listed at restore. Each new process restores the head commit; it never
replays historical Python and never restores a call stack. Handles in the
restored namespace rebind by object id, and awaiting one that already ended
returns its terminal value. A child Agent starts with no commit.

The resident process is the session; the OS sandbox is disposable. The
process runs under the OS isolation profile frozen when it started. Effects
outside the process cross the syscall boundary as Operations, each checked
against current permissions; a leaving beyond the isolation asks through the
existing approval and is executed by the Host. Each shell command runs in a
sandbox built from the current configuration and discarded after it. A
widened permission therefore needs no process change: new commands use the
new configuration and the process adopts it at its next idle reclaim. A
tightened permission applies at once: a revoked account, tool or outbound
target is refused at the next Operation, and tightening the process's own
OS isolation scope (for example from writable to read-only) replaces the
process, settling its running CodeRuns as `interrupted` and restoring the
namespace from the latest commit. A change counts as widened only when every
declaration is proven at least as wide as before; a mixed change, or one whose
direction cannot be read, counts as tightened. A CodeRun whose Context changes
its declarations or File policy while the CodeRun is starting starts again under
the new ones; it is not settled as `interrupted`. Permission or metadata revisions alone do not
replace Context-held driver owners; materialized Plugin views follow the
construction inputs described in [Plugin system](plugin-system.md).

A process crash or Host restart settles every running CodeRun as
`interrupted` with the committed Operations and unknown outcomes; the next
process restores the latest commit, and subscriptions keep firing from
committed facts.

Pending Email acquisition is joined before its leases and inbound bindings are
removed and its sockets close. Committed outbound deliveries own independent
mail submission attempts.

The model names each CodeRun with the `code` tool's `title`. No inference
names executions; a person's Context title is the Context's only other label.

The `ProcessBroker` is OS parent and reaper for managed subprocesses.
`ProcessRegistry` owns their Host lifetime. Broker loss fails pending and live
work without a fallback spawn path; process groups cannot outlive their owner.

A condition the Host process cannot recover ends that Host and starts a new
one. Its owner reports it to the Host's `ShutdownClock`
(`stop_to_restart`) once, before any waiter it fails resumes: the process
broker on a loss nobody asked for, the Instance-root lease when the root path
names another directory or none, and the `InstanceActor` when its fault makes
the control plane unavailable. The broker logs one error line when its child
exits, with the child's pid, return code and whether the Host restarts. The
`ProcessRegistry` also reports the first spawn the broker refused as lost or
closing, whether or not the broker reported its loss; the clock treats it as a
broker loss unless the Host is already stopping, so a scheduled wake never
fails against a broker that is gone while the Host keeps serving. The clock
keeps the first reason
(`HostRestartReason`) and marks the stop, so no claim is granted and
provider waits end from then on. The HTTP server records the reason beside the
Instance lock (`<instance>.restart.json`), stops through the ordinary
shutdown, and the Host process exits with `HOST_RESTART_EXIT_STATUS` (75).
`perdura start` then starts a new Host, whose restart recovery settles the
CodeRuns the stopped Host left. A finished Plugin dependency installation
restarts the Host through the same clock. A new condition joins by reporting to the same
clock; nothing restarts a broker, reopens a lost root or rebuilds the actor
inside one Host.

Each launch first execs an isolated standard-library launcher in the broker's
session. It waits for the Host to record its stable identity and confirm the
launch before creating the workload session and execing the admitted command.
Closing the confirmation pipe prevents an unacknowledged target from starting;
the exec-status pipe preserves actual launch failures. The caller's requested
signal scope remains independent of this session ownership. Session release
captures and signals its members, joins kernel exit notifications, and reconciles
members created before those exits before publishing confirmed process exit.
Streams retain separate ownership until EOF: per-child acknowledged stdin
chunks and per-stream output credits bound data delivery while the request loop
continues serving control. An unread output stream cannot delay exit notification.

## Shutdown and external effects

The Host stops execution and joins owned work before releasing writers and
logs. Instance ingress closes before Context resources unwind, so a command
already accepted can still commit and a new command is refused. A Host stop
releases the live email transport and does not commit removal of an open
Context's retained email connection; the next Host restores it. Archive
settlement commits that removal and releases the transport, including when a
Host stop has already been requested and the instance still accepts the
command. A departure that does not finish both keeps the connection and the
driver that still owes it. The Context stays closing until a later close
confirms the removal and the live release. One release failure does not skip
the others. A dispatch in progress gets the existing bounded settlement
opportunity.
An Inference whose model request the Host stop ends keeps its admitted
lifecycle open, and the next start asks again from its committed evidence.
So does one that waits for its code: the wait ends with the stop request
however long it was to last, the code settles as interrupted, and the next
start goes on with the inference from that result. An environment build ends
with the stop request too, without publishing anything. On upgrade, an interrupted Step is settled from its recorded interruption
evidence and the old Run ends. A working Run ends as stopped so a native
Inference can answer the same input; an already requested pause or cancellation
retains that outcome. Old Step and Run records stay readable and their
interrupted work is never dispatched as another Step.
A process lost before settlement leaves interrupted CodeRuns for recovery,
never a fabricated terminal result.

HTTP draining and Host teardown draw from one 75-second stop clock that
starts at the first stop request. A direct application exit, with no HTTP
server in front of it, is that request too and marks the clock before
Context unwind. Work that releases a Context while the Host is still
serving does not start that clock or its unwind phase. The
drain stays a short 2-second window under a 3-second cap. Later phases are
caps of the time still left, not
added waits: signal handling stays inside the server's existing turn (1
second), the hub 2 seconds, managed-process
escalation 5 seconds for one terminate-then-kill-then-reap, the broker 5
seconds, process homes 2 seconds, and interpreter exit 2 seconds. Context
and service release keeps the 5-second escalation reserve when more than
that remains. A release still starts when no time is left: one that needs no
wait finishes, and one that has to wait is abandoned and stated. A published driver provides an asynchronous shutdown before
its operations are published. An unused deferred driver is not constructed
just to stop it. The broker asks an owned child to exit and confirms that
exit before the broker itself exits; if the deadline wins, the unconfirmed
identity stays. The Host does not re-raise the stop signal after handlers
are restored, so interpreter cleanup still runs. An interrupted CodeRun does
not settle any WorkItem. A provider stream waiting for another chunk
ends when this host's stop is marked; that signal wakes the wait. An
upstream timeout or transport error stays that error. The attempt is not
retried. An inference whose model request the stop ended -- in flight,
waiting to retry, or not yet sent -- records no outcome for it: the stop is
not the provider's answer, so its claim stays with the stopped Host session
and the next start releases the claimed inputs to the next inference. The
retry wrapper builds no error for the stop and publishes no inference failure;
it logs the stop at info and raises `ProviderRequestStopped`.
The Host writes a conservative resource statement synchronously, before the
bounded release of the hub, managed processes, broker and process homes
begins. The write spends none of the stop budget, so a spent budget or a
process that exits during the release still leaves the statement. After the
release the Host clears the statement when release is confirmed, or rewrites
it with what stayed, again synchronously. A statement that could not be written
makes the next start of the Instance in the same process refuse, since the
outstanding resources are unknown.
Processes carry their captured PID and creation time, and hub endpoints carry
their acquired path, device and inode. Startup reconciles outstanding resources
before serving the Instance; an unsuccessful reclaim retains its statement and
refuses startup. Reused PIDs and replacement socket paths are left alone.

External effects cross the typed syscall boundary and canonical Operation
state. Background completions are bracketed by their owner's lifetime.
Releasing ownership stops effects and prevents late completions from committing.
A live owner's completion failure settles its original Operation with its cause.
An unknown external outcome remains unknown; retries use recorded operation and
receipt identity rather than blindly issuing another effect.

Shell privilege and external-process admission use typed permission and
operation-bound approval. A posted message does not authorize a launch. Denial,
timeout, broker failure and execution settle the same Operation. These paths
do not turn an ordinary shell into an ambient privileged process.

## Implementation entrypoints

Paths are relative to `packages/perdura/src/perdura/`:

- `kernel/actor/instance.py`: Instance writer.
- `kernel/context/actor.py`: Context writer.
- `infra/runtime/instance_lifecycle.py`: administration lifetime.
- `infra/runtime/context_supervisor.py`: opening and quarantine.
- `infra/inbox/scheduler.py`: the scheduler: one task per Context with an
  inference lane and a code lane.
- `infra/coderun/`: the code host: the resident process, its effects and
  calls.
- `infra/runtime/execution/recorded_call.py`: what one recorded call may do.
- `infra/runtime/execution/run_owned_operations.py`: what its provider may ask.
- `infra/runtime/context_execution_access.py`: recorded caller validation and
  coordinated Context writes.
- `bootstrap/application_host.py`: final composition and lifetime order.
- `bootstrap/host_services.py`: what every composition of one Host shares.
- `bootstrap/context_services.py`: Context package, owner and read composition.
- `bootstrap/context_execution_composition.py`: Python execution, continuation,
  supervisor and observer composition.
- `bootstrap/context_transport_services.py`: Email/IM and delivery composition.
- `bootstrap/context_background_services.py`: closing, residency and deletion
  composition within the Host lifetime.

Actors receive typed ports, registries and clocks. Domain code receives no
container or raw SQLite connection. HTTP and Plugin adapters submit through
application authorities rather than constructing competing writers.

## Related authorities and validation

[Event log and storage](event-log-and-storage.md) owns transactions;
[Code-act execution](code-act-execution.md) owns CodeRun execution, settlement and capture;
[Context lifecycle and data plane](context-lifecycle-and-data-plane.md) owns
prompt projections.

Behavior evidence includes these paths relative to `packages/perdura/`:

- `tests/integration/runtime/test_context_directory_restart.py`
- `tests/integration/runtime/test_context_owner_fault_containment.py`
- `tests/integration/runtime/test_context_lifecycle_transitions.py`
- `tests/unit/infra/runtime/test_context_scheduler.py`
- `tests/unit/infra/runtime/test_context_residency.py`

Their presence is not a passing receipt. Readiness and delivery require the
repository selector and exact-tip validation authorities.

Sandbox startup imports the admitted binding models independently of Host
authoring and registration interfaces. CEL parsing is loaded only when a
condition is compiled or evaluated. Observation models defer unused schema
construction until validation; one process-wide reentrant owner serializes
first schema rebuilds and retries a failed construction on later validation. Once namespace binding completes, the sandbox
releases the decoded startup binding documents; tool bindings and the Handle
registry retain their validated contracts. Each sandbox remains an independent
interpreter, and only the Context's admitted implementations are resolved.
