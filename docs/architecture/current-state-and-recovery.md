# Current state and recovery

## Responsibility boundary

This document owns Actor current-state loading, independently recoverable
Context owners, interrupted CodeRun settlement, operation reconciliation and
namespace commit recovery. Ordered history and physical generation
eligibility belong to [Event log and storage](event-log-and-storage.md).

The rows of a store are its current state. A Command writes the rows it changes
and appends the facts that say why in one transaction. Restart, wake, routing,
prompt rendering, parent views and the Dashboard read rows and never replay
facts. Message history supplies queryable evidence and structural Command
receipts; it is never reduced to reconstruct startup state.

## Actor recovery

The native format has one Instance store and one store per Context. Logical
ancestry lives in the Instance Context directory and Context metadata; it does
not select nested storage roots. Stores outside the declared format and revision chain are refused without
modification. The current SQLite revision is declared by `format_identity.py`
and the admission baseline is 1, the first release format;
[Event log and storage](event-log-and-storage.md) owns the upgrade step.
A store carrying another revision is refused unchanged; startup does not infer
missing filesystem identity, Host Handle source provenance, or an older permission policy.

The owning Context's Work terminal index belongs to this admitted storage
revision. Native waits read an exact terminal from that index through the
position they observed. It commits with the terminal Message and never
requires assembling past terminal observations at Context open. An interrupted
CodeRun's recorded wait cannot acquire a new position during restart.

Instance recovery reads every row of the Instance store into `InstanceRows`, the
copy its readers see.
`ContextSupervisor` opens a declared Context lazily and:

1. creates its initial store only for a recorded provisioning intent, or opens
   its existing native store;
2. checks that the store is of this scope and belongs to this Context;
3. checks Context identity, parent identity, provisioning identity and, for a
   ready directory entry, the exact opening acknowledgment;
4. requires the Catalog packages that current live bindings and nonterminal
   CodeRuns name;
5. checks the retained history it has not checked before, discards interrupted
   Resource preparation, once in a Host's life, and starts `ContextActor`.

Opening reads the rows it names here and no others, so it costs the same however
long the Context has run. An owner exists to write: a Host start opens only the
Contexts that have something to do, any later Command opens the owner it needs,
and the owner of a Context at rest closes again. It closes nothing else: event
streams of the Context stay open and hear the commit that follows a new opening.

`ContextSupervisor.read` answers one question from the stored rows at one
committed position (`perdura.kernel.context.reads`). It opens no owner, so a
Context that is closed, at rest or whose owner failed answers like any other.
A caller that submitted a Command and got its receipt reads what that Command
wrote. A question returns values and keeps nothing; a caller that needs a later
answer asks again. `me.history(refs=...)` and the Dashboard's activity and audit
pages read facts through explicit paged queries.

What the lanes, the observers and the lists of the Dashboard ask again and
again is declared as a `StandingQuestion`: its answer rests on the rows alone.
The supervisor keeps that answer until a commit writes a kind of row the
question read. The read itself records those kinds, so no list of them exists
beside the question, and every observer still wakes for every commit. Text that
names a secret is kept as it was stored and redacted when it is shown. An answer
is never kept from a read that a commit overtook, across a commit that was
refused, failed or was cancelled, or after a read met a damaged row.

Answers stand for a Context at rest too, because only an owner writes a store
while the supervisor runs: an upgrade ends before that, and the Instance lock
keeps a second Host out. They end when an owner opens, when the Context is
deleted and with the supervisor. Damage done to a store at rest is therefore
met by the next question that is not answered yet or by the next opening.

A question that needs many rows names them ahead (`ContextRows.read_ahead`), so
they are read with one statement for each way of finding them. Within one
snapshot each row is read and decoded once.

Opening checks retained history only after what it already checked. The
disposable `history_check` table records the position the log's row invariants
(dense positions, whole Command batches, fingerprints, reply and cause
parents) were checked through, and the definitions digest and position the
typed decode was checked through. A later open checks only the rows after
those positions; changed definitions decode the whole history once. The typed
decode checks the reference of a Run's configuration and does not read its body.

Before serving, Host start finishes every creation an earlier Host recorded and
left (`perdura.app.context_creation_finishing`). The Instance records a
creation before the Context's store is made, so a Host that stops in between
leaves a Context nobody can use. Each step has an identity derived from the
recorded creation, and a start that is cut off repeats the same Commands. The
Context above is not asked again, so a child of a closed Workspace is finished
and then closed by the cascade below. A creation that cannot be finished ends:
the Context above receives `context.agent_not_created` with the reason once,
and no later start tries it. One refused for want of a machine resource is
tried by the next start. Neither holds up the deletion of the Workspace, which
takes what was made.

