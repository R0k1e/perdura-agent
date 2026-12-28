# Perdura architecture

Perdura is a single-host, event-driven personal Agent runtime. Instance
administration, durable user Context and replaceable Agent execution have
separate authorities. An accepted Command appends immutable raw records and,
in the same transaction, updates the snapshot of every object it changes, in
scoped SQLite.

This page is the discovery map. Responsibility pages own detailed contracts.
Durable state is separated into an Instance and Contexts.

## Objects

There is one execution model: an Inference is one model call and a CodeRun is
one Python program run in the Agent's resident process. They are the only
executions. Seven objects make up a Context's world:

| Object | Is | Authority |
| --- | --- | --- |
| Context | The persistent Agent: instructions, permissions, context sections, namespace and history. Personal, workspace and child Agent are roles | `ContextActor` |
| Message | One communication in a Channel, with its sender, reply edge and attachments | Its row, in the store of the Context that owns the Channel |
| Inference | One model call. Its input is a rendered prompt revision and the Inbox inputs it claimed; its output is text recorded only in the Agent's own context and zero or more `code` submissions | `ContextActor` |
| CodeRun | One Python program from submission to settlement, with `origin` `inference`, `subscription` or `maintenance` | `ContextActor` |
| Operation | One controlled external effect (a tool call, a download, a send) with authorization, settlement and unknown outcome | `ContextActor` |
| WorkItem | Business work with acceptance conditions, owned by one Context, created by `work.create` or by a delegation it received; the only settlement unit | Owning `ContextActor` |
| Subscription | A source and an optional async action; a hit submits a CodeRun running the action, or wakes the model when there is none | `ContextActor` |

The Inbox is a partition of each Context's state: typed inputs waiting to be
claimed, and the only way a model wakes. A CodeRun runs zero or more
Operations; WorkItem progress and completion are written by CodeRuns through
Operations. Every object id is a one-letter class prefix and 12 random
base32 characters (`m` Message or card, `w` WorkItem, `a` Agent, `c` Channel,
`o` Operation, `f` file, `s` Subscription, `e` context entry, `r` CodeRun),
inserted by its single writer, which regenerates on a key conflict. The same
id appears in storage, the Dashboard, the Public API, the prompt and logs;
older records keep their long ids. `me.get(id)` returns a Handle for every
class except CodeRun, whose id is used only by the model-side `code` tool.

## Records and snapshots

Raw records are the append-only fact log. A snapshot is the stored current
state of one object. Rendering arranges snapshots into a prompt or a page.
Every runtime path -- restart, wake, routing, prompt rendering, a parent's or
the Dashboard's current view -- reads snapshots and never scans or replays
raw records. They read the same snapshot and keep no writable copy. A
snapshot holds current state, not history: a Channel's snapshot keeps its
cursor, unread count and latest few messages. A Message never changes: its row
holds what it says and is paged by key, and the raw record of its post names it. A missing snapshot field is a defect of the write and is
never filled by reading records. Raw records are complete, indexed by object
id, kind, time and source, and read only by explicit paged queries such as
`me.history(refs=...)`; no query truncates silently. Cold records may be
packed and compressed and stay queryable.

## Ownership and runtime

Contexts use one local declaration representation at every depth. Single-parent
containment supplies lineage, not runtime placement or a required tree-shaped
user interface. Each direct child of Personal is a user workspace root; its
subtree shares that root's directory and memory by default. A workspace created from
the Dashboard or through public Context creation may record an existing Host
folder as that directory, with its memory
in the folder's `.perdura/memory/`; deleting the workspace leaves the folder.
Personal has no workspace, and sibling workspaces remain isolated. Each Context
records its layer (personal, workspace or child) at creation, and every role and
workspace reading uses that record, never the Context's depth. Context namespaces and
contexts stay independent. A shallow explicit reference names exported content; it does
not import policy, transcripts, mutable residency or implicit read permission.
A Context has instructions, written by its creator and never settled; it has
no goal, arguments or return shape. A change of instructions is an Inbox input
to the Agent. Closing a Context
still closes every open Context below it, and a Context is CLOSED only once all
of them are; no open Context has a non-open ancestor. People archive and restore
workspaces: those operations close and reopen the workspace and the agents that
archive closed.

