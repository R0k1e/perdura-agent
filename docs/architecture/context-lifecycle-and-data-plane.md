# Context lifecycle and data plane

Agent context is a stored snapshot, not a replay. It is five ordered lists,
one per section; a new fact is appended to the tail list in the transaction
that commits it, and an Agent's edits are written back when the CodeRun that
made them settles. An entry that shows a Message as it was posted, or code as it
was submitted, is stored as the id of that object and the length of its text,
which it gets from the object's row; an entry the Agent rewrote holds its own
text. How full the tail is, and so whether idle Maintenance is due, is asked
without reading a Message or code, and a settlement reads the text of only the
entries its code rewrote. Rendering reads only that snapshot and the current state of
the Context's objects; it never scans or replays raw records. Raw records --
every Message, CodeRun, Operation and WorkItem -- stay complete and indexed,
and `me.history(refs=...)` reads them back, cursor-paged and never silently
truncated. An Agent edits the snapshot, never the records.

Agent-visible knowledge has two lifetimes:

1. In context: the five sections below, as the Agent and the Runtime keep them.
2. On demand: `me.history(...)` for any raw record, including entries the Agent
   pruned or folded, `wiki.search` for memory, and `man()` for a contract.

## Instructions and work

A Context has instructions and no goal. The instructions say who the Agent is
and what it is responsible for. The creator -- the person, Personal or a parent
Agent -- writes and revises them; the Agent cannot edit them, and they never
settle. A revision is an Inbox input that wakes the Agent. Creation makes an
Agent and carries no work, arguments or return shape:
`workspace.open(instructions, folder=..., model=...)` and
`agents.create(instructions)`. Work comes from two places only: another Agent
delegates it (`item = await agent.delegate(task, done_when=..., returns=...,
inputs=..., parent=...)`), or the Agent records its own with `work.create`.
The WorkItem is the only settlement unit: `await item.complete(result=...,
files=[...])`, or `await item.cancel(result="failed", note=...)` when it
cannot be done and `cancel(result="abandoned")` when it is no longer needed.
When the delegator declared `returns`, completion validates the result against
it and judges nothing else about its content; a refused completion raises in
the owner's code and leaves the item in progress. A CodeRun's last expression value is shown to
the model and settles nothing.

The Personal Context's instructions state its entry-point role: small bounded
requests are handled directly; distinct work needing continuing state, future
actions or independent project coordination opens a workspace. Personal alone
has `workspace.open` and `workspace.list`. Workspace Agents and their children
use `agents.create` while `subagents_enabled` is true; children share the
caller's workspace directory and memory and start with an empty namespace and
their own context. Agents hold Handles, or ids they pass to `me.get(id)`,
rather than selecting identities.

One availability condition on each callable governs catalog membership and
call admission. `subagents_enabled` additionally omits the `agents.create`
entrance and its creation teaching from the catalog, manuals and capabilities
block when false; AgentHandle management stays. Personal has no
`agents.create`, browser automation or persistent shell sessions, and its
`events.subscribe` accepts only messages it receives: timer, file and webhook
subscriptions belong to workspaces and their children, and Personal opens a
workspace for anything to keep doing beyond the current exchange, including
reminders, recurring briefs and watches. It retains web search/read, Python,
own files, memory and messages. Workspace and child Agents have no
`workspace.open` or `workspace.list`.

`await handle.state()` reads the target's current snapshot and waits for
nothing. An AgentHandle's state includes its instructions, status, open
WorkItems, active subscriptions with next fire, and the newest result version
across its WorkItems. It also states `availability`; an unavailable Agent
adds `unavailable_cause`, `unavailable_failure` and `unavailable_reason`, the
sentence a call through the Handle is refused with. A WorkItem Handle states its phase, progress, what it
declared it waits for, and its latest result with version, title, files and
completion time.

A subscription belongs to its Context; its action runs as a CodeRun with
`origin=subscription` under the workspace's current authority
([Event system](event-system.md)). Ending a Context ends its active
subscriptions and their resource leases.