Closed-ancestor reconciliation then reads the validated lifecycle
metadata of provisioned parents. It checks the Context's directory ownership
and opening acknowledgement. The repair opens a parent only when it is
closed and eligible for the existing descendant cascade.

After a restart every runtime path of a Context asks for what is open: execution
supervision for running CodeRuns and unclaimed inputs, Operation recovery for
unsettled Operations, delivery catch-up for unsettled sends, routing for the
delegation anchors of WorkItems and for subscriptions, and a parent for its
child's WorkItems. Each is one indexed lookup.

The page of a Channel asks the rows of its Context in one question
(`perdura.kernel.communication.channel_reads`), so a Message, its thread, its
card and the Inferences it reached are shown at one position. A page reads its
own Messages; unread Messages and the length of the Channel are counted without
reading a row, and a thread reads only the replies it shows. A reader who
follows a Channel is sent the Messages each logged fact names, read again.

An Inference is one row under its admitted Inference
identity. Its admission freezes its input, model, configuration reference and
request authority before dispatch. Its lifecycle stays queued during the
model and code tool loop, including when the Host stops and restarts. What
fails after the stop began failed because of it, whatever the error: it is not
recorded as a failure, and the next Host takes the same inference up. A
committed end or explicit failure, cancellation or pause advances that row
with the exact terminal Message and occurrence time. The Inference claims its
canonical input at admission, after routing and existing CodeRun awaits and
subscriptions have had their opportunity to claim it. Earlier Run records
remain historical records and do not schedule an admitted native Inference.

The configurations of ended Inferences and Runs stay stored, and nobody reads
them when a Context opens. A question or a Command that needs one reads that one
row and its parts by the digest that names it. A configuration that is absent or
does not read fails that question or Command with its cause; the Context works
without it. A fact of the log that names a configuration holds an
`UnreadRunConfiguration`, which has the digest of the stored body and refuses
any other read.

Code can outlive the Run whose flags it runs under. When those flags do not
read, nothing knows what the code may do: code that has not started settles as
interrupted, and a call that still waits for an approval is cancelled, each
with the cause. Work that goes on from such a Run, also through a message it
sent, gets the narrowest flags, so it never may do more than its request. Later
requests have their own flags. Only a Run from before Runs recorded their flags
can lose them this way. The prompt after a Run whose model is lost names no
change of model. Supervision completes an ended Run without its configuration,
because a process that never read it holds no Plugin resource for that Run.

A row is checked against its checksum, its model and its key whenever it is
read. A malformed store cannot become an empty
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
permissions and Context identity are unchanged. The Command also gives the
unfinished Inference the Builtins this Host ships, in its saved configuration, and releases one the Host no longer ships unless an
active Skill of it needs it; its third-party Plugins keep their exact pin. The
Inference then names the new stored configuration. The configuration a
recorded fact names stays stored, so history reads back as it was written. It
needs no quiescence: nothing is resident yet, and each claimed CodeRun executes
the configuration it was claimed with. A configuration the shipped Builtin does
not accept stays stored for its old digest and out of effect, and each start
records a `context.builtin_pin_retained` diagnostic with the cause until a
person configures the Plugin again or a release accepts the values. The
Context works without it; an unfinished Inference that was admitted with it
ends with the cause. Otherwise the next start finds nothing to change.

A released Run keeps its saved configuration as it was admitted. An email
delivery it routed is sent under the Context's own configuration.

A pin nothing in the running Host answers resolves to no package: no shipped
Builtin and no stored Catalog package answers its name, which means a Builtin
the Host no longer ships, because Catalog removal is refused while a binding
holds a package; or its exact package is held refused. Step 4 requires nothing for
such a pin, whether a binding or a nonterminal CodeRun's configuration holds it.
The same start Command releases such local bindings with
their configuration and names each in the fact's `releases`, so a removed
Builtin or a refused package never locks a Context. A Catalog pin whose name the
Catalog holds only at another version stays a loud
`definition_pin_unavailable`, because re-admitting the exact package recovers
it.

A Run whose Plugins still cannot be loaded ends with that cause before its next
model request. The Agent stays open and answers its next message.

