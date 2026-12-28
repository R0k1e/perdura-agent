# Context lifecycle and data plane

Agent context is a stored snapshot, not a replay. It is five ordered lists,
one per section; a new fact is appended to the tail list in the transaction
that commits it, and a CodeRun stages its tail edits for publication when it settles. An entry that shows a Message as it was posted, or code as it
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

Automatic memory recall searches each claimed text message independently. A conversation anchor carried by a settlement is not a new query.
`MemoryRuntimes` authorizes the Context's own store, its workspace root's store
and explicitly authorized target Context stores. Personal and sibling-workspace
memory require source grants. `recall_text_memory` ranks those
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
| T1 system | Protocol, capabilities, role, me and permissions | Runtime | First request and publication. A new program version refreshes the system message | Routing |
| T2 standing | Instructions, active Skills, lasting facts and decisions | Agent in Maintenance | Publication | Extended |
| T3 history | Work history | Agent in Maintenance | Publication | Prefix |
| Tail | State snapshot, messages, code, settlements and updates in commit order | Agent | Publication | End of last block |
| Input | Time, waiting messages, routing notices and the current task | Runtime | Each inference | Volatile |

The first request freezes the beginning. Each later inference compares the
current entries with those last told. A new or changed entry joins the tail
in full. A withdrawal names the entry. Instruction files are named by
source, Skills by name and MCP servers by connection id. A capability entry
is one outermost block of the catalog: a primitive, or a module with its
submodules, calls and Handle types. An update of it states the whole block.
Each permission and grant has its own entry. A section with one body
contributes one entry. Publication incorporates the current facts and
retires their updates. A Skill change delivered with a code result enters
the tail when that request is recorded. The next inference carries that
entry in its prefix. The raw records remain readable through `me.history`.

The first request and the first after either end of Maintenance start the
tail with the current state. Each later inference compares rows by id and
sends all changes in one tail update. The latest row wins. A withdrawal
removes the row. An unchanged state adds nothing. At either end the new
snapshot replaces these updates. A failure keeps the frozen beginning
and its updates. A Maintenance page uses that beginning unless it needs
a shorter one to fit.

A hidden or rewritten entry of the current state stays so until its fact
changes. Its digest is of the text without a time zone, so a new time zone
changes only the times that are shown.

The current state includes open WorkItems, outstanding decisions, lost
work, cards, subscriptions, variables, functions and Handles. Running code
has one row per CodeRun with its id, title, start time and the top-level
names it writes. Elapsed time alone never changes a row. Personal sees
the Workspace directory, one row per
workspace with its name, instructions, status (idle, inferring, running code,
waiting for the user, paused) and its open delegations, each with the phase
and latest progress line of its WorkItem. A row is read from that Workspace's
own current state when the prompt is rendered or code reads `me.context`, and
hiding a row lasts until the row changes. When several
statuses hold, the order is paused, waiting for the user, running code,
inferring. Personal's state also lists the routes taken since its last
inference, counted by target. The last message carries those notices,
the Inbox, the initial Workspace listing when present, the time and input.
These describe this request alone. Code reads the live state through
`me.context.state`.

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
Tail edits outside Maintenance wait for publication. Code reads the waiting
tail, including later arrivals, while the prompt keeps its sent prefix.
The settlement names what this edit removed, rewrote and added by id and
states when waiting edits take effect. A deleted entry that must stay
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
T3, tail, input -- followed by the current inference's own `code`
calls and their results. The element renderers stay as they are: namespace and
variable rows, data-plane sections, state forms, media, tool contracts and
definition changes, and cache boundaries. The system section contains one
bounded Capabilities catalog: every effective callable module, Handle type and
top-level primitive, with no state marker; a name it lists is callable now. It
names no Skill and no MCP server. The catalog carries no callable signatures,
Skill bodies, MCP methods, or discovery recipes; `man(target)` remains the
detail boundary.

Prompt-cache identity is a Kernel projection, not a provider heuristic. The
boundaries fall at the ends of T1, T2 and the tail. `derive_prompt_cache_key`
(`perdura-abi/plugin/provider.py`), the sole Provider-cache-key authority,
derives the opaque routing key from the T1 fingerprint and the API model alone.
Each request seals one block of new tail entries. Later arrivals start
another block, including late results of earlier code. The last user
message holds waiting messages, time and input. Within an inference the model
turns follow it and the next inference sees their entries in the tail. Each boundary carries its own
message index, character offset and fingerprint. `PromptCacheDirective`
carries them, and `apply_anthropic_prompt_cache_directive`
(`perdura-abi/plugin/provider.py`) is the one realization an Anthropic Messages
route asks for: it takes the caller's declared `realize` set, holds no
provider-name branch, marks exactly the boundaries the directive carries as
`cache_control`, verifies each fingerprint against the exact messages and never
moves a boundary to fit. It can also mark the last block before the latest
assistant message; that marker is positional, not a Kernel boundary, and is
placed last into the budget the boundaries leave. LiteLLM on Anthropic marks routing, the end of the tail and the block before the latest assistant. The Claude Code route sends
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

