# Event log and storage

## Responsibility boundary

This document owns immutable Message history, structural Command idempotency,
atomically materialized Actor current state, storage generations, and
definition-independent raw history. Runtime recovery policy belongs to
[Current state and recovery](current-state-and-recovery.md).

## MessageLog generations

Instance and Context actors use the same SQLite adapter:

```text
<instance>/_instance/db/domain.db
<instance>/contexts/<sha256(context_id)>/domain.db
```

Physical Context placement is independent of logical ancestry. Execution content
lives beneath its owning Context, not in a separate domain store.

The rows are the truth; the log says why they changed. Every object of a store
(for a Context: its Channels, Messages, inputs, Inferences, CodeRuns,
Operations, WorkItems, Subscriptions and the rest) is one row. The owning Actor
is the one writer: a Command writes the rows it changes and appends its facts in
one transaction. Restart, wake, routing, prompt rendering, parent views and the
Dashboard ask the rows by key or by a declared lookup, never scanning or
replaying facts, and no reader keeps a writable copy. Facts are indexed by
object id, kind, time and source; every query pages and none truncates
silently. A prompt is stored as a revision of section
references, never as a whole copy. Object ids are a one-letter class prefix
and 12 base32 characters of the intent digest that already makes their
creation idempotent, so a retry yields the same id; older long ids remain valid.
Each Message payload is stored as a tagged BLOB containing UTF-8 JSON.
The writer uses an independent zlib frame when it is smaller than the raw
bytes. Indexed envelope columns and command receipts are directly readable.
Typed and raw history reads decode the payload from its row with a size limit.
The pre-release native revision 1 fixture uses this layout.

Selected large syscall result values use immutable content-addressed bytes
in the owning Context's Resource store. The success Message and operation
state carry a digest, size and codec. The bytes become durable before the
log append and the history pin commits with the result. Startup retains
content pinned by the operation history or by Resource registration.
Typed reads hydrate the result and raw history returns its reference.
SQLite upgrade snapshots use the original Context Resource root when
restored. Trajectory export hydrates from that root.

The text and the files of a posted Message are in its row only. The fact
`communication.message_posted` names the Message by its own identity and states
its Channel; `context.message_received` names the source Message and its
Channel, an input repeats that fact, and a context entry the Agent did not
rewrite names the Message; none repeats the text.

Each time a WorkItem ends, that end is one row, `work_terminal`, found by the
fact that ended it. It holds the returned value or the cancellation, the source
versions the result rests on and the immutable result references. The fact
`work.completed` names it by its own identity and does not repeat the value;
the item names its current end. The row, the item and the fact commit in one
transaction, and no later change touches an end. A reader takes the first end
after a position of its owner's log or one end by its identity, so native waits
and delegation settlement page no log.

A delegation is one row of the Agent that delegated: the whole request, and
later how the work ended. The fact `work.delegated` names it by its own
identity and states only the receiver and its WorkItem. What the receiver is
handed is read from that row, also when the Host stopped in between. The
receiver keeps the request Message and, on its WorkItem, who asked and what
must be returned. The fact `work.created` of that item cites the Message and
names the delegation; a reader takes the first goal from the Message. A change
line says which transition happened and who caused it, and no goal.

Raw history and the diagnostics export show each record that names a row as
stored and, beside it in `named`, the kind and the content of that row; a
missing or damaged row is named there and the record stays. A page reads at
most one row for each of its records.

`inference.prompt_recorded` keeps each request of a native inference, and each
naming request, as the Provider adapter received it. Its row holds no long
text: a text is cut into sections at its own lines, the row names them by
digest, and the Context store's `prompt_section` table keeps each section once.
Row and sections commit in one transaction, upgrade snapshots carry the table
with the store, and nothing rebuilds it. A typed read restores the sections and
checks each digest; raw history returns the digests. The request's `revision`
is the digest of its whole content.