An owner that still fails to open is quarantined until Host restart, except one
whose store was refused for now, as below. The first
failure is logged once with its traceback; the `context.owner_failed`
diagnostic and every 503 refusal carry its typed cause instead of exception
text: `definition_pin_unavailable` with the Plugin names when a Catalog pin is
gone, otherwise `owner_failed` with the kind of its first failure:
`records_invalid` when a record failed validation while the owner opened or was read,
`store_failed` when the store could not be opened, read or written,
`store_not_opened` when the system refused a store that is there without a
reason, `open_files_exhausted`, `memory_exhausted` or `disk_full` when the Host
lacked that resource, and `other`. When one damaged row is the cause, the refusal
carries its `kind` and `key` as `record`, and the Host log names them in a warning.
The refusal detail names the Context whose owner cannot open, which for a lineage
read is the ancestor. The Dashboard directory
and the attention query report such a Context, and a Context waiting on an
unavailable ancestor as `parent_unavailable`, instead of failing their reads.
The results of a workspace name an Agent whose creation is not finished as
`being_created`.
When Personal is the unavailable one, the Host still starts and Instance
settings work; its workspaces stay readable, and new work in them is refused
with Personal's cause while the declarations they inherit from it cannot be read.
No other Personal is created. A damaged row of Personal that is no declaration,
such as the saved configuration of one of its own Inferences, blocks no workspace.

A row is found by its lookups, which stand beside it. A read compares the lookup
it asked for with what the row says, and names a row that says otherwise as
damaged. A lost lookup leaves no row to compare. SQLite keeps each lookup twice,
so after an unclean stop, Host start and the opening of a store compare the two,
and a store in which they differ is `records_invalid`: work that waits there
would otherwise stay hidden. How a kind computes its lookups is part of the
reviewed structures, because older rows keep the values they were written with.

The last four kinds before `other` show no damage, so such a Context is tried
again. `infra/process/exhausted_resource.py` is the one place that tells them
apart; damage found first wins, and a missing store is damage. The Context stays
stated as unavailable until its owner opens. Every Command asks for the owner
again, and Context residency does so by itself every `TRY_AGAIN_SECONDS`, because
the resource returns without a log advance. A lane or an observer lifetime that
ends this way is replaced after the same delay without counting towards its
restart bound. A commit refused by a full disk was rolled back: only its request
fails, with that cause, and the owner goes on. The Dashboard health report lists every
Context known not to open as the warning `runtime.contexts`, which leaves the
report's status and the `/health` answer unchanged.

A read that the other rows still answer shows them and names the damaged one:
`me.history()` and search over code list that CodeRun with `unreadable` in place
of its code. The Dashboard's lists of code and activity show a CodeRun whose
settlement is damaged with the status `unreadable`; its detail is refused by
name. `events.list_subscriptions()`, the observation of an Agent and the
Dashboard's list of triggers show a subscription whose function is damaged with
`unreadable`, and its activity marks a damaged occurrence; an input whose
occurrence is damaged reaches the model with `unreadable` in place of the event.
The subscription itself pauses, and the others go on. Whichever reader meets the
damaged function first, a new firing or submitted code that has not begun, pauses it
and tells it once; all its firings without running code wait for the repair.
Code that begins has read its function. A subscription whose own row
is damaged is listed with its identity and `unreadable` alone, and the current
state in the prompt names it. The delegations of an Agent are brought up to date each on its own.
A damaged one is left alone and logged once by name, code that awaits it is
refused by name, and the rest goes on. Its result, or a reply to its request,
is kept and starts nothing until the row reads again: only that row says which
request the work was for, and so with which permissions the answer may run.
Other inputs of the Agent are answered meanwhile. As long as it waits, the
attention list shows it (`input_waits`), and the Agent reads the reason beside
the input in its context.

An input whose own row is damaged is left out the same way: what it says and
whose work it belongs to are unknown, so it starts nothing, and the Agent goes
on with the others. Whoever sent it may write nothing more, so the dispatcher
records one notice for it, `inbox.input_unreadable`, an input that starts an
Inference unless the Agent is paused. The id of the notice comes from the
damaged input, so the stored notice says that the Agent was told, also after a
restart. The Agent reads the name of the input with the Channel it came from,
which its lookup still says, and how to answer whoever wrote it: nothing else
reaches a person in a chat app or by mail. The attention list shows it, and a Message it
brought states the row as `unreadable`, so the person sees in the Dashboard's
conversation that it was not answered. Failed work that answers such an
input is not tried again. When the row is damaged after an Inference took the
input beside the one it answers, that Inference goes on and the input says there
that it is lost. The attention list also shows an open delegation
whose row is damaged before anything of it has come back.

