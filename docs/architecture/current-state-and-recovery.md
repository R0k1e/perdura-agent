# Current state and recovery

## Responsibility boundary

This document owns Actor current-state loading, independently recoverable
Context owners, interrupted CodeRun settlement, operation reconciliation and
namespace commit recovery. Ordered history and physical generation
eligibility belong to [Event log and storage](event-log-and-storage.md).

Raw records are queryable; the runtime reads snapshots. The ContextActor
appends raw records and updates the snapshots of the objects they change in
one transaction. Restart, wake, routing, prompt rendering, parent views and
the Dashboard read those snapshots and never scan or replay raw records.
Message history supplies queryable evidence and structural Command receipts;
it is never reduced to reconstruct startup state.

## Actor recovery

The native format has one Instance store and one store per Context. Logical
ancestry lives in the Instance Context directory and Context metadata; it does
not select nested storage roots. Stores outside the declared format and revision chain are refused without
modification. The current SQLite revision is declared by `format_identity.py`
and the admission baseline is 1, the first release format;
[Event log and storage](event-log-and-storage.md) owns the adjacent steps.
A store carrying another revision is refused unchanged; startup does not infer
missing filesystem identity, Host Handle source provenance, or an older permission policy.

The owning Context's Work terminal index belongs to this admitted storage
revision. Native waits read an exact terminal from the indexed projection through
their observed owner snapshot. It commits with the terminal Message and never
requires assembling past terminal observations at Context open. An interrupted
CodeRun's recorded wait cannot acquire a new position during restart.

Instance recovery assembles `InstanceState` from bounded current-state records.
`ContextSupervisor` opens a declared Context lazily and:

1. creates its initial store only for a recorded provisioning intent, or opens
   its existing native store;
2. assembles a `CurrentContextState` from its sealed root and its current
   partitions, without reading the records of its history partitions;
3. checks Context identity, parent identity, provisioning identity and, for a
   ready directory entry, the exact opening acknowledgment;
4. loads definitions for current live bindings and nonterminal CodeRuns,
   validates rows with those definitions, and validates unavailable settled
   Plugin rows through the definition-independent history contract;
5. starts `ContextActor` on that validated current state.

A Context opens with current state only, so opening costs the same however long
its history is. Host start reads only each Context's root and metadata, so its
cost does not depend on the size of any Context. Startup reconciliation of
closed Contexts, workspace reclaim and Context filesystem projections decide from
current state; a Context loads its history only for a Command, a retained
interrupted Step to settle, or input whose wake cannot be decided from bounded evidence.
A loaded history is dropped again once its owner has served nothing for a minute
and the Context holds no active Inference, no unsettled historical Run and no
retained active Step. Code may still run then: each of its calls loads the
history first (`ContextActor.load_history`), and a call that runs on finds its
own unsettled Operation in current state.
Current partitions hold snapshots: each object's current
state, the latest namespace commit, the unclaimed Inbox, subscriptions,
WorkItems, running CodeRuns and routing counts. A snapshot holds current
state, not history: a Channel snapshot keeps its cursor, unread count and the
latest few Messages, and Message bodies stay in raw records. History
partitions keep every raw record, indexed by object id, kind, time and source,
and are read only by an explicit paged query such as `me.history(refs=...)`
or a Dashboard activity or audit page. A query never truncates silently. A
snapshot field that is missing is a defect of the write, never filled by
reading records.

`ContextSupervisor.snapshot` and the first Command make the owner check, once
under the writer lock, that the current view its loaded state selects equals
the stored one,
prepare the writer indexes and discard interrupted Resource preparation before
the first write. Reads use `ContextSupervisor.current`; a
`CurrentContextState` refuses every read of history with
`ContextHistoryNotLoaded` except that of an Operation it holds, by id, and
runtime paths do not import the raw-record query
interface. An import contract keeps them from naming the record of a model
request, which changes no state. The current partitions are derived in the same commit as the raw
records, so a crash leaves both or neither, and a rebuild from history gives
the stored current state.