Settings, Plugin management and secret bindings are grouped in the workspace
module and implicitly target the caller space. A result is recorded only by a
WorkItem completion, and each version belongs to one existing item. Personal
and workspace Agents may configure execution settings, enable/configure/disable
Plugins and list/store secrets. Children read settings and list/use opaque
secret references. Existing operator security-field restrictions and resource
authorization remain in force.

## Message presentation

An exact Message name with a registered visibility becomes a Context input when
it commits; a name without one stays internal. The context tail states each
input the Agent reads, and the prompt renders that tail from the Context
snapshot.

The visible `meta.message_id` is the canonical Message identity and visible
`data` is one object. There is no grouping stage, plural source identity, or
indexed payload representation. [Message-to-Inbox
pipeline](fact-to-mailbox-notice-pipeline.md) owns the stages and the claim.

Automatic memory recall attaches hits once, when an entry joins the tail.
`MemoryRuntimes` authorizes the Context's own store, its workspace root's store
and explicitly authorized target Context stores. Personal and sibling-workspace
memory require source grants. `recall_visible_messages_memory` ranks those
runtimes together under the configured `MemoryRecallPolicy`, retaining each
hit's owner, path, excerpt, score and status markers. The policy is supplied by
composition, not a kernel constant. Recall is per message, separate from the
Memory Index. Memory means the LLM Wiki documents only and is not one of the
five sections.

## Provider conversation

The Agent Provider conversation is the closed `AgentProviderMessage` contract.
It contains only `system`, `user`, and `assistant` role/content pairs, plus the
native `code` calls and their results within the current inference. `content`
is plain text for a message that carries no media; when it does, `content` is
an ordered tuple of content blocks in entry order, with a leading text block
before the first media reference so prompt-cache extraction still reads the
preceding prefix. There is no Prompt entry kind, semantic kind, control scope,
or synthetic tool row.

## Five sections

| Section | Content | Edited by | Takes effect | Cache |
| --- | --- | --- | --- | --- |
| T1 system | Execution protocol and tool contracts; then role, `me`, and permissions | The Runtime only | -- | Boundary 1 |
| T2 standing | First the Context's instructions (read-only, revised by the creator); then lasting facts, decisions and conventions | The Agent, in Maintenance | When Maintenance publishes | Boundary 2 |
| T3 history | Work history the Agent wrote | The Agent, in Maintenance | When Maintenance publishes | Boundary 3 |
| Tail | Raw messages, code and settlements since the last Maintenance, in arrival order | The Agent, any time: prune, fold, replace | The next inference | Volatile |
| Current state | Inbox, WorkItems, running code, variable observation, and Personal's Workspace directory | The Agent, any time: hide or rewrite entries | The next inference | Volatile |

The declared `AGENTS.md` entries and the active Skills stand at the head of T2.
They are read from their files at each inference and are not entries of
`me.context`.

Every section but T1 is the Agent's to edit. The Runtime writes no summary of
its own. Historical Step code, outcomes and earlier compressed history are
carried into the Context snapshot before its first native inference; the
retained records remain readable without executing Step code or a Compression
Step.
Pruning the tail is how an Agent drops context it no longer needs, such as
folding a 2,000-line download log into one conclusion after reading it; the
pruned entries stay in the raw records.

A hidden or rewritten entry of the current state stays so until its fact
changes. Its digest is of the text without a time zone, so a new time zone
changes only the times that are shown.

The current state section carries, besides the Inbox and the Agent's open
WorkItems: the running code, one row per CodeRun with its id, the `title` the
model gave it, how long it has run, what it is waiting on (an Operation, a
message or a WorkItem) and the top-level names it writes; the variable
observation below; the Memory Index; and, for Personal, the Workspace directory, one row per
workspace with its name, instructions, status (idle, inferring, running code,
waiting for the user, paused) and its open delegations, each with the phase
and latest progress line of its WorkItem. A row is read from that Workspace's
own current state when the prompt is rendered or code reads `me.context`, and
nothing keeps a copy; hiding a row lasts until the row changes. When several
statuses hold, the order is paused, waiting for the user, running code,
inferring. Personal's state also lists the routes taken since its last
inference, counted by target. Every rendered state line is current state; a
standing rule about how to read it is stated once, in T1.