An Inference whose row is damaged stops nothing either; its lookups still say
how far it was, and `kernel/context/lost_inferences.py` owns what follows. One
that had not ended is lost: it counts as running no more, and the next dispatch
gives back what it took. An input its code answered, with a text sent to the
conversation the input came from, is ended; every other one is unclaimed again
and goes to the next Inference, each with its own permissions. A paused one is
lost once the Context resumes. A result that still arrives of a lost Inference
is refused. The Agent reads which Inference was lost and how each CodeRun of it
ended, so it does not repeat an effect blindly, and loads the Skills it needs
again, because none are taken over from the damaged row.

Permissions are never guessed. An input that goes on with the work of a damaged
Inference waits like that of a damaged delegation, and its code runs on
read-only and without asking. An input that names no work waits only while the
newest Inference is the damaged one: a new message starts the next, and the
attention list says so. Failed work whose row is damaged is not tried again;
the refusal says to write a new message. The Dashboard's list of Inferences
names each damaged one in `unreadable`, and its detail is refused by name.

An input that starts work is checked before it is stored: a person's message, a
message or delegation of another Agent, a firing timer, a changed file and a
webhook. `ContextCommandAdmission` asks for the rows the answering Inference will
read (its configuration, the last Inference and turn, the notes, the prompt
sections with the Messages and the code they show, current state and the inputs that wait)
and for nothing else. When one
is damaged, the input is refused as `records_invalid` and nothing is stored; the
owner is not quarantined, and a damaged row outside that set blocks nothing. The
sender reads the reason. An instant message or a mail is dropped, and its
connection goes on for other Contexts. A timer stays due and a file change stays
owed until the row reads again. A webhook delivery is recorded as failed, after
its sender was answered. `RefusedInputs` publishes one diagnostic for each of
these four kinds of input until the Context takes an input again. It names the
conversation, the connection or the webhook, never what the input says.

What the Host itself tells a Context, such as that a connection is away, that work
ended or that work is still open, has no sender to refuse and is stored. While a
row its answer needs is damaged it waits, `RefusedInputs` states that as well,
and each change of the Context asks again. A damaged row that a Command meets
refuses that Command alone, as it does a read: nothing of it is kept, and the
owner goes on.

The next Host opens such a Context as well. Its owner needs the row of the
Context itself and the lookups, and no more: the check of its Plugin packages
passes over a row that does not read, its Builtin pins stay as they are until a
later start, and no abandoned resource body is deleted while a row that may name
it is damaged. A turn that was admitted stays queued while its configuration or a
row its end must be recorded with does not read, and work that the last Host left
running is settled, before anything new starts, once its rows read. Each waits as
above. A turn that has begun and meets another damaged row fails with that
reason; its input stays open and goes with the next message.

The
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
reconciliation. It reads rows, consumes log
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

The Dashboard reads the rows of a Context, which record tokens, cost and
duration per Inference and CodeRun. There is no
derived execution table in the Instance store and no separate trace database
for these reads.

## What the rows of a Context hold

A listing follows the order in which its rows were first put in. The kinds follow
the seven objects (Context, Message, Inference, CodeRun, Operation, WorkItem,
Subscription), the inputs of the Inbox, communication and resources. There is no
per-execution state container. Browser pins are not Actor state.

A row of the kind `permission_rule` is one of the Context's ordered object
rules, under its stable rule ID, with its actual owner, level, lifetime and
provenance. Recovery derives no grant from history. The current lineage resolver
still decides which rules apply when they are used.

A prompt is not stored whole: an Inference records its prompt revision and
references to the five context sections it rendered. Recovery reads those rows
without scanning historical request payloads.

A Command validates its input and each row it writes, and nothing it did not
change. What must hold between rows (an input has one consumer, a call belongs to
code that runs, a claim names the current authorization and instructions
revision) is checked by the Command that would break it, on the rows of its own
transaction.

An Inference or CodeRun retains its claim and settlement Message identities
and occurrence times. Recovery reads its content-addressed configuration from the
owning Context's rows. A claim binds its Host session and attempt number. The
position a row was last changed at is storage metadata, not a continuation
authority.

