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

Raw records are queryable; the runtime reads snapshots. The ContextActor is the
one writer: each commit appends the raw records and updates the snapshot of
every affected object (Context, Inference, CodeRun, Operation, WorkItem,
Subscription and the Inbox partition) in the same transaction. Restart, wake,
routing, prompt rendering, parent views and the Dashboard read only those
snapshots, never scanning or replaying raw records, and they share one stored
snapshot rather than keeping writable copies. A snapshot holds current state,
not history: a Channel's snapshot keeps its cursor, unread count and latest
few Messages, and message bodies are read from raw records on demand. A
snapshot missing a field is a defect of its write, never repaired by reading
records. Raw records are indexed by object id, kind, time and source; every
query pages and none truncates silently. Runtime hot paths do not import the
raw-record query interface. A prompt is stored as a revision of section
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

`inference.prompt_recorded` keeps each request of a native inference, and each
naming request, as the Provider adapter received it. Its row holds no long
text: a text is cut into sections at its own lines, the row names them by
digest, and the Context store's `prompt_section` table keeps each section once.
Row and sections commit in one transaction, upgrade snapshots carry the table
with the store, and nothing rebuilds it. A typed read restores the sections and
checks each digest; raw history returns the digests. The request's `revision`
is the digest of its whole content.

An Instance Command is one function. It runs on the store's connection inside one
`BEGIN IMMEDIATE` transaction that first answers a stored receipt and compares the
log position with the one the owner holds. The function reads the rows it needs by
key or by a declared lookup, puts and deletes rows, and appends its facts; the
receipt, the facts and the rows commit together or not at all. A refusal leaves
the store as it was. A lookup is indexed, so a Command's cost does not depend on
how many rows the store holds. After the commit the owner replaces the changed
rows in the copy its readers see; no Command reads that copy.

Each accepted Context Command computes its frozen resulting state before persistence.
One SQLite transaction:

1. checks that each Message of one non-empty batch carries its current
   definition's payload model, and appends the batch -- the domain-command
   boundary validated each payload once and hands the validated Messages
   down, so the store does not validate them again;
2. stores the structural Command receipt;
3. applies inserted, updated, and deleted bounded current-state records;
4. updates changed partition descriptors;
5. advances the single Actor state root.

The SQLite connection is touched only by its aiosqlite worker thread, and each
submission to that thread is a round trip the event loop waits for, costing
about one GIL switch interval when another Python thread is busy. The
transaction therefore crosses to that thread a fixed number of times, whatever
the batch or the owning Context holds: steps 1 to 5 run as one synchronous unit, and
COMMIT is a second crossing, so a caller cancelled while the unit runs still
rolls back before anything commits. An idempotent replay crosses once; a
failure or cancellation adds one rollback crossing. The Command path's two
pre-decision reads, the Command receipt and the high water, cross once each.