### `me.context`

`me.context` holds four plain Python lists, `standing`, `history`, `tail` and
`state`, each of entries `{"id", "kind", "text", "sources"}` whose ids match
the prompt. The Agent edits them with any Python. Each read of `me.context`
returns the reading CodeRun's own copy, keyed by its contextvar, and records
the snapshot version it was read at; concurrent CodeRuns never see each
other's unfinished edits through it. When the CodeRun settles, the Runtime
compares the lists with that version by id:

- an id that disappeared is a deletion;
- an entry whose text changed is an edit;
- an entry without an id is new, and the Runtime assigns its id;
- list order is the new order.

Only what changed travels to the Host: an unchanged entry is sent as its id.
The edit is committed as its own fact just before the settlement, against the
snapshot the code read, so the settlement's own tail entry and namespace
change follow it. Entries appended to a list after the read keep their place
at its end. Current state lists live facts, so a new state entry is refused
with a note to write it into the tail.
The comparison also enforces three guarantees. A deleted entry that must stay
visible -- the instructions, the Agent's own open WorkItems, running code,
unanswered cards and questions, a pending `NeedsDecision` -- is restored and
the settlement says so; the same protection rule decides which entries a full
section keeps. Edits to `standing` or `history` outside Maintenance do not take
effect, and the settlement says why and points to `await me.maintain(reason)`.
Two CodeRuns that edited the same id from the same version: the later
settlement's edit does not take effect and it is told; edits to different ids
both apply. A state entry the Agent removed stays hidden until its fact
changes, then reappears. A new or edited entry over an entry limit (more than
64 sources, or text over 200,000 characters) does not take effect and the
settlement says which limit it broke; the code's other edits still apply and
the CodeRun settles as its code ended.

### Execution protocol

T1 states, once, how code runs. Each submitted piece of code is a task on the
Agent's resident event loop and may use top-level `await`. The `code` tool
waits for it and returns its settlement -- value, output, traceback and
Operations -- and past its wait window the code continues in the background
and its end is reported later. Text the model writes is visible only to itself;
to speak to anyone, code sends a message. Several pieces of code may run at
once and share one namespace, switching only at `await`; code that updates a
shared name across an `await` builds the value in a local and assigns it once.
CPU-bound or blocking synchronous calls go through `await
asyncio.to_thread(...)`. Code has no top-level `return`: the value of a final
expression is shown to the model, work is delivered with `item.complete(...)`,
and `raise NeedsDecision(...)` asks for the model's judgment.

### Variable observation

After each CodeRun settles, the resident process produces the variable
observation, the default content of the current state's namespace rows: each
top-level name with its type, a short value, the CodeRun (id and title) that
last wrote it, when, and whether running code is writing it now; each function
with its signature, docstring and defining CodeRun. A value rests on what that
CodeRun read, so the `r_` id in its row is the reference to cite for it. It is part of the namespace snapshot and
renders without any per-turn source.

### Settings

The admitted configuration includes the effective user timezone resolved from
Instance defaults and Context declarations. No reply language is stated: an
Agent answers in the person's language. There is no CodeRun compute budget to
disclose. `workspace.settings.read()` surfaces `sandbox` as readable and not
patchable, and `ExecutionContextSettingsPatch` carries `progress_reminder` and
`operation_timeout`, the Agent's defaults for the long-running reminder and an
external operation's timeout, inherited by nearest-wins resolution. The
Runtime sets a floor on each and no ceiling.

## Rendering and cache boundaries