A Command is one function. It runs on the store's connection inside one
`BEGIN IMMEDIATE` transaction that first answers a stored receipt. The function
reads the rows it needs by key or by a declared lookup, puts and deletes rows,
and appends its facts; the receipt, the facts and the rows commit together or
not at all. A refusal leaves the store as it was. A lookup is indexed, so what a
Command costs depends on the rows it names, not on how many the store holds.
After the commit the Instance owner replaces the changed rows in the copy its
readers see; a Context has no such copy. No Command reads one.

The SQLite connection is touched only by its aiosqlite worker thread, and each
submission to that thread is a round trip the event loop waits for, costing
about one GIL switch interval when another Python thread is busy. The whole
Command therefore crosses to that thread once, and COMMIT is a second crossing,
so a caller cancelled while the Command runs still rolls back before anything
commits. An idempotent replay crosses once; a failure or cancellation adds one
rollback crossing.

Facts and rows have different roles. Facts are immutable queryable evidence.
Rows are the sole authority for what is so now. Neither is a duplicate display
DTO.

There is one exception to immutable Message rows. A Command may
hand over tombstones; only `instance.mark_contexts_deleted` does. In the
transaction that commits it, each deleted Context's
`instance.context_provisioning` row is rewritten in place to
`instance.context_tombstone`, keeping its position, identity, command metadata,
source, causality and recorded time, with SQLite `secure_delete` on, and the WAL
is truncated with `TRUNCATE` after the commit. No other Message is rewritten and
there is no general update operation.

Writable opening of an Instance store drops the disposable `run_projection`
table an earlier version kept there. Read-only admission accepts the table and
validates its schema when it is present. Nothing reads or writes its rows.

A Context store keeps no receipt total. Home, the receipt lists and one opened
receipt read the measured figures of the Context's turns and CodeRuns, without
their bodies, and sum them for the range and the WorkItems they show. A range
uses exact timestamps and clipped spans, so civil dates use the viewer's time
zone. A WorkItem's row holds its own dates, and an index holds each of its
ends, written in the transaction of the fact that ends it. Stores of earlier
builds hold tables of running totals; the next writable opening drops them.

A definition is resolved by its exact stored `(name, schema_version)` through
the current definition registry. Raw history and structural receipts do not
need that semantic decode. A CodeRun settlement carries its value summary,
output tails, traceback, Operations with their terminal states, the variable
observation and atomic file captures alongside its record. Work lifecycle
facts carry their Context-change notices. Typed reads resolve these items from
scoped anchor IDs and validate the requested kind and ordinal. The views use
the anchor's position, with idle at the command tail. Raw history exposes the
compound payload and physical position. Command receipts remain physical.

## Rows of a store

A store holds one row of the `object` table for each object: its kind, its key,
its canonical JSON body, the position that last changed it, and the number it
was first put in under, which orders a listing. `object_lookup` holds the
values a kind declares for finding rows without their key. A kind names its
model and derives the key from it, in
`perdura.kernel.instance.rows.INSTANCE_KINDS` and
`perdura.kernel.context.rows.CONTEXT_KINDS`. A checksum over the kind, key and
body is written with each row and checked whenever the row is read, so a row
whose bytes no Command wrote is refused by its kind and key. A body its model
refuses and a key its body does not derive are refused in the same way. Nothing
is rebuilt from history.

An Instance store's rows are all read at Host start, and one that does not read
is a readiness failure. A Context's rows are read when somebody asks for them.
An unreadable row fails the question that needed it; one that the opening of its
owner needs makes only that Context unavailable. An unknown version in any store
is a readiness failure.

The lookup `live` of a Context kind holds the rows an owner may still act on:
open Work, an unsettled CodeRun, an input whose consumer has not ended. A row
leaves it by the Command that ends the object and stays in the table, so finding
what is open costs the same however long the Context has run. A Message's
identity and owner-log position are canonical only in `message_log`
(`message_id` is unique, `seq` is the position).

An Inference's row holds its admission, with the exact input, model and
configuration reference, and its lifecycle, with the phase, the terminal Message
and the settlement time. A CodeRun's submission, claim, settlement and record are
rows of their own, and the submission, which holds the code, stays when the
CodeRun ends: the record alone says whether it is open. A Run or Step of a released store was given the rows of an
Inference, its turns and its CodeRuns by the upgrade.

