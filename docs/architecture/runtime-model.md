# Runtime model

## Responsibility boundary

This page owns command writers, structured lifetimes, execution residency and
fault containment. Context containment is a domain relation; it does not
add a supervisor for every ancestry edge.

## Ownership

| Authority | Durable state | Volatile responsibility |
| --- | --- | --- |
| `InstanceActor` | Administration, Catalog and Context provisioning directory | Serializes Instance Commands |
| `ContextActor` | Declarations, communication, executions, Steps, CodeRuns, Operations, Work, schedules, references and results | Serializes one Context's Commands |
| `ContextSupervisor` | None | Opens Context writers lazily, quarantines unavailable owners and retires a deleting Context's owner |
| `ContextExecutionSupervisor` | None | Owns one independent `ContextRunLoop` per started Context |
| `ContextRunLoop` | None | Reconciles committed execution state, admits and dispatches Steps, brackets Python residency |
| `PythonRuntimeActor` | None | Owns a replaceable Agent, sandbox and execution residency |

The Host brackets these owners with structured anyio lifetimes. A Context's
parent identity is not its parent's Actor reference. The ordinary root Context
uses the same provisioning, declaration and execution contracts as every child.
There is no Home role, permanent root Task, Home operation port or dispatch relay.

Instance and Context writers share the stateless domain-command processor,
immutable Message ABI, typed Command registry and atomic append/current-state
transaction. An execution or Python runtime owns no separate MessageLog.

The CodeRun queue records the submitted program and inputs before returning its
append receipt. A Context grants an exclusive claim for the queue head. Only
that claim may settle the run. The current-state store retains pending entries,
the active claim, and settled outcomes across Context reopen. The execution supervisor
settles a recovered claim as interrupted before its loop reports ready.
When an executor is supplied, a structured queue consumer in that loop
subscribes before reading current state. It processes one claim at a time and
shares a code capacity limit across Contexts, independently of the Run loop's
residency slots. Stopping the loop cancels the consumer and joins it before
releasing the Context subscription.
A resident executor gives each sandbox submission the committed claim identity.
A returned Python value is stored in the Context's value repository and the
settlement holds its reference. Value pruning coordinates with claims so an
uncommitted result stays available to the active executor.
A CodeRun settlement requesting judgment also becomes an input in its owning
Context. The ordinary wake dispatcher uses the settlement Message as the
admission identity, so reconciliation after restart can admit an unconsumed
request and recognizes one that already admitted a Run.
Code submissions and claims capture the Context's code goal revision. An
explicit goal change advances this revision and invalidates queued code and
future effects from older claims. Normal conversation completion still expires
the conversation's temporary grants, while the code goal revision stays fixed.
A store without an existing code goal revision partition reconstructs the
revision from committed goal edits. The latest accepted code submission or
inference reply can supply the starting revision for the edits after it. This
preserves revisions from earlier experimental Hosts and keeps goal edits in a
legacy Context from introducing a new current-state partition.
When the loop has a Context inference executor, a Dashboard input or a code
judgment wake can use its admitted Run as an inference envelope. The completion
settles that Run and consumes its exact input in the same append as its reply
or code submission. This path does not allocate a Python Step.

An anchored handoff from Personal records its Dashboard input and Workspace
message in the Workspace's parent channel. A direct text reply on that thread
is projected back onto the original Personal Dashboard message. The projection
uses the Workspace reply identity so retry or restart preserves one reply.
Each handoff uses its recorded Operation identity. Repeating that Operation
keeps the receipt, while a Personal request can send separate instructions to
the same Workspace.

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
before residency reconciliation begins. Releasing a closing Context's residency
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
remaining budget. Host run naming lives in the supervisor's own task group;
stopping one Context does not join those naming tasks. Recovery of a previous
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
unaffected. Resident-content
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
child group immediately rather than waiting for a live Step to reach its
compute deadline; it still joins all final cleanup before confirming release.
The supervisor excludes each member from reopening for the rest
of its lifetime while confirming the same writer/log closure. The execution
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
identity, parent and provisioning acknowledgement, loads exact retained Plugin
definition publications, then validates typed history. It never reconstructs
current state by reducing history or executes historical Python. The same
Context layout builder serves every containment depth.

`ContextActor` owns a bounded mailbox. Expected domain refusals fail a request
without faulting the owner. A refusal is a `CommandRefusal`. Every domain
refusal type carries that marker, and the domain Command pipeline raises an
untyped `ValueError` or `LookupError` from authorization, decision or
pre-reduction as `CommandDecisionRefused`. Nothing has been appended at that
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

## Execution admission and Step dispatch

`agents.create` provisions a child Context with one goal and a fixed args/return
signature when that entrance is visible (`subagents_enabled`, default true).
Messages address existing Contexts. Only the runtime admits an execution for
actionable creation, directed input, an event message or a satisfied recorded
wake condition. Opening a Context with a non-blank goal is actionable
creation; a name-only Context whose goal is blank stays idle until later
actionable input. Ambient history is not actionable. An execution has no caller
Handle, goal, arguments, return contract, priority or manual name.