`InstanceActor` serializes Instance writes. `ContextActor` serializes one
Context's writes and is the only writer of its raw records and snapshots.
Both use the same stateless command processor and storage
transaction. `ContextSupervisor` opens writers lazily and independently
quarantines unavailable owners. One execution subsystem has three parts: the
scheduler (two lanes per Context and the wake table), the code host (one
resident process, event loop and namespace per active Agent) and Operation
dispatch (admission, authorization and settlement). Each Context has an
inference lane, with at most one Inference at a time and a global rotation by
provider concurrency. Its current Inference admission records the exact input,
configuration reference and lifecycle. The code lane runs several CodeRuns
concurrently under a global cap on resident processes. The ready index is rebuilt at Host
start from pending Inbox inputs, pending CodeRuns and due timers. A claim is
bound to the Host session and an attempt number; the claim and every
controlled effect recheck current authorization and the instructions
revision.

An ordinary Context writer fault preserves its store and does not fault
siblings or Instance administration. Explicit recovery opens a new Host and
supervisor lifetime; there is no automatic writer-retry loop. An Instance writer fault
makes administration unavailable for the process lifetime, while process
liveness and diagnostics remain separate. See [Runtime model](architecture/runtime-model.md).

## Canonical state and storage

Cross-layer identities live in `perdura.primitive.identities`. Immutable
Message and MessageDefinition contracts live in `perdura.abi.notice`;
execution and syscall boundary values live in `perdura.abi.execution`.
There is no parallel event envelope, task-event database or chat database.

The Instance directory records provisioning intent. Creating and acknowledging
its Context store is an idempotent recoverable protocol, not an atomic
transaction across databases. Physical layout is independent of containment:

```text
<instance>/_instance/db/domain.db
<instance>/contexts/<sha256(context_id)>/domain.db
<instance>/contexts/<sha256(context_id)>/shared/        # me.agentdir
<instance>/contexts/<sha256(context_id)>/media-inputs/
<instance>/contexts/<sha256(context_id)>/runtime-state/       # Plugin artifact markers, never Agent-visible
<instance>/_instance/cache/context-runtime/<sha256(context_id)>/...
```

A Context's bytes are of two classes. State lives under its Context root (raw
records, snapshots, workspace, private directory, media inputs, memory and its Python
environment) and only explicit operator deletion removes it: ordinary deletion
requires a CLOSED subtree; damaged-workspace deletion requires confirmed
quiescence, complete reference checks and a verified retained backup. The directory then keeps an
identity tombstone and the provisioning Message becomes one. Cache lives under
the Instance cache root and is reclaimed by its one lease rule, at store open
and when a closing Context releases its residency. See
[Workspace archive, restore, and retained reads](architecture/archive-retention-and-restore.md).

Only the owning writer changes canonical records. Observation reads may update
the bounded derived execution projection table in the Instance store through its
serialized connection; it is excluded from history and Actor recovery.
Append, receipt, changed current-state
records and state-root advance commit together. Recovery validates materialized
current state and its high-water position; it never rebuilds state by replaying
history. Context state retains exact Plugin definition pins as immutable
identity evidence for committed records; the core capabilities are Host code and
have none. Those historical pins do
not retain executable package artifacts: recovery requires exact packages only for
current live bindings and nonterminal execution snapshots. Settled Plugin Message
history remains readable through the definition-independent raw-history path.

Each persisted format carries an explicit revision. Revision 1 is the format
released builds wrote: the SQLite upgrade baseline is 1 and its current revision
is 7, reached by one registered step. Revisions 2 to 6 were never released; a
store at one of them is refused with the instruction to open a copy a released
build left. Exact current shape validation refuses incompatible
sources even at the same revision; a Catalog package whose stored manifest the
running build rejects refuses only that package. The step framework remains for
future upgrades; unsupported revisions are refused without modifying source. A release
ships the format of its exported tree. Incompatible changes after publication require
an explicit decision with a migration.
Layout builders are the only path authority. Only Instance creation and Host
start validation create the Instance root and its fixed directories; while a
Host holds them no writer recreates one, so a removed root stays removed and
the write fails. See
[Startup and configuration](architecture/startup-and-configuration.md),
[Event log and storage](architecture/event-log-and-storage.md) and
[Current state and recovery](architecture/current-state-and-recovery.md).