Owners project their models, including Message aliases and excluded fields,
before delegating compact sorted Unicode JSON to
`perdura.primitive.json.canonical_json`. Command receipt fingerprints retain
the RFC8785 encoding contract described below.

The Instance directory records Context provisioning and opening acknowledgments.
Each Context stores its metadata, declarations, Inference and CodeRun records, Inbox,
WorkItems, subscriptions, communication, results and resources as rows.
Disabled declarations have rows of their own; inheritance does not introduce another store or copy ancestor state
into live child declarations. An execution retains the configuration admitted for
that execution. Admission, lifecycle and execution rows refer
to the canonical body of a configuration by SHA-256 and UTF-8 byte length.  The admission Message carries the configuration
reference, and a transaction records the body in the same content-addressed
configuration store. An input claim names the Inference's own identity;
CodeRuns keep their separate claims and terminals. No new native execution
emits a Run admission or Run terminal Message. The
owning Context stores each configuration once under that digest in one row of
the kind `configuration`: the revisions of its lineage, its short
fields, and the content digest of each longer field. Each such field is kept
once in a row of the kind `configuration_part`, so a settings change adds one
small row and the fields it changed. A body an earlier release stored whole stays
as it is and is read as it is. Configuration, parts and reference commit together. A Context opens without reading any of them; see
[Current state and recovery](current-state-and-recovery.md). Typed history resolves exact references by key in the same owner,
puts the parts back, checks the content and the referring command's committed
range, and restores the admitted configuration. Raw history returns the stored
reference.

## Immutable raw history

The stable raw-history read validates only stored envelope identity, UTF-8,
JSON shape, and pagination. It returns:

```text
MessageHistoryPage {
  records: tuple[MessageHistoryRecord, ...]
  next_after_position: LogPosition | None
}
```

The record includes scope, owner, position, Command batch metadata, Message
identity/name/source/causality, stored schema version, and parsed JSON data.
Reading raw history never imports a payload class, Plugin runtime,
presentation model, or historical Tool implementation. After an external
Plugin package is removed, its settled Messages remain available in this raw
form. A retained Context definition pin preserves identity and provenance,
not package bytes or executable code.

The Dashboard endpoint is:

```text
GET /ui-api/v1/history/{scope}/{owner_id}/messages
```

Command idempotency similarly reads structural receipt columns and does not
decode Message payloads. Typed semantic reads remain available for current
features but are not used for startup recovery. An owner's open checks that its
retained Messages decode under the installed definitions only after the position
the disposable `history_check` table recorded for the same definitions
digest, so an unchanged Host does not decode its history again on every open.

The fingerprint a receipt stores is the SHA-256 of the RFC 8785 canonical JSON
of the Command name and the JSON-mode dump of its fingerprint projection
(`kernel/messaging/command_registry.py`). The dump is serialised once by the
standard library's C JSON encoder; only the number tokens RFC 8785 writes
differently from Python (an exponent, an integral float, an integer outside the
ECMAScript safe range) are rewritten, outside strings. A dump holding a
non-finite float, a lone surrogate, or keys whose UTF-16 and code point orders
could disagree takes the pure-Python RFC 8785 reference path. Both paths write
the same bytes, so every stored fingerprint keeps matching.

## Generation inspection, upgrade and refusal

Creation and upgrade share one temporary SQLite publication owner. A complete,
closed and validated database is published from a same-directory reservation
through the shared durable-write helper. Exclusive creation links the completed
file atomically. After an upgrade copy validates, SQLite checkpoints the old
canonical incarnation before replacement, so its WAL cannot overwrite the new
generation and an interruption before replacement retains the old commits.
Under the Instance lock, readiness reclaims precisely recognised
unpublished SQLite families in canonical store directories before strict
inspection. Canonical stores and unknown files are never removed by that pass.