One renderer produces the prompt from the five sections in order -- T1, T2,
T3, tail, current state -- followed by the current inference's own `code`
calls and their results. The element renderers stay as they are: namespace and
variable rows, data-plane sections, state forms, media, tool contracts and
definition changes, and cache boundaries. The system section contains one
bounded Capabilities catalog: every effective callable module, Handle type and
top-level primitive, with no state marker; a name it lists is callable now. It
names no Skill and no MCP server. The catalog carries no callable signatures,
Skill bodies, MCP methods, or discovery recipes; `man(target)` remains the
detail boundary.

Prompt-cache identity is a Kernel projection, not a provider heuristic. The
boundaries fall at the ends of T1, T2 and T3. `derive_prompt_cache_key`
(`perdura-abi/plugin/provider.py`), the sole Provider-cache-key authority,
derives the opaque routing key from the T1 fingerprint and the API model alone.
T2 and T3 change only when Maintenance publishes, so editing the tail or the
current state never invalidates a cached prefix. Each boundary carries its own
message index, character offset and fingerprint. `PromptCacheDirective`
carries them, and `apply_anthropic_prompt_cache_directive`
(`perdura-abi/plugin/provider.py`) is the one realization an Anthropic Messages
route asks for: it takes the caller's declared `realize` set, holds no
provider-name branch, marks exactly the boundaries the directive carries as
`cache_control`, verifies each fingerprint against the exact messages and never
moves a boundary to fit. It can also mark the last block before the latest
assistant message; that marker is positional, not a Kernel boundary, and is
placed last into the budget the boundaries leave. The Claude Code route sends
boundaries only once its own live cache proof is recorded. Dashboard character
geometry draws the boundaries from the same projection; it never infers one
from token ratios. The Codex subscription adapter may realize the first
boundary as two consecutive user input messages at transport time; their
concatenated text is byte-identical to the recorded message and the
segmentation is not persisted.

The host declares the Memory Index through the configured Context memory
provider. Own, workspace-root and explicitly authorized shared Context stores
retain their owner identity; there is no implicit grant to every ancestor's
memory. Each index is the text of that store's root `index.md` as the file is,
followed by what the indexes miss: an unlinked document or subdirectory, a
directory that holds documents and no `index.md`, a dead index link, and an
unreadable markdown file with its reason. A long index is shown by the
long-text display rule; there is no budget, ranking, or tag block. A recalled
hit is rendered `scope=<word> path=<name>`.

## Records

Each inference records its claimed Inbox inputs and one prompt revision: the
references to the section snapshots it rendered, the effective
`TimezonePolicy`, and the model completion, rather than a whole copy of the
prompt. Dashboard, diagnostics and search read that revision through the same
renderer without reconstructing current state; an inference without one
reports typed unavailability. Provider completion and execution are
independent facts: a succeeded inference records one complete
`ModelCompletion` even if a submitted CodeRun later fails, and each CodeRun
records its own settlement.

Ambient Channel history is not context. An externally imported transcript
stays in the canonical communication log and enters no section, variable,
memory concept, or reply chain. An Agent can inspect it only through the bound
Channel capability; `messages(limit, cursor)` delegates to the same
cursor-paged Channel query used by Public and Dashboard projections.

## Budget and Maintenance

The context budget is crossed when `max(measured_input_tokens,
estimated_input_tokens)` crosses its own factor of the model's
`context_window` (`context_budget_measured_factor` and
`context_budget_estimated_factor`, declared in
`kernel/instance/settings_models.py`). A crossing and a provider
`CONTEXT_OVERFLOW` rejection enter one remedy, Maintenance; there is no other
overflow path. What the Agent keeps is its decision: the Runtime holds no
ratio, target size or predicted-relief gate.