Inside the unit, `sqlite3` releases the GIL around every statement it steps, and
under the same contention each release waits about one switch interval, so the
unit also runs a fixed set of statements: `BEGIN IMMEDIATE`, one read that
returns as a single row every stored fact the checks use (the Command's stored
receipt, the high water, the root, the partition descriptors, which of the
batch's Message ids and relation targets are committed, and which of the
delta's record keys exist), then one statement per kind of write -- the Message
insert, the descriptor upsert, the record delete, the record upsert, and the
root upsert. Row writes bind their values in one multi-row statement, split
only when they exceed SQLite's per-statement variable limit. A partition's
record count and the root digest are derived from that read and the plan, not
re-read after the writes.

The Context Actor installs the already computed state only after commit. The
durable invariant of a Context store is:

```text
actor_state_root.position == message_log.high_water
```

Message rows and current-state rows have different roles. Message rows are
immutable queryable evidence. Current-state rows are the sole Actor readiness
authority. Neither is a duplicate display DTO.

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

A Context store keeps disposable Work receipt metadata and sparse UTC
quarter-hour totals for settled Inferences and CodeRuns. Each bucket groups counts, measured
spans and pricing inputs by recorded Work scope, including unowned and
shared work. Each bucket also keeps exact running totals through itself for
the Context, for unowned work and for every Work item present in it. A range
subtracts the running totals at its two inner bucket boundaries, so its cost
does not grow with the range or the history. A partial first or last bucket
uses its exact timestamps and clipped spans, so civil dates use the viewer's
time zone even when an offset or a clock change moves the boundary. Settlement
normally changes only the latest buckets; evidence dated before later buckets
rewrites their running totals. A running Inference or CodeRun still comes
from current state.

The owning writer upserts changed buckets and Work metadata in the same
transaction as the log append and the state-root advance. Home and receipt
lists use those totals and kept Context and Work dates. Opening one receipt can read its
full activity record. Stored pricing inputs retain billed usage and the
measurements needed to price unbilled usage against current settings.
Missing or incompatible receipt data is rebuilt on writable opening from
recorded Work Messages and materialized Inference, CodeRun and Operation records. Rebuild
does not reconstruct Actor state or change the canonical revision or upgrade
interface.

A definition is resolved by its exact stored `(name, schema_version)` through
the current definition registry. Raw history and structural receipts do not
need that semantic decode. A CodeRun settlement carries its value summary,
output tails, traceback, Operations with their terminal states, the variable
observation and atomic file captures alongside its record. Work lifecycle
facts carry their Context-change notices. Typed reads resolve these items from
scoped anchor IDs and validate the requested kind and ordinal. The views use
the anchor's position, with idle at the command tail. Raw history exposes the
compound payload and physical position. Command receipts remain physical.

## Instance rows

An Instance store holds one row of the `object` table for each object: its kind,
its key, its canonical JSON body, the position that last changed it, and the
number it was first put in under, which orders a listing. `object_lookup` holds
the values a kind declares for finding rows without their key. A kind names its
model and derives the key from it, in
`perdura.kernel.instance.rows.INSTANCE_KINDS`. A row of an unknown kind, a body
its model refuses, a key its body does not derive, and rows that contradict one
another refuse the store. Nothing is rebuilt from history. A checksum over the
kind, key and body is written with each row and checked whenever the row is
read; a row whose bytes no Command wrote is refused by its kind and key.

## Bounded current-state records of a Context

A Context store holds its state in three tables.

`actor_state_root` owns scope, Actor identity, schema version, exact log
position, the closed ordered partition manifest, and its digest.
`actor_state_partition` owns record count, schema version, and last-changed
position. `actor_state_record` owns a domain identity key, an ordinal,
record schema version, canonical UTF-8 JSON payload, digest, and
last-changed position.

Owners project their models, including Message aliases and excluded fields,
before delegating compact sorted Unicode JSON to
`perdura.primitive.json.canonical_json`. Command receipt fingerprints retain
the RFC8785 encoding contract described below.

One codec registry is the single mapping between the frozen `ContextState` and
physical records. Collections persist
one entity per record; no record may hide an unbounded peer collection.
Ordinals preserve observable tuple order without creating a second domain
identity. They only order a partition's records and need not be dense: each
kind of a partition holds its own band of ordinals (`kind_band`), its records
numbered consecutively from the band's start, so a kind that grows writes its
own records and moves none of another kind's.

Current state holds no record per committed Message. A Message's identity and
owner-log position are canonical only in `message_log` (`message_id` is unique,
`seq` is the position), and the state carries the high-water `log_position`.
Record and partition last-changed positions remain storage metadata; reducers
and schedulers do not derive causal order from them.

A Context read of current state leaves the records of its history partitions
unread and states them as omitted; their descriptors stay in the root, so the
root digest and every partition count are still checked. The complete read
reads them all.

The native Inference admission and lifecycle are materialized in the
Inference admission partition. Its immutable authority includes the exact
input, model and configuration reference; its terminal projection states the
phase, terminal Message and settlement time. A CodeRun's submission and
settlement belong to its keyed record. Each unsettled Operation stays in
current state.

Retained Step history has a separate read projection. Old snapshots may keep
a Step's execution record, including the code, output, whole namespace
observation and originated Operations, for a previously executing Run. The
execution and settled Operations of ended Steps remain available from the
history partitions on demand, by key.

Host start admits a Context store from its sealed root and its metadata
record alone, together with the schema, revision and root-digest checks; the
other partitions are decoded when the Context's owner opens, and an owner whose
records fail that check is unavailable by itself. Instance rows are all read at
start.

Missing partitions, duplicate identities or ordinals, digest mismatches and
root/high-water divergence make only that Context unavailable. An Instance store
that does not read is a readiness failure. An unknown version in
any store is a readiness failure. There is no whole-Actor snapshot fallback.

The Instance directory records Context provisioning and opening acknowledgments.
Each Context stores its metadata, declarations, Inference and CodeRun records, Inbox,
WorkItems, subscriptions, communication, results and resources in the closed
`CONTEXT_STATE_PARTITIONS` catalog. Disabled declarations have their own keyed
records; inheritance does not introduce another store or copy ancestor state
into live child declarations. An execution retains the configuration admitted for
that execution. Admission, lifecycle history, and the execution partition refer
to the canonical body of a configuration by SHA-256 and UTF-8 byte length. The native Inference's keyed record stores its immutable admission and
its lifecycle projection. The admission Message carries the configuration
reference, and a transaction records the body in the same content-addressed
configuration store. An input claim names the Inference's own identity;
CodeRuns keep their separate claims and terminals. No new native execution
emits a Run admission or Run terminal Message. The
owning Context stores each configuration once under that digest in the keyed
`context.run_configuration` partition: the revisions of its lineage, its short
fields, and the content digest of each longer field. Each such field is kept
once in `context.run_configuration_part`, so a settings change adds one small
record and the fields it changed. A body an earlier release stored whole stays
as it is and is read as it is. Configuration, parts and reference commit
together. A Context opens without the configurations of its ended Inferences and Runs; see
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
Reading raw history never imports a payload class, reducer, Plugin runtime,
presentation model, or historical Tool implementation. After an external
Plugin package is removed, its settled Messages remain available in this raw
form; a typed payload projection requires reinstalling and rebinding the exact
package. A retained Context definition pin preserves identity and provenance,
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
timeouts and wait-boundary refusals lose those fields; work and suspend
deadline schedules and Operations started by an event `spawn` action are
removed. The `msg` action of an Agent's subscription becomes a function that
raises `NeedsDecision` with the text, and the Runtime's own watches lose
theirs. A live subscription with a `spawn` or `code` action is cancelled with
its pending timer; its action becomes a function that prints the original, from
which the Context tells its Agent once. An Inbox
frame takes the current shape of its Message; a frame about a removed wait goes
with its deliveries, and the settlement of an event `spawn` command is no longer
a conversation input. The step reads each payload unpacked and writes it back
packed, and the log is again untouched. The fourth
(`grounded_write_upgrade`) derives each Context's known canonical
file path and byte digest versions from successful Operation records, with the
measured size needed for the write capture bound. It materializes the version
projection and reseals the current-state root without
rewriting the log. The remaining transforms of `released_upgrade` are
transforms, one module each, that run on the unpublished copy in one fixed
order and keep every log row as it was; the order also names transforms that change
nothing yet. It first
(`pending_event_firings`) materializes outstanding eligible callback
occurrences from committed fire
facts, excluding those already admitted as CodeRuns under either retained ID
form, and those of a subscription registered under other instructions than the
current ones, which earlier releases never ran. Held occurrences remain
available for resume. The migration writes the
keyed current-state projection and reseals the root on the unpublished copy;
the fire facts keep their original bytes. Dispatch reads the current projection.
It then (`work_terminal_index`) indexes every retained
WorkItem terminal fact by its actual owner-local log position and terminal
Message identity. It also records the actual request position of retained
native WorkItem waits. New Context commits write the terminal projection in
the same transaction as the fact, with immutable result publication references
and the exact returned value or cancellation. The owner checks the required
table and index at admission, and checks each returned record's identity and
payload digest. A reader selects the first terminal after its owner-local
cursor through the Context snapshot's position or reads one known terminal ID.
Opening the Context does not assemble the historical terminals, and native
waits and delegation settlement do not page the raw log to locate them.
The migration preserves the source Message bytes and materializes the index
on the unpublished copy.
Then (`message_index`) it packs each long Message
record and rebuilds the `message_index` table from the Message records.
Before the object merge (`active_work`) it stores each WorkItem a released
build left created, which it recorded as `ready`, as active, since a WorkItem
now starts when it is created.
Next (`retired_work`) it turns each retired Run into the Inference admission
it was, each Step into a CodeRun record numbered as the Step was and an
archived CodeRun that keeps the code, its output, the calls it made and how
it ended, without the prompt the Step was shown, and each model call into an
Inference turn with the usage of every provider call. The converted model-call
Operations, the Run and Step records and the conversation lineage go.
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
A workspace or Agent a Step opened and that still works is not settled: it
records its own end, as it does for a current build.
What named a Run in current state names its Inference: an input the Run
read or held for its prompt is claimed by that Inference, a pause or cancel
asked of the Run controls it, and a subscription the Run registered is the
Context's own. An Inference whose Run was stopped is marked: when the child
opens, its creator is told the WorkItem results that Run published, under
the identity the released build would have used, so one already told is not
told again.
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
first version could state a removed mechanism has schema version 2, and its chain
(`kernel/context/message_migrations.py`) reads a version 1 payload as version 2.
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

Revision 1 Context stores written before file publications may omit the result
partition. Their stored roots are validated as written. The Context starts with
an empty result store and records the partition with its first publication.

Because an upgrade rewrites only these canonical stores, the upgrade snapshot a
source version switch takes holds exactly them and the observation database,
copied through the SQLite backup API under the Instance lock into
`_instance/superseded/upgrade-snapshot` beside a manifest. The generation gate
does not walk that reserved subtree. A restore removes each store's journal
sidecars before atomically replacing it with its copy, so a repeated restore
completes an interrupted one. The
[installation, release, upgrade and rollback](installation-release-upgrade-and-rollback.md#upgrade-and-rollback)
page owns when a snapshot is taken, restored and removed.

Message history is immutable evidence. A Context owner first assembles current
state, installs definitions for its current live bindings and nonterminal executions,
then validates history before publishing its Actor. Rows with an installed
definition receive typed validation in their own schema version; a Plugin row whose package is no longer
installed receives envelope and JSON validation through the raw-history
contract. That check does not reduce history into state. A CodeRun record,
including its canonical code, belongs to its CodeRun partition. Current-state
partitions are validated as one sealed root. Historical Step and Run records
remain readable raw records. Prior native histories with an exact provider
request can retain their Inference admission and configuration authority from
upgrade evidence; a retained Run is not a new execution authority.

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
uses the shared JSON migration chain. Partition payload changes belong to the root upgrader.

## Composition and implementation entrypoints

- [`perdura.abi.notice.message_history`](../../packages/perdura-abi/src/perdura/abi/notice/message_history.py)
  owns the definition-independent record and page contract shared by
  persistence, application, and HTTP boundaries.
- [`perdura.kernel.messaging.message_log`](../../packages/perdura/src/perdura/kernel/messaging/message_log.py)
  defines typed history, raw-page, receipt, and atomic commit protocols.
- [`perdura.kernel.messaging.actor_current_state`](../../packages/perdura/src/perdura/kernel/messaging/actor_current_state.py)
  defines the root, partition, record, and delta contracts.
- [`perdura.kernel.messaging.rows`](../../packages/perdura/src/perdura/kernel/messaging/rows.py)
  and [`perdura.kernel.messaging.row_commands`](../../packages/perdura/src/perdura/kernel/messaging/row_commands.py)
  define kinds, the transaction and Commands that write rows;
  [`perdura.kernel.instance.rows`](../../packages/perdura/src/perdura/kernel/instance/rows.py)
  declares the Instance's kinds.
- [`perdura.kernel.context.current_state`](../../packages/perdura/src/perdura/kernel/context/current_state.py)
  owns the Context codec registry.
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

Persistence depends on canonical Commands, Message definitions, frozen state
codecs, SQLite, and confined paths. Actors are the sole canonical writers;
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