## Interrupted CodeRuns and operations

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
`OperationOutcomeCertainty` is derived from the record of the operation. Work
under a Handle whose end is still to come is `running`, not uncertain: it goes on
without its code and records its own end. Any other call whose row holds
`started_at` and no terminal result may have run, whatever ended it. v0.1.4 kept
that start only in the log; the upgrade writes it into the row.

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
such buffer over on its channel, each no larger than its `RLIMIT_FSIZE`. A
value the pickler cannot encode (an open file, a socket, a generator, a lock,
some C extension objects), a buffer larger than that limit and a part whose own encoding is larger omit
from the generation exactly the top-level names that reach them, and the
generation of every other name is saved. Their variable observation rows
state why (the buffer's size and the limit, or the pickler's error) and that
the value is lost if the residency is replaced; after a restore from that
generation, the namespace recovery lists them under `lost_names`. A skeleton
whose in-band parts together exceed the limit, a skeleton that cannot be
pickled, or more new bytes than the Host accepts in one dump (half of the
machine's memory) makes the value graph unavailable with a typed reason, which
for a size over a limit names the largest contributors; the CodeRun keeps its
own settlement.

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
is a control-protocol failure. Restore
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
scans unreferenced directories; when both are absent or damaged, the process
starts with an empty namespace. One that is there and cannot be read is not
lost: the CodeRun ends as not started with that cause, nothing is saved, and
the next one tries the head again.
A process is created on first need and restores the head. Values that could
not be committed (an open connection, a live session) are recorded as missing
and listed at restore: the first CodeRun on the restored process carries, in
its result's context notes, the names not restored, every Handle not
reconciled, a newest commit that was lost, or the empty namespace
that replaced an unreadable one. The notes never say the process restarted.
Before a process opens, the inference reads the committed manifest and
observation lane for recovery notes, including names omitted from the
checkpoint. The value graph, buffers and Handle bindings are read at restore. The first
CodeRun also reports losses discovered while restoring Python values and
Handles. Interrupted settlements state their boundary
and any uncertain effect. An ordinary exception is not
described as a rolled-back namespace.
A Context keeps Resource bytes, result bodies, Python value graphs and long
text in one content-addressed store under `resources/sha256`. A writer puts
the bytes first; the value index (`kernel/context/value_index.py`, stored in
`context.history_blob`) records each body with its kind in the commit of the
fact that first names it. The first history load of each open discards any
stored file that neither a Resource record nor the index names and that was put
a day or more before this Host started, so bytes whose fact is about to commit
stay. An indexed body is never deleted while the Context exists. A Context
written before values were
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
venv is also replaced while the record of what it held stands beside it. The
Host writes that record right before a package command may change the venv and
removes it only once the command ended by itself, so a command that was cut off
is known from the record and never from file times. A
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
steps, and unknown revisions receive typed refusals without source
mutation. Format changes use the containing artifact's upgrade authority and
retained source fixtures for its steps.

The shapes of the rows advance with the store's revision, not with versions of
their own; an upgrade step rewrites the rows it changes.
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

- [`perdura.kernel.context.rows`](../../packages/perdura/src/perdura/kernel/context/rows.py)
  declares the kinds of a Context's rows and what they are found by.
- [`perdura.kernel.context.reads`](../../packages/perdura/src/perdura/kernel/context/reads.py)
  is how anything outside a Command asks them.
- [`perdura.infra.runtime.context_supervisor`](../../packages/perdura/src/perdura/infra/runtime/context_supervisor.py)
  opens, closes and quarantines the owners of Contexts and answers questions.
- [`perdura.kernel.messaging.payload_digest`](../../packages/perdura/src/perdura/kernel/messaging/payload_digest.py)
  renders the structural digest that detects a changed persisted shape.
- [`perdura.infra.persistence.message_log.sqlite`](../../packages/perdura/src/perdura/infra/persistence/message_log/sqlite.py)
  runs a Command and commits its rows, facts and receipt together.
- [`perdura.infra.runtime.instance_row_reads`](../../packages/perdura/src/perdura/infra/runtime/instance_row_reads.py)
  reads the rows of the Instance store at Host start.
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
- `packages/perdura/tests/integration/runtime/test_an_idle_workspace_opens_when_something_reaches_it.py`
- `packages/perdura/tests/unit/infra/runtime/test_a_context_is_read_without_its_owner.py`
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
running as `interrupted` before the Context's command intake closes. Code
that was claimed and not begun ends the same way and says that none of it ran;
it is not run by the next start, whose Agent decides. A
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