Maintenance is an inference in maintenance mode. When it is triggered, the
next inference of the Context runs in that mode. The Runtime freezes a context
revision and a boundary for every source, and the prompt carries that frozen
revision, the first page of content, and the entries whose sources changed
since they were written. The model submits code that runs at once in the
resident process, beside any other running code, reads further pages of the
same revision, and edits `me.context.standing`, `history` and `tail`; each result
returns within the inference, so the model reads and edits in turn. Those
edits are staged on the revision and published together, atomically, when
Maintenance succeeds: the staged standing context and history replace the
live ones, and the tail keeps the staged form of each frozen entry still
present, every entry Maintenance added and every entry appended after the
freeze. A failed or interrupted Maintenance discards them all, keeps the
previous revision and returns its requests. A Host that was killed discards
them when it next starts that Context, before any inference. A returned
request waits for idle instead of starting Maintenance again by itself; a
budget request is dropped, and the next inference still over budget makes a
new one.
Editing locates entries by id, so entries on pages not read are kept; the
Runtime assigns ids to new entries. Messages arriving after the frozen boundary
stay in the tail. Maintenance occupies the inference lane: inputs arriving
meanwhile wait for the next inference, and running code is not affected.

Usually the Agent writes the tail into T3, moves lasting conclusions into T2
and clears the tail entries it absorbed; how much it writes is its own choice.
Maintenance is triggered by idleness when the tail holds at least
`maintenance_idle_min_tail_chars` characters, by budget pressure -- where it is
the only remedy and must be able to run over budget --, by a source change, and
by the Agent's own `await me.maintain(reason)`. If the
context is still over budget after Maintenance, the Runtime writes no summary:
rendering omits the oldest tail entries, states how many it omitted and their
ids (a long run by its first and last), and requests Maintenance again. Every omitted entry stays readable through
`me.history`.

Entries also leave the context by a Maintenance or an edit, and some CodeRuns
never had one. After the tail the prompt therefore counts the messages and
CodeRuns that no entry it shows names as a source, for whatever reason, and
names the calls that read them: `me.history` page by page or by id, and the
search of the Agent's own Handle for messages, code and results.

What stands beside the tail must not take the room of the message to answer,
nor of the Maintenance that repairs it. The current state takes at most half
of the budget. The standing context and history do too, but only once they do
not fit whole, and such a render requests Maintenance as well. Over its room,
an entry longer than one common size keeps its start and its end; that size is
halved until all fit, so one more entry rarely changes the others. What does
not fit even then is counted by kind, after what waits for the Agent and the
newest entries. The message to answer is always shown, shortened if it is
longer than the room. The lists of `me.context` hold every entry whole.

T2 and T3 entries record their `sources` as the ids of the records they came
from, and the Runtime stores beside them the version of each file, page and
instructions revision those records rest on. Rewriting an entry keeps both the
link and the version: the version advances only when a CodeRun of the same
inference read the source again, and dropping a link takes a new entry. When
Maintenance starts, the Runtime compares each stored version with the source
and its input lists every changed one with the version read, the current one,
the record that read it and the entries resting on it. An unchanged source adds
nothing, and files and pages are compared only then and at an effect that
declares them: no watcher runs for them.
[Operations and their sources](tool-kernel-execution-model.md#source-versions)
owns the versions and the comparison. When a WorkItem one of them cites is updated, completed or cancelled,
the Runtime requests Maintenance and names the citing entries; Maintenance
input lists them, and the Agent rewrites them from the source rather than
patching a copy. Requests are recorded as `context.maintenance_requested` facts. The
Agent's own request and budget pressure start Maintenance as soon as no Inference is
queued or active, over budget or not; an over-budget render requests it once
per published revision, and again after a Maintenance that failed. A source-change request waits for the
Context to go idle and is listed among the reasons then.

## Recovery and Work

Restart reads the snapshots: the five sections, each object's current state
and the latest namespace commit. It replays no history and runs no historical
code. Prompt revisions are never recovery inputs. Namespace recovery
reconciles each Handle by its id against its canonical owner; a value that
could not be restored is listed as missing in current state without discarding
ordinary values or independently valid Handles.

CodeRun durability and Work progress are separate. A settlement, a context
edit and a namespace commit create no second progress ledger. Work lifecycle
Messages, especially `work.completed`, reduce the canonical WorkState, the
Context's sole semantic plan, and the WorkItem snapshot is what every reader
reads.