## Declarations, capabilities and authorization

The lineage resolver starts with the current Instance settings as defaults and
applies Context declarations in root-to-leaf order. The nearest Context
declaration wins for each field; a claim reads the resulting values when it
is taken, and each controlled effect checks them again. Context
origins retain their exact Context/revision. Local settings, Plugin bindings and
disablements, secret references and permissions have typed
representations. Permission decisions retain their own algebra; inheritance is
not a generic dictionary merge. An execution receives an admitted snapshot and
capabilities, not a new configuration layer. See
[Startup and configuration](architecture/startup-and-configuration.md).

Object requirements use READ or READ_WRITE. A sandbox leaving is decided by
the sandbox mode and the approval policy. An account and a counterpart are
authorization objects on the same approval card, not a sixth leaving: an
explicit revocation wins and names its writer, then a positive grant of that
exact object or the requesting Context's current authenticated-setup proof
authorizes it. Absence asks and the original operation waits. The card and
that wait are one admission. A request that has not started, and is not linked
to a card, is not resumed. A later exact requirement replaces the recorded
wait before the provider runs. Distinct operations are not replacements.
Two dispatchers cannot both enter the provider for one operation. A denied or
cancelled missing grant can be reconsidered on that card for later work only;
the stopped attempt stays stopped. Every blocker stays visible. A conflicting
object is shown and is not applied; checking the current rule decides on the
facts it shows then. Authenticated ownership
is the selected enabled profile, the admitted credential mapping, and the
current revisions of this Context. A sandbox mode,
an always-allow entry, and an all-objects grant do not authorize an account.
A grant answered on a card is either once, for one Operation, or for the
workspace. A workspace grant is durable state of the requesting Context,
recorded through its normal records; its row is the only authority and every
decision reads it. It survives Host restarts and ends when the Context closes or when a Context Command
revokes that exact entry. Revoking a workspace grant commits before answering
and enforces the same effect on running code, the idle resident process, open
connections and file watches as revoking an always-allow entry; listing reads
only open Context metadata and grant rows. A child Agent starts with its
parent's workspace grants as they stand at its creation, at every level; a
grant made or revoked later affects only the Context it targets and does not
alter an already-created child's copy. Neither scope depends
on the instructions. Continuing
object rules inherit through lineage. A leaving under on-request records or reuses one
approval and the work waits. A call made by a CodeRun waits inside that
running code while the card is pending; the inference lane stays free, and the
answer resumes the call without replaying it. Never posts one card that does not wait, then
refuses. A changed provider proof, an ambiguous identity, a closed Context,
or a non-delegable role is a structural refusal, not a card. Providers freeze
actual targets before authorization, and native admission records preserve
source evidence rather than granting ownership. See
[Tool execution](architecture/tool-kernel-execution-model.md).

Instance admission owns Plugin artifact bytes and credential material. A Context
owns its bindings and authorized local declarations. Effective Plugin resolution
uses admitted immutable artifacts and explicit lineage; removal waits for all
live Context bindings and nonterminal executions to release the exact package, while
settled history does not retain its bytes. Agent principals cannot write
operator-owned security inputs. Export references never grant access by
themselves. See [Plugin system](architecture/plugin-system.md),
[Secrets and credentials](architecture/secrets-and-credentials.md), and
[Agent-visible tool surfaces](architecture/agent-visible-tool-surfaces.md).

## Agent interaction and execution evidence

### Creation and roles

`workspace.open(instructions, *, folder=None, model=None)` and
`agents.create(instructions)` create an Agent and carry no work. Both run
one `ContextCreateOptions` pipeline that fixes the role and its defaults:

| | Workspace | Child Agent |
| --- | --- | --- |
| Created by | Personal only; a new folder needs the person's approval on a card | A workspace Agent or its children while `subagents_enabled` is true, the default |
| Place | A direct child of Personal, a project the person sees | Inside its workspace's subtree, a worker of that workspace |
| Directory and memory | Its own (an existing folder may be attached), isolated from sibling workspaces | Shared with its workspace |
| Permissions | Configured by the person and Personal: Plugins, secrets and settings of its own | Equal to its parent's; a missing grant is requested on the existing approval card and recorded on that child only |
| Lifetime | Persists until the person archives or deletes it; idleness reclaims only its process | Closes once idle with no open WorkItem; a message, a delegation or `await child.reopen()` reopens it with its namespace and context restored from snapshots |
| Model | May be chosen | Inherits its parent's by default |

Public creation defaults to a workspace. With `spec.layer=child` or
`perdura run --worker`, the Host creates an empty workspace and gives its
child the instructions. `perdura settings
set --subagents-enabled` / `--no-subagents-enabled` and the Dashboard field
`execution.subagents_enabled` state the instance value; a Context declaration
replaces it by nearest-wins resolution. When it is false the catalog and
manuals omit `agents.create`. One catalog availability condition controls
prompt membership and call admission by role and caller scope.

Only Personal has `workspace.open` and `workspace.list` and operates its
workspaces as the person does: pause, resume, close, rename, revise
instructions and, on the person's card, delete. The instance module, each
change on the person's card, is Personal's too. An Agent never closes,
cancels or pauses itself; those controls act on descendants.
workspace.settings, workspace.plugins and workspace.secrets expose
role-filtered management of the caller space. `AgentHandle` has `send`,
`delegate`, `history`, `cancel` and `reopen` (any Agent may reopen an Agent
below its own), plus Personal's management operations; an Agent
reads its own capabilities with `me.capabilities()` and resolves any short
id with `me.get(id)`. Inferences and CodeRuns have no Agent Python, Public HTTP or SDK
creation or control surface.

### Work and settlement

The WorkItem is the only unit of work and settlement. Work arrives two ways:
`item = await agent.delegate(task, done_when=..., returns=..., inputs=...,
parent=...)` sends a message with a delegation identity, and the receiving
ContextActor creates the receiver's WorkItem in the same transaction, recording
the delegation and its anchor; or the Agent records its own work with
`work.create(...)`. The owner writes progress with `item.update(progress=...)`,
declares what it waits for with `item.update(waiting_for=h)`, and settles with
`await item.complete(result=..., files=[...])` or `await item.cancel(result=...,
note=...)` with `"failed"` or `"abandoned"`. When the delegator declared `returns`,
`complete` validates the result and refuses a placeholder in the owner's code,
leaving the item open. The delegator only reads the owner's WorkItem
snapshot; `await item` returns the result or raises with the failure note. A
delegation with `parent=W` hangs the receiver's item under W, forming a tree
across Agents; a parent never completes because its children did, and
cancelling it sends a cancellation request to each open child. Completion with
files records immutable result versions atomically with the phase change;
reopening through `reopen` keeps earlier versions. When an Agent is idle with
no running code, no pending input and no declared wait while its own WorkItems
are open, the Runtime reminds it once, listing them. WorkItem completion
records the Agent's claim that the acceptance conditions are met without
independently verifying them.

### Code and Handles

The model-side `code` tool submits one CodeRun and behaves like a shell tool:
it waits for settlement and returns it as the tool result, and past the wait
window (30 seconds by default, `wait=` adjusts it), or once a message from
someone else arrives, it returns "still running" while the code
continues; `wait=0` returns at once. It also takes `cancel`, and
`title`, `notify` and `progress_reminder`. A settlement returned as a tool
result is claimed and wakes nothing; code that moved to the background wakes
the model by its `notify` when it settles. Code compiles as a module with
top-level `await`: its last expression's value is shown to the model and
settles nothing, and there is no top-level `return`. `raise
NeedsDecision(reason, evidence=...)` settles `needs_decision` and wakes the
Agent's own model once.