`ContextState` admits at most one mutating execution and Step per Context;
different Contexts execute independently. Admission freezes then-current driver,
settings, Plugin pins, secrets and permission scopes. Account and counterpart
grants follow their declared lifetime; a sandbox task answer covers the
Context's current goal within its Host, and Allow once the one Step that
takes it, or the subscription whose registration took it while that
subscription is active in the goal. Live capability checks
remain in force. Committed `step.started` is the activation
barrier; coroutine scheduling is not an activation authority.

Every return, suspend/wait, pause, failure or cancellation ends the execution
permanently. Waiting conditions and paused scheduling belong to the Context.
A later actionable wake starts a new execution with fresh authority. Inputs
arriving while paused queue until explicit Context resume. Resume admits work
only when actionable; it never reopens a historical execution. Agent Context controls select current work inside the owning Actor command decision.
Operator controls carry revision/conflict protection so a stale observed command
cannot stop a successor; conflicts never refresh and retry an old intent.
Only the explicit goal return/failure changes the Context's function outcome.

Every committed active Step is dispatched even if its Context has begun closing.
Before residency acquisition and again before code execution, current execution
cancellation settles that Step as cancelled without running code. A cancellation
already present at dispatch needs no Python residency or sandbox. Reconciliation
refreshes canonical state after awaited completed-execution cleanup before selecting
work, and dispatch rechecks it so an already settled Step is never executed again.
The execution loop owner removes its supervisor entry when it ends; a cancelled
stop waiter cannot retain a dead loop.

The loop derives continuation, mailbox input, filesystem projection and runtime
binding from canonical state. Runtime File authority and the state used to bind
the committed Step are read together under the admission coordinator. File-policy
reads for an earlier snapshot compare configuration scope and permission goal
epoch; an unrelated record update does not invalidate their authority.
Startup, inference and execution retain their own
phase bounds. Each persistence submission receives a fresh finite mailbox
admission and start deadline. Dequeue transfers a live request to the Actor.
A request that expires or is abandoned while queued never runs. After that
handoff the caller remains attached through settlement, including when its
surrounding cancellation scope is cancelled. The executor owns its operation
budget and the Actor returns the resulting outcome. Startup, inference,
execution and settlement failures follow the typed execution failure policy.

Each mailbox ask retains a unique request identity, safe command name and identity,
caller Context, Step and Operation where available, and enqueue, admission,
processing, outcome and reply timestamps on the monotonic clock. Start timeout
and failed reply delivery diagnostics share these facts. Caller identities are
task-scoped and remain distinct from the target Actor. Payloads and failure text
are excluded. A timeout adds no effect retry.

Body-free log-advance subscriptions wake reconciliation and own no recovery
cursor. Timed waits implement cancellation deadlines; there is no periodic
state-polling loop.

The Context writer publishes only generic committed partition/record keys into
its bounded in-memory coverage ring before exposing the installed state.
Snapshot capture is synchronous with that ring and identifies the owner
incarnation. Projection readers cannot add work or awaits to the writer path;
coverage loss asks those readers to validate a persistent derived prefix or
rebuild rather than retrying a writer. Only observation readers write the
auxiliary Instance projection table; it adds no work to ordinary Actor commits.

The first stop request assigns the existing complete cancellation escalation
window to the execution loop's owned TaskGroup. Repeated or concurrent requests do
not extend it. A Step may settle naturally within that window. Expiry cancels
the live loop and residency, then the existing bounded cleanup releases owned
resources. Cancellation does not manufacture a terminal Step; reopening the
Context records interrupted execution through the recovery authority. Host
process teardown remains a separate lifetime.

If a stop waiter is cancelled before its execution owner finishes, that owner
continues its bounded cleanup. After successful exit, a CLOSING Context receives
the existing Host activity hint so residency reconciliation can finish without
another domain command. The hint neither records a fact nor retries an external
effect. An OPEN Context receives no close hint.

## Python residency

A Context execution loop holds at most one Python residency. Before dispatch, the
loop compares `RunRebindAuthority` with its resident binding and replaces an
idle residency if needed. It never swaps a residency underneath a dispatching
Step. Durable execution identity survives an idle residency replacement.

A `ContextExecutionSupervisor` shares `ResidencyConfig.max_resident_tasks`
across every Context loop it owns. A loop waits for capacity before committing
a new Step or dispatching a recovered active Step. A full capacity evicts no
residency: the loop waits until an execution ending releases one. Each
Context still owns at most one mutating execution; callers supply no execution
priority.

An execution ending releases residency and wakes loops waiting for capacity.
Pending Email acquisition is joined before its successful execution leases and
inbound bindings are removed and its sockets close. Committed outbound
deliveries own independent mail submission attempts. Graceful cancellation has bounded
escalation; hard cancellation closes the execution process and derives evidence
from committed Operations rather than requesting a final executor report.