The context budget is the smaller of the model window less the answer limit
and the budget set by the model's
`context_window` (`context_budget_measured_factor` and
`context_budget_estimated_factor`, declared in
`kernel/instance/settings_models.py`). Before a measurement the Runtime
uses three characters per token and the estimated factor. For each Context
and model, the first answered request with a positive input token count
sets the ratio of request characters to input tokens. Each image contributes
4,800 characters to the request size and the measurement. Each later measurement
contributes 30 percent of the updated ratio. The measured factor applies
from the first measurement. A smaller allowance takes effect on the next
request. An increase waits until Maintenance ends and the tail is chosen anew.
A crossing and a provider
`CONTEXT_OVERFLOW` rejection use Maintenance. A message named by the input still travels with the work after retirement.
An inline result that crosses the mark ends the inference before the next request. More than `observation_window_ceiling` model steps
(default 40) triggers the same path. A step is one model answer, with or without code. Inputs, code and late
results add no steps. Work continues after Maintenance, including when the
crossing occurs inside an inference.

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
live ones. The tail keeps the suffix beginning at the first entry of
the newest `observation_window` steps (default 10), entries added in
Maintenance and arrivals after the freeze. Each step starts immediately
after the previous answer. Messages and results arriving between answers
belong to the later step. Only entries shown on the Maintenance page can leave.
An oversized first entry shows its start, id and the call to read it whole.
Entries beyond the page stay for a later Maintenance, even after a bulk
deletion. After a partial page the next request names the folded records
within the available room. The suffix takes at most half the budget, keeping at least one
step for a positive window. A message whose work continues after Maintenance
takes its room with the input, outside the allowance for retained steps.
Publication limits notes to the space left within three quarters of
the budget after the frozen beginning and retained tail. When a retained
step would consume that space, notes can use up to a quarter of the budget
within the room left by the fixed prefix. The input
states the number of departing entries and retained steps and the room in
characters for standing context and history. The allowance also fits the
space left by this page for the code and settlement of the edit. The page
uses the frozen beginning, shortening instructions and notes when needed. A failed
or interrupted Maintenance discards the edits, keeps the
previous revision and returns its requests. A Host that was killed discards
them when it next starts that Context, before any inference. A returned
request waits for idle instead of starting Maintenance again by itself; a
budget request is dropped. The high mark stays at the budget. The answer reserves at most half the model window.
At the first freezing and each publication, the system and Agent sections
aim for half the budget. The catalog lists names and points to
`man(target)` when the full descriptions would crowd out other sections.
A change of layout alone does not announce a capability change.
Editing locates entries by id, so entries on pages not read are kept; the
Runtime assigns ids to new entries. Messages arriving after the frozen boundary
stay in the tail. Maintenance occupies the inference lane: inputs arriving
meanwhile wait for the next inference, and running code is not affected.

Idle Maintenance counts only characters due to leave against
`maintenance_idle_min_tail_chars`. The Agent can request Maintenance
with `await me.maintain(reason)`. The first request and the first after either ending of Maintenance choose
the shown tail. A failure leaves the frozen beginning and all entries except state updates intact.
Subtract the beginning, current state, input and other sections from the
budget. The tail takes at most three quarters of the room left. First give
the messages being answered and the latest code and result of continuing
work bounded parts of that room. Then take older entries newest first.
A readable beginning with the sender and the call to read the rest takes
precedence over the three-quarter target, up to the model input limit.

The start, omission line and lengths of shown entries stay fixed across
restarts until the next Maintenance ends. Every new entry joins the next
block. A size crossing asks for Maintenance before sending that request.
The first ordinary request after Maintenance uses the new selection. It
can cross the size mark again only after new work. If the fixed sections
alone exceed the model input limit, the inference fails and the Runtime
replies to the unanswered messages with the reason. When many messages
arrive together, the newest readable ones take precedence. The input names
all the claims and the omission line identifies the earlier entries.
This leaves a quarter of the room for growth after either ending. Earlier
entries stay in `me.context.tail` and the next Maintenance shows them first.
A message that has left the tail travels with the input.

Entries leave the context at publication, and some CodeRuns
never had one. After the tail the prompt therefore counts the messages and
CodeRuns that no entry it shows names as a source, for whatever reason, and
names the calls that read them: `me.history` page by page or by id, and the
search of the Agent's own Handle for messages, code and results.

What stands beside the tail must not take the room of the message to answer,
nor of the Maintenance that repairs it. A fresh state snapshot takes at most half
of the budget and yields room to the input. Its size stays fixed until
Maintenance ends. Each update takes space in the tail.
The standing context and history do too, but only once they do
not fit whole at publication. Over its room,
an entry longer than one common size keeps its start and its end; that size is
halved until all fit, so one more entry rarely changes the others. What does
not fit even then is counted by kind, after what waits for the Agent and the
newest entries. When a message named by the input is absent from the shown
tail, the input carries its text and attachments. The lists of `me.context` hold every entry whole.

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
queued or active, over budget or not. A source-change request waits for the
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