Opening checks retained history only after what it already checked. The
disposable `history_check` table records the position the log's row invariants
(dense positions, whole Command batches, fingerprints, reply and cause
parents) were checked through, and the definitions digest and position the
typed decode was checked through. A later open checks only the rows after
those positions; changed definitions decode the whole history once. The typed
decode checks the reference of a Run's configuration and does not read its body.

Before serving, closed-ancestor reconciliation reads the validated lifecycle
metadata of provisioned parents. It checks the Context's directory ownership
and opening acknowledgement. The repair opens a parent only when it is
closed and eligible for the existing descendant cascade.

After a restart every runtime path serving a reopened Context reads
snapshots: execution supervision reads running CodeRuns and unclaimed Inbox
inputs; Operation recovery reads unsettled Operations; delivery catch-up reads
unsettled deliveries; routing reads delegation anchors on WorkItems and
subscriptions; a parent reads its child's WorkItem snapshots. None of them
loads history. `ContextSupervisor.history_loads` counts the loads of each
owner's life, which only explicit queries cause.

Schedules, subscriptions, Work, declarations, lineage and configuration are
current partitions and are read without history.

A current view holds only some of a Context's Messages
(`perdura.kernel.context.held_messages`): each Channel's 20 most recent, every
Message after a reader's cursor that the reader did not send, every Message a current
partition names (an unclaimed input, an unsettled delivery, an open
Operation's awaited or approval Message, a WorkItem or delegation anchor, an
open Inference's input, a CodeRun's claimed Message, a cursor's own Message),
every open interaction request, each Message a live Message handle counts
together with all its replies, and, to a fixed point, the reply parents of
what it holds and the interaction response of each interaction request it
holds. Opening asks that selection of
the store through `message_index`
(`perdura.infra.persistence.message_log.message_index`): one row per Message
record, keyed by its ordinal and record key and unique by Message identity,
with the Channel, kind, reply parent, request fields and the ordinal of the
first response that answers it. The commit that writes a Message record writes
its row, so open requests are one indexed lookup over the Channels asked.
Message records rest packed like every other record; the table is derived and
the 5->6 upgrade rebuilds it from the records. `ContextState.current_view()` asks
the same selection of the complete Messages, so the two views are equal. A
Message's order is its stored ordinal and its position among all Messages;
read cursors are kept by that order. The view knows how many Messages are
stored and the retired Steps that posted any of them (the index's origin
columns), not their identities: a lookup of a Message it does not hold raises
`MessageNotLoaded` until the store has answered it, and a walk over all
Messages raises `ContextHistoryNotLoaded`. `ContextSupervisor.read_message`
reads one Message by id from the store and keeps it in the view until the next
selection, or remembers that the Context has none, without loading history.

The owner decides a Command on its history with only the held Messages
(`SQLiteMessageLog.read_decision_state`), never on every Message. A decision
that reads a Message the view lacks, such as checking that a posted identity
is new, stops before anything is written; the owner reads that Message by id
and decides again. Only a decision that walks every Message loads them all. A
commit writes the Message records it posted or rewrote, planned from the
Messages the two states hold, so neither its time nor its reads grow with the
Message history. The view holds what is posted into it until the owner selects
it again from the store, which it does after 256 Messages past its selection
and when it releases its idle history. A reader of the owner's state
(`ContextSupervisor.current`) sees that history; one that walks every Message
asks for the complete state, as it does of a current view. A
complete state commits by appending too: its Message index is carried to the
state the commit installs, so a commit on it does not index every Message
again.

A Dashboard or API query over a current view reads the Messages it lacks
through `ContextSupervisor.stored_messages`
(`perdura.kernel.communication.stored_messages`): explicit paged reads bounded
to the Messages the served state knows. A Channel history page reads one page
newest first past a cursor; attention counts unread Messages in the store and
reads only open requests and unread alerts; reply counts and threads read a
Channel's reply edges; search and receipts walk stored records a page at a
time. A view of a Message is given its reply parents and its request's response
(`perdura.app.stored_message_views.holding`). Each answer equals the complete
state's.

An Inference owns one keyed current record under its admitted Inference
identity. Its admission freezes its input, model, configuration reference and
request authority before dispatch. Its lifecycle stays queued during the
model and code tool loop, including when the Host stops and restarts. A
committed end or explicit failure, cancellation or pause advances that record
with the exact terminal Message and occurrence time. The Inference claims its
canonical input at admission, after routing and existing CodeRun awaits and
subscriptions have had their opportunity to claim it. Earlier Run records
remain historical records and do not schedule an admitted native Inference.

The configurations of ended Inferences and Runs stay stored when a Context
opens. Only the configurations of unfinished Inferences and historical Runs
still requiring recovery are read. An ended Run holds an `UnreadRunConfiguration`, which has the digest of
the stored body and refuses any other read. Loading history follows the same
rule.

A native query asks `ContextRuntimeQueries.inference_execution` for the exact
admitted configuration. A historical query asks `ContextRuntimeQueries.run_configuration`, which
also resolves its Builtins, or `run_with_configuration` for it as admitted; the
Context's owner then reads that one record and its parts and keeps them. A
Command decision is pure and cannot read the store, so one that needs the
configuration of an ended Run stops before anything is written, and the owner
reads it and decides again. A configuration of an ended Run that is absent or
does not read fails that query or Command with its cause. The Context opens and
works without it, and its record keeps its place in the partition. A missing
configuration of an unfinished Run still refuses the opening.

Code can outlive the Run whose flags it runs under. When those flags do not
read, nothing knows what the code may do: code that has not started settles as
interrupted, and a call that still waits for an approval is cancelled, each
with the cause. Work that goes on from such a Run, also through a message it
sent, gets the narrowest flags, so it never may do more than its request. Later
requests have their own flags. Only a Run from before Runs recorded their flags
can lose them this way. The prompt after a Run whose model is lost names no
change of model. Supervision completes an ended Run without its configuration,
because a process that never read it holds no Plugin resource for that Run.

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
its close-cascade revision. History, Messages, settled executions,
permissions and Context identity are unchanged. The Command also gives each
unfinished Run and the unfinished Inference the Builtins this Host ships, in
its saved configuration, and releases one the Host no longer ships unless an
active Skill of it needs it; its third-party Plugins keep their exact pin. The
Inference then names the new stored configuration. The configuration a
recorded fact names stays stored, so history reads back as it was written. It
needs no quiescence: nothing is resident yet, and each claimed CodeRun executes
the configuration it was claimed with. A configuration the shipped Builtin does
not accept stays stored for its old digest and out of effect, and each start
records a `context.builtin_pin_retained` diagnostic with the cause until a
person configures the Plugin again or a release accepts the values. The
Context works without it; an unfinished Run that was admitted with it ends
with the cause. Otherwise the next start finds nothing to change.

A settled Run, a waiting one included, keeps its saved configuration as it was
admitted. Reads that need its Plugins, such as a Handle it produced, an email
delivery it routed or its configuration view, resolve its Builtin pins to the
shipped Builtins (`settled_run_configuration`).

A pin nothing in the running Host answers resolves to no package: no shipped
Builtin and no stored Catalog package answers its name, which means a Builtin
the Host no longer ships, because Catalog removal is refused while a binding
holds a package; or its exact package is held refused. Step 4 installs no
definitions for such a pin, whether a binding or a nonterminal CodeRun's
configuration holds it, and its Plugin's history rows stay readable through the
raw-history contract. The same start Command releases such local bindings with
their configuration and names each in the fact's `releases`, so a removed
Builtin or a refused package never locks a Context. A Catalog pin whose name the
Catalog holds only at another version stays a loud
`definition_pin_unavailable`, because re-admitting the exact package recovers
it.

A Run whose Plugins still cannot be loaded ends with that cause before its next
model request. The Agent stays open and answers its next message.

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
unavailable ancestor as `parent_unavailable`, instead of failing their reads.
When Personal is the unavailable one, the Host still starts and Instance
settings work; its workspaces stay readable, and new work in them is refused
with Personal's cause until a restart opens it. No other Personal is created. The
directory names an unavailable Context by the title its store records, read
without opening its owner, and by no title when that store is unreadable too.
Another Context's execution does not depend on it: memory resolution skips it, a held or
listed `AgentHandle` to it reads `availability: unavailable` with the cause,
the failure kind and the sentence a call through it is refused with, and that
call returns a typed `context_unavailable` result naming the Context and its
cause. Its reference reads as unknown only when no cause is recorded, because
then the owner may serve again. Personal's Workspace directory lists such a
Workspace as unavailable with the same sentence instead of dropping it.

`ContextScheduler` separately owns each Context's execution subsystem and
replaceable resident processes. At a Context's open it closes what retired
Runs left open, once, and settles interrupted CodeRuns before ordinary
reconciliation. It consumes canonical snapshots and log
advance notifications, and submits commands to the owning Context Actor;
it owns no durable writer or replay database.

Owner failure is local. `ContextSupervisor` retains the failed Context in its
process-local unavailable map, closes its log and notification resources, and
refuses subsequent access through `ContextRuntimeUnavailableError`. It does
not reopen that owner in a retry loop. `ContextScheduler` similarly
retains a failed Context task's fault. Neither fault is a second persisted lifecycle
or permission declaration.

Opaque secret revisions need no recovery: a value is stored before the command
that names its revision commits, so committed state always names a stored value.
Once per Host start, `delete_unreferenced_secrets_once` reads the committed secret
bindings of every Context, without opening its owner, and deletes the values that
no committed state names, except those this Host wrote, whose command may still be
committing. A Context that cannot be read keeps every
value until the next start.
No recovery path copies plaintext into Actor state or replays a Message payload.

The Dashboard reads Context snapshots and the receipt and usage buckets, which
record tokens, cost and duration per Inference and CodeRun. There is no
derived execution table in the Instance store and no separate trace database
for these reads.

## Bounded records and incremental validation

Partition ordinals preserve the order of each state's tuples. The Context
partition catalog is organized by the seven objects (Context, Message,
Inference, CodeRun, Operation, WorkItem, Subscription), the Inbox partition,
communication and resources. There is no display-order partition or
per-execution state container. Browser pins are not Actor state.

`context.permission_rule` stores the Context's ordered object rules by their
stable rule IDs. Each record retains its actual owner, level, lifetime and
provenance. Recovery restores those rules without deriving grants
from history or loading separate File, Tool, Network or unmatched-policy records.
The current lineage resolver still decides their applicability when used.

A prompt is not stored whole: an Inference records its prompt revision and
references to the five context sections it rendered. Recovery assembles those
partitions without scanning historical request payloads. Operations retain
request order; settlement replaces the existing record rather than changing
its ordinal.

Immutable values use `perdura.primitive.derived_index` for indexes held beside
the value, outside equality and persistence. Operation, Inbox, WorkItem and
communication indexes serve their respective readers. The Context prepares
indexes of recovered state before accepting commands. Carried operation folds
track measured input and read, shown and written paths. The file-path indexes
share unchanged entries across states.

Before commit, `revalidate_replaced_nodes` validates created or replaced nodes.
Unchanged object identities remain trusted only within that already validated
state. `IdentitySpan` bounds changed tuple members. `ContextState.admit_change`
checks execution deltas against frozen configuration ownership, Inference and
CodeRun links, Inbox claims and operation ownership. A claim checks the
claimed inputs, the definition pins and the current authorization and
instructions revision. Opening validates current state; loading history assembles and fully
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

An Inference or CodeRun retains its claim and settlement Message identities
and occurrence times. Recovery resolves its content-addressed configuration
from the owning Context's configuration partition, independent of history
reduction. A claim binds its Host session and attempt number. Physical record
`last_changed_position` remains storage metadata, not a continuation authority.

## Interrupted CodeRuns and operations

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

A CodeRun is the Python recovery unit. A Host restart, a crash or a process
kill settles every CodeRun that was running in that process as `interrupted`,
exactly once, through one idempotent settlement command. Its settlement states
the line each coroutine last stood at and what it awaited (from the
in-process monitor's periodic record, or the `faulthandler` stack written
before a kill), the committed Operations and those with unknown outcome (from
the Operation ledger, not the process), and the time of the latest namespace
commit. Python from an interrupted CodeRun is never resumed or executed again;
the call stack is not restored. When the inference that submitted it is still
open, the next start replays that inference, and the settlement is its call's
result: it wakes nothing. Otherwise the settlement is an Inbox input and wakes
the model by the ordinary wake table. No inference is admitted for a Context
until all that the last Host left running there is settled, so one inference
reads the settlements together with any message that waited.

A Host that runs CodeRuns also settles what an earlier Host left in a Step, and
runs no Step for it. A call that never began, one awaiting an approval
included, is recorded as not started; one that had begun is recorded as
unknown. An interrupted Step is settled as such. The Run that was working then
fails as stopped, whatever its Step had reached, and its system-recovery
replacement starts an inference that answers the same original input. That
replacement comes before any other input that could wake the Context. A Run past
its last recovery is not replaced. A pausing Run ends paused and a cancelling
one cancelled, without an inference. Each part repeats after another stop
until the Run has ended. A decision of a Step is found under the id the store's
own release gave it, the whole digest or the short one.

Runs, Steps, Run names, Step prompts and their prompt fronts are retired
records. Readers outside the retired Run package and the execution scheduler
read them through `kernel/legacy` (`runs.py`, `steps.py`, and `step_prompt.py`
for a recorded Step prompt), and an import contract lets only those owners and
the storage that decodes them name the decoded Step types. A recorded Step
prompt still renders for the Dashboard and trajectory export as it was sent.

A non-open Context or a cancelling CodeRun settles as `cancelled` with the
recorded cancellation facts and Host-derived Operation evidence. No progress
or namespace commit is fabricated.

An Inference claim records its Host session and attempt. A claim of an earlier
Host session whose completion was never committed is released, and its inputs
are claimed by the next inference; a completion that committed keeps its
inputs consumed. An awaiting coroutine lost to the restart passes the fact it
awaited to the next consumer in claim order: a matching message subscription,
then the wake table. Subscriptions keep firing from committed facts.

Operation state remains independently durable:

- `REQUEST_COMMITTED` that never began cannot imply an external result;
- `EXECUTING` without a trusted terminal result settles as
  `OUTCOME_UNKNOWN` whether or not effect settlement is projected to the
  Agent. Turning that projection off removes the unknown status, its
  sentence, and the unknown-outcome guide from the Agent. It does not record
  the operation as not dispatched, not started, or cancelled. The CodeRun
  interruption sentence drops only its uncertainty clause. Generic process
  interruption and namespace recovery stay. A later result read of the
  recorded unknown outcome remains `OperationOutcomeUnknown`;
- `SETTLED` retains its exact outcome;
- a repeated matching `OperationId` returns its recorded outcome without
  calling the executor;
- a conflicting identity is rejected.

The Host sends a settled outcome to the live resident process without recording
delivery confirmation. A crash can leave the actual send unknown. Operation
recovery and matching retries use the recorded outcome.
`OperationOutcomeCertainty` projects phase and outcome.

File captures submitted with a CodeRun settlement are recorded as settled
operations on it. Their operation views retain the capture identity, read hash
or write versions and the settlement as their source. The settlement and these
captures become durable in one commit. Earlier write carries remain durable at their
own recording boundaries.

## Namespace generation recovery

The resident process commits the namespace at every CodeRun settlement and
before the process is reclaimed. A commit is the namespace at that moment,
including values other still-running CodeRuns have written. It writes only
the top-level names assigned since the previous commit, which compilation
knows for each CodeRun, and deduplicates large values by content. A commit is
one immutable directory whose manifest independently addresses:

- the ordinary value graph: a skeleton pickle naming its parts and, as files
  of the same directory, the out-of-band buffers it names, each listed by
  ordinal, size and digest;
- newline-delimited Handle records;
- the bounded variable observation.

A cancelled CodeRun still commits, because the commit is the process's, not
the CodeRun's. A process kill returns the namespace to the latest commit;
values written after it are lost, and the interrupted settlements say when
that commit was made.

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
generation of every other name is saved. Their variable observation rows
state why (the buffer's size and the limit, or the pickler's error) and that
the value is lost if the residency is replaced; after a restore from that
generation, the namespace recovery lists them under `lost_names`. A skeleton
whose in-band parts together exceed the limit, a skeleton that cannot be
pickled, or a segment that cannot be created makes the value graph unavailable
with a typed reason, which for a skeleton over the limit names its largest
in-band contributors; the CodeRun keeps its own settlement.

A generation saves only what changed. The Host offers the sandbox the digests
of the buffers of the generation it continues, the last one this process
restored or committed; a buffer with one of them crosses as its digest, and the
store hard-links that file of the continued generation, from the head or its
demoted place, into the staging directory before publishing it. Every
generation directory therefore holds every file its manifest names, and the
retention rule below frees a shared buffer only with its last directory. If
the continued generation no longer holds a named buffer, nothing is published
and the Host dumps again and writes every buffer. Change is found by content:
every part is pickled on every dump and compared by digest, so a value mutated
in place through any reference is written. The Handle binding walk runs only
over values whose encoding met a Handle or a mapping outside `dict`, or could
not be encoded, and a variable observation row keeps its excerpt and fingerprint while
its value's content digest is unchanged; a restored value keeps the
fingerprint its generation recorded. Only a reply the Host cannot parse
or a named segment it cannot open is a control-protocol failure. Restore
copies each buffer into memory the restored value owns.

Context current state owns the namespace head: the reference of the newest
committed generation, moved in that same commit, which also records the head
it replaced, so the lineage is the head walked through those links; it is
never derived from timestamps. The retention rule keeps the lineage's newest
`namespace_generation_keep` generations (declared in `kernel/config.py`).
The head is state under the Context root; its predecessor is cache, in its
Context's Instance cache entry. The runtime acquires the cache lease within
its shared-lock wait budget, recreating a removed area beneath the Instance
cache when needed. Recovery tries the head and then its predecessor and never
scans unreferenced directories; when neither can be read, the process starts
with an empty namespace.
A process is created on first need and restores the head. Values that could
not be committed (an open connection, a live session) are recorded as missing
and listed at restore: the first CodeRun on the restored process carries, in
its result's context notes, the names not restored, every Handle not
reconciled, a newest commit that could not be read, or the empty namespace
that replaced an unreadable one. The notes never say the process restarted.
The first inference after a process replacement sees the restore in the
variable observation, and the interrupted settlements state their boundary
and any uncertain effect. An ordinary exception is not
described as a rolled-back namespace.
A Context keeps Resource bytes, result bodies, Python value graphs and long
text in one content-addressed store under `resources/sha256`. A writer puts
the bytes first; the value index (`kernel/context/value_index.py`, stored in
`context.history_blob`) records each body with its kind in the commit of the
fact that first names it. The first history load of each open discards any
stored file that neither a Resource record nor the index names. Cleanup
deletes only Python-value entries that no settled CodeRun result, code Handle
value or retired Step result names, and only while no CodeRun is committing
and no Operation of the Context is unsettled; long text and result bodies stay
while the Context exists. A Context written before values were
content-addressed adopts its `python-values/` directory on its first open:
the bytes join the store, one `value.adopted` fact indexes them, and the
directory is removed. A reference recorded without a digest is read through
the index.
Corruption is lane-local: a bad Handle record cannot discard other Handles or
the observation, and an unusable value graph does not fabricate values.

Namespace generation admission uses the revision declared by
`kernel/execution/namespace_generation.py`. An unsupported revision or a lane
that fails its declared contract is unavailable and is left unchanged.

Handles in a restored namespace rebind by object id to current Kernel or
host-resource authority according to `HandleSpec.lifecycle_kind`. `await` on a
rebound Handle works as before; one whose object already ended returns its
terminal value at once. Its state comes from the Operation record, so recovery
restores no read fact of its own. An undeclared or retired Handle type is dropped
with an Agent-visible recovery report and cannot block Actor readiness. Tool
implementations and kernel callables always come from current runtime
composition and are never persisted.
Resource recovery uses the bound driver's Context-scoped
`HeldObjectAuthority.holds` and `recorded_end`, without assigning the object
to the new process. The contribution-owner chain selects that driver;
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
stated in the first settlement after it, and packages an earlier CodeRun installed are not
reconstructed: a restore that needs one reports `RUNTIME_INCOMPATIBLE`. A
reused venv is not proved and no install receipt is read. The sealed runtime
is proved -- metadata refusals and a real import probe of the bootstrap -- at
most once per seed identity per Host process, and again only if its seed
manifest or site-packages directory changed on disk. The Host import-path
refusal reads the site-packages top level, the only place a `.pth` file takes
effect. The Host does not refresh the tree per CodeRun.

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
A crash before the head reference is committed therefore leaves only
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

### WorkItem results

A Context has no goal outcome. The WorkItem is the only settlement unit: its
`complete` validates the delegator's declared `returns` and commits the result
and its immutable file versions with the phase change, once. A delegation
creates the receiver's WorkItem in the receiving transaction, keyed by the
delegation identity. After a restart the Runtime re-delivers committed
terminal states to delegators from the WorkItem and delegation records,
deduplicated by delegation identity and terminal identity, so a crash after
commit cannot duplicate completion or replay Agent code.

Explicit submitted deliverables and their optional reliable notification are
separate canonical operations. A notification failure cannot undo submission.
There is no Home dispatch partition or relay. See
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
- [`perdura.infra.coderun.code_residency`](../../packages/perdura/src/perdura/infra/coderun/code_residency.py)
  restores referenced generations and the Context environment.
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
- `packages/perdura/tests/integration/runtime/test_a_restart_resumes_work_waiting_on_its_provider.py`
- `packages/perdura/tests/unit/host/sandbox/test_namespace_generation_store.py`
- `packages/perdura/tests/integration/runtime/test_current_store_admission.py`
- `packages/perdura/tests/integration/runtime/test_fresh_store_generation_gate.py`
- `packages/perdura/tests/unit/kernel/messaging/test_payload_digest.py`

## Operations

Startup holds readiness closed until current state, operation reconciliation,
interrupted CodeRun settlement, runtime composition, and referenced generation
validation are complete. Graceful shutdown stops claims, drains accepted Actor
commands, commits each resident namespace, and settles the CodeRuns still
running as `interrupted` before the Context's command intake closes. A
CodeRun that cannot settle in that window is left running in the record,
exactly like a process stop that discards uncommitted Python memory, and the
next start settles it as `interrupted`. A process stop cannot erase accepted
history or materialized state.

Email startup reconciliation reads each lease's referenced canonical owner before
transport acquisition. It removes terminal/orphan entries and their bindings,
restores eligible nonterminal entries against their frozen configuration, and
keeps an unavailable owner unreconnected for explicit recovery. Instance state
stores execution identity only, with no mirrored execution phase. The native SQLite
revision is declared in `infra/persistence/message_log/format_identity.py`;
roots outside its registered upgrade chain are refused unchanged.