Every CodeRun of an Agent is an asyncio task in that Agent's one resident
event loop, compiled against one shared global namespace: a top-level write
is visible to every other CodeRun at once, and switching happens only at
`await`. Submission reports top-level names that overlap with running code.
Objects with an end -- an Operation, a WorkItem, a sent message, a card -- are
awaited with native asyncio, alone or through `gather`, `TaskGroup` and
`asyncio.timeout`. A tool call submits and records its work at once and
returns its Handle. Cancelling a waiter or a timeout only stops waiting;
`await h.cancel()` stops the work, and `await h.state()` reads its snapshot.
Persistent objects -- an Agent, a Channel, a Subscription, a session -- expose
methods instead. A reply is awaited with `await m.response()`.

### Messages and routing

Model text is recorded only in the Agent's own context and is sent to nobody.
Every outbound message is sent from code: `await agent.send(...)`,
`await me.get(id).reply(...)`, a card such as `request_choice(...)`. Endpoint,
Channel and Message identities are distinct; reply edges, sender attribution
and the routing basis are canonical facts, not UI deductions. External
transcripts can be imported as ambient Channel history without waking anyone.

Routing has two layers. Between Agents the Runtime decides deterministically
and records the basis on the receiver's `context.message_received` fact: an
explicit target (the Context the Dashboard selected or the Public API named),
else the reply chain back to a delegation anchor or a card, whose owner
receives it, else Personal. This layer runs no model and no user code; a
follow-up in a delegation thread reaches its workspace without a Personal
inference, and a broken or unauthorized anchor is refused with its reason.
Inside an Agent the ContextActor claims each input atomically for exactly one
consumer, in fixed order: a live coroutine awaiting it, then a Subscription
whose source matches it, then the wake table. If an awaiting coroutine was
lost to a restart the input passes to the next consumer.

| Inbox input | Wakes the model |
| --- | --- |
| A message from a person or another Agent | Yes, after the routing above |
| A CodeRun settlement, `origin=inference` | By default always |
| A CodeRun settlement, `origin=subscription` | By default only on failure, `NeedsDecision` or an unknown outcome |
| Either default above | Overridden by `notify` (`"always"`, `"on_failure"` or `"never"`) on `code` or `events.subscribe` |
| `NeedsDecision` | Once per settlement |
| A long-running reminder | Yes, without failing anything |
| A result consumed by a live `await` | No |
| A delegated result nobody awaits | Wakes the delegator once; the receipt is already shown to the person |
| An instructions change by the creator | Yes |
| Maintenance due | Starts a Maintenance inference |
| An inference ended because its context was full | Goes on with the same work in a new inference after Maintenance |

An inference claims every pending input atomically when it starts; input
arriving during it waits for the next one. A chain of consecutive CodeRun
settlements without progress, counted per submitting inference, stops waking
the model at the no-progress ceiling (five by default). A wake solely for
the loss of a background CodeRun's process continues the submitting
inference's chain. A Subscription pauses
when as many of its firings in a row failed (three for an upgraded scheduled
command), or at once when it is unknown how
one ended; a firing that succeeds resets its count. The person is told the
source, the count and the latest error.