SQLite `application_id` identifies the format and `user_version` carries its
root revision. Their declared values live in
`infra/persistence/message_log/format_identity.py`. Whole-instance inspection
checks canonical Instance and Context stores before writable opening. Context
layout recognition uses physical digest directories, not logical tree depth.
Agent workspaces, execution content and extracted packages are pruned from that
store walk. Unknown databases, incompatible format identities, misplaced
stores and revisions outside the registered chain are refused unchanged.
An upgrade step that fails on one Context store leaves that store in its
format, because the step works on a copy; the other stores are upgraded and the
Host starts. Its Context is unavailable with the store failure as its cause,
and the store is upgraded at a later start once it reads.

The persistence format declares one optional physical index, `idx_message_log_name_time_seq`, on
`message_log(name, occurred_at DESC, seq DESC)`. Writable opening validates the
canonical store before atomically creating a missing index on its owning
connection. Read-only opening never creates it; named-time activity reads then
report unavailable instead of scanning history or returning an empty page.
Unknown indexes and a wrong definition of the declared index remain refused.
Index initialization changes no history rows, sealed current state, format
identity or root revision. Older binaries whose exact schema validator does
not recognize this index refuse an indexed root without mutation; downgrade
does not silently remove it.

The release format identifies every SQLite root with a stable `application_id`
(`PERSISTENCE_FORMAT_ID`) and uses `PRAGMA user_version` as its sole root
revision (`PERSISTENCE_FORMAT_REVISION`). Its schema includes exact execution
ownership for email connections and bindings, independently admitted delivery
routes, and declared disposable projections. Revision 1 is the format released builds wrote
and the upgrade baseline. Revision 7 is the current one, reached by one step
(`released_upgrade`); revisions 2 to 6 were development revisions, and a store
at one of them is refused with the instruction to open a copy a released build
left. Until a release ships the current revision, a change to the stored format
moves the current revision and changes that one step; it adds no step.
The step's first transforms bring a revision 1 Context store to the shapes the
later ones read. The first (`settled_input_upgrade`) does two things. It
releases the pending deliveries an ended execution carried and never read,
keeping each unread Message's original delivery, by the rule the running
Context applies when an execution settles. It also replaces each Step prompt
record's full copy with a reference to the log position of the request Message
that carries the same body (`prompt_reference`); readers resolve the reference
to the exact recorded bytes and refuse a body whose digest differs. The log is
never rewritten. The second (`packed_history_upgrade`) stores each
record payload of 512 bytes or more as a tagged zlib frame when that is
clearly smaller and drops the execution of every current Step whose Run is not
executing together with the current Operations of those Steps. A packed payload keeps
the digest of its unpacked canonical text, and a reader unpacks it before the
digest check, so every record reads back byte-identical; the log is again
untouched. The writer packs a payload as it stores it. The third
(`retired_waits_and_actions_upgrade`) drops the admission-wait log
index and rewrites the records of removed mechanisms: WorkItem waits, Run wait
timeouts and wait-boundary refusals lose those fields. An Operation an event
`spawn` action started stays and names the firing it ran for as its claim, and
the occurrence of that firing says whether its command was selected or skipped, so the
Event pages state how each earlier command ended and which failure paused its
subscription. No CodeRun is made for them, so none counts toward the failure
limit. A subscription takes the time it was registered and last fired from its
facts and its next time from its schedules, which have no row of their own. The
`msg` action of an Agent's subscription becomes a function that
raises `NeedsDecision` with the text, and the Runtime's own watches lose
theirs. A `spawn` action becomes a function that runs the same command, and its
subscription goes on. A live subscription with a `code` action is cancelled with
its pending timer; its action becomes a function that prints the original, from
which the Context tells its Agent once. An Inbox
frame takes the current shape of its Message; a frame about a removed wait goes
with its deliveries, and the end of an event `spawn` command is claimed by the
Run it was assigned to, whose Inference answers it. One assigned to no Run stays
unclaimed, so the next Inference answers it, after a resume if the Context is
paused. The step reads each payload unpacked and writes it back
packed, and the log is again untouched. The fourth
(`grounded_write_upgrade`) derives each Context's known canonical
file path and byte digest versions from successful Operation records, with the
measured size needed for the write capture bound. It materializes the version
projection and reseals the current-state root without
rewriting the log. The remaining transforms of `released_upgrade` are
transforms, one module each, that run on the unpublished copy in one fixed
order and keep every log row as it was; the order also names transforms that change
nothing yet. It first
(`event_occurrences`) gives the function of each subscription a record of its own
and writes an occurrence for each committed fire and condition-failure fact.
No release ran a function, so of the past ones only a command that v0.1.4 had
selected and not started still waits. Held occurrences remain
available for resume. The migration writes the
keyed current-state projection and reseals the root on the unpublished copy;
the fire facts keep their original bytes. Dispatch reads the current projection.
It then (`wait_positions`) records the actual request position of retained
native WorkItem waits. The object merge below writes the row of every end from
the retained terminal facts, at the log position each has, and leaves the bytes
of those facts as they are.
Then it packs each long Message record.
Before the object merge (`active_work`) it stores each WorkItem a released
build left created, which it recorded as `ready`, as active, since a WorkItem
now starts when it is created.
Next (`retired_work`) it turns each retired Run into the Inference admission
it was, each Step into a CodeRun record numbered as the Step was and an
archived CodeRun that keeps the code, its output, the calls it made and how
it ended, along with its recorded mailbox and observations. It discards the
system prompt and fixed front and turns each model call into an
Inference turn with the usage of every provider call. The converted model-call
Operations, the Run and Step records and the conversation lineage go. The time
the code of such a CodeRun took is the execution time its archive states; a
Step that recorded none states no time, whatever start and end it has.
Every existing log row stays byte-identical at its position. Work that was
open when the Host stopped is settled as recovery at open would have settled
it, and only that work appends rows: the terminal facts recovery would have
written (an Inference ended paused, cancelled, or failed with "Execution
stopped before it finished"; an Operation cancelled or with its outcome
unknown), in the same transaction as the converted records, after the last
row. They are current Messages the current reader decodes, and they wake no
Agent and send nothing: the input such a Run answered stays for the Context.
Work whose end a stored Message states, such as a Run that waited for input,
points to that Message, and a store with no open work gains no row.
A call that opened a workspace or an Agent ends as succeeded with the Step that
recorded its Handle, and appends nothing: the released build kept it open until
the goal it handed over settled, which the delegation states now.
What named a Run in current state names its Inference: an input the Run
read or held for its prompt is claimed by that Inference, a pause or cancel
asked of the Run controls it, and a subscription the Run registered is the
Context's own. A request to the person that a Run had left unanswered, and
whose Run had not ended, becomes the Context's own too (`open_requests`), as a
request of code is: the person still answers it, and the answer reaches the
Agent. That holds for a request whose code the stop cut off too: the call that
waited on it has ended, so the answer goes to the Agent, which may call again.
A WorkItem that waited for the answer to one Message, or for one hand-off still
open, declares that wait in its current form (`timed_waits`); one that waited for
several things or for an Event declares none, and the Event still wakes the
Agent. An Inference whose Run was stopped is marked: when the child
opens, its creator is told the WorkItem results that Run published, under
the identity the released build would have used, so one already told is not
told again.
The upgrade of one store reads others: the Instance takes the always-allow
grants of every Context, and a Context and its creator read which delegated
work is open. `other_store` reads them. A damaged one is logged with its reason
and the upgrade goes on without it: its grants are asked for again, no block is
lost because a block makes no Instance entry, and its creator records the work
as open unless it was told a result. A disk read error is read again a few times
within a second and then counts as damage. A failure that can pass, such as a
locked store or too many open files, stops the upgrade of the reading store, which
runs again at the next start.
Earlier development revisions were
never shipped and no step
reads them, so a store carrying any other revision is refused without
rewriting its source bytes. A fresh
store has the current Context instructions, context sections, Inbox and
execution shape. A matching revision number does not admit an
incompatible shape: exact schema/current-state validation refuses it unchanged.
Each Host-produced asynchronous Handle retains its exact Host invoking operation.
Agent requests explicitly have no such source fact; public
operation projections exclude it. File subscriptions retain their canonical filesystem
source, and permission rules retain canonical objects and levels.
The log keeps its rows, so the upgrade step and the migration chain of
each `MessageDefinition` are the only readers of an old shape. A Message whose
first version could state a removed mechanism, or repeated what a row holds, has
schema version 2, and its chain (`kernel/context/message_migrations.py`) reads a
version 1 payload as version 2.
A fact about a removed mechanism and nothing else, such as a registered WorkItem
wait, has no current form: typed readers pass over it and fill their page with
the rows after it, and the raw-history contract still returns it. The payload
tags of Steps that settled a WorkItem wait and the base64 Operation result codec
are also read and never written. The one value
judged per record is a Catalog package's stored manifest, which is portable
Agent Plugins JSON: a manifest the running build's model rejects refuses only
that package, and the store opens (see [Plugin system](plugin-system.md)).