A namespace generation is retained terminal-Step evidence. Context current
state owns one namespace lineage and its head, in commit order across all
executions. Each new residency restores the newest readable generation before
its first Step; it never replays historical Python. Handles rebind independently
against the new execution's current authority, and lost or replaced bindings
are stated in the first-Step recovery notice when the presentation projects
state. When that residency replaces a
process that died during a Step, or follows a Step settled as interrupted, and
that Step did not publish the namespace head, that projecting notice names the restored
snapshot or states that no saved user namespace exists. The projecting state
segment then shows the current bindings. An ordinary transcript withholds the
restored-name inventory, the Code History index, and the other automatic
directories, and still states which Step supplied the values in use, what
that restore did not keep, and which effect is uncertain. The
generation and an explicit inspection remain. A child starts with no head.
Permission or metadata revisions alone do not replace Context-held driver
owners; materialized Plugin views follow the construction inputs described in
[Plugin system](plugin-system.md), while each new operation reads fresh authority.
Generation collection keeps the Context lineage's newest
`namespace_generation_keep` generations, including an unpublished terminal
Command's candidate generation.

`ContextState.conversation` owns ordered Steps, the head, retained-turn window,
Code History and budget crossings. `step_seq` continues across execution
boundaries. Wake provenance stays in Mailbox items; model changes are state
deltas and actual namespace loss appears in `[Namespace Recovery]`. `[Me]` holds
the Context goal/signature, places and permitted settings. The provider prompt
session is keyed by Context and effective model; a model change preserves the
lineage under the ordinary window. A historical execution is never reopened.
The no-progress detector and frozen code timeout start afresh per execution.

The Context observer starts one tool-less naming inference beside an
execution the person's message triggered, and beside the first execution of a
Context, using that execution's frozen driver. An execution a timer, an event,
a wake, a suspend deadline or an Agent's message started is not named: every
surface shows it by its trigger excerpt, so a wake-heavy task pays no model
call per wake for a label. An execution with no text of its own (Try again,
a resume, a recovery, a wake without an action text) is shown by the request it
serves: a workspace's goal, or in the Personal Context, whose goal instructs
its Agent rather than states a request, the nearest earlier execution that has
its own text. The inference records an automatic Dashboard label
and, for the first execution of an untitled Context, a Context title, both in
the language of the person's request. An execution the person's message
triggered uses that message. A first execution the person did not trigger uses
the request that opened its workspace or goal: for a Context another execution
opened, such as a workspace from `workspace.open`, the person's last messages
that execution had received when it opened it, of which the naming inference
takes the one the request serves (one execution may open a workspace for each
of several requests); otherwise the person's last messages in the Context,
else its goal. The goal an Agent wrote never decides the language, and the
person's words only show it.
Naming never delays a Step; failure records nothing and is not retried.
Execution names have no manual producer. A person's Context title wins over
automatic naming. Naming usage is counted on the execution, not a Step.

The pre-ZMQ `ProcessBroker` is OS parent and reaper for managed subprocesses.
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
(`HostRestartReason`) and marks the stop, so no Step is dispatched and
provider waits end from then on. The HTTP server records the reason beside the
Instance lock (`<instance>.restart.json`), stops through the ordinary
shutdown, and the Host process exits with `HOST_RESTART_EXIT_STATUS` (75).
`perdura start` then starts a new Host, whose restart recovery settles the
Runs the stopped Host left. A new condition joins by reporting to the same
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
A process lost before settlement leaves an interrupted Step for recovery,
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
that remains. A published driver provides an asynchronous shutdown before
its operations are published. An unused deferred driver is not constructed
just to stop it. The broker asks an owned child to exit and confirms that
exit before the broker itself exits; if the deadline wins, the unconfirmed
identity stays. The Host does not re-raise the stop signal after handlers
are restored, so interpreter cleanup still runs. An interrupted Step is not
recorded as a completed goal. A provider stream waiting for another chunk
ends when this host's stop is marked; that signal wakes the wait. An
upstream timeout or transport error stays that error. The attempt is not
retried. A Step decision whose model request the stop ended -- in flight,
waiting to retry, or not yet sent -- records no outcome for it: the stop is
not the provider's answer, so the decision stays started, the Step stays
open and the Run unsettled, and the next start recovers that Step like one
lost with its process. The retry wrapper builds no error for the stop and
publishes no inference failure; it logs the stop at info and raises
`ProviderRequestStopped`. A Step
already inside synchronous compute still ends on the existing compute
deadline.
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
- `infra/runtime/context_execution.py`: execution supervisor and execution loop.
- `infra/runtime/context_execution_access.py`: recorded caller validation and
  coordinated Context writes.
- `bootstrap/context_execution_services.py`: execution authority composition.
- `bootstrap/context_python_execution.py`: Python execution composition.
- `bootstrap/application_host.py`: final composition and lifetime order.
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
[Code-act execution](code-act-execution.md) owns sandbox execution and capture;
[Context lifecycle and data plane](context-lifecycle-and-data-plane.md) owns
prompt projections.

Behavior evidence includes these paths relative to `packages/perdura/`:

- `tests/integration/runtime/test_context_directory_restart.py`
- `tests/integration/runtime/test_context_owner_fault_containment.py`
- `tests/unit/infra/runtime/test_context_run_execution.py`
- `tests/integration/runtime/test_context_lifecycle_transitions.py`
- `tests/unit/infra/runtime/test_context_execution.py`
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