`events.subscribe(source, action=None, *, notify="on_failure", name=None)`
is the one subscription primitive. Sources are timers, files, webhooks and
the Agent's own received messages (`messages(channel=..., sender=...,
reply_to=...)`). An `async def` action runs as a `subscription` CodeRun with
the namespace at that time; `action=None` wakes the model. Personal
subscribes only to its own messages; timer, file and webhook sources belong to
workspaces. Personal's routing rules are message Subscriptions, and its
current state lists the routing since its last inference.

### Context and Maintenance

The prompt has five sections, rendered from their snapshots:

| Section | Holds | Edited by | Applies |
| --- | --- | --- | --- |
| System | Role, execution protocol, tool contracts, permissions | Runtime only | -- |
| Standing context | The instructions (read-only, revised by the creator), then lasting facts, decisions and conventions | The Agent, in Maintenance | When Maintenance publishes |
| Work history | History the Agent wrote | The Agent, in Maintenance | When Maintenance publishes |
| Tail | Raw messages, code and settlements since the last Maintenance, in arrival order | The Agent, at any time | Code reads waiting edits at settlement. The prompt changes at publication |
| Current state | Inbox, WorkItems, running code (id, title, running time, what it awaits, names it writes), the namespace observation, Personal's Workspace directory (each Workspace's name, the one title the prompt shows; status; delegations with their progress) | The Agent, at any time | Next inference |

`me.context` exposes `standing`, `history`, `tail` and `state` as plain
lists of `{"id", "kind", "text", "sources"}` entries, a per-CodeRun copy that
the Runtime diffs by id at settlement. Required items (instructions, open
own WorkItems, running code, unanswered cards and questions, pending
`NeedsDecision`) are restored if removed; standing and history edits outside
Maintenance do not apply; a later edit of an id another CodeRun changed from
the same version does not apply. Edits change the snapshot, never raw
records, which `me.history(refs=...)` reads back. The Runtime writes no
summary into these sections. Retained Step transcripts and their earlier
compression records remain queryable as historical evidence; they do not
invoke a writer or an execution path.

Maintenance is a maintenance-mode inference on the inference lane. It receives
a frozen revision, the first page and the list of entries whose sources
changed; its code runs at once beside other code, reads further pages and
edits standing, history and tail, which are staged and published atomically
when the inference ends, or discarded if it fails. It runs when the Agent is idle
with a tail of at least `maintenance_idle_min_tail_chars` characters, under
context budget pressure (it must run over budget), when sources change, and on
`await me.maintain(reason)`. If the
context still exceeds the budget afterwards, rendering omits the oldest tail
entries, names their ids and requests Maintenance again. Memory means only the
LLM Wiki documents, outside these sections.

An Operation that reads a file or a page records the version it read, and
entries and WorkItem results keep the versions they rest on. An effect or
`item.complete` with `based_on=[...]` commits only while those versions are
current; otherwise it raises `StaleSource` and does nothing
([source versions](architecture/tool-kernel-execution-model.md#source-versions)).

### Execution evidence

A CodeRun settles `succeeded`, `failed`, `cancelled`, `interrupted` or
`needs_decision` in one settlement fact holding the value summary, output
tails, the traceback on failure and its Operations with their outcomes. An
external operation's own timeout raises `TimeoutError` in Agent code. A
CodeRun has no absolute deadline: without progress it produces a long-running
reminder, from 10 minutes and doubling. Cancellation raises `CancelledError`
in its own tasks. Only a resource breach kills the process; its running
CodeRuns settle `interrupted` with the line each stopped at, what it awaited
and the committed and unknown Operations, and the namespace returns to its
latest commit, made at every settlement and before an idle process is
reclaimed. Restart settles running CodeRuns the same
way and never runs historical Python. Filesystem mutation capture and
grounded-write checks retain their declared Python interception boundary and
do not cover subprocess or C-extension writes. External effects use canonical
Operation identity and receipts; an unknown outcome is not silently retried as
a new effect.

## HTTP, UI and live observation

| Plane | Prefix | Authority |
| --- | --- | --- |
| Public | `/api/v1` | Programming protocol and generated Remote SDK |
| Dashboard | `/ui-api/v1` | Generated GUI client |
| Ingress | `/ingress/v1` | Authenticated provider callbacks |
| Bridge | `/bridge/v1` | Capability-bound Plugin ports and assets |
| Host | `/dashboard/*`, `/health` | Packaged assets and process liveness |

A DTO, router and generated client belongs to exactly one plane. Public and
Dashboard requests authenticate through the same resident Instance credential
authority on loopback and Serve alike. Public requires Bearer; Dashboard also
accepts its persistent browser session cookie, bound to the current token.
Host routing and origin admission confer no identity;
Ingress and Bridge retain their provider and capability credentials. The
same-origin and packaged-native-origin rules remain enforced at their owning
boundary. Token possession grants no dangerous sandbox capability.

The Public API has three steps: create a Context with `instructions`,
delegate work to it (`task`, `returns`, `inputs`, answered with a WorkItem id)
and read that WorkItem's result, which can be awaited. The backend also
exposes Context-owned reads and writes, messages, canonical request responses
and explicit Plugin application ownership. Only the Dashboard exposes
Inference and CodeRun evidence.
An embedded application is bound to an authorized Context; its assets or visual
location do not grant authority. Workspace Apps use trusted page kinds or bounded
page files in an opaque frame. Both use the same declared command ports and
workspace shell boundary. The frontend renders backend projections and
keeps navigation/preferences separate from canonical domain state. Generated
contracts are produced from the backend schema authority, never edited to hide
an integration mismatch.

The personal product shell presents Context work independently of Instance
administration and execution evidence, and its concepts are WorkItems: a
delegation card under the original message is the receiver's WorkItem, with
its progress and `waiting_for`; receipts and workspace results are the result
versions its completion records; Home's pending list holds WorkItems waiting
on the person and unanswered cards; the workspace header shows its
instructions; the subtask tree is the delegations linked by `parent`. Home
groups current state and pending decisions by workspace. Receipts reads Work
items by recorded dates across workspaces, and a workspace's Overview reads
its own Work items. Dated reads sum the tokens, cost and time that the rows of
each Inference turn and CodeRun state. Channel read positions
track unread messages, and viewed result and receipt versions track unread
deliveries. Activity exposes paged records and Inference, CodeRun and Operation references.
Search groups workspaces, Work items, the person's conversations with an
Agent and files, newest first, from the rows of each Context; it
reads no history. A workspace it cannot read is listed with what is known:
still being created, or the owner that cannot serve and its typed cause.
Personal's conversation keeps each delegation to a workspace that cannot be
read, from Personal's own record, with that cause.
Event subscriptions show their continuation conditions, optional names and
next timer firing time.
Context events use the shared `eventsQueries.ts` readers and `EventFireRow` for committed firings;
navigation carries the recorded event, Context and CodeRun identities.
A delivered file's result belongs to its delivering Context and canonical
actual path. WorkItem completion records result versions, which Overview and
Receipts link from the owning Work item. Messages carry immutable Resource
attachments. A delivery announcement attaches the Resources of its exact
completed versions.

WorkItem dialogs show plan conditions, prerequisites, results and the CodeRuns that worked on the item. Canonical code, tool attribution and cited Message evidence remain in CodeRun detail. See
[Work review](architecture/context-work-review.md) for rendered ownership.

Log-advance notifications and invalidation streams are disposable live hints.
Clients read canonical projections with their recorded cursors and identities.
Neither an open stream nor a browser cache owns recovery or proves an execution ended.
Dashboard source and packaged assets follow the checkout-bound build authority;
a copied bundle cannot stand in for genuine frontend/backend acceptance.

## Responsibility index

Start with this map, follow the page owning the affected boundary, then trace
its production and test implementations.

| Responsibility | Detailed authority |
| --- | --- |
| Startup and Instance configuration | [Startup and configuration](architecture/startup-and-configuration.md) |
| Actor ownership, quarantine and residency | [Runtime model](architecture/runtime-model.md) |
| Concurrent initialization, resource ownership and stability evidence | [Concurrency and stability](architecture/concurrency-and-stability.md) |
| Storage transactions and generation admission | [Event log and storage](architecture/event-log-and-storage.md) |
| Restart and current-state recovery | [Current state and recovery](architecture/current-state-and-recovery.md) |
| Scheduling, wakes, the Inbox claim and settlement | [Context execution](architecture/context-execution-model.md) |
| Resident process, CodeRuns, effects and namespace commits | [Code-act execution](architecture/code-act-execution.md) |
| Syscall admission and tool dispatch | [Tool execution](architecture/tool-kernel-execution-model.md) |
| Context sections, rendering and Maintenance | [Context lifecycle and data plane](architecture/context-lifecycle-and-data-plane.md) |
| Inbox inputs and the wake table | [Fact-to-mailbox pipeline](architecture/fact-to-mailbox-notice-pipeline.md) |
| Agent tools and provider backing | [Tool surfaces](architecture/agent-visible-tool-surfaces.md), [Backing contracts](architecture/tool-runtime-backing-contract.md) |
| Plugin admission, bindings and removal | [Plugin system](architecture/plugin-system.md) |
| Provider/gateway onboarding and reconnection | [Communication topology](architecture/communication-topology.md) |
| Channel delivery and replies | [Messaging and delivery](architecture/messaging-and-delivery.md) |
| Model capabilities and inference | [Provider capability](architecture/provider-capability-and-inference.md) |
| Events and schedules | [Event system](architecture/event-system.md) |
| Files and workspaces | [Files and workspaces](architecture/files-and-workspaces.md) |
| Public, Dashboard, Ingress, Bridge and Host | [HTTP planes](architecture/http-planes.md) |
| Dashboard source and served assets | [Dashboard build and delivery](architecture/dashboard-build-and-delivery.md) |
| Dashboard navigation and browser-local state | [Dashboard state model](architecture/dashboard-state-model.md) |
| Work review and execution evidence | [Context work review](architecture/context-work-review.md) |
| Credentials | [Secrets and credentials](architecture/secrets-and-credentials.md) |
| Diagnostics, telemetry and health | [Diagnostics, telemetry and health](architecture/diagnostics-telemetry-and-health.md) |
| Retention, archive and restore | [Archive, retention and restore](architecture/archive-retention-and-restore.md) |
| Installation, release and rollback | [Installation, release, upgrade and rollback](architecture/installation-release-upgrade-and-rollback.md) |
| Test selection and validation | [Validation](architecture/validation-and-receipts.md) |
| Public contributions and integration | [Contribution workflow](architecture/delivery-protocol.md) |

## Repository and contribution authorities

`packages/perdura-abi` owns boundary contracts, `packages/perdura` owns the
runtime, and application packages compose clients and entrypoints. Dependency
direction is declared by the exact direct-import contracts in `pyproject.toml`
and enforced by `lint-imports` in the shared static gate:

| Namespace | Permitted direct Perdura dependencies |
| --- | --- |
| `primitive` | None |
| `abi` | `primitive` |
| `contracts` | `primitive`, `abi` |
| `kernel` | `primitive`, `abi` |
| `app` | `primitive`, `abi`, `contracts`, `kernel` |
| `infra` | `primitive`, `abi`, `contracts`, `kernel`, `app` |
| `plugins` | `primitive`, `abi` |
| `sdk` | None; generated wire contracts are independent of runtime imports |
| `api.http` | `primitive`, `abi`, `contracts`, `app` |
| `cli` | `primitive`, `abi`, `contracts`, `app`, `sdk` |
| `bootstrap` | `primitive`, `abi`, `kernel`, `app`, `api.http`, `infra`, `plugins` |
| `cli.composition` and `__main__` | All listed owners except `api.http` |

Infrastructure implements application-owned ports and consumes their boundary
values, so `infra` may import `app`; `app` cannot import `infra`. The outer
bootstrap and CLI composition roots construct services and bind adapters.
Infrastructure does not construct application use-case authorities. The
`cli` row names the non-composition CLI modules enumerated by the contracts;
the composition row has its own wider boundary. Indirect imports are allowed
through the declared direct edges. The table describes those contracts and
does not introduce a second dependency checker.

There is one Host, storage implementation, test execution and delivery
authority.

- [Decision constraints](architecture/decision-constraints.md): durable don'ts
  and the rule that reopens one.
- [Contribution workflow](architecture/delivery-protocol.md): fork pull
  requests against `main`, focused validation and maintainer review.
- [Decisions](decisions/README.md): decision records, where present, and
  discovery of the log.
- [Agent entry](../AGENTS.md): what an Agent reads before changing the
  repository, and the `docs/development/` page for each kind of change.
- `tools/perdura_development/config/test-gates.toml`: test sections and the
  declared validation script authorities.
- `Justfile`: targeted validation and static-check recipes.
- `mise.toml`: contributor and CI toolchain.

Passing a component test or writing an architecture page is not evidence of
completed integration. Hosted CI validates the complete proposed tree.