The upgrade framework remains the authority for future steps. It plans
all canonical Instance and Context stores under the Instance lock before
writing, upgrades staged copies, validates each target generation and publishes
atomically. Unknown/ahead revisions and failed staging leave canonical sources
unchanged. Read-only trajectory export uses a leased upgraded scratch copy and
leaves its source untouched. Source fixture provenance and chain
registration checks remain enforced.

### Release format and migrations

A release ships the persisted format of its exported tree. Operators who ran
pre-release builds create fresh Instances for the first release. After
publication, an incompatible format change requires an explicit decision
that provides its migration. This policy relies on that decision and its
migration evidence. The declarations check validates current shapes and the
compatibility test shard exercises store admission and upgrades.

Because an upgrade rewrites only these canonical stores, the upgrade snapshot a
source version switch takes holds exactly them,
copied through the SQLite backup API under the Instance lock into
`_instance/superseded/upgrade-snapshot` beside a manifest. The start that
converts them keeps a backup in `_instance/superseded/upgrade-backup`, complete
before the first store is converted. The generation gate
does not walk that reserved subtree. A restore removes each store's journal
sidecars before atomically replacing it with its copy, so a repeated restore
completes an interrupted one. The
[installation, release, upgrade and rollback](installation-release-upgrade-and-rollback.md#upgrade-and-rollback)
page owns when a snapshot or a backup is taken, restored and removed.

Message history is immutable evidence. A Context owner first admits the rows its
opening needs, with the Plugins its live bindings and unfinished executions name,
then validates the history it has not validated before, and only then serves.
Facts with an installed definition are validated in their own schema version; a
Plugin fact whose package is no longer installed receives envelope and JSON
validation through the raw-history contract. That check writes no row. Historical
Step and Run facts remain readable as they were recorded, and a retained Run is
not a new execution authority.

Every generation stores Work restricted-Python expressions unchanged. Message and
Webhook CEL conditions remain independently typed values and no persistence
path translates between the predicate languages.

Plugin artifact location is determined by Builtin-root or Instance-Catalog
membership. Closed persisted payloads reject fields outside their declared
schema; no alias or path-shape inference supplies artifact provenance.

Namespace generations, retired Python-value manifests and secret-operation
documents carry revisions declared by their respective format owners. Each reader admits
its declared supported revision chain and leaves unsupported source bytes
unchanged. A lane that fails the observation contract is unavailable.

Namespace metadata, Handle bindings, observations and retired Python-value
manifests are non-executable structured documents validated by the Host. Python graph
lanes and their buffers are opaque bytes: integrity validation, publication,
copying, retained-reference checks and later-execution preparation never unpickle
them on the Host. Only a receiving execution subprocess reconstructs these
objects, including delegation inputs, `returns` shapes, Event inputs and CodeRun
values. A checksum establishes byte integrity and does not grant execution
authority. Namespace transport uses the same split between metadata and graph
segments as durable storage; executable envelopes have no Host decoding path.

The persisted-contract catalog enumerates current writers, root identities,
structural contracts and one current fixture per artifact owner. The repository
check classifies core filesystem and SQLite write sites, validates current
fixture provenance and SHA-256 coverage, and checks the declared current shapes.
Fixtures use a placeholder home (`/Users/someone`) to keep developer paths out
of fixture bytes. Adding an
upgrade requires fixture coverage for its source version. MessageDefinition
uses the shared JSON migration chain. A changed shape of a row belongs to the store's upgrade.

## Composition and implementation entrypoints

- [`perdura.abi.notice.message_history`](../../packages/perdura-abi/src/perdura/abi/notice/message_history.py)
  owns the definition-independent record and page contract shared by
  persistence, application, and HTTP boundaries.
- [`perdura.kernel.messaging.message_log`](../../packages/perdura/src/perdura/kernel/messaging/message_log.py)
  defines typed history, raw-page, receipt, and atomic commit protocols.
- [`perdura.kernel.messaging.rows`](../../packages/perdura/src/perdura/kernel/messaging/rows.py)
  and [`perdura.kernel.messaging.row_commands`](../../packages/perdura/src/perdura/kernel/messaging/row_commands.py)
  define kinds, the transaction and Commands that write rows;
    [`perdura.kernel.instance.rows`](../../packages/perdura/src/perdura/kernel/instance/rows.py)
  and [`perdura.kernel.context.rows`](../../packages/perdura/src/perdura/kernel/context/rows.py)
  declare the kinds of the two scopes.
- [`perdura.kernel.context.definitions`](../../packages/perdura/src/perdura/kernel/context/definitions.py)
  and [`perdura.kernel.context.command_table`](../../packages/perdura/src/perdura/kernel/context/command_table.py)
  name every fact and every Command of a Context.
- [`perdura.infra.persistence.message_log.sqlite`](../../packages/perdura/src/perdura/infra/persistence/message_log/sqlite.py)
  is the sole SQLite implementation.
- [`perdura.infra.persistence.instance.generation_gate`](../../packages/perdura/src/perdura/infra/persistence/instance/generation_gate.py)
  performs read-only whole-instance inspection. Context layout builders
  enumerate canonical stores independently of logical ancestry and identify
  Context/execution content roots. Inspection does not traverse workspaces, extracted
  packages or execution environments as candidate domain stores. Unknown stores
  outside the declared content roots remain an explicit refusal.
- [`perdura.infra.persistence.instance.generation_upgrade_runner`](../../packages/perdura/src/perdura/infra/persistence/instance/generation_upgrade_runner.py)
  plans the complete canonical store set and atomically publishes eligible upgrades.
- [`perdura.infra.persistence.message_log.generation_materialization`](../../packages/perdura/src/perdura/infra/persistence/message_log/generation_materialization.py)
  owns staged copies and leased current-generation read views.
- [`perdura.abi.notice.json_migration`](../../packages/perdura-abi/src/perdura/abi/notice/json_migration.py)
  owns adjacent JSON steps shared by MessageDefinition payloads.
- [`perdura.infra.persistence.contract_catalog`](../../packages/perdura/src/perdura/infra/persistence/contract_catalog.py)
  owns writer and compatibility-evidence metadata.

## Dependencies and consumers

Persistence depends on canonical Commands, Message definitions, row kinds, SQLite, and confined paths. Actors are the sole canonical writers;
observation readers write only their declared auxiliary projection table on the
owning connection. Raw history, current fixtures, diagnostics, search, and
HTTP projections consume stored data
without becoming recovery authorities.

The live CLI provider snapshot is a bounded read-only SQLite connection using
ordinary `mode=ro` locking, `query_only`, and one read transaction. It is not an
`immutable=1` view: a resident Host may still be writing the same database, so
the snapshot participates in SQLite's live locking and closes before the
provider projection is rendered. The snapshot is permitted only after exact
current-format validation; exclusive readiness owns generation upgrades.

## Validation entrypoints

- `packages/perdura/tests/unit/host/persistence/test_sqlite_message_log.py`
- `packages/perdura/tests/integration/runtime/test_message_log_command_path.py`
- `packages/perdura/tests/integration/runtime/test_a_commit_crosses_one_thread_once.py`
- `packages/perdura/tests/integration/runtime/test_actor_current_state_recovery.py`
- `packages/perdura/tests/integration/runtime/test_fresh_store_generation_gate.py`
- `packages/perdura/tests/integration/runtime/test_current_store_admission.py`

## External prerequisites

The instance filesystem must support SQLite locking, atomic replacement, file
and directory sync, and durable storage. Backup transport and secret recovery
belong to their own boundaries.
